#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
رادار الصفقات المصري الاحترافي — V41 (High-Precision Multi-Source & Google-Aware Engine)
========================================================================================
التحسينات الجذرية في V41:
1. معايير قبول عالية وصارمة: منع إرسال أي عرض مبني على خصم مشطوب غير موثق أو بلا إثبات سعري حقيقي.
2. تحقق مباشر متعدد المصادر: فحص السعر في المنافسين (أمازون / نون) + فحص أسعار السوق عبر جوجل قبل الإرسال.
3. توسيع نطاق الفحص وتحسين استخراج الموديلات لزيادة عدد المنتجات القابلة للمقارنة الحقيقية.
4. معالجة تقطع فتح جوميا: تنويع الروابط والصفحات، وتقليل التزامن عليها، وتبديل آليات الجلب عند الحجب المؤقت.
5. منع التكرار لمدة 14 يوماً بالرابط وهوية المنتج معاً + الحفاظ على التعلم الذاتي النظيف.
"""

from __future__ import annotations

import concurrent.futures
import hashlib
import html as htmllib
import json
import os
import random
import re
import shutil
import statistics
import subprocess
import sys
import threading
import time
import traceback
import urllib.parse
import queue
from collections import Counter, defaultdict
from datetime import datetime
from typing import Any, Dict, List, Optional, Set, Tuple

print("⚡ بدء تشغيل محرك الصفقات V42 (معايير صارمة + تحقق مباشر + فحص جوجل + تحسين جوميا)...", flush=True)

import requests
from bs4 import BeautifulSoup

try:
    from curl_cffi import requests as cffi_requests
    HAS_CFFI = True
except ImportError:
    HAS_CFFI = False

try:
    import cloudscraper
    HAS_CLOUDSCRAPER = True
except ImportError:
    HAS_CLOUDSCRAPER = False

# ================= الإعدادات والمعايير الصارمة =================
DAY = 86400
BOT_TOKEN = os.environ.get("BOT_TOKEN")
CHAT_ID = os.environ.get("CHAT_ID")
ADMIN_USER_ID = os.environ.get("ADMIN_USER_ID")

MIN_PRODUCT_PRICE_GLOBAL = int(os.environ.get("MIN_PRODUCT_PRICE", 50))
MAX_REALISTIC_DISC = int(os.environ.get("MAX_REALISTIC_DISC", 65))

MIN_CONF_VERIFIED = int(os.environ.get("MIN_CONF_VERIFIED", 72))

MAX_DEALS_AMAZON = 15
# V52.64 (طلب main 19 ديسمبر): سقف 6 تنبيهات في المسحة، والباقي يترحّل للمسحة الجاية بدل ما يتشال.
SEND_CAP_PER_SCAN = int(os.environ.get("SEND_CAP_PER_SCAN", 6))
CARRY_MAX = int(os.environ.get("CARRY_MAX", 180))          # يوم كامل عند السقف (30 مسحة × 6)
CARRY_TTL_S = int(os.environ.get("CARRY_TTL_S", 5400))     # 90 دقيقة: الأقدم من كده سعره بايت
SEND_BUDGET = {"left": SEND_CAP_PER_SCAN}
CARRY_DIAG: Counter = Counter()
MAX_DEALS_NOON = 12
MAX_DEALS_JUMIA = 10
MAX_DEALS_OTHER = int(os.environ.get("MAX_DEALS_PER_STORE", 7))
MAX_TOTAL_SENT_PER_RUN = 30
INSTANT_ALERTS = os.environ.get("INSTANT_ALERTS", "1").strip() != "0"   # V50.3: إرسال كل صفقة فور التحقق

REALERT_DAYS = 14
REALERT_MIN_EXTRA_DROP_RATIO = 0.90

MAX_WORKERS = 10
VERIFY_WORKERS = 5
MAX_LIVE_VERIFICATIONS = 55

# V50: وضع «القمر الصناعي» للابتوب المنزلي — يعمل بجانب GitHub Actions دون أن يمس ملفاته المشتركة
LOCAL_ROLE = os.environ.get("LOCAL_ROLE", "").strip().lower()
SAT = LOCAL_ROLE == "satellite"
SAT_BASE_KEYS: Set[str] = set()
SAT_ONLY_STORES = {"arkdisc"} | ({"jumia"} if (os.environ.get("BROWSER_FETCH", "").strip() == "1") else set()) | ({"amazon"} if (os.environ.get("AMZ_LAPTOP", "").strip() == "1") else set())   # المرحلة 1: اكتشاف أرخص فين فقط (محجوب على السيرفر السحابي)، لا تداخل مع مسح أمازون/نون السحابي
LOCAL_SENT_FILE = os.path.join("local", "sent_local.json")   # الملف الوحيد الذي يكتبه اللابتوب في المستودع
CLOUD_DATA_DIR = "data" if os.path.isdir("data") else "."
DATA_DIR = "local_run" if SAT else CLOUD_DATA_DIR
if SAT:
    os.makedirs(DATA_DIR, exist_ok=True)
STATE_FILE = os.path.join(DATA_DIR, "sent_deals.json")
HISTORY_FILE = os.path.join(DATA_DIR, "history.json")
RULES_FILE = os.path.join(DATA_DIR, "learned_rules.json")

# V49.4: تفضيلات المستخدم الشخصية (إعجابات/حظر) لا تُحفظ علنًا — تُشفَّر داخل learned_rules.json بمفتاح RULES_KEY
RULES_PRIVATE_KEYS = ("liked_brands", "word_strikes", "bigram_strikes", "blocked_deals", "blocked_keywords", "blocked_bigrams")


def _rules_fernet():
    k = os.environ.get("RULES_KEY", "").strip()
    if not k:
        return None
    try:
        from cryptography.fernet import Fernet
        return Fernet(k.encode())
    except Exception:
        return None


def save_rules(rules: dict) -> None:
    payload = dict(rules)
    f = _rules_fernet()
    if f is not None:
        secret = {k2: payload.pop(k2) for k2 in RULES_PRIVATE_KEYS if k2 in payload}
        try:
            payload["_sealed"] = f.encrypt(json.dumps(secret, ensure_ascii=False).encode()).decode()
        except Exception:
            payload.update(secret)
    save_json(RULES_FILE, payload)


def load_rules() -> dict:
    data = load_json(RULES_FILE)
    if isinstance(data, dict) and data.get("_sealed"):
        f = _rules_fernet()
        if f is not None:
            try:
                data.update(json.loads(f.decrypt(data.pop("_sealed").encode()).decode()))
            except Exception as e:
                log(f"⚠ تعذر فك تشفير تفضيلات المستخدم: {e}")
    return data
MARKET_FILE = os.path.join(DATA_DIR, "market_index.json")
BLOCKED_FILE = os.path.join(DATA_DIR, "blocked_stores.json")
STATS_FILE = os.path.join(DATA_DIR, "stats.json")
# V43: إدخالات الذاكرة القديمة (قبل إطلاق V42 = البوت غير الموثق) تحجب التكرار 3 أيام فقط بدل 14
LEGACY_CUTOFF_TS = 1795543920  # 2026-11-24 18:12 UTC
LEGACY_TTL_DAYS = 3
PROOF_MAX_AGE = 2 * DAY  # سجل السوق الأقدم من 48 ساعة لا يصلح دليلاً بدون تحقق حي
STRICT_MATCH_CATS = {"MOB", "LAP", "TV", "APPL"}  # مطابقة صارمة بالموديل فقط
STORE_COOLDOWN = 6 * 3600  # إيقاف مؤقت لمتجر محجوب 6 ساعات
STORE_FAIL_THRESHOLD = 5   # V52.61: عدد الجولات الفاشلة المتتالية قبل الإيقاف المؤقت
DISCOVERY_SIDS = {"arkdisc", "friendsite"}   # مصادر اكتشاف: نجاحها = إن المصدر رد، مش إنه طلّع منتج

UA_LIST = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Safari/605.1.15",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:127.0) Gecko/20100101 Firefox/127.0",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
]
AR_LANG = "ar-EG,ar;q=0.9,en-US;q=0.8,en;q=0.7"

# تحديد سعة متوازي أهدأ لجوميا لتقليل حجب 403/429
_DOMAIN_SEMAPHORES: Dict[str, threading.Semaphore] = {
    "jumia": threading.Semaphore(1),
    "amazon": threading.Semaphore(1),
    "noon": threading.Semaphore(3),
}
_DEFAULT_SEM = threading.Semaphore(3)
AMZ_MIN_GAP = 4.0
_AMZ_LAST = [0.0]

_LIVE_CACHE_LOCK = threading.Lock()
_LIVE_SEARCH_CACHE: Dict[Tuple[str, str], List[dict]] = {}
_GOOGLE_PRICE_CACHE: Dict[str, int] = {}

_AR_DIGITS = "".join(chr(0x0660 + i) for i in range(10)) + "".join(chr(0x06F0 + i) for i in range(10)) + "\u066b\u066c\u060c"
_TRANS = str.maketrans(_AR_DIGITS, "0123456789" * 2 + ".,,")
_AR_NORM_MAP = str.maketrans({"أ": "ا", "إ": "ا", "آ": "ا", "ة": "ه", "ى": "ي", "ؤ": "و", "ئ": "ي", "ـ": ""})
_DIACRITICS_RE = re.compile(r"[\u064B-\u065F]")


def log(msg: str) -> None:
    print(msg, flush=True)


_AR_CH = "\u0600-\u06FF"
_GROC_SHORT_RE_CACHE: Dict[str, Any] = {}


def _has_grocery_word(t: str) -> bool:
    """V48.9: الكلمات القصيرة (<=4 حروف) تُطابق ككلمة كاملة (مع بادئات عربية شائعة) — لا كجزء من كلمة أخرى.
    كان «سكر» يطابق داخل «عسكري» فيُصنَّف واقي عدسة كاميرا كبقالة."""
    for g in _GROCERY_WORDS:
        if len(g) > 4:
            if g in t:
                return True
            continue
        if not re.search(r"[\u0600-\u06FF]", g):
            rx = _GROC_SHORT_RE_CACHE.get(g)
            if rx is None:
                rx = re.compile(r"(?<![a-z0-9])" + re.escape(g) + r"s?(?![a-z0-9])")
                _GROC_SHORT_RE_CACHE[g] = rx
            if rx.search(t):
                return True
            continue
        rx = _GROC_SHORT_RE_CACHE.get(g)
        if rx is None:
            rx = re.compile(r"(?<![" + _AR_CH + r"])(?:وال|بال|لل|ال|و|ب|ل)?" + re.escape(g) + r"(?![" + _AR_CH + r"])")
            _GROC_SHORT_RE_CACHE[g] = rx
        if rx.search(t):
            return True
    return False


SITE_IMG: Dict[str, str] = {}          # V49.0: صور المنتجات لموقع العروض (رابط المنتج -> رابط الصورة)
SITE_POSSIBLE: Dict[str, dict] = {}    # V49.0: عروض محتملة غير متحقق منها (للمراجعة اليدوية فقط، لا تُرسل لتيليجرام)


def _img_key(link: str) -> str:
    return str(link or "").lower().split("?")[0].rstrip("/")


def _add_possible(link: str, title: str, store: str, cat: str, price: int, old: int, why: str,
                  rating: float = 0.0, reviews: int = 0, now: int = 0) -> bool:
    """V52.24 (قرار المستخدم 11 ديسمبر): كل عرض بلا مرجع مستقل يذهب إلى تبويب «عروض محتملة» بدل تيليجرام.
    المرجع المستقل = تاريخ سعر محفوظ لنا لنفس الإعلان، أو مقارنة مع متجر آخر. لا شيء هنا يُرسل لتيليجرام."""
    try:
        clean = _img_key(link)
        price = safe_int(price)
        old = safe_int(old)
        if not clean or price <= 0 or not str(title or "").strip():
            return False
        if len(SITE_POSSIBLE) >= 1500:
            return False
        _dp = round((old - price) / old * 100) if old > price > 0 else 0
        _e = SITE_POSSIBLE.get(clean)
        if _e is not None:
            _e["price"] = price
            _e["ts"] = now or _e.get("ts", 0)
            _e["why"] = why
            if old > price:
                _e["old"] = old
                _e["drop_pct"] = _dp
            return True
        SITE_POSSIBLE[clean] = {
            "id": hashlib.md5(clean.encode()).hexdigest()[:8],
            "title": str(title), "store": str(store or ""), "cat": str(cat or "GEN"),
            "price": price, "old": old if old > price else 0, "drop_pct": _dp,
            "link": str(link), "ts": now, "rating": safe_float(rating), "reviews": safe_int(reviews),
            "why": why, "img": SITE_IMG.get(_img_key(link), ""),
        }
        return True
    except Exception:
        return False


def _note_img(link: str, url: str) -> None:
    try:
        if link and url and str(url).startswith("http") and len(SITE_IMG) < 20000:
            SITE_IMG[_img_key(link)] = str(url)
    except Exception:
        pass


def get_domain_semaphore(store_id: str) -> threading.Semaphore:
    return _DOMAIN_SEMAPHORES.get(store_id, _DEFAULT_SEM)


def safe_int(v: Any, default: int = 0) -> int:
    try:
        if v is None:
            return default
        return int(float(str(v).strip()))
    except (ValueError, TypeError):
        return default


def safe_float(v: Any, default: float = 0.0) -> float:
    try:
        if v is None:
            return default
        return float(str(v).strip().replace(",", "."))
    except (ValueError, TypeError):
        return default


def normalize_text(text: str) -> str:
    if not text:
        return ""
    s = _DIACRITICS_RE.sub("", str(text).lower().translate(_TRANS).translate(_AR_NORM_MAP))
    return re.sub(r"\s+", " ", s).strip()


def tokenize_words(text: str) -> Set[str]:
    return set(re.findall(r"[a-z0-9]+|[\u0600-\u06FF]+", normalize_text(text)))


def extract_bigrams(text: str) -> Set[str]:
    words = [w for w in re.findall(r"[a-z0-9]+|[\u0600-\u06FF]+", normalize_text(text)) if len(w) >= 3]
    return {f"{words[i]} {words[i+1]}" for i in range(len(words) - 1)}


def sanitize_url(url: str) -> str:
    if not url:
        return ""
    u = url.strip()
    if not u.startswith(("http://", "https://")):
        return ""
    return htmllib.escape(u, quote=True)


BASE_INSTALLMENT_WORDS = tuple(normalize_text(w) for w in (
    "قسط", "شهري", "شهريا", "شهرياً", "ميني كاش", "minicash", "/شهر", "per month",
    "تقسيط", "أقساط", "اقساط", "installment", "/mo", "بدون فوائد", "دفعة مقدمة", "تمويل"
))

PHONE_ACCESSORY_WORDS_NORM: Set[str] = {normalize_text(w) for w in (
    "جراب", "اسكرينه", "اسكرينة", "لاصقه حمايه", "لاصقة حماية", "حامي شاشه",
    "phone case", "screen protector", "tempered glass", "حامل موبايل", "وصله شاحن",
    "كفر موبايل", "غطاء حمايه", "حافظه موبايل", "استيك ساعه", "سوار بديل"
)}

GENERIC_SHIELD_WORDS: Set[str] = {normalize_text(w) for w in (
    "رجالي", "حريمي", "نسائي", "اطفال", "للرجال", "للنساء", "للجنسين", "شبابي",
    "اسود", "ابيض", "ازرق", "احمر", "اخضر", "رمادي", "فضي", "ذهبي", "بيج", "بني", "كحلي", "وردي",
    "كبير", "صغير", "متوسط", "مقاس", "حجم", "لون", "اصلي", "جديد", "ضمان", "محلي", "مصر", "الوكيل",
    "بلوتوث", "لاسلكي", "سلكي", "شحن", "سريع", "بطاريه", "قويه", "سمارت", "ذكي", "رقمي", "انالوج",
    "قطن", "جلد", "معدن", "ستانلس", "بلاستيك", "زجاج", "كهربائي", "يدوي", "متعدد", "الاستخدامات",
    "مجموعه", "طقم", "عبوه", "قطعه", "قطع", "كيلو", "جرام", "لتر", "ملي", "بوصه", "واط", "فولت",
    "black", "white", "blue", "silver", "gold", "grey", "gray", "red", "green", "men", "women",
    "original", "new", "smart", "wireless", "bluetooth", "fast", "charging", "dual", "sim", "edition",
    "middle", "east", "egypt", "warranty", "official", "pack", "piece", "pieces", "set", "kit",
    "stainless", "steel", "cotton", "leather", "digital", "analog", "electric", "portable", "mini"
)}

PROTECTED_WORDS_NORM: Set[str] = GENERIC_SHIELD_WORDS | {normalize_text(w) for w in (
    "samsung", "سامسونج", "apple", "ابل", "iphone", "ايفون", "ipad", "ايباد",
    "xiaomi", "شاومي", "redmi", "ريدمي", "poco", "بوكو", "realme", "ريلمي",
    "oppo", "اوبو", "vivo", "فيفو", "infinix", "انفينكس", "tecno", "تكنو",
    "honor", "هونر", "huawei", "هواوي", "nokia", "نوكيا", "anker", "انكر",
    "soundcore", "ساوندكور", "oraimo", "اورايمو", "jbl", "sony", "سوني",
    "lg", "toshiba", "توشيبا", "sharp", "شارب", "tornado", "تورنيدو",
    "fresh", "فريش", "beko", "بيكو", "zanussi", "زانوسي", "kiriazi", "كريازي",
    "unionaire", "يونيون", "carrier", "كاريير", "midea", "ميديا", "haier", "هاير",
    "dell", "ديل", "hp", "lenovo", "لينوفو", "asus", "اسوس", "acer", "ايسر",
    "msi", "philips", "فيليبس", "braun", "براون", "tefal", "تيفال", "تروفال",
    "moulinex", "مولينكس", "kenwood", "كينوود", "black", "decker", "dyson",
    "karcher", "كارشر", "logitech", "razer", "redragon", "hyperx",
    "casio", "كاسيو", "seiko", "سيكو", "citizen", "سيتيزن", "fossil", "فوسيل",
    "tommy", "تومي", "adidas", "اديداس", "nike", "نايكي", "puma", "بوما",
    "skechers", "سكيتشرز", "defacto", "ديفاكتو", "lc waikiki", "وايكيكي",
    "lattafa", "لطافه", "armaf", "ارماف", "afnan", "افنان", "rasasi", "رصاصي",
    "sauvage", "سوفاج", "dior", "ديور", "chanel", "شانيل", "versace", "فرزاتشي",
    "bosch", "بوش", "makita", "ماكيتا", "dewalt", "ديوالت", "stanley", "ستانلي",
    "total", "توتال", "ingco", "انجكو", "apt", "crown", "كراون",
    "nescafe", "نسكافيه", "lipton", "ليبتون", "ariel", "اريال", "persil", "برسيل",
    "tide", "تايد", "downy", "داوني", "fairy", "فيري", "crystal", "كريستال",
    "سماعة", "موبايل", "هاتف", "شاشة", "تلفزيون", "لابتوب", "غسالة", "ثلاجة",
    "تكييف", "ميكروويف", "قلاية", "خلاط", "مكواة", "مكنسة", "شاحن", "باور",
    "ساعة", "عطر", "برفان", "حذاء", "كوتشي", "تيشيرت", "بنطلون", "قميص", "جاكيت",
    "شنيور", "صاروخ", "مفك", "عدة", "زيت", "ارز", "مكرونة", "قهوة", "شاي"
)}

_GENERIC_BRAND_WORDS = {"generic", "جينيريك", "جينريك", "عام", "بدون علامه", "غير محدد", "no brand", "unbranded"}

_CUR_PRICE_RE = re.compile(
    r"(?:(\d{1,3}(?:,\d{3})+|\d{2,6})\s*(?:ج\.?م\.?|جنيه|جنية|EGP|L\.?E\.?)"
    r"|(?:ج\.?م\.?|جنيه|جنية|EGP|L\.?E\.?)\s*(\d{1,3}(?:,\d{3})+|\d{2,6}))",
    re.I
)
_EGP_TOKEN_RE = re.compile(r"(?:ج\.?م|جنيه|جنية|\bEGP\b|\bL\.?E\.?\b)", re.I)
_FOREIGN_CUR_RE = re.compile(r"(?:\$|€|£|\bUSD\b|\bSAR\b|\bAED\b|\bKWD\b|\bريال\b|\bدرهم\b|\bدولار\b|\bدينار\b)", re.I)
_UNIT_PRICE_RE = re.compile(r"(?:/\s*(?:\d+\s*)?(?:جرام|جم|كجم|كيلو|مل|ملي|لتر|قطعه|قطعة|count|g|kg|ml|l|oz)\b|لكل\s+\d+)", re.I)

_REAL_COUPON_CODE_RE = re.compile(
    r"(?:كود\s*خصم\s*[:\s]*([A-Za-z0-9_-]{3,15})|كوبون\s*[:\s]*([A-Za-z0-9_-]{3,15})|وفر\s+\d+\s*(?:%|ج\.?م|جنيه)\s*مع\s*الكوبون|خصم\s+\d+\s*(?:%|ج\.?م|جنيه)\s*مع\s*الكوبون|\bsave\s+\d+%?\s*with\s*coupon|\bpromo\s*code\s*[:\s]*([A-Za-z0-9_-]{3,15})|\bcoupon\s*[:\s]*([A-Za-z0-9_-]{3,15}))",
    re.I
)

_EVENT_BADGE_RE = re.compile(
    r"(?:الجمعه\s*البيضاء|الجمعه\s*الصفراء|بلاك\s*فرايدي|عرض\s*محدود|صفقه\s*اليوم|عرض\s*اليوم|فلاش\s*سيل|تخفيضات\s*نوفمبر|white\s*friday|yellow\s*friday|black\s*friday|limited\s*time\s*deal|lightning\s*deal|flash\s*sale)",
    re.I
)

_NON_MODEL_ALPHANUM_RE = re.compile(
    r"^(?:\d+(?:w|mah|mp|hz|v|a|mm|cm|m|rpm|btu|bar|psi|db|fps|nit|nits|gb|tb|ml|gm|g|kg|l|pcs|th|nm|ghz|mhz|kw|hp|oz)"
    r"|ip\d{2}|usb\d?|usbc|typec|wifi\d?|bt\d(?:\.\d)?|ddr\d|lpddr\d[x]?|pcie\d|win\d{2}|hdr\d*|gen\d{1,2}|cat\d[a-z]?"
    r"|m\.?2|fhd|uhd|qhd|4k|8k|2k|3d|5g|4g|3g|2g|lte|nfc|gps|led|lcd|ips|oled|qled|edp|edt|edc|202\d)$",
    re.I
)


# ================= إدارة الملفات وتنظيف البيانات =================

def sanitize_state(raw_state: Any) -> dict:
    if not isinstance(raw_state, dict):
        return {}
    clean = {}
    for k, v in raw_state.items():
        if isinstance(k, str) and isinstance(v, dict):
            clean[k] = {
                "price": safe_int(v.get("price")),
                "ts": safe_int(v.get("ts")),
                "title": str(v.get("title") or ""),
                "brand": str(v.get("brand") or ""),
                "category": str(v.get("category") or "GEN"),
                "variant_key": str(v.get("variant_key") or ""),
                "store": str(v.get("store") or ""),
                "kw": str(v.get("kw") or ""),
                "link": str(v.get("link") or ""),
                "message_id": safe_int(v.get("message_id")),
                "auto_rewarded": bool(v.get("auto_rewarded", False)),
                "rated_by": [str(u) for u in (v.get("rated_by") or []) if isinstance(u, (str, int))]
            }
            # V48.8: حقول المراجعة (V48.4) كانت تُمسح عند كل تحميل للحالة — تُحفظ الآن
            if v.get("alert"):
                clean[k]["alert"] = str(v.get("alert"))[:1800]
            # V52.68 (ملاحظة main): "watch" كانت مش في القائمة فتنبيهات المتابعة كانت بتتحول لصفقة عادية عند التحميل
            if v.get("via") in ("own_page", "listing", "ark", "lowqta", "watch"):
                clean[k]["via"] = v.get("via")
            # V52.68: الحقول اللي بيحتاجها حارس التكرار القريب (V52.67) كانت بتضيع عند التحميل
            if v.get("sid"):
                clean[k]["sid"] = str(v.get("sid"))
            if v.get("ref_price"):
                clean[k]["ref_price"] = safe_int(v.get("ref_price"))
            if isinstance(v.get("site"), dict):
                _s = v["site"]
                clean[k]["site"] = {"img": str(_s.get("img") or "")[:300], "ref_price": safe_int(_s.get("ref_price")),
                                    "saving_pct": safe_int(_s.get("saving_pct")), "deal_type": str(_s.get("deal_type") or "")[:80],
                                    "rating": safe_float(_s.get("rating")), "reviews": safe_int(_s.get("reviews"))}
            if isinstance(v.get("src_age_h"), (int, float)):
                clean[k]["src_age_h"] = float(v["src_age_h"])
    return clean


def sanitize_history(raw_history: Any, now: int) -> dict:
    if not isinstance(raw_history, dict):
        return {}
    clean = {}
    for k, v in raw_history.items():
        if isinstance(k, str) and isinstance(v, dict):
            valid_pts = []
            raw_pts = v.get("pts")
            if isinstance(raw_pts, list):
                for item in raw_pts:
                    if isinstance(item, (list, tuple)) and len(item) == 2:
                        ts_v = safe_int(item[0])
                        p_v = safe_int(item[1])
                        if p_v >= MIN_PRODUCT_PRICE_GLOBAL and 1600000000 < ts_v <= now:
                            valid_pts.append([ts_v, p_v])
            ts_latest = safe_int(v.get("ts"), default=now)
            rec = {"pts": valid_pts, "ts": ts_latest}
            if v.get("vk"):
                rec["vk"] = str(v.get("vk"))
            if v.get("st"):
                rec["st"] = get_canonical_store_id(str(v.get("st")))
            clean[k] = rec
    return clean


def sanitize_market_index(raw_market: Any, now: int) -> dict:
    if not isinstance(raw_market, dict):
        return {}
    clean = {}
    cutoff = now - 14 * DAY
    for mkey, store_map in raw_market.items():
        if not isinstance(mkey, str) or not isinstance(store_map, dict):
            continue
        valid_stores = {}
        for st_id, rec in store_map.items():
            if isinstance(rec, (list, tuple)) and len(rec) >= 2:
                p_v = safe_int(rec[0])
                ts_v = safe_int(rec[1])
                if p_v >= MIN_PRODUCT_PRICE_GLOBAL and ts_v >= cutoff:
                    canon_st = get_canonical_store_id(str(st_id))
                    entry = [p_v, ts_v, str(rec[2]) if len(rec) > 2 else ""] + ([str(rec[3])[:90]] if len(rec) > 3 and rec[3] else [])
                    prev = valid_stores.get(canon_st)
                    if not prev or ts_v > safe_int(prev[1]) or (ts_v == safe_int(prev[1]) and p_v < safe_int(prev[0])):
                        valid_stores[canon_st] = entry
        if valid_stores:
            clean[mkey] = valid_stores
    return clean


def sanitize_rules(raw_rules: Any) -> dict:
    if not isinstance(raw_rules, dict):
        raw_rules = {}

    raw_strikes = raw_rules.get("word_strikes") or {}
    strikes = {
        str(k): safe_int(v)
        for k, v in raw_strikes.items()
        if safe_int(v) > 0 and normalize_text(str(k)) not in PROTECTED_WORDS_NORM
    }

    raw_blocked_kw = raw_rules.get("blocked_keywords") or []
    blocked_keywords = [
        str(x) for x in raw_blocked_kw
        if isinstance(x, str) and normalize_text(x) not in PROTECTED_WORDS_NORM
    ]

    bigram_strikes = {
        str(k): safe_int(v)
        for k, v in (raw_rules.get("bigram_strikes") or {}).items()
        if safe_int(v) > 0 and not (set(normalize_text(str(k)).split()) <= PROTECTED_WORDS_NORM)
    }
    blocked_bigrams = [
        str(x) for x in (raw_rules.get("blocked_bigrams") or [])
        if isinstance(x, str) and not (set(normalize_text(x).split()) <= PROTECTED_WORDS_NORM)
    ]

    liked = {str(k): safe_int(v) for k, v in (raw_rules.get("liked_brands") or {}).items() if safe_int(v) != 0}
    cat_affinity = {str(k): safe_int(v) for k, v in (raw_rules.get("category_affinity") or {}).items() if safe_int(v) != 0}
    store_mod = {str(k): safe_int(v) for k, v in (raw_rules.get("store_discount_modifiers") or {}).items() if -4 <= safe_int(v) <= 15}
    page_cursors = {str(k): safe_int(v, 1) for k, v in (raw_rules.get("page_cursors") or {}).items() if 1 <= safe_int(v, 1) <= 14}
    # V52.57: مؤشر دوران أقسام المتتبع الخارجي كان بيتحفظ في rules ثم يُسقطه الوايت-ليست هنا،
    # فكل مسحة كانت ترجع لقسم «beauty» — نفس عطل V52.6 اللي حصل مع ضغط الحجب.
    _fs_n = len(globals().get("FRIENDSITE_CATS") or []) or 24
    fs_cat_idx = max(0, safe_int(raw_rules.get("fs_cat_idx"))) % _fs_n
    # V52.60 (فحص الذهاب والعودة اللي main طلبه): كل مفتاح بيكتبه البوت في rules لازم يرجع من هنا.
    # اللي كان ناقص كان بيضيع كل مسحة: daily_report_date (تقرير اليوم اتبعت مرتين ليلة 18/17)،
    # store_fail_counts (إيقاف المتجر بعد 5 فشولات عمره ما اشتغل)، tg_leads_seen، تقييمات نون، وحساب ميزانية أمازون.
    _drd = str(raw_rules.get("daily_report_date") or "")
    daily_report_date = _drd if re.match(r"^\d{4}-\d{2}-\d{2}$", _drd) else ""
    store_fail_counts = {str(k): min(100, max(0, safe_int(v))) for k, v in (raw_rules.get("store_fail_counts") or {}).items() if safe_int(v) >= 0}
    tg_leads_seen = [str(x) for x in (raw_rules.get("tg_leads_seen") or []) if isinstance(x, (str, int))][-400:]
    noon_ratings = {}
    for k, v in (raw_rules.get("noon_ratings") or {}).items():
        if isinstance(v, list) and len(v) >= 2 and safe_float(v[0]) > 0:
            noon_ratings[str(k)] = [round(safe_float(v[0]), 1), safe_int(v[1])]
    _br_raw = raw_rules.get("noon_rating_breaker")
    noon_rating_breaker = ({"until": safe_int(_br_raw.get("until")), "fails": safe_int(_br_raw.get("fails"))}
                           if isinstance(_br_raw, dict) else None)
    _abl = raw_rules.get("amz_budget_last")
    amz_budget_last = ({"blocked": safe_int(_abl.get("blocked")), "ok_pages": safe_int(_abl.get("ok_pages")),
                        "tier": str(_abl.get("tier") or "normal")} if isinstance(_abl, dict) else {})
    send_carry = []
    for _e in (raw_rules.get("send_carry") or [])[:CARRY_MAX]:
        if isinstance(_e, dict) and isinstance(_e.get("it"), dict) and str(_e.get("sid") or ""):
            send_carry.append({"sid": str(_e["sid"]), "ts": safe_int(_e.get("ts")), "it": _e["it"]})
    impact = {}
    for k, v in (raw_rules.get("impact") or {}).items():
        if not isinstance(v, dict):
            continue
        _rows = [[safe_int(r[0]), safe_int(r[1]), safe_int(r[2])] for r in (v.get("win") or [])
                 if isinstance(r, list) and len(r) >= 3][-IMPACT_WINDOW_SCANS:]
        impact[str(k)] = {"win": _rows, "scans": len(_rows),
                          "checked": sum(r[1] for r in _rows), "sent": sum(r[2] for r in _rows),
                          "warned": safe_int(v.get("warned"))}

    schema_ver = safe_int(raw_rules.get("schema_version"), 0)
    if schema_ver < 41:
        kw_scores: Dict[str, int] = {}
        log("🧹 ترقية الذاكرة إلى V41: إعادة معايرة نقاط الكلمات وتطهير الكلمات العامة.")
    else:
        kw_scores = {str(k): safe_int(v, 0) for k, v in (raw_rules.get("keyword_scores") or {}).items() if -10 <= safe_int(v, 0) <= 100}

    model_baselines = {}
    for k, v in (raw_rules.get("model_baselines") or {}).items():
        if isinstance(k, str) and isinstance(v, dict):
            med = safe_int(v.get("med"))
            cnt = safe_int(v.get("cnt"))
            ts = safe_int(v.get("ts"))
            if med >= MIN_PRODUCT_PRICE_GLOBAL and cnt > 0:
                model_baselines[k] = {"med": med, "cnt": cnt, "ts": ts}

    store_zero_streak = {str(k): max(0, safe_int(v)) for k, v in (raw_rules.get("store_zero_streak") or {}).items() if safe_int(v) > 0}
    stats_raw = raw_rules.get("stats") or {}
    _snap_raw = raw_rules.get("amz_ff_snapshot") or {}
    return {
        "schema_version": 41,
        "webhook_cleared": bool(raw_rules.get("webhook_cleared", False)),
        "last_update_id": safe_int(raw_rules.get("last_update_id")),
        "run_counter": safe_int(raw_rules.get("run_counter")),
        "blocked_deals": [str(x) for x in (raw_rules.get("blocked_deals") or []) if isinstance(x, (str, int))],
        "blocked_keywords": blocked_keywords,
        "blocked_bigrams": blocked_bigrams,
        "word_strikes": strikes,
        "bigram_strikes": bigram_strikes,
        "liked_brands": liked,
        "category_affinity": cat_affinity,
        "store_discount_modifiers": store_mod,
        "page_cursors": page_cursors,
        "fs_cat_idx": fs_cat_idx,
        "daily_report_date": daily_report_date,
        "store_fail_counts": store_fail_counts,
        "store_zero_streak": store_zero_streak,
        "tg_leads_seen": tg_leads_seen,
        "noon_ratings": noon_ratings,
        "noon_rating_breaker": noon_rating_breaker,
        "amz_budget_last": amz_budget_last,
        "send_carry": send_carry,
        "impact": impact,
        # تشخيصات بتتكتب كل مسحة — بنحفظها كمان عشان فحص الذهاب والعودة يبقى بلا استثناءات
        "exp_mode": str(raw_rules.get("exp_mode") or "baseline"),
        "exp_paced_req": bool(raw_rules.get("exp_paced_req")),
        "exp_paced_applied": bool(raw_rules.get("exp_paced_applied")),
        "exp_depth_req": bool(raw_rules.get("exp_depth_req")),
        "exp_depth_applied": bool(raw_rules.get("exp_depth_applied")),
        "depth_boost": bool(raw_rules.get("depth_boost")),
        "amz_paced": bool(raw_rules.get("amz_paced")),
        "amz_hour_mode": str(raw_rules.get("amz_hour_mode") or ""),
        "keyword_scores": kw_scores,
        "model_baselines": model_baselines,
        "stats": {
            "total_positive": safe_int(stats_raw.get("total_positive")),
            "total_negative": safe_int(stats_raw.get("total_negative")),
            "auto_verified_wins": safe_int(stats_raw.get("auto_verified_wins")),
            "fake_caught_live": safe_int(stats_raw.get("fake_caught_live")),
            "google_cheaper_caught": safe_int(stats_raw.get("google_cheaper_caught")),
            "arkhas_cheaper_caught": safe_int(stats_raw.get("arkhas_cheaper_caught")),   # V47.1: حفظ العداد عبر الجولات (من مراجعة اقتراح Gemini)
            "last_decay_ts": safe_int(stats_raw.get("last_decay_ts"))
        },
        "fetch_backoff": {str(k): min(BACKOFF_MAX, max(0.0, safe_float(v))) for k, v in (raw_rules.get("fetch_backoff") or {}).items() if safe_float(v) > 0},   # V48.1
        # V52.6: ضغط الحجب ومستوى ميزانية أمازون كانا يُحفظان ثم يُسقطان هنا عند التحميل، فيعود كل مسحة إلى الافتراضي ولا تُصغَّر الميزانية أبداً
        "amz_block_pressure": max(0.0, safe_float(raw_rules.get("amz_block_pressure"))),
        "amz_budget_tier": "low" if str(raw_rules.get("amz_budget_tier") or "").strip().lower() == "low" else "normal",
        "amz_ff_snapshot": {
            "blocked": safe_int(_snap_raw.get("blocked")) if isinstance(_snap_raw, dict) else 0,
            "ok_pages": safe_int(_snap_raw.get("ok_pages")) if isinstance(_snap_raw, dict) else 0,
        }
    }


def load_json(path: str) -> dict:
    for p in (path, os.path.basename(path), os.path.join("data", os.path.basename(path))):
        if os.path.exists(p):
            try:
                with open(p, encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    try:
                        shutil.copy2(p, p + ".last_good_bak")
                    except Exception:
                        pass
                    return data
            except Exception:
                if os.path.exists(p + ".last_good_bak"):
                    try:
                        with open(p + ".last_good_bak", encoding="utf-8") as fb:
                            d_bak = json.load(fb)
                        if isinstance(d_bak, dict):
                            shutil.copy2(p + ".last_good_bak", p)
                            return d_bak
                    except Exception:
                        pass
    return {}


def save_json(path: str, data: dict) -> bool:
    if not isinstance(data, dict):
        return False
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        tmp_path = path + ".tmp"
        serialized = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        json.loads(serialized)
        with open(tmp_path, "w", encoding="utf-8") as f:
            f.write(serialized)
        os.replace(tmp_path, path)
        return True
    except Exception as e:
        log(f"⚠ تعذر حفظ {path}: {e}")
        return False


def _git_sync_with_priority() -> bool:
    """V49.5: دمج مع origin/main مع أولوية لنسخة البوت المحلية من ملفات الحالة عند التعارض.
    V52.3: صار يفشل بصوت عالٍ. قبل هذا كان يرجع True في كل الحالات تقريباً، فالتزام عالق واحد
    يُفشل كل المسحات في الجولة كلها بصمت (حدث اليوم من 09:25 حتى نهاية الجولة)."""
    subprocess.run(["git", "fetch", "origin", "main"], capture_output=True, check=False)
    rb = subprocess.run(["git", "rebase", "--autostash", "origin/main"], capture_output=True, text=True, check=False)
    if rb.returncode == 0:
        return True
    if not _is_git_rebase_in_progress():
        log(f"⚠ مزامنة git فشلت بلا rebase: {(rb.stderr or rb.stdout or '').strip()[:300]}")   # V52.3
        return False
    for _ in range(10):
        if not _is_git_rebase_in_progress():
            return True
        conf = subprocess.run(["git", "diff", "--name-only", "--diff-filter=U"], capture_output=True, text=True, check=False)
        files = [f for f in conf.stdout.splitlines() if f.strip()]
        if files:
            subprocess.run(["git", "checkout", "--theirs", "--"] + files, capture_output=True, check=False)
            subprocess.run(["git", "add", "--"] + files, capture_output=True, check=False)
        cont = subprocess.run(["git", "-c", "core.editor=true", "rebase", "--continue"], capture_output=True, text=True, check=False)
        if cont.returncode == 0:
            return True
        if not _is_git_rebase_in_progress():
            log(f"⚠ rebase توقف: {(cont.stderr or cont.stdout or '').strip()[:300]}")   # V52.3
            return False
        subprocess.run(["git", "rebase", "--skip"], capture_output=True, check=False)   # التزام أصبح فارغًا بعد الحل
    subprocess.run(["git", "rebase", "--abort"], capture_output=True, check=False)
    log("⚠ rebase لم يكتمل بعد 10 محاولات — أُلغي، سنبدأ الجولة القادمة من origin/main")   # V52.3
    return False


def _is_git_rebase_in_progress() -> bool:
    res = subprocess.run(["git", "rev-parse", "--git-dir"], capture_output=True, text=True, check=False)
    if res.returncode != 0:
        return False
    git_dir = res.stdout.strip()
    return os.path.exists(os.path.join(git_dir, "rebase-merge")) or os.path.exists(os.path.join(git_dir, "rebase-apply"))


def _sat_prepare() -> None:
    """V50 (لابتوب فقط): انسخ آخر ملفات السحابة إلى مجلد محلي غير متتبَّع. لا نكتب فوق ملفات السحابة أبدًا."""
    for fn in ("sent_deals.json", "history.json", "learned_rules.json", "market_index.json"):
        src = os.path.join(CLOUD_DATA_DIR, fn)
        if os.path.exists(src):
            try:
                shutil.copyfile(src, os.path.join(DATA_DIR, fn))
            except Exception as e:
                log(f"⚠ نسخ {fn} فشل: {e}")
    bf = os.path.join(DATA_DIR, "blocked_stores.json")
    if not os.path.exists(bf):
        with open(bf, "w", encoding="utf-8") as f:
            f.write("{}")
    # blocked_stores.json محلي بالكامل: إيقاف أرخص فين على السحابة لا يوقفه عند اللابتوب (إنترنت البيت مختلف)


def _merge_local_sent(state: dict) -> int:
    """يضم عروض اللابتوب المرسلة (local/sent_local.json) إلى الذاكرة حتى لا تتكرر من أي طرف."""
    try:
        loc = load_json(LOCAL_SENT_FILE)
    except Exception:
        return 0
    n = 0
    if isinstance(loc, dict):
        for k, v in loc.items():
            if isinstance(v, dict) and k not in state:
                state[k] = v
                n += 1
    return n


def _commit_satellite(state: dict, base_keys: Set[str]) -> bool:
    """V50: اللابتوب يدفع ملفين فقط (local/sent_local.json و local/ark_cache.json). لا تعارض مع ملفات السحابة."""
    try:
        new = {k: v for k, v in state.items() if k not in base_keys and isinstance(v, dict)}
        files: List[str] = []
        if new:
            os.makedirs("local", exist_ok=True)
            cur = load_json(LOCAL_SENT_FILE)
            cur = cur if isinstance(cur, dict) else {}
            cur.update(new)
            cutoff = int(time.time()) - 16 * DAY
            cur = {k: v for k, v in cur.items() if isinstance(v, dict) and safe_int(v.get("ts")) >= cutoff}
            save_json(LOCAL_SENT_FILE, cur)
            files.append(LOCAL_SENT_FILE)
        if _ARK_ORACLE_DIRTY[0] and os.path.exists(ARK_REMOTE_FILE):
            files.append(ARK_REMOTE_FILE)
        if not files:
            return True
        subprocess.run(["git", "config", "user.name", "deals-radar-laptop"], check=False)
        subprocess.run(["git", "config", "user.email", "laptop@users.noreply.github.com"], check=False)
        _ad = subprocess.run(["git", "add", "--"] + files, capture_output=True, text=True, check=False)
        if _ad.returncode != 0:
            log(f"⚠ اللابتوب: git add فشل: {(_ad.stderr or _ad.stdout or '').strip()[:300]}")   # V52.0: كان الفشل صامتاً
        c = subprocess.run(["git", "commit", "-m", "chore: laptop sent list / proof cache", "--only", "--"] + files, capture_output=True, text=True, check=False)
        if c.returncode != 0:
            log(f"⚠ اللابتوب: git commit فشل: {(c.stderr or c.stdout or '').strip()[:300]}")
            return False
        for _ in range(2):
            if not _git_sync_with_priority():
                log("⚠ اللابتوب: مزامنة git (rebase) فشلت")
                break
            _pu = subprocess.run(["git", "push", "origin", "main"], capture_output=True, text=True, check=False)
            if _pu.returncode == 0:
                log("💾 اللابتوب: تم رفع " + " و ".join(files))
                return True
            log(f"⚠ اللابتوب: git push فشل: {(_pu.stderr or _pu.stdout or '').strip()[-300:]}")
        subprocess.run(["git", "fetch", "origin", "main"], capture_output=True, check=False)
        subprocess.run(["git", "reset", "--soft", "origin/main"], capture_output=True, check=False)
        return False
    except Exception as e:
        log(f"⚠ خطأ رفع اللابتوب: {e}")
        return False


# V52.33 (طلب المستخدم 15 ديسمبر): تقييمات نون — قوائم نون مالهاش تقييم في HTML،
# فبنجيبه من نفس API اللي صفحة نون بتستخدمه (بحث بالـ SKU) ونحطه على كروت الموقع.
NOON_RATING_MAX_PER_SCAN = 8   # V52.36: نون بقت بترفض الطلبات الكتير من نفس العنوان — جرعة صغيرة كل مسحة
NOON_RATING_DIAG: Counter = Counter()
_NOON_RATING_CACHE: Dict[str, Tuple[float, int]] = {}


def _noon_sku_from_link(link: str) -> str:
    m = re.search(r"/([A-Za-z0-9]{8,})/p/?$", (link or "").split("?")[0].rstrip("/"), re.I)
    return m.group(1).upper() if m else ""


def _noon_rating_lookup(sku: str) -> Tuple[float, int]:
    """تقييم منتج نون من API البحث بالـ SKU. بيرجع (0,0) لو مش متاح — مش بيخترع رقم."""
    if not sku:
        return (0.0, 0)
    if sku in _NOON_RATING_CACHE:
        return _NOON_RATING_CACHE[sku]
    res: Tuple[float, int] = (0.0, 0)
    _url = "https://www.noon.com/_svc/catalog/api/v3/u/search"
    _hdr = {"Accept": "application/json", "Accept-Language": AR_LANG,
            "User-Agent": random.choice(UA_LIST) if UA_LIST else "Mozilla/5.0"}
    _payload = None
    _definitive = False
    for _attempt in range(2):
        try:
            if _attempt == 1 and HAS_CFFI:   # نفس مسار الفحص اللي بيشتغل مع نون في المسحة العادية
                r = cffi_requests.get(_url, params={"q": sku.lower(), "limit": 5},
                                      headers={"Accept": "application/json", "Accept-Language": AR_LANG},
                                      impersonate="chrome120", timeout=10)
            else:
                r = requests.get(_url, params={"q": sku.lower(), "limit": 5}, headers=_hdr, timeout=10)
            NOON_RATING_DIAG["st_" + str(r.status_code)] += 1
            if r.status_code == 200:
                _payload = r.json()
                break
        except Exception:
            continue
    try:
        if _payload is not None:
            _definitive = True
            NOON_RATING_DIAG["hits_" + ("some" if (_payload.get("hits") or []) else "none")] += 1
            for h in (_payload.get("hits") or []):
                if str(h.get("sku") or "").upper() != sku:
                    continue
                pr = h.get("product_rating") or {}
                val = safe_float(pr.get("value"))
                cnt = safe_int(pr.get("count"))
                if 0 < val <= 5:
                    res = (round(val, 1), cnt)
                break
    except Exception:
        res = (0.0, 0)
    if res[0] > 0 or _definitive:
        _NOON_RATING_CACHE[sku] = res   # V52.34: نتائج مؤكدة بس (تقييم موجود، أو 200 برد فاضي) — أي فشل شبكة يتعاد في المسحة الجاية
    return res


_NOON_TRIED: Set[str] = set()   # V52.34: عشان كل مسحة تاخد كروت جديدة بدل ما تلف على نفس أول 40


def _enrich_noon_ratings(rules: Optional[dict] = None, limit: int = NOON_RATING_MAX_PER_SCAN, budget_s: float = 90.0) -> None:
    """يحط تقييم نون على كروت الموقع اللي هتتعرض.
    V52.35: التقييم بيتخزن في rules["noon_ratings"] بالـSKU، فالكارت بيفضل متقيّم في المسحات الجاية
    من غير ما نطلب من نون تاني. الطلبات الجديدة بميزانية وقت، وأي فشل = الكارت يفضل من غير تقييم."""
    _store = (rules or {}).get("noon_ratings")
    if not isinstance(_store, dict):
        _store = {}
        if rules is not None:
            rules["noon_ratings"] = _store
    # 1) تطبيق اللي محفوظ (بلا شبكة)
    for clean, e in list(SITE_POSSIBLE.items()):
        try:
            if not isinstance(e, dict) or safe_float(e.get("rating")) > 0:
                continue
            if "نون" not in str(e.get("store") or ""):
                continue
            _sku0 = _noon_sku_from_link(str(e.get("link") or clean))
            _hit0 = _store.get(_sku0) if _sku0 else None
            if isinstance(_hit0, list) and len(_hit0) >= 2 and safe_float(_hit0[0]) > 0:
                e["rating"] = safe_float(_hit0[0])
                e["reviews"] = safe_int(_hit0[1])
                NOON_RATING_DIAG["from_store"] += 1
        except Exception:
            continue
    # V52.37: قاطع — لو نون رفضت طلباتنا في مسحتين ورا بعض، نوقف المحاولات 6 ساعات بدل ما نضيّع 80 ثانية كل مسحة.
    _br = (rules or {}).get("noon_rating_breaker") if rules is not None else None
    if isinstance(_br, dict) and safe_int(_br.get("until")) > time.time():
        NOON_RATING_DIAG["breaker_open"] += 1
        if NOON_RATING_DIAG:
            log(f"⭐ تقييمات نون: {dict(NOON_RATING_DIAG)}")
        return
    done = 0
    _t0 = time.time()
    for clean, e in list(SITE_POSSIBLE.items()):
        if done >= limit:
            break
        if time.time() - _t0 > budget_s:
            NOON_RATING_DIAG["budget_stop"] += 1
            break
        try:
            if not isinstance(e, dict) or safe_float(e.get("rating")) > 0:
                continue
            if "نون" not in str(e.get("store") or ""):
                continue
            sku = _noon_sku_from_link(str(e.get("link") or clean))
            if not sku:
                NOON_RATING_DIAG["no_sku"] += 1
                continue
            if sku in _NOON_TRIED:
                NOON_RATING_DIAG["rotated"] += 1
                continue
            _NOON_TRIED.add(sku)
            time.sleep(0.8)   # V52.36: فاصل بسيط بين الطلبات
            val, cnt = _noon_rating_lookup(sku)
            done += 1
            NOON_RATING_DIAG["attempted"] += 1
            if val > 0:
                e["rating"] = val
                e["reviews"] = cnt
                _store[sku] = [val, cnt, int(time.time())]
                NOON_RATING_DIAG["ok"] += 1
            else:
                NOON_RATING_DIAG["fail"] += 1
        except Exception:
            NOON_RATING_DIAG["err"] += 1
    if rules is not None:
        try:
            _ok = safe_int(NOON_RATING_DIAG.get("ok")) + safe_int(NOON_RATING_DIAG.get("from_store"))
            if NOON_RATING_DIAG.get("attempted", 0) > 0 and safe_int(NOON_RATING_DIAG.get("ok")) == 0:
                _f = safe_int((_br or {}).get("fails")) + 1
                if _f >= 2:
                    rules["noon_rating_breaker"] = {"until": int(time.time()) + 6 * 3600, "fails": _f}
                    log("⭐ تقييمات نون: قاطع 6 ساعات — نون رفضت طلباتنا مرتين ورا بعض")
                else:
                    rules["noon_rating_breaker"] = {"until": 0, "fails": _f}
            elif safe_int(NOON_RATING_DIAG.get("ok")) > 0:
                rules.pop("noon_rating_breaker", None)
        except Exception:
            pass
    if NOON_RATING_DIAG:
        log(f"⭐ تقييمات نون: {dict(NOON_RATING_DIAG)}")


def commit_state(state: dict, history: dict, rules: dict, market_index: dict) -> bool:
    if SAT:
        return _commit_satellite(state, SAT_BASE_KEYS)
    try:   # V52.33: تقييمات نون قبل التصدير (حد أقصى لكل مسحة)
        _nr_before = len((rules.get("noon_ratings") or {}))
        _enrich_noon_ratings(rules)
        if len((rules.get("noon_ratings") or {})) != _nr_before:
            save_rules(rules)   # V52.35: نخزّن التقييمات الجديدة عشان الكارت يفضل متقيّم في المسحات الجاية
    except Exception as _nr:
        log(f"⚠ تقييمات نون: {type(_nr).__name__}")
    try:   # V49.0: موقع العروض — أي خطأ هنا لا يمس البوت
        import site_export
        site_export.export_site(state, history, market_index, SITE_POSSIBLE)
    except Exception as _se:
        log(f"⚠ تصدير الموقع فشل (لا يؤثر على البوت): {_se}")
    target_files = [f for f in (STATE_FILE, HISTORY_FILE, RULES_FILE, MARKET_FILE, BLOCKED_FILE, STATS_FILE, "docs/data.json", ARK_QUEUE_FILE) if os.path.exists(f)]
    if not target_files:
        return False

    try:
        if _is_git_rebase_in_progress():
            return False

        subprocess.run(["git", "config", "user.name", "deals-radar[bot]"], check=False)
        subprocess.run(["git", "config", "user.email", "deals-radar@users.noreply.github.com"], check=False)

        add_res = subprocess.run(["git", "add", "--"] + target_files, capture_output=True, text=True, check=False)
        if add_res.returncode != 0:
            return False

        diff_res = subprocess.run(["git", "diff", "--cached", "--quiet", "--"] + target_files, check=False)
        if diff_res.returncode == 0:
            return True

        c_res = subprocess.run(
            ["git", "commit", "-m", "chore: update radar verified memory V41", "--only", "--"] + target_files,
            capture_output=True, text=True, check=False
        )
        if c_res.returncode != 0:
            return False

        if not _git_sync_with_priority():
            # لا يبقى أي التزام محلي عالق يُفشل كل المزامنات القادمة — نعود لآخر نسخة بعيدة والتغييرات محفوظة على القرص
            subprocess.run(["git", "fetch", "origin", "main"], capture_output=True, check=False)
            subprocess.run(["git", "reset", "--soft", "origin/main"], capture_output=True, check=False)
            save_json(STATE_FILE, state)
            save_json(HISTORY_FILE, history)
            save_rules(rules)
            save_json(MARKET_FILE, market_index)
            return False

        push_res = subprocess.run(["git", "push", "origin", "main"], capture_output=True, text=True, check=False)
        if push_res.returncode != 0:   # سباق دفع آخر — مزامنة ثم محاولة أخيرة
            log(f"⚠ git push فشل: {(push_res.stderr or push_res.stdout or '').strip()[-300:]}")   # V52.3: كان صامتاً
            if _git_sync_with_priority():
                push_res = subprocess.run(["git", "push", "origin", "main"], capture_output=True, text=True, check=False)
        if push_res.returncode == 0:
            log("💾 تم حفظ ومزامنة الذاكرة والسجل السوقي في GitHub بنجاح.")
            return True
        log(f"⚠ فشل حفظ الحالة في GitHub: {(push_res.stderr or push_res.stdout or '').strip()[-300:]}")   # V52.3
        return False
    except Exception as e:
        log(f"⚠ خطأ Git: {e}")
        return False


# ================= تليجرام والتعلم الذاتي =================

def _tg_post(endpoint: str, payload: dict) -> Optional[dict]:
    if not BOT_TOKEN:
        return None
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/{endpoint}"
    for _ in range(3):
        try:
            r = requests.post(url, json=payload, timeout=12)
            if r.status_code == 200:
                body = r.json()
                if body.get("ok") is True:
                    return body
            if r.status_code == 429:
                wait = safe_int(r.json().get("parameters", {}).get("retry_after"), default=4)
                time.sleep(wait + 1)
                continue
            if r.status_code == 400 and payload.get("parse_mode") == "HTML":
                payload = dict(payload)
                payload.pop("parse_mode", None)
                payload["text"] = re.sub(r"<[^>]+>", "", payload.get("text", ""))[:4000]
                continue
        except Exception:
            pass
        time.sleep(1.2)
    return None


def send_telegram_deal(message: str, deal_hash: str) -> Optional[int]:
    if not BOT_TOKEN or not CHAT_ID:
        return None
    keyboard = {
        "inline_keyboard": [
            [
                {"text": "👍 صفقة حقيقية ممتازة", "callback_data": f"good:{deal_hash}"},
                {"text": "👎 وهمي / أرخص بمكان تاني", "callback_data": f"bad:{deal_hash}"}
            ]
        ]
    }
    payload = {
        "chat_id": CHAT_ID,
        "text": message[:4000],
        "parse_mode": "HTML",
        "disable_web_page_preview": False,
        "reply_markup": keyboard
    }
    res = _tg_post("sendMessage", payload)
    if res and isinstance(res.get("result"), dict):
        msg_id = safe_int(res["result"].get("message_id"))
        if msg_id > 0:
            _links = re.findall(r'href="([^"]+)"', message)
            _flat = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", message)).strip()[:300]
            log(f"📨 SENT hash={deal_hash} msg_id={msg_id} link={_links[0] if _links else ''} | {_flat}")   # V52.4: كل إرسال يُسجل بالعنوان والرابط ومعرّف الرسالة
            return msg_id
        log(f"⚠ SENT بلا msg_id hash={deal_hash}")   # V52.4
        return None
    log(f"⚠ فشل إرسال hash={deal_hash} res={str(res)[:200]}")   # V52.4
    return None


def send_telegram_summary(message: str) -> bool:
    if SAT or not BOT_TOKEN or not CHAT_ID:
        return False
    payload = {
        "chat_id": CHAT_ID,
        "text": message[:4000],
        "parse_mode": "HTML",
        "disable_web_page_preview": False
    }
    return _tg_post("sendMessage", payload) is not None


def verify_and_register_callback(cb: dict, state: dict) -> Tuple[bool, str, str, str]:
    cb_data = str(cb.get("data", ""))
    action, sep, deal_hash = cb_data.partition(":")
    if not sep or action not in {"good", "bad"} or not deal_hash:
        return (False, "malformed_data", "", "")

    valid_chat = str(CHAT_ID or "").strip()
    if not valid_chat:
        return (False, "no_chat_id", action, deal_hash)

    from_user = cb.get("from") or {}
    msg_obj = cb.get("message") or {}
    user_id = str(from_user.get("id", "")).strip()
    chat_id = str((msg_obj.get("chat") or {}).get("id", "")).strip()
    clicked_msg_id = safe_int(msg_obj.get("message_id"))

    if not user_id or chat_id != valid_chat:
        return (False, "unauthorized_chat", action, deal_hash)

    admin_id = str(ADMIN_USER_ID or "").strip()
    if valid_chat.startswith("-"):
        if not admin_id or user_id != admin_id:
            return (False, "unauthorized_group_user", action, deal_hash)
    else:
        if user_id != valid_chat and (not admin_id or user_id != admin_id):
            return (False, "unauthorized_user", action, deal_hash)

    rec = state.get(deal_hash)
    if not isinstance(rec, dict):
        return (False, "unknown_deal", action, deal_hash)

    saved_msg_id = safe_int(rec.get("message_id"))
    if saved_msg_id <= 0 or clicked_msg_id <= 0 or saved_msg_id != clicked_msg_id:
        return (False, "message_id_mismatch", action, deal_hash)

    rated_by: List[str] = list(rec.get("rated_by", []))
    if user_id in rated_by:
        return (False, "already_rated", action, deal_hash)

    rated_by.append(user_id)
    rec["rated_by"] = rated_by
    return (True, "ok", action, deal_hash)


def apply_strike_decay(rules: dict, now: int) -> None:
    stats = rules.setdefault("stats", {})
    last_decay = safe_int(stats.get("last_decay_ts"), default=now)
    if (now - last_decay) >= 14 * DAY:
        word_strikes = rules.get("word_strikes", {})
        new_strikes = {w: cnt - 1 for w, cnt in word_strikes.items() if cnt > 1}
        rules["word_strikes"] = new_strikes
        rules["blocked_keywords"] = [w for w, cnt in new_strikes.items() if cnt >= 4]

        bg_strikes = rules.get("bigram_strikes", {})
        new_bg = {bg: cnt - 1 for bg, cnt in bg_strikes.items() if cnt > 1}
        rules["bigram_strikes"] = new_bg
        rules["blocked_bigrams"] = [bg for bg, cnt in new_bg.items() if cnt >= 3]

        stats["last_decay_ts"] = now


def process_telegram_feedback(rules: dict, state: dict, now: int) -> None:
    if not BOT_TOKEN:
        return
    try:
        apply_strike_decay(rules, now)

        if not rules.get("webhook_cleared"):
            wh_res = _tg_post("deleteWebhook", {"drop_pending_updates": False})
            if wh_res and wh_res.get("ok") is True:
                rules["webhook_cleared"] = True

        offset = safe_int(rules.get("last_update_id")) + 1
        r = requests.get(
            f"https://api.telegram.org/bot{BOT_TOKEN}/getUpdates",
            params={"offset": offset, "timeout": 4, "allowed_updates": json.dumps(["callback_query"])},
            timeout=10
        )
        if r.status_code != 200 or not r.json().get("ok"):
            log(f"⚠ getUpdates فشل: HTTP {r.status_code} — {(r.text or '')[:200]}")
            if r.status_code == 409:
                rules["webhook_cleared"] = False
                log("⚠ تعارض webhook — سيُعاد مسحه في الجولة القادمة")
            return

        updates = r.json().get("result", [])
        blocked_deals: List[str] = list(rules.get("blocked_deals", []))
        word_strikes: Dict[str, int] = dict(rules.get("word_strikes", {}))
        bigram_strikes: Dict[str, int] = dict(rules.get("bigram_strikes", {}))
        blocked_keywords: List[str] = list(rules.get("blocked_keywords", []))
        blocked_bigrams: List[str] = list(rules.get("blocked_bigrams", []))
        liked_brands: Dict[str, int] = dict(rules.get("liked_brands", {}))
        cat_affinity: Dict[str, int] = dict(rules.get("category_affinity", {}))
        store_modifiers: Dict[str, int] = dict(rules.get("store_discount_modifiers", {}))
        kw_scores: Dict[str, int] = dict(rules.get("keyword_scores", {}))
        stats = rules.setdefault("stats", {})

        reject_messages = {
            "already_rated": "تم تسجيل تقييمك لهذا العرض مسبقاً ℹ️",
            "unauthorized_group_user": "التقييم متاح لمشرف الرادار فقط 🔒",
            "unauthorized_user": "غير مصرح لك بتعديل قواعد التعلم 🔒",
            "unknown_deal": "انتهت صلاحية بيانات هذا العرض ⌛",
            "message_id_mismatch": "رسالة غير موثقة ⚠️",
            "malformed_data": "بيانات الزر غير صالحة ⚠️"
        }

        for u in updates:
            rules["last_update_id"] = u["update_id"]
            cb = u.get("callback_query")
            if not cb:
                continue

            cb_id = cb.get("id")
            allowed, status_reason, action, deal_hash = verify_and_register_callback(cb, state)
            if not allowed:
                if cb_id:
                    _tg_post("answerCallbackQuery", {
                        "callback_query_id": cb_id,
                        "text": reject_messages.get(status_reason, "تعذر قبول التقييم ⚠️"),
                        "show_alert": False
                    })
                continue

            deal_info = state.get(deal_hash, {})
            title = deal_info.get("title", "")
            brand = deal_info.get("brand", "")
            cat = deal_info.get("category", "GEN")
            store = deal_info.get("store", "")
            kw = deal_info.get("kw", "")
            canonical_store = get_canonical_store_id(store)

            if action == "bad":
                stats["total_negative"] = safe_int(stats.get("total_negative")) + 1
                if deal_hash not in blocked_deals:
                    blocked_deals.append(deal_hash)

                if canonical_store:
                    store_modifiers[canonical_store] = min(10, store_modifiers.get(canonical_store, 0) + 2)
                if brand:
                    liked_brands[brand] = liked_brands.get(brand, 0) - 1
                if cat:
                    cat_affinity[cat] = max(-5, cat_affinity.get(cat, 0) - 1)
                if kw:
                    kw_scores[kw] = max(-10, kw_scores.get(kw, 0) - 3)

                words_list = [w for w in re.findall(r"[a-z0-9]+|[\u0600-\u06FF]+", normalize_text(title)) if len(w) >= 5 and not w.isdigit()]
                for w in words_list:
                    if w not in PROTECTED_WORDS_NORM:
                        word_strikes[w] = word_strikes.get(w, 0) + 1
                        if word_strikes[w] >= 4 and w not in blocked_keywords:
                            blocked_keywords.append(w)

                for bg in extract_bigrams(title):
                    bg_tokens = set(bg.split())
                    if not (bg_tokens & PROTECTED_WORDS_NORM):
                        bigram_strikes[bg] = bigram_strikes.get(bg, 0) + 1
                        if bigram_strikes[bg] >= 3 and bg not in blocked_bigrams:
                            blocked_bigrams.append(bg)

                if cb_id:
                    _tg_post("answerCallbackQuery", {
                        "callback_query_id": cb_id,
                        "text": "تم حظر العرض وتشديد الفلتر على المتجر ✅",
                        "show_alert": False
                    })

            elif action == "good":
                stats["total_positive"] = safe_int(stats.get("total_positive")) + 1
                if canonical_store:
                    store_modifiers[canonical_store] = max(-3, store_modifiers.get(canonical_store, 0) - 1)
                if brand:
                    liked_brands[brand] = liked_brands.get(brand, 0) + 2
                if cat:
                    cat_affinity[cat] = min(10, cat_affinity.get(cat, 0) + 1)
                if kw:
                    kw_scores[kw] = min(100, kw_scores.get(kw, 0) + 4)

                if cb_id:
                    _tg_post("answerCallbackQuery", {
                        "callback_query_id": cb_id,
                        "text": "ممتاز! تم تعزيز أولوية الماركة والقسم 🌟",
                        "show_alert": False
                    })

        rules["blocked_deals"] = list(dict.fromkeys(blocked_deals))[-3000:]
        rules["blocked_keywords"] = list(dict.fromkeys(blocked_keywords))[-400:]
        rules["blocked_bigrams"] = list(dict.fromkeys(blocked_bigrams))[-400:]
        rules["word_strikes"] = dict(sorted(word_strikes.items(), key=lambda kv: kv[1], reverse=True)[:1000])
        rules["bigram_strikes"] = dict(sorted(bigram_strikes.items(), key=lambda kv: kv[1], reverse=True)[:1000])
        rules["liked_brands"] = liked_brands
        rules["category_affinity"] = cat_affinity
        rules["store_discount_modifiers"] = store_modifiers
        rules["keyword_scores"] = kw_scores
    except Exception as e:
        log(f"⚠ خطأ في محرك التعلم الذاتي: {e}")


# ================= توحيد هوية المتجر =================

def get_canonical_store_id(store_str: str) -> str:
    s = normalize_text(store_str)
    if any(k in s for k in ("amazon", "امازون")):
        return "amazon"
    if any(k in s for k in ("noon", "نون")):
        return "noon"
    if any(k in s for k in ("jumia", "جوميا")):
        return "jumia"
    if any(k in s for k in ("carrefour", "كارفور")):
        return "carrefour"
    if any(k in s for k in ("2b", "تو بي")):
        return "2b"
    if any(k in s for k in ("raneen", "رنين")):
        return "raneen"
    if any(k in s for k in ("dream2000", "دريم")):
        return "dream2000"
    if any(k in s for k in ("b.tech", "btech", "بي تك")):
        return "btech"
    if any(k in s for k in ("raya", "رايه", "راية")):
        return "raya"
    if any(k in s for k in ("cairosales", "cairo sales", "كايرو سيلز", "كايرو")):
        return "cairosales"
    return s[:15]


CANONICAL_AR_NAMES = {
    "amazon": "أمازون مصر",
    "noon": "نون مصر",
    "jumia": "جوميا مصر",
    "2b": "2B Egypt",
    "raneen": "رنين",
    "dream2000": "دريم 2000",
    "btech": "بي تك",
    "raya": "راية",
    "cairosales": "كايرو سيلز",
    "carrefour": "كارفور مصر",
    "google": "نتائج جوجل"
}


# ================= قراءة الأسعار وحاسبة الكوبون =================

def has_installment_or_blocked(text: str, custom_blocked_tokens: Set[str], custom_blocked_bigrams: Set[str] = set()) -> bool:
    if not text:
        return False
    norm = normalize_text(text)
    for phrase in BASE_INSTALLMENT_WORDS:
        if phrase in norm:
            return True
    if re.search(r"(\d+\s*شهر|شهريا|بدون مقدم|تقسيط|فائده\s*0)", norm):
        return True
    if custom_blocked_tokens and (tokenize_words(norm) & custom_blocked_tokens):
        return True
    if custom_blocked_bigrams and (extract_bigrams(norm) & custom_blocked_bigrams):
        return True
    return False


def parse_price(value: Any, custom_blocked_tokens: Set[str], explicit_egp: bool = False) -> int:
    if value is None or isinstance(value, bool):
        return 0
    if isinstance(value, (int, float)):
        if not explicit_egp:
            return 0
        v = int(round(value))
        return v if MIN_PRODUCT_PRICE_GLOBAL <= v <= 500000 else 0

    text = str(value)
    if _FOREIGN_CUR_RE.search(text):
        return 0
    if _UNIT_PRICE_RE.search(text):
        return 0
    if has_installment_or_blocked(text, custom_blocked_tokens):
        return 0

    text = text.translate(_TRANS).replace("\u00a0", " ")
    text_no_dec = re.sub(r"[.,]\d{1,2}(?!\d)", " ", text)

    m_cur = _CUR_PRICE_RE.search(text_no_dec)
    if m_cur:
        raw_num = (m_cur.group(1) or m_cur.group(2)).replace(",", "")
        v = safe_int(raw_num)
        if MIN_PRODUCT_PRICE_GLOBAL <= v <= 500000:
            return v

    if not explicit_egp:
        return 0

    comma_nums = re.findall(r"\d{1,3}(?:,\d{3})+", text_no_dec)
    for m in comma_nums:
        v = safe_int(m.replace(",", ""))
        if MIN_PRODUCT_PRICE_GLOBAL <= v <= 500000:
            return v

    for m in re.finditer(r"\d+", text_no_dec):
        v = safe_int(m.group(0))
        if v in (2022, 2023, 2024, 2025, 2026):
            continue
        if MIN_PRODUCT_PRICE_GLOBAL <= v <= 500000:
            # لا نقبل رقماً عارياً (مثل 500 مل أو 650 واط) إلا إذا لاصقه رمز العملة
            window = text_no_dec[max(0, m.start() - 30): m.end() + 30]
            if _EGP_TOKEN_RE.search(window):
                return v
    return 0


def compute_net_coupon_price(cur_price: int, coupon_text: str) -> int:
    if not coupon_text or cur_price <= 0:
        return cur_price
    txt = coupon_text.translate(_TRANS)
    m_pct = re.search(r"(\d{1,2})\s*%", txt)
    if m_pct:
        pct = safe_int(m_pct.group(1))
        if 2 <= pct <= 50:
            discount = cur_price * pct / 100.0
            # احترام سقف الخصم مثل "بحد أقصى 50 جنيه"
            m_cap = re.search(r"(?:حد اقصي|بحد اقصي|اقصي|max)\D{0,15}(\d{2,5})", normalize_text(txt))
            if m_cap:
                discount = min(discount, safe_float(m_cap.group(1)))
            return max(MIN_PRODUCT_PRICE_GLOBAL, int(round(cur_price - discount)))
    m_egp = re.search(r"(\d{2,4})\s*(?:ج\.?م|جنيه|egp)", txt, re.I)
    if m_egp:
        val = safe_int(m_egp.group(1))
        if 10 <= val <= cur_price * 0.5:
            return max(MIN_PRODUCT_PRICE_GLOBAL, cur_price - val)
    return cur_price


def clean_title(t: str) -> str:
    t = re.sub(r"\s+", " ", t or "").strip()
    return re.sub(r"^[-\u2212\u2013]?\s*\d{1,2}\s?%\s*", "", t)[:190]


# ================= محرك الهوية ومطابقة الموديلات =================

_BRAND_ALIASES = {
    "سامسونج": "samsung", "ابل": "apple", "ايفون": "apple", "ايباد": "apple",
    "شاومي": "xiaomi", "redmi": "xiaomi", "ريدمي": "xiaomi", "poco": "xiaomi", "بوكو": "xiaomi",
    "ريلمي": "realme", "اوبو": "oppo", "فيفو": "vivo", "انفينكس": "infinix", "تكنو": "tecno",
    "هونر": "honor", "هواوي": "huawei", "نوكيا": "nokia", "انكر": "anker",
    "ساوندكور": "soundcore", "اورايمو": "oraimo", "سوني": "sony", "توشيبا": "toshiba",
    "شارب": "sharp", "تورنيدو": "tornado", "فريش": "fresh", "بيكو": "beko",
    "زانوسي": "zanussi", "كريازي": "kiriazi", "كاريير": "carrier", "ميديا": "midea",
    "هاير": "haier", "ديل": "dell", "لينوفو": "lenovo", "اسوس": "asus",
    "ايسر": "acer", "فيليبس": "philips", "براون": "braun", "تيفال": "tefal",
    "تروفال": "truval", "مولينكس": "moulinex", "كينوود": "kenwood", "كارشر": "karcher",
    "اتش بي": "hp", "ال جي": "lg", "جالاكسي": "samsung",
    "كاسيو": "casio", "سيكو": "seiko", "سيتيزن": "citizen", "فوسيل": "fossil",
    "تومي": "tommy", "اديداس": "adidas", "نايكي": "nike", "نايك": "nike",
    "بوما": "puma", "سكيتشرز": "skechers", "ديفاكتو": "defacto", "وايكيكي": "lcwaikiki",
    "لطافه": "lattafa", "لطافة": "lattafa", "ارماف": "armaf", "افنان": "afnan",
    "رصاصي": "rasasi", "ديور": "dior", "شانيل": "chanel", "فرزاتشي": "versace",
    "لوريال": "loreal", "نيفيا": "nivea", "غارنييه": "garnier", "ميبيلين": "maybelline",
    "بوش": "bosch", "ماكيتا": "makita", "ديوالت": "dewalt", "ستانلي": "stanley",
    "توتال": "total", "انجكو": "ingco", "كراون": "crown", "بلاك اند ديكر": "blackanddecker",
    "نسكافيه": "nescafe", "ليبتون": "lipton", "اريال": "ariel", "برسيل": "persil",
    "تايد": "tide", "داوني": "downy", "فيري": "fairy", "كريستال": "crystal",
    "جهينه": "juhayna", "المراعي": "almarai", "نستله": "nestle", "احمد تي": "ahmadtea",
    "الضحى": "eldoha", "عافيه": "afia", "سلايت": "slite", "كنور": "knorr", "موتورولا": "motorola"
}

_AR_MODEL_LETTERS = {
    "ايه": "a", "اي": "a", "اس": "s", "ام": "m", "اف": "f",
    "سي": "c", "جي": "g", "اكس": "x", "في": "v", "زد": "z"
}

_STRICT_TIERS = {"pro", "max", "ultra", "plus", "lite", "fe", "mini", "se", "fold", "flip", "air"}
_AR_TIERS = {
    "برو": "pro", "ماكس": "max", "الترا": "ultra", "بلس": "plus",
    "لايت": "lite", "ميني": "mini", "نوت": "note", "اف اي": "fe"
}
_TV_TECH_WORDS = {"oled", "qled", "miniled", "nanocell", "crystal", "uhd", "fhd", "hd", "4k", "8k", "qned"}

_LAPTOP_FORM_FACTORS = {
    "laptop", "notebook", "macbook", "ideapad", "thinkpad", "thinkbook", "yoga", "legion", "loq",
    "vivobook", "zenbook", "tuf", "rog", "strix", "zephyrus", "inspiron", "vostro", "latitude",
    "xps", "alienware", "pavilion", "envy", "spectre", "omen", "victus", "elitebook", "probook",
    "15s", "14s", "aspire", "nitro", "swift", "predator", "katana", "cyborg", "stealth",
    "لابتوب", "لاب توب", "نوت بوك"
}

_PERFUME_WORDS = {"عطر", "برفان", "ماء عطر", "او دو", "تواليت", "بارفيوم", "سبراي جسم", "مزيل عرق", "edp", "edt", "perfume", "parfum", "eau de", "fragrance", "cologne"}
_WATCH_WORDS = {"ساعه يد", "ساعه كلاسيك", "ساعه انالوج", "ساعه رقميه", "ساعه رجالي", "ساعه حريمي", "كرونوغراف", "ساعه كاسيو", "ساعه ذكيه", "سمارت ووتش", "wristwatch", "chronograph", "analog watch", "quartz", "smartwatch", "smart watch"}
_FASHION_WORDS = {"تيشيرت", "قميص", "بنطلون", "جينز", "جاكيت", "سويت شيرت", "هودي", "فستان", "عبايه", "بلوزه", "بيجامه", "شورت", "حذاء", "كوتشي", "سنيكرز", "صندل", "شبشب", "شنطه ظهر", "حقيبه يد", "محفظه", "t-shirt", "shirt", "pants", "jeans", "jacket", "hoodie", "sneakers", "shoes", "slippers", "backpack", "handbag"}
_TOOLS_WORDS = {"شنيور", "مثقاب", "صاروخ", "جلخ", "مفك", "مفتاح", "زراديه", "بنسه", "منشار", "شاكوش", "متر قياس", "طقم عده", "صندوق عده", "مفاتيح", "لقم", "كمبروسر", "منفاخ", "كاويه", "افوميتر", "دريل", "هلتي", "drill", "grinder", "screwdriver", "wrench", "pliers", "tool set", "socket set", "toolbox", "hammer", "saw"}
_GROCERY_WORDS = {"زيت", "سمن", "زبده", "ارز", "مكرونه", "سكر", "دقيق", "شاي", "قهوه", "نسكافيه", "كاكاو", "حليب", "لبن", "جبنه", "تونه", "صلصه", "كاتشب", "مايونيز", "عسل", "مربى", "شوكولاته", "بسكويت", "مسحوق غسيل", "منظف", "منعم اقمشه", "صابون", "شامبو", "بلسم", "شاور جل", "معجون اسنان", "مناديل", "حفاضات", "coffee", "tea", "olive oil", "sunflower oil", "pasta", "rice", "detergent", "shampoo", "lotion", "tissue", "diapers"}
_APPLIANCE_WORDS = {"ثلاجه", "غساله", "بوتاجاز", "تكييف", "سخان", "ميكروويف", "قلايه", "خلاط", "كبه", "مفرمه", "مكواه", "مكنسه", "مروحه", "فلتر مياه", "كاتل", "غلايه", "ماكينه قهوه", "توستر", "مضرب بيض", "فرن كهربائي", "ديب فريزر", "refrigerator", "washer", "air conditioner", "microwave", "air fryer", "blender", "vacuum", "kettle"}


def is_phone_accessory(title: str, price: int) -> bool:
    norm = normalize_text(title)
    if price < 450 and any(w in norm for w in PHONE_ACCESSORY_WORDS_NORM):
        return True
    return False


def is_generic_product(title: str, brand: str) -> bool:
    if brand:
        return False
    norm = normalize_text(title)
    return any(g in norm for g in _GENERIC_BRAND_WORDS)


def _extract_ram_and_storage(t: str, is_laptop_context: bool) -> Tuple[List[str], List[str]]:
    ram_set: Set[int] = set()
    storage_gb_set: Set[int] = set()
    storage_tb_set: Set[int] = set()
    work = t

    combo_re = re.compile(r"\b(\d{1,2})\s*(?:gb|g|جيجا|جيجابايت)?\s*[/+]\s*(\d{2,4})\s*(gb|tb|g|جيجا|جيجابايت|تيرا|تيرابايت)\b")
    for m in combo_re.finditer(work):
        r_val, s_val, s_unit = safe_int(m.group(1)), safe_int(m.group(2)), m.group(3)
        if 2 <= r_val <= 64:
            ram_set.add(r_val)
        if s_unit in ("tb", "تيرا", "تيرابايت") or s_val in (1, 2, 4):
            storage_tb_set.add(s_val)
        elif s_val >= 32:
            storage_gb_set.add(s_val)
    work = combo_re.sub(" ", work)

    ram_explicit_patterns = [
        r"\b(\d{1,3})\s*(?:gb|g|جيجا|جيجابايت)\s*(?:ram|رام|رامات|ddr4|ddr5|lpddr\d?)\b",
        r"\b(?:ram|رام|رامات)\s*(\d{1,3})\s*(?:gb|g|جيجا|جيجابايت)?\b"
    ]
    for pat in ram_explicit_patterns:
        for m in re.finditer(pat, work):
            v = safe_int(m.group(1))
            if 2 <= v <= 128:
                ram_set.add(v)
        work = re.sub(pat, " ", work)

    tb_pat = r"\b(\d{1,2})\s*(?:tb|تيرا\s*بايت|تيرابايت|تيرا)\b"
    for m in re.finditer(tb_pat, work):
        v = safe_int(m.group(1))
        if 1 <= v <= 16:
            storage_tb_set.add(v)
    work = re.sub(tb_pat, " ", work)

    rem_gb = []
    for m in re.finditer(r"\b(\d{1,4})\s*(?:gb|g\.b|جيجا\s*بايت|جيجابايت|جيجا)\b", work):
        rem_gb.append((safe_int(m.group(1)), m.start(), m.end()))

    for v, _, end_pos in rem_gb:
        after_slice = work[end_pos:end_pos + 20]
        if re.search(r"\b(ssd|nvme|hdd|هارد|تخزين|ذاكره)\b", after_slice):
            if v >= 32:
                storage_gb_set.add(v)
            continue
        if v >= 128:
            storage_gb_set.add(v)
        elif v == 64:
            if is_laptop_context and (storage_tb_set or "ssd" in t or "nvme" in t):
                ram_set.add(v)
            else:
                storage_gb_set.add(v)
        elif v == 32:
            has_larger_storage = bool(storage_tb_set or storage_gb_set or any(x >= 128 for x, _, _ in rem_gb))
            if has_larger_storage or is_laptop_context:
                ram_set.add(v)
            else:
                storage_gb_set.add(v)
        elif 2 <= v <= 24:
            ram_set.add(v)

    return [f"{v}gb" for v in sorted(ram_set)], [f"{v}gb" for v in sorted(storage_gb_set)] + [f"{v}tb" for v in sorted(storage_tb_set)]


def _extract_volume_and_weight(t: str) -> List[str]:
    specs = []
    for m in re.finditer(r"\b(\d+(?:\.\d+)?)\s*(ml|مل|ملي|ملل|g|gm|جم|جرام|غ|kg|كجم|كيلو|l|لتر|قطعه|قطعة)\b", t):
        val = m.group(1)
        unit = m.group(2)
        if unit in ("ml", "مل", "ملي", "ملل"):
            specs.append(f"{val}ml")
        elif unit in ("g", "gm", "جم", "جرام", "غ"):
            specs.append(f"{val}g")
        elif unit in ("kg", "كجم", "كيلو"):
            specs.append(f"{val}kg")
        elif unit in ("l", "لتر"):
            specs.append(f"{val}l")
        else:
            specs.append(f"{val}pcs")
    return sorted(set(specs))[:3]


def analyze_product_identity(title: str, hint_cat: str = "") -> Dict[str, Any]:
    t = normalize_text(title)
    brand = ""

    if re.search(r"\b(iphone|ipad|ايفون|ايباد|ماك بوك|macbook|airpods|ايربودز)\b", t):
        brand = "apple"
    elif re.search(r"\b(xiaomi|redmi|poco|شاومي|ريدمي|بوكو)\b", t):
        brand = "xiaomi"

    # فيفو بوك = ASUS VivoBook (لاب توب)، وليس ماركة فيفو للموبايلات
    if re.search(r"فيفو\s*بوك|vivobook|vivo\s*book", t):
        brand = "asus"

    for ar_b, en_b in _BRAND_ALIASES.items():
        norm_ar = normalize_text(ar_b)
        if not brand and re.search(r"(?<!\w)" + re.escape(norm_ar) + r"(?!\w)", t):
            brand = en_b
        t = re.sub(r"(?<!\w)" + re.escape(norm_ar) + r"(?!\w)", f" {en_b} ", t)

    for ar_t, en_t in _AR_TIERS.items():
        norm_ar_t = normalize_text(ar_t)
        t = re.sub(r"(?<!\w)" + re.escape(norm_ar_t) + r"(?!\w)", f" {en_t} ", t)

    for ar_let, en_let in _AR_MODEL_LETTERS.items():
        t = re.sub(r"(?<!\w)" + re.escape(ar_let) + r"\s*(\d{1,3})\b", f" {en_let}\\1 ", t)

    t = re.sub(r"الجيل\s+الخامس", " 5g ", t)
    t = re.sub(r"الجيل\s+الرابع", " 4g ", t)
    t = re.sub(r"بوصه|بوصة|انش|inches|\"|''", " inch ", t)

    vol_weight_specs = _extract_volume_and_weight(t)

    cpu_family = ""
    m_cpu_full = re.search(r"\b(i[3579]|ryzen\s*[3579]|m[1234](?:\s*(?:pro|max))?)\s*[-_]?\s*(\d{4,5}[a-z]{0,3})?\b", t)
    if m_cpu_full:
        cpu_family = re.sub(r"\s+", "", m_cpu_full.group(1))
        t = re.sub(r"\b(i[3579]|ryzen\s*[3579])\s*[-_]?\s*\d{4,5}[a-z]{0,3}\b", " ", t)

    gpu_token = ""
    m_gpu = re.search(r"\b(rtx|gtx|mx)\s*(\d{3,4})\s*(ti|super)?\b", t)
    if m_gpu:
        gpu_token = f"{m_gpu.group(1)}{m_gpu.group(2)}{m_gpu.group(3) or ''}"
        t = re.sub(r"\b(rtx|gtx|mx)\s*\d{3,4}\s*(?:ti|super)?\b", " ", t)

    raw_words_set = set(re.findall(r"[a-z0-9]+|[\u0600-\u06FF]+", t))
    is_laptop_ctx = bool(
        cpu_family
        or gpu_token
        or "لاب توب" in t or "لابتوب" in t or "نوت بوك" in t or "نوتبوك" in t
        or (raw_words_set & _LAPTOP_FORM_FACTORS)
        or (brand in ("dell", "hp", "lenovo", "asus", "acer", "msi") and not any(w in raw_words_set for w in ("شاشه", "monitor", "موبايل", "phone", "تابلت", "tablet", "ساعه", "شنطه", "ماوس", "كيبورد")))
    )

    ram_vals, storage_vals = _extract_ram_and_storage(t, is_laptop_ctx)

    t = re.sub(r"\b\d{1,2}\s*(?:gb|g|جيجا|جيجابايت)?\s*[/+]\s*\d{2,4}\s*(?:gb|tb|g|جيجا|جيجابايت|تيرا|تيرابايت)\b", " ", t)
    t = re.sub(r"\b\d{1,4}\s*(?:gb|tb|g\.b|جيجا|جيجابايت|جيجا|تيرا|تيرابايت|تيرا)\b", " ", t)
    t = re.sub(r"(\d{2}(?:\.\d)?)[\s-]*inch\b", r" \1inch ", t)

    t = re.sub(r"\b(iphone|ipad|redmi|poco|note|tab|watch|band|airpods|series|mi|reno|narzo|spark|hot|camon|pop|moto|edge)\s*[-_]?\s*(\d{1,3}[a-z]?)\b", r"\1\2", t)
    t = re.sub(r"\b(s|a|m|f|c|g|x|v)\s*[-_]?\s*(\d{2})\s*(fe)\b", r"\1\2 \3", t)
    t = re.sub(r"\b([a-z]{1,3})\s*[-_]\s*(\d{2,4}[a-z]?)\b", r"\1\2", t)
    t = re.sub(r"\b(a|s|m|f|c|g|x|v)\s+(\d{2}[a-z]?)\b", r"\1\2", t)

    tokens = re.findall(r"[a-z0-9.]+|[\u0600-\u06FF]+", t)
    inch_vals = [f"{m}inch" for m in sorted(set(re.findall(r"\b(\d{2}(?:\.\d)?)inch\b", t)))]
    strict_tiers = sorted({tok for tok in tokens if tok in _STRICT_TIERS})
    net_tier = "5g" if "5g" in tokens else ("4g" if "4g" in tokens else "")
    tv_tech = sorted({tok for tok in tokens if tok in _TV_TECH_WORDS})

    _is_screen_prot = bool(re.search(r"واقي\s*شاشه|شاشه\s*حمايه|حامي\s*شاشه|سكرين|اسكرين|screen\s*(?:protector|guard)|tempered\s*glass|واقي\s*عدسه", t))
    _is_groc_brand = brand in ("nescafe", "lipton", "ariel", "persil", "tide", "downy", "fairy", "crystal", "juhayna", "almarai", "eldoha", "afia")
    _has_groc = _has_grocery_word(t) or _is_groc_brand
    _has_appl = any(ap in t for ap in _APPLIANCE_WORDS)
    _is_phone_or_tab = (not _is_screen_prot) and bool(re.search(r"\b(موبايل|هاتف|smartphone|iphone|ايفون|ipad|ايباد|تابلت|tablet)\b", t))
    _has_tv_word = bool(
        (tv_tech and not _is_phone_or_tab and not _has_appl)
        or "تلفزيون" in t
        or re.search(r"\btv\b", t)
        or ("شاشه" in t and not _is_screen_prot and not _has_appl and not _is_phone_or_tab)
        or (any(safe_int(x.replace("inch", "")) >= 27 for x in inch_vals) and not _is_phone_or_tab and not _has_appl)
    )

    if any(p in t for p in _PERFUME_WORDS) or (hint_cat == "PERF" and not _has_groc and not _has_appl and not _is_phone_or_tab):
        cat = "PERF"
    elif any(w in t for w in _WATCH_WORDS) or brand in ("casio", "seiko", "citizen", "fossil") or (hint_cat == "WATCH" and not _is_phone_or_tab and not _has_appl):
        cat = "WATCH"
    elif _has_groc or (hint_cat == "GROC" and not _has_appl and not _is_phone_or_tab and not _has_tv_word):
        cat = "GROC"
    elif _has_appl:
        cat = "APPL"
    elif any(tl in t for tl in _TOOLS_WORDS) or (brand in ("bosch", "makita", "dewalt", "stanley", "total", "ingco", "crown") and not _has_appl) or (hint_cat == "TOOLS" and not _has_groc and not _has_appl and not _is_phone_or_tab and not _has_tv_word):
        cat = "TOOLS"
    elif any(f in t for f in _FASHION_WORDS) or brand in ("adidas", "nike", "puma", "skechers", "defacto", "lcwaikiki", "tommy") or (hint_cat == "FASH" and not _is_phone_or_tab and not _has_appl):
        cat = "FASH"
    elif is_laptop_ctx:
        cat = "LAP"
    elif _is_phone_or_tab:
        cat = "MOB"
    elif _has_tv_word:
        cat = "TV"
    elif hint_cat == "APPL":
        cat = "APPL"
    elif (not _is_screen_prot) and (ram_vals or storage_vals or brand in ("samsung", "apple", "xiaomi", "realme", "oppo", "vivo", "infinix", "tecno", "honor", "huawei", "nokia", "motorola") or hint_cat == "MOB"):
        cat = "MOB"
    else:
        cat = "GEN" if _is_screen_prot else (hint_cat or "GEN")

    # تنقية مستويات (tiers) زائفة في الشاشات: "QNED Color Pro" ليست نسخة Pro، و"Mini LED" تقنية شاشة وليست نسخة Mini
    if cat == "TV" and strict_tiers:
        if re.search(r"كولور\s*pro|color\s*pro|quantum\s*pro|كوانتم\s*pro", t):
            strict_tiers = [x for x in strict_tiers if x != "pro"]
        if re.search(r"mini\s*led|miniled|ميني\s*ليد|ليد\s*ميني", t):
            strict_tiers = [x for x in strict_tiers if x != "mini"]

    stop_words = GENERIC_SHIELD_WORDS | {
        "عرض", "خصم", "سنه", "مع", "من", "في", "شاشه", "موبايل", "هاتف", "تلفزيون",
        "ثنائي", "الشريحه", "شريحتين", "شبكه", "رام", "رامات", "ذاكره", "داخليه",
        "لابتوب", "هارد", "inch", "ram", "galaxy", "laptop", "notebook", "core",
        "mobile", "phone", "tv", "with", "for", "and", "the", "pro", "max", "ultra",
        "plus", "lite", "fe", "mini", "se", "fold", "flip", "air", "5g", "4g"
    }

    known_brands = set(_BRAND_ALIASES.values()) | {"hp", "lg", "jbl", "msi", "dyson", "razer", "redragon", "logitech", "apple", "xiaomi"}
    models = []
    core_words = []

    for tok in tokens:
        if not brand and tok in known_brands:
            brand = tok
            continue
        if (
            tok in known_brands
            or tok in stop_words
            or tok in _TV_TECH_WORDS
            or _NON_MODEL_ALPHANUM_RE.match(tok)
            or re.fullmatch(r"\d+(?:\.\d)?(?:gb|tb|inch|ml|g|kg|l|pcs)", tok)
        ):
            continue
        if len(tok) >= 2 and re.search(r"[a-z]", tok) and re.search(r"\d", tok):
            models.append(tok)
        elif len(tok) >= 3 and not tok.replace(".", "").isdigit():
            core_words.append(tok)

    # موديلات سامسونج الكاملة (UA65U8000HUXEG) يُشتق منها أيضاً مفتاح السلسلة (u8000h)
    # لمطابقة العناوين المختصرة — وحرف السنة (f مقابل h) يبقى جزءاً من المفتاح فلا تختلط الموديلات
    for m_tok in list(models):
        m_sam = re.fullmatch(r"ua\d{2}([a-z]?\d{4,5}[a-z])ux[a-z]{2}", m_tok)
        if m_sam:
            models.append(m_sam.group(1))

    models = sorted(set(models), key=lambda x: (len(x), x))
    core_sorted = list(dict.fromkeys(core_words))[:5]

    specs_dict = {
        "ram": ram_vals[0] if ram_vals else "",
        "storage": storage_vals[0] if storage_vals else "",
        "cpu": cpu_family,
        "gpu": gpu_token,
        "inch": inch_vals[0] if inch_vals else "",
        "vw": vol_weight_specs[0] if vol_weight_specs else "",
        "tiers": "-".join(strict_tiers),
        "net": net_tier
    }

    # توسيع تعريف الهوية المحددة لتشمل أي منتج بماركة + (موديل أو كلمتين جوهريتين أو مواصفة) لزيادة المقارنات
    has_exact_id = bool(
        brand and (
            models
            or (len(core_sorted) >= 2)
            or (core_sorted and (vol_weight_specs or inch_vals or storage_vals or cpu_family))
        )
    )

    lookup_keys: List[str] = []
    if has_exact_id:
        primary_model = models[0] if models else "-".join(core_sorted[:2])
        if models:
            for m_tok in models[:3]:
                lookup_keys.append(f"{cat}|{brand}|{m_tok}")
        else:
            lookup_keys.append(f"{cat}|{brand}|{primary_model}")

        variant_key = f"{cat}|{brand}|{primary_model}|{specs_dict['tiers']}|{specs_dict['storage']}|{specs_dict['inch']}|{specs_dict['vw']}|{specs_dict['cpu']}|{specs_dict['gpu']}"
        if cat == "MOB":
            variant_key += f"|{specs_dict['ram']}"   # V47.0: تمييز نسخ الرام في الذاكرة والسجل (6/128 ≠ 8/128)
        q_parts = [brand, primary_model]
        if specs_dict["tiers"]:
            q_parts.append(specs_dict["tiers"].replace("-", " "))
        if specs_dict["storage"]:
            q_parts.append(specs_dict["storage"])
        elif specs_dict["inch"]:
            q_parts.append(specs_dict["inch"].replace("inch", ""))
        elif specs_dict["vw"]:
            q_parts.append(specs_dict["vw"])
        elif specs_dict["cpu"]:
            q_parts.append(specs_dict["cpu"])
        search_query = " ".join(p for p in q_parts if p).strip()

        return {
            "sig": variant_key,
            "lookup_keys": lookup_keys,
            "variant_key": variant_key,
            "search_query": search_query,
            "core_tokens": set(models) | set(core_sorted),
            "specs": specs_dict,
            "exact_model": True,
            "brand": brand,
            "category": cat
        }

    fallback_var = f"{cat}|{brand}|W:{'-'.join(core_sorted[:3])}|{specs_dict['vw']}|{specs_dict['storage']}"
    q_parts = ([brand] if brand else []) + core_sorted[:3] + ([specs_dict["vw"]] if specs_dict["vw"] else [])
    return {
        "sig": fallback_var,
        "lookup_keys": [],
        "variant_key": fallback_var,
        "search_query": " ".join(q_parts).strip(),
        "core_tokens": set(core_sorted),
        "specs": specs_dict,
        "exact_model": False,
        "brand": brand,
        "category": cat
    }


_MOB_EXCLUDE_RE = re.compile(
    r"tablet|ipad|ايباد|\btab\b|تابلت|smart\s*watch|\bwatch\b|ساعه|ساعة|earbuds?|earphones?|headphones?|headset|سماع|ايربودز|airpods|\bband\b|باند"
    r"|charger|شاحن|cable|كابل|cover|جراب|لابتوب|laptop|macbook|screen\s*protector|شاشه\s*حمايه"
)


def _is_mobile_phone_cat(cat: str, title: str) -> bool:
    """V47.0 (طلب المستخدم 1 ديسمبر): «الموبيلات» = هواتف فقط — لا تابلت/ساعات/سماعات/إكسسوارات ولو صُنفت العنوان MOB."""
    return cat == "MOB" and not _MOB_EXCLUDE_RE.search(normalize_text(title or ""))


_ARK_SCOPE_DEVICE_RE = re.compile(r"ipad|ايباد|tablet|تابلت|\btab\b|earbuds?|earphones?|headphones?|headset|airpods|ايربودز|سماعات|سماعه")
_ARK_SCOPE_ACC_RE = re.compile(r"case|cover|جراب|حافظه|حافظة|charger|شاحن|cable|كابل|screen\s*protector|شاشه\s*حمايه|holder|حامل|stand|كفر|سكرين|قلم")


def _is_ark_compare_cat(cat: str, title: str) -> bool:
    """V52.26 (طلب المستخدم 11 ديسمبر، حرفيًا): «أرخص فين» يبقى مصدر مقارنة للموبايلات والتابلت والسماعات فقط،
    والإكسسوارات مستبعدة صراحةً عشان الجراب أو الكابل ما يعدّيش كجهاز."""
    t = normalize_text(title or "")
    if _ARK_SCOPE_ACC_RE.search(t):
        return False
    if cat == "MOB" and not _MOB_EXCLUDE_RE.search(t):
        return True
    return bool(_ARK_SCOPE_DEVICE_RE.search(t))


def specs_are_compatible(s1: Dict[str, str], s2: Dict[str, str], cat: str) -> bool:
    if s1.get("tiers", "") != s2.get("tiers", ""):
        return False

    n1, n2 = s1.get("net", ""), s2.get("net", "")
    if n1 and n2 and n1 != n2:
        return False

    st1, st2 = s1.get("storage", ""), s2.get("storage", "")
    if cat == "MOB":
        # V47.0 (طلب المستخدم 1 ديسمبر): للموبيلات السعة والرام جزء من الهوية —
        # اختلافهما أو غيابهما عن أحد الطرفين = تطابق غير مؤكد (128≠256، ونسخ الرام المتشابهة)
        if (st1 or st2) and st1 != st2:
            return False
    elif st1 and st2 and st1 != st2:
        return False

    r1, r2 = s1.get("ram", ""), s2.get("ram", "")
    if cat == "MOB":
        if (r1 or r2) and r1 != r2:
            return False
    elif r1 and r2 and r1 != r2:
        return False

    if cat == "LAP":
        c1, c2 = s1.get("cpu", ""), s2.get("cpu", "")
        if c1 and c2 and c1 != c2:
            return False
        g1, g2 = s1.get("gpu", ""), s2.get("gpu", "")
        if g1 and g2 and g1 != g2:
            return False

    i1, i2 = s1.get("inch", ""), s2.get("inch", "")
    # في الشاشات المقاس هو هوية المنتج: غياب المقاس من أحد الطرفين أو اختلافه = منتج مختلف
    if cat == "TV" and i1 != i2:
        return False
    if i1 and i2 and i1 != i2:
        return False

    v1, v2 = s1.get("vw", ""), s2.get("vw", "")
    if cat in ("PERF", "GROC") and (v1 and v2 and v1 != v2):
        return False

    return True


# ================= الجلب المتوازي ومعالجة حجب جوميا =================

def is_blocked_page(text: str, status: int, is_amazon: bool = False, store_id: str = "") -> bool:
    if not text:
        return True
    if status in (403, 429, 503) and len(text) < 25000:
        return True

    head = text[:8000].lower()
    if any(c in head for c in ("validatecaptcha", "api-services-support@amazon.com", "enter the characters you see below", "cf-browser-verification", "vercel security checkpoint")):
        return True

    if is_amazon:
        if len(text) < 12000 and "/dp/" not in text:
            return True
        if "data-asin" not in text and "/dp/" not in text:
            return True
    elif store_id == "jumia":
        if len(text) < 2500 and "prd" not in text:
            return True
    elif len(text) < 1500:
        return True

    m = re.search(r"<title[^>]*>(.*?)</title>", head, re.I | re.S)
    title = re.sub(r"\s+", " ", m.group(1)).strip().lower() if m else ""
    return any(b in title for b in ("just a moment", "attention required", "access denied", "403 forbidden", "security checkpoint", "robot check", "one more step", "sorry! something went wrong"))


FETCH_FAIL: Dict[str, Counter] = defaultdict(Counter)
# تراجع تكيفي: كلما ظهرت صفحة حجب/كابتشا لمتجر ينتظر أطول بين طلباته، وكلما نجح الطلب يقل الانتظار
BOT_BACKOFF: Dict[str, float] = defaultdict(float)
BACKOFF_STORES = ("amazon", "noon", "2b", "raneen")
BACKOFF_MAX = 14.0


# V52.8: JinaReader صار يرد 401 (حد مجاني/مفتاح) — بعد 4 رفض متتالٍ نتوقف عن استدعائه لبقية المسحة بدل إهدار طلب على كل صفحة محجوبة.
# الحالة داخل العملية فقط، فكل مسحة تعيد المحاولة مرة واحدة ثم تتوقف إن استمر الرفض.
_JINA_STATE = {"fails": 0, "skip": False}
JINA_MAX_FAILS = 4

_AMZ_BLOCK_STREAK = [0]   # V52.2: pages rejected consecutively by Amazon (challenge/IP) since last success
AMZ_BLOCK_MODE_AFTER = 12  # V52.2: after 12 consecutive rejections enter economy mode: one fingerprint attempt per page

# V52.6: ميزانية طلبات أمازون تتقلص مؤقتاً عندما يكون ضغط الحجب عالياً.
# الضغط = أحداث حجب لكل صفحة أمازون نجحت في المسحة السابقة. فوق الحد العالي تصغر الميزانية
# (صفحة واحدة لكل قسم، صفحتان للعروض بدل 4، وكلمتان لكل قسم بدل 3) بلا أي تغيير في معيار التحقق،
# وتعود وحدها عندما يهبط الضغط تحت الحد المنخفض (hysteresis) حتى لا تتذبذب كل مسحة.
AMZ_BUDGET_HIGH_PRESSURE = float(os.environ.get("AMZ_BUDGET_HIGH_PRESSURE", 3.5))   # قياس حقيقي ليلي: 111 حجب على 28 صفحة نجحت = 3.96
AMZ_BUDGET_LOW_PRESSURE = float(os.environ.get("AMZ_BUDGET_LOW_PRESSURE", 2.5))
AMZ_BUDGET_CRITICAL_PRESSURE = float(os.environ.get("AMZ_BUDGET_CRITICAL_PRESSURE", 10.0))
AMZ_LOW_SECOND_PAGES = int(os.environ.get("AMZ_LOW_SECOND_PAGES", 2))   # V52.77: في وضع الضغط العالي، الصفحة التانية لأعلى قسمين عائدًا بس
# V52.78 (طلب المستخدم 23 ديسمبر 19:52): طبقة العروض الموسمية — رأس السنة/الكريسماس/نهاية العام، عربي وإنجليزي.
# الموسم بيقفل لوحده بعد SEASONAL_UNTIL (بتوقيت القاهرة): بعد التاريخ مفيش صفحة موسمية واحدة بتتبني،
# فما بيسيبش صفحات ميتة زي صفحتي أمازون اللي اتشالوا في V52.77. تمديد الموسم أو قفله = تغيير تاريخ واحد.
SEASONAL_UNTIL = os.environ.get("SEASONAL_UNTIL", "2027-01-08")   # آخر يوم تشتغل فيه (yyyy-mm-dd بتوقيت القاهرة)
SEASONAL_AMZ_PAGES = int(os.environ.get("SEASONAL_AMZ_PAGES", 9))   # = عدد صفحات الكلمات اللي بتتوفّر وقت الموسم، فأمازون يفضل على نفس ميزانيته
SEASONAL_NOON_PAGES = int(os.environ.get("SEASONAL_NOON_PAGES", 3))
SEASONAL_QUERIES: List[Tuple[str, str]] = [
    ("عروض رأس السنة", "GEN"), ("خصم رأس السنة", "GEN"), ("عروض الكريسماس", "GEN"),
    ("تخفيضات نهاية السنة", "GEN"), ("عروض السنة الجديدة", "GEN"), ("عروض نهاية العام", "GEN"),
    ("new year deals", "GEN"), ("christmas deals", "GEN"), ("end of year sale", "GEN"),
]
SEASONAL_DIAG: Counter = Counter()
AMZ_PACE_SECONDS = float(os.environ.get("AMZ_PACE_SECONDS", 45))   # V52.43: تجربة التقطير — فاصل بين تسليم طلبات أمازون
# V52.44: حارس «الوضع اللي اتنفذ فعلًا» — أي تجربة/وضع لازم يتسجل من مسار الكود اللي اشتغل،
# وأي تعارض بين المطلوب والمُنفّذ يظهر كخطأ صريح في stats، مش يعدّي كأنه افتراضي.
EXP_AUDIT: Counter = Counter()


def _bo_hit(store_id: str) -> None:
    if store_id in BACKOFF_STORES:
        BOT_BACKOFF[store_id] = min(BACKOFF_MAX, BOT_BACKOFF[store_id] * 1.5 + 1.0)


def _bo_ok(store_id: str) -> None:
    if store_id in BOT_BACKOFF:
        BOT_BACKOFF[store_id] = max(0.0, BOT_BACKOFF[store_id] * 0.8 - 0.2)
    if store_id == "amazon":
        _AMZ_BLOCK_STREAK[0] = 0   # V52.2: a page succeeded, block broken, full chain again


def smart_fetch(url: str, store_id: str, is_amazon: bool = False, fast_mode: bool = False, allow_proxy: bool = True) -> Tuple[str, bool]:
    """يرجع (الصفحة, هل أتت من بروكسي/كاش خارجي؟). صفحات البروكسي قد تكون مخزنة قديمة."""
    sem = get_domain_semaphore(store_id)
    with sem:
        if store_id == "amazon":
            # V46.3: طلب واحد في كل مرة وفاصل ≥ 4 ثوانٍ بين صفحات أمازون (تخفيف الضغط، بطلب المستخدم)
            _gap = AMZ_MIN_GAP - (time.time() - _AMZ_LAST[0])
            if _gap > 0:
                time.sleep(_gap + random.uniform(0, 1.5))
            _AMZ_LAST[0] = time.time()
        if AMZ_LAPTOP and store_id == "amazon":
            if not _amz_laptop_ready():
                return "", False
            time.sleep(random.uniform(*AMZ_LAPTOP_GAP))
            _h = _browser_get_html(url)
            _AMZ_LAPTOP_PAGES[0] += 1
            if _h and not is_blocked_page(_h, 200, is_amazon=True, store_id="amazon"):
                _bo_ok(store_id)
                FETCH_FAIL[store_id]["browser_ok"] += 1
                return _h, False
            if _h:
                FETCH_FAIL[store_id]["browser_wall"] += 1
                _amz_laptop_wall("صفحة حجب/تحدٍّ")
            else:
                FETCH_FAIL[store_id]["browser_none"] += 1
            return "", False

        if BROWSER_FETCH and store_id == "jumia":
            time.sleep(random.uniform(2.5, 4.5))   # وتيرة بطيئة ومحترمة
            _h = _browser_get_html(url)
            if _h and not is_blocked_page(_h, 200, is_amazon=False, store_id="jumia"):
                _bo_ok(store_id)
                return _h, False
            FETCH_FAIL[store_id]["browser_none"] += 1
            return "", False
        sleep_range = (0.6, 1.3) if store_id == "jumia" else ((0.15, 0.4) if fast_mode else (0.25, 0.55))
        time.sleep(random.uniform(*sleep_range))
        if BOT_BACKOFF.get(store_id, 0) > 0.5:
            time.sleep(random.uniform(0.7, 1.3) * BOT_BACKOFF[store_id])

        base_headers = {
            "Accept-Language": AR_LANG,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
            "Referer": "https://www.jumia.com.eg/" if store_id == "jumia" else "https://www.google.com.eg/",
            "Cache-Control": "no-cache",
            "Upgrade-Insecure-Requests": "1",
            "User-Agent": random.choice(UA_LIST)
        }
        if is_amazon:
            base_headers["Cookie"] = "i18n-prefs=EGP; lc-acbamo=ar_AE"

        # V43.12: عند انتحال متصفح، لا نرسل User-Agent/Accept مختلفين عن بصمة TLS (عدم التطابق علامة بوت). نترك المكتبة تضع رؤوس كروم الأصلية.
        clean_headers = {"Accept-Language": AR_LANG}
        if is_amazon:
            clean_headers["Cookie"] = base_headers["Cookie"]

        if HAS_CFFI:
            fps = ["chrome131", "chrome124", "chrome136", "chrome120"]
            random.shuffle(fps)
            attempts = 2 if fast_mode else (4 if store_id == "jumia" else 3)
            if is_amazon and _AMZ_BLOCK_STREAK[0] >= AMZ_BLOCK_MODE_AFTER:
                attempts = 1   # V52.2: IP-level block confirmed, another fingerprint does not help and multiplies requests (same logic as V51.0 for 503)
                FETCH_FAIL[store_id]["block_mode_pages"] += 1
            _n404 = 0
            for fp in fps[:attempts]:
                try:
                    sess = cffi_requests.Session(impersonate=fp)
                    r = sess.get(url, headers=clean_headers, timeout=11 if store_id == "jumia" else 9)
                    if not is_blocked_page(r.text, r.status_code, is_amazon=is_amazon, store_id=store_id):
                        _bo_ok(store_id)
                        return r.text, False
                    FETCH_FAIL[store_id][f"cffi_{r.status_code}_blocked"] += 1
                    if is_amazon:
                        _AMZ_BLOCK_STREAK[0] += 1
                    if r.status_code == 404 and store_id != "jumia":
                        _n404 += 1
                        if _n404 >= 2:
                            return "", False   # صفحة غير موجودة فعلاً، لا داعي لمزيد من الطلبات
                    else:
                        _bo_hit(store_id)
                        if is_amazon and r.status_code == 503:
                            break   # V51.0: 503 = خنق على مستوى الـIP، تغيير البصمة لا يفيد ويضاعف الطلبات
                except Exception as _e:
                    FETCH_FAIL[store_id]["cffi_exc_" + type(_e).__name__] += 1

        if HAS_CLOUDSCRAPER:
            cs_tries = 2 if store_id == "jumia" else 1
            for _ in range(cs_tries):
                try:
                    local_scraper = cloudscraper.create_scraper(browser={"browser": "chrome", "platform": "windows", "mobile": False})
                    r = local_scraper.get(url, headers=clean_headers, timeout=11 if store_id == "jumia" else 9)
                    if not is_blocked_page(r.text, r.status_code, is_amazon=is_amazon, store_id=store_id):
                        _bo_ok(store_id)
                        return r.text, False
                    _bo_hit(store_id)
                    FETCH_FAIL[store_id][f"cloudscraper_{r.status_code}_blocked"] += 1
                    if is_amazon:
                        _AMZ_BLOCK_STREAK[0] += 1
                except Exception as _e:
                    FETCH_FAIL[store_id]["cloudscraper_exc_" + type(_e).__name__] += 1

        if fast_mode and store_id != "jumia":
            return "", False

        if not allow_proxy:
            return "", False

        sep_cb = "&" if "?" in url else "?"
        fresh_url = f"{url}{sep_cb}_cb={int(time.time() // 300)}"
        enc = urllib.parse.quote(fresh_url, safe="")
        if is_amazon:   # V51.0: CodeTabs وAllOrigins صارا يردان بجسم فارغ/15 بايت لأمازون (ميتان) — لا نضيّع طلبات
            proxies = [("JinaReader-HTML", f"https://r.jina.ai/{fresh_url}")]
        else:
            proxies = [
                ("CodeTabs", f"https://api.codetabs.com/v1/proxy?quest={enc}"),
                ("AllOrigins-Raw", f"https://api.allorigins.win/raw?url={enc}"),
                ("JinaReader-HTML", f"https://r.jina.ai/{fresh_url}")
            ]
        for pname, purl in proxies:
            if pname == "JinaReader-HTML" and _JINA_STATE["skip"]:   # V52.8
                continue
            try:
                h = {"User-Agent": random.choice(UA_LIST), "Accept-Language": AR_LANG, "Cache-Control": "no-cache"}
                if pname == "JinaReader-HTML":
                    h["X-Return-Format"] = "html"
                    h["X-With-Links-Summary"] = "true"
                r = cffi_requests.get(purl, headers=h, impersonate="chrome120", timeout=14) if HAS_CFFI else requests.get(purl, headers=h, timeout=14)
                if r.status_code != 200 or not r.text:
                    FETCH_FAIL[store_id][f"{pname}_{r.status_code}"] += 1
                    if pname == "JinaReader-HTML" and r.status_code in (401, 402, 403, 429):   # V52.8
                        _JINA_STATE["fails"] += 1
                        if _JINA_STATE["fails"] >= JINA_MAX_FAILS and not _JINA_STATE["skip"]:
                            _JINA_STATE["skip"] = True
                            log("⏭ JinaReader يرفض الطلبات: أوقفناه لبقية هذه المسحة فقط")
                    continue
                if not is_blocked_page(r.text, 200, is_amazon=is_amazon, store_id=store_id):
                    if pname == "JinaReader-HTML":
                        _JINA_STATE["fails"] = 0   # V52.8: نجح، نصفّر العد
                    return r.text, True
                FETCH_FAIL[store_id][f"{pname}_blocked_page"] += 1
                if is_amazon:
                    _AMZ_BLOCK_STREAK[0] += 1
            except Exception as _e:
                FETCH_FAIL[store_id][f"{pname}_exc_{type(_e).__name__}"] += 1
                continue

        return "", False


# ================= استخراج المنتجات للمتاجر =================

def _strip_installment_nodes(container) -> None:
    for bad_el in container.find_all(class_=re.compile(r"installment|minicash|monthly|tabby|tamara|bnpl|valu", re.I)):
        bad_el.decompose()
    for tag in container.find_all(["span", "div", "p", "small", "li"]):
        if not tag.find(True):
            txt = tag.get_text(" ", strip=True)
            if 0 < len(txt) <= 90 and has_installment_or_blocked(txt, set()):
                tag.decompose()


def _element_has_egp(price_el) -> bool:
    if price_el is None:
        return False
    for node in (price_el, price_el.parent, price_el.parent.parent if price_el.parent else None):
        if node is not None:
            txt = node.get_text(" ", strip=True)
            if len(txt) <= 120 and _EGP_TOKEN_RE.search(txt):
                return True
    return False


_MULTIBUY_RE = re.compile(r"(?:وفر|save)\s*(\d{1,2})\s*%\s*(?:على|on|when you buy)\s*(\d{1,2})\s*(?:سلع|قطع|items?|units?)", re.I)


def extract_amazon_items(html_text: str, custom_blocked: Set[str], custom_bigrams: Set[str], hint_cat: str = "", kw_tag: str = "") -> List[dict]:
    items = []
    seen_asins = set()
    soup = BeautifulSoup(html_text, "html.parser")

    cards = soup.select('div[data-component-type="s-search-result"], div[data-asin]')
    for div in cards:
        asin = (div.get("data-asin") or "").strip()
        if len(asin) != 10 or asin in seen_asins:
            continue

        _strip_installment_nodes(div)

        h2 = div.find(["h2", "h3"]) or div.find("span", class_=re.compile(r"a-text-normal", re.I))
        title = clean_title(h2.get_text(" ", strip=True)) if h2 else ""
        if len(title) < 5 and div.find("img", alt=True):
            title = clean_title(div.find("img", alt=True)["alt"])
        if len(title) < 5 or has_installment_or_blocked(title, custom_blocked, custom_bigrams):
            continue

        cur = old = 0
        for p in div.select("span.a-price"):
            full_price_txt = p.get_text(" ", strip=True)
            parent_txt = p.parent.get_text(" ", strip=True) if p.parent else full_price_txt
            if _UNIT_PRICE_RE.search(parent_txt) or has_installment_or_blocked(parent_txt, custom_blocked):
                continue
            has_local_egp = _element_has_egp(p)
            off_txt = (p.select_one("span.a-offscreen") or p).get_text(" ", strip=True)
            val = parse_price(off_txt, custom_blocked, explicit_egp=has_local_egp)
            if p.get("data-a-strike") == "true" or "a-text-price" in (p.get("class") or []):
                old = old or val
            else:
                cur = cur or val

        whole_el = div.select_one("span.a-price-whole")
        if whole_el and _element_has_egp(whole_el):
            whole_val = parse_price(whole_el.get_text(" ", strip=True), custom_blocked, explicit_egp=True)
            if whole_val:
                cur = whole_val

        if cur < MIN_PRODUCT_PRICE_GLOBAL or is_phone_accessory(title, cur):
            continue

        card_text = div.get_text(" ", strip=True).translate(_TRANS)
        rating = 0.0
        reviews = 0
        m_rate = re.search(r"([1-5](?:[.,]\d)?)\s*(?:من\s*5|out\s*of\s*5)", card_text, re.I)
        if m_rate:
            rating = safe_float(m_rate.group(1))
        m_rev = re.search(r"\((\d{1,3}(?:,\d{3})*|\d+)\)", card_text)
        if m_rev:
            reviews = safe_int(m_rev.group(1).replace(",", ""))

        has_event_badge = bool(_EVENT_BADGE_RE.search(card_text))
        m_coup = _REAL_COUPON_CODE_RE.search(card_text)
        coupon_txt = m_coup.group(0).strip() if m_coup else ""
        net_cur = compute_net_coupon_price(cur, coupon_txt)
        if net_cur < cur and not old:
            old = cur

        _mb = _MULTIBUY_RE.search(card_text)   # V51.7: عرض كمية من نص القائمة نفسه (وفر X% على N سلع)
        multibuy = (int(_mb.group(1)), int(_mb.group(2))) if _mb and 1 <= int(_mb.group(1)) <= 60 and 2 <= int(_mb.group(2)) <= 50 else None

        seen_asins.add(asin)
        _im = div.select_one("img.s-image")
        if _im is not None:
            _note_img(f"https://www.amazon.eg/dp/{asin}", _im.get("src") or "")
        items.append({
            "title": title,
            "price": net_cur,
            "old": old if old > net_cur else 0,
            "link": f"https://www.amazon.eg/dp/{asin}",
            "coupon": coupon_txt,
            "multibuy": multibuy,
            "has_event_badge": has_event_badge,
            "rating": rating,
            "reviews": reviews,
            "hint_cat": hint_cat,
            "kw": kw_tag
        })
    return items


def _is_noon_root_egp(root_json: dict) -> bool:
    if not isinstance(root_json, dict):
        return False
    props = root_json.get("props")
    if not isinstance(props, dict):
        return False
    page_props = props.get("pageProps")
    if not isinstance(page_props, dict):
        return False
    for key in ("CleanState", "initialState", "appState", "config", "locale"):
        sub = page_props.get(key)
        if isinstance(sub, dict):
            curr = str(sub.get("currency") or sub.get("currencyCode") or "").upper()
            country = str(sub.get("country") or sub.get("countryCode") or "").lower()
            if curr == "EGP" or country == "eg":
                return True
    return False


def _balanced_json_at(text: str, start: int, max_len: int = 30000) -> Optional[str]:
    """يلتقط كائن JSON متوازن الأقواس ابتداءً من '{' مع تجاهل الأقواس داخل النصوص."""
    depth = 0
    in_str = False
    esc = False
    for i in range(start, min(len(text), start + max_len)):
        ch = text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
        else:
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return text[start:i + 1]
    return None


def _card_img(card: Any, base: str) -> str:
    """أول صورة منتج في كارت HTML (src أو data-src أو srcset)، بدون data: URIs."""
    try:
        for im in card.find_all("img", limit=4):
            for att in ("src", "data-src", "data-original", "data-lazy-src"):
                u = (im.get(att) or "").strip()
                if u and not u.startswith("data:") and not u.endswith(".svg"):
                    return urllib.parse.urljoin(base, u)
            ss = (im.get("srcset") or im.get("data-srcset") or "").strip()
            if ss:
                u = ss.split(",")[0].strip().split(" ")[0]
                if u and not u.startswith("data:"):
                    return urllib.parse.urljoin(base, u)
    except Exception:
        pass
    return ""


def _noon_img(link: str, node: dict) -> None:
    """صورة نون من image_key (أو أول عنصر في image_keys)."""
    try:
        k = node.get("image_key")
        if not k and isinstance(node.get("image_keys"), list) and node["image_keys"]:
            k = node["image_keys"][0]
        if k and isinstance(k, str):
            _note_img(link, f"https://f.nooncdn.com/p/{k}.jpg" if not k.startswith("http") else k)
    except Exception:
        pass


def _noon_item_from_node(node: dict, custom_blocked: Set[str], custom_bigrams: Set[str], hint_cat: str, kw_tag: str, seen_links: Set[str], app_curr_egp: bool = True) -> Optional[dict]:
    sku = node.get("sku") or node.get("catalog_sku")
    name = node.get("name") or node.get("title")
    raw_curr = str(node.get("currency") or node.get("currency_code") or "").upper()
    is_node_egp = (raw_curr == "EGP") or (raw_curr == "" and app_curr_egp)
    if not (sku and is_node_egp and isinstance(name, str) and len(name) >= 5):
        return None
    if has_installment_or_blocked(name, custom_blocked, custom_bigrams):
        return None
    p_sale = parse_price(node.get("sale_price"), custom_blocked, explicit_egp=True)
    p_reg = parse_price(node.get("price"), custom_blocked, explicit_egp=True)
    p_was = parse_price(
        node.get("was_price") or node.get("crossed_price") or node.get("original_price")
        or node.get("retail_price")
        or (node.get("pricing", {}).get("was") if isinstance(node.get("pricing"), dict) else None),
        custom_blocked, explicit_egp=True
    )
    cur = p_sale if p_sale > 0 else p_reg
    old = p_was if p_was > cur else (p_reg if (p_sale > 0 and p_reg > p_sale) else 0)
    node_url = str(node.get("url") or "").strip("/")
    if not node_url:
        return None
    link = f"https://www.noon.com/egypt-ar/{node_url}/{sku}/p/"
    if cur < MIN_PRODUCT_PRICE_GLOBAL or is_phone_accessory(name, cur) or link in seen_links:
        return None
    seen_links.add(link)
    _noon_img(link, node)
    plp_tags = str(node.get("plp_specifications") or node.get("deal_tag") or node.get("badge") or "")
    return {
        "title": clean_title(name), "price": cur, "old": old, "link": link,
        "coupon": "", "has_event_badge": bool(_EVENT_BADGE_RE.search(plp_tags)) or bool(node.get("is_express") and old > cur),
        "rating": safe_float(node.get("product_rating") or node.get("rating")),
        "reviews": safe_int(node.get("num_reviews") or node.get("rating_count") or node.get("reviews_count")),
        "hint_cat": hint_cat, "kw": kw_tag
    }


def extract_noon_items(html_text: str, custom_blocked: Set[str], custom_bigrams: Set[str], hint_cat: str = "", kw_tag: str = "") -> List[dict]:
    items = []
    seen_links = set()
    soup = BeautifulSoup(html_text, "html.parser")

    next_script = soup.find("script", id="__NEXT_DATA__")
    if next_script and next_script.string:
        try:
            root_json = json.loads(next_script.string)
            app_curr_egp = _is_noon_root_egp(root_json)

            stack = [root_json]
            while stack:
                node = stack.pop()
                if isinstance(node, dict):
                    sku = node.get("sku") or node.get("catalog_sku")
                    name = node.get("name") or node.get("title")
                    raw_curr = str(node.get("currency") or node.get("currency_code") or "").upper()
                    is_node_egp = (raw_curr == "EGP") or (raw_curr == "" and app_curr_egp)
                    if sku and is_node_egp and isinstance(name, str) and len(name) >= 5 and not has_installment_or_blocked(name, custom_blocked, custom_bigrams):
                        raw_sale = node.get("sale_price")
                        raw_price = node.get("price")
                        raw_was = (
                            node.get("was_price")
                            or node.get("crossed_price")
                            or node.get("original_price")
                            or node.get("retail_price")
                            or (node.get("pricing", {}).get("was") if isinstance(node.get("pricing"), dict) else None)
                        )

                        p_sale = parse_price(raw_sale, custom_blocked, explicit_egp=True)
                        p_reg = parse_price(raw_price, custom_blocked, explicit_egp=True)
                        p_was = parse_price(raw_was, custom_blocked, explicit_egp=True)

                        cur = p_sale if p_sale > 0 else p_reg
                        old = p_was if p_was > cur else (p_reg if (p_sale > 0 and p_reg > p_sale) else 0)
                        rating = safe_float(node.get("product_rating") or node.get("rating"))
                        reviews = safe_int(node.get("num_reviews") or node.get("rating_count") or node.get("reviews_count"))
                        plp_tags = str(node.get("plp_specifications") or node.get("deal_tag") or node.get("badge") or "")
                        has_ev = bool(_EVENT_BADGE_RE.search(plp_tags)) or bool(node.get("is_express") and old > cur)

                        node_url = str(node.get("url") or "").strip("/")
                        if not node_url:
                            continue
                        link = f"https://www.noon.com/egypt-ar/{node_url}/{sku}/p/"
                        if cur >= MIN_PRODUCT_PRICE_GLOBAL and not is_phone_accessory(name, cur) and link not in seen_links:
                            seen_links.add(link)
                            _noon_img(link, node)
                            items.append({
                                "title": clean_title(name), "price": cur, "old": old, "link": link,
                                "coupon": "", "has_event_badge": has_ev, "rating": rating,
                                "reviews": reviews, "hint_cat": hint_cat, "kw": kw_tag
                            })
                    for v in node.values():
                        if isinstance(v, (dict, list)):
                            stack.append(v)
                elif isinstance(node, list):
                    for v in node:
                        if isinstance(v, (dict, list)):
                            stack.append(v)
        except Exception:
            pass

    # نون هجرت __NEXT_DATA__ إلى بث JSON مجزأ — التقاط الكائنات مباشرة من النص الخام
    if not items:
        seen_skus = set()
        for m_sale in re.finditer(r'"sale_price"', html_text):
            start = html_text.rfind("{", max(0, m_sale.start() - 20000), m_sale.start())
            hops = 0
            while start != -1 and hops < 40:
                hops += 1
                blob = _balanced_json_at(html_text, start)
                node = None
                if blob:
                    try:
                        node = json.loads(blob)
                    except Exception:
                        node = None
                if isinstance(node, dict) and node.get("sku") and node.get("sale_price") and node.get("name"):
                    sku_key = str(node.get("sku"))
                    if sku_key not in seen_skus:
                        seen_skus.add(sku_key)
                        it = _noon_item_from_node(node, custom_blocked, custom_bigrams, hint_cat, kw_tag, seen_links)
                        if it:
                            items.append(it)
                    break
                start = html_text.rfind("{", max(0, start - 20000), start)

    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if "/p/" not in href or ("/egypt-" not in href and href.startswith("http") and "egypt" not in href):
            continue
        link = urllib.parse.urljoin("https://www.noon.com", href).split("?")[0]
        if link in seen_links:
            continue

        _strip_installment_nodes(a)

        t_el = a.find(attrs={"data-qa": re.compile(r"product-name|title", re.I)}) or a.find(["h2", "h3"])
        title = clean_title(t_el.get_text(" ", strip=True) if t_el else a.get("title") or "")
        if len(title) < 5 and a.find("img", alt=True):
            title = clean_title(a.find("img", alt=True)["alt"])
        if len(title) < 5 or has_installment_or_blocked(title, custom_blocked, custom_bigrams):
            continue

        p_now = a.find(attrs={"data-qa": re.compile(r"selling-price|price-now", re.I)}) or a.find(class_=re.compile(r"priceNow|amount", re.I))
        p_was = a.find(attrs={"data-qa": re.compile(r"old-price|price-was", re.I)}) or a.find(class_=re.compile(r"priceWas|oldPrice|strike", re.I))

        cur = parse_price(p_now.get_text(" ", strip=True), custom_blocked, explicit_egp=_element_has_egp(p_now)) if p_now else 0
        old = parse_price(p_was.get_text(" ", strip=True), custom_blocked, explicit_egp=_element_has_egp(p_was)) if p_was else 0
        has_ev = bool(_EVENT_BADGE_RE.search(a.get_text(" ", strip=True)))

        if cur >= MIN_PRODUCT_PRICE_GLOBAL and not is_phone_accessory(title, cur):
            seen_links.add(link)
            _note_img(link, _card_img(a, "https://www.noon.com"))
            items.append({
                "title": title, "price": cur, "old": old if old > cur else 0, "link": link,
                "coupon": "", "has_event_badge": has_ev, "rating": 0.0, "reviews": 0,
                "hint_cat": hint_cat, "kw": kw_tag
            })
    return items


def extract_jumia_items(html_text: str, custom_blocked: Set[str], custom_bigrams: Set[str], hint_cat: str = "", kw_tag: str = "") -> List[dict]:
    items = []
    seen_links = set()
    soup = BeautifulSoup(html_text, "html.parser")

    cards = soup.select("article.prd, div.sku, article.c-prd, a.core")
    for card in cards:
        a = card if card.name == "a" else card.find("a", href=True)
        if not a or not a.get("href", "").strip():
            continue
        link = urllib.parse.urljoin("https://www.jumia.com.eg", a["href"].strip()).split("?")[0]
        if link in seen_links:
            continue

        _strip_installment_nodes(card)

        name_el = card.select_one("h3.name, div.name, h2.name, [class*='name']")
        title = clean_title(name_el.get_text(" ", strip=True) if name_el else (a.get("title") or a.get("aria-label") or ""))
        if len(title) < 5 or has_installment_or_blocked(title, custom_blocked, custom_bigrams):
            continue

        prc_el = card.select_one("div.prc, span.prc")
        old_el = card.select_one("div.old, span.old")

        cur = parse_price(prc_el.get_text(" ", strip=True), custom_blocked, explicit_egp=True) if prc_el else 0
        old = parse_price(old_el.get_text(" ", strip=True), custom_blocked, explicit_egp=True) if old_el else 0

        rating = 0.0
        reviews = 0
        rev_el = card.select_one("div.rev, [class*='rev']")
        if rev_el:
            rev_txt = rev_el.get_text(" ", strip=True).translate(_TRANS)
            m_rt = re.search(r"([1-5](?:[.,]\d)?)\s*out\s*of\s*5", rev_txt, re.I)
            if m_rt:
                rating = safe_float(m_rt.group(1))
            m_rv = re.search(r"\((\d+)\)", rev_txt)
            if m_rv:
                reviews = safe_int(m_rv.group(1))

        has_ev = bool(_EVENT_BADGE_RE.search(card.get_text(" ", strip=True))) or bool(card.select_one(".bdg._mall, .bdg._bf"))

        if cur >= MIN_PRODUCT_PRICE_GLOBAL and not is_phone_accessory(title, cur):
            seen_links.add(link)
            _note_img(link, _card_img(card, "https://www.jumia.com.eg"))
            items.append({
                "title": title, "price": cur, "old": old if old > cur else 0, "link": link,
                "coupon": "", "has_event_badge": has_ev, "rating": rating, "reviews": reviews,
                "hint_cat": hint_cat, "kw": kw_tag
            })
    return items


def extract_general_items(html_text: str, base_domain: str, custom_blocked: Set[str], custom_bigrams: Set[str], hint_cat: str = "", kw_tag: str = "") -> List[dict]:
    items = []
    seen_links = set()
    soup = BeautifulSoup(html_text, "html.parser")

    cards = soup.find_all(
        ["li", "div", "article"],
        class_=re.compile(r"product-item|productCard|product-container|prd|product-layout|plp-product-card|product-card|grid-item|c_item", re.I)
    )
    for card in cards:
        _strip_installment_nodes(card)

        a = card.find("a", href=True)
        if not a or not a["href"].strip() or a["href"].startswith("#") or "javascript:" in a["href"]:
            continue
        link = urllib.parse.urljoin(base_domain, a["href"].strip()).split("?")[0]
        if link in seen_links:
            continue

        t_el = (
            card.find(["h2", "h3", "h4", "strong"], class_=re.compile(r"name|title|link", re.I))
            or card.find("a", class_=re.compile(r"product-name|product-title|name|title", re.I))
            or card.find(class_=re.compile(r"product-name|product-title", re.I))
            or a
        )
        title = clean_title(t_el.get_text(" ", strip=True) or a.get("title") or "")
        if len(title) < 5 and card.find("img", alt=True):
            title = clean_title(card.find("img", alt=True)["alt"])
        if len(title) < 5 or has_installment_or_blocked(title, custom_blocked, custom_bigrams):
            continue

        sp_el = (
            card.find(attrs={"data-price-type": "finalPrice"})
            or card.find(class_=re.compile(r"special-price|finalPrice|price-new|prc|current|product-price|content_price", re.I))
            or card.find("ins")
        )
        old_el = (
            card.find(attrs={"data-price-type": "oldPrice"})
            or card.find(class_=re.compile(r"old-price|oldPrice|price-old|old|was|regular", re.I))
            or card.find(["del", "s", "strike"])
        )

        cur = parse_price(sp_el.get_text(" ", strip=True), custom_blocked, explicit_egp=True) if sp_el else 0
        old = parse_price(old_el.get_text(" ", strip=True), custom_blocked, explicit_egp=True) if old_el else 0

        if not cur:
            for pt in card.find_all(class_=re.compile(r"price", re.I)):
                v = parse_price(pt.get_text(" ", strip=True), custom_blocked, explicit_egp=_element_has_egp(pt))
                if v >= MIN_PRODUCT_PRICE_GLOBAL:
                    cur = v
                    break

        if cur >= MIN_PRODUCT_PRICE_GLOBAL and not is_phone_accessory(title, cur):
            seen_links.add(link)
            _note_img(link, _card_img(card, base_domain))
            items.append({
                "title": title, "price": cur, "old": old if old > cur else 0, "link": link,
                "coupon": "", "has_event_badge": False, "rating": 0.0, "reviews": 0,
                "hint_cat": hint_cat, "kw": kw_tag
            })
    return items


# ================= التحقق المباشر عبر المنافسين + فحص أسعار جوجل =================

def _live_search_store(target_store: str, query: str) -> List[dict]:
    cache_key = (target_store, query.lower())
    with _LIVE_CACHE_LOCK:
        if cache_key in _LIVE_SEARCH_CACHE:
            return _LIVE_SEARCH_CACHE[cache_key]

    enc_q = urllib.parse.quote_plus(query)
    if target_store == "noon":
        url = f"https://www.noon.com/egypt-ar/search/?q={enc_q}&limit=24"
        html_txt, _vp = smart_fetch(url, "noon", is_amazon=False, fast_mode=True)
        res = extract_noon_items(html_txt, set(), set()) if html_txt else []
    else:
        url = f"https://www.amazon.eg/s?k={enc_q}&language=ar_AE"
        html_txt, _vp = smart_fetch(url, "amazon", is_amazon=True, fast_mode=True)
        res = extract_amazon_items(html_txt, set(), set()) if html_txt else []

    enriched = []
    for item in res[:20]:
        ident = analyze_product_identity(item["title"])
        item["brand"] = ident["brand"]
        item["category"] = ident["category"]
        item["specs"] = ident["specs"]
        item["lookup_keys"] = ident["lookup_keys"]
        item["core_tokens"] = ident["core_tokens"]
        item["exact_model"] = ident["exact_model"]
        enriched.append(item)

    with _LIVE_CACHE_LOCK:
        _LIVE_SEARCH_CACHE[cache_key] = enriched
    return enriched


_ARKHAS_CACHE: Dict[str, Tuple[int, str]] = {}
_ARKHAS_LOCK = threading.Lock()


_ARK_NET_LOCK = threading.Lock()
_ARK_LAST_CALL = [0.0]
_ARK_COOLDOWN_UNTIL = [0.0]
ARK_MIN_GAP = 3.0
ARK_PAUSE_HOURS = 4
ARK_PAUSE = {"until": 0.0}   # V46.9: إيقاف مخزَّن بين المسحات (blocked_stores.json['arkhasfeen']) مع فحص خفيف واحد بعد انتهائه
ARK_HDR = {"User-Agent": "Mozilla/5.0", "Accept": "application/json"}


# V50.1: جلب بمتصفح حقيقي (Chrome/Edge/Brave) على اللابتوب فقط، مُعطَّل افتراضياً (BROWSER_FETCH=1 + LOCAL_ROLE=satellite).
# لا حلّ للتحديات ولا التفاف: إن لم يزُل تحدي Cloudflare من نفسه خلال 30 ثانية يُترك غير معروف.
# النافذة تعمل مصغّرة وخارج الشاشة (BROWSER_HEADLESS=1 لوضع بلا نافذة). متصفح واحد في خيط مخصّص (Playwright لا يقبل تعدد الخيوط).
BROWSER_FETCH = SAT and os.environ.get("BROWSER_FETCH", "").strip() == "1"

# V51.1 (خامل افتراضياً — يُشغَّل بمفتاح AMZ_LAPTOP=1): أمازون من لابتوب المستخدم عبر متصفحه الحقيقي.
# قيود ثابتة: وتيرة أبطأ من إنسان، سقف صفحات لكل جولة، وتوقّف تام عند أول تحدٍّ/حجب (بلا إعادة محاولة) لمدة 6 ساعات.
AMZ_LAPTOP = SAT and BROWSER_FETCH and os.environ.get("AMZ_LAPTOP", "").strip() == "1"
AMZ_LAPTOP_MAX_PAGES = 14
AMZ_LAPTOP_LIST_PAGES = 8
AMZ_LAPTOP_GAP = (45.0, 75.0)
AMZ_LAPTOP_COOLDOWN_H = 6
_AMZ_LAPTOP_PAGES = [0]
_AMZ_LAPTOP_STOP = [0.0]


def _amz_laptop_pause_file() -> str:
    return os.path.join(DATA_DIR, "amz_browser_pause.json")


def _amz_laptop_ready() -> bool:
    if not AMZ_LAPTOP:
        return False
    if _AMZ_LAPTOP_STOP[0] > time.time():
        return False
    try:
        d = load_json(_amz_laptop_pause_file())
        until = safe_int((d or {}).get("until")) if isinstance(d, dict) else 0
    except Exception:
        until = 0
    if until > time.time():
        return False
    if _AMZ_LAPTOP_PAGES[0] >= AMZ_LAPTOP_MAX_PAGES:
        return False
    return True


def _amz_laptop_wall(why: str) -> None:
    until = int(time.time()) + AMZ_LAPTOP_COOLDOWN_H * 3600
    _AMZ_LAPTOP_STOP[0] = until
    try:
        save_json(_amz_laptop_pause_file(), {"until": until, "why": why, "ts": int(time.time())})
    except Exception:
        pass
    log(f"⛔ أمازون (لابتوب): {why} — توقف {AMZ_LAPTOP_COOLDOWN_H} ساعات، بلا إعادة محاولة")
BROWSER_HEADLESS = os.environ.get("BROWSER_HEADLESS", "").strip() == "1"
_BROWSER_Q: "queue.Queue" = queue.Queue()
_BROWSER = {"thread": None, "failed": False, "which": "", "n_ok": 0}
BROWSER_DIAG: Counter = Counter()


def _browser_challenge(title: str) -> bool:
    t = (title or "").lower()
    return "لحظة" in t or "just a moment" in t or "attention required" in t or "access denied" in t


def _browser_worker() -> None:
    page = None
    try:
        from playwright.sync_api import sync_playwright
        pw = sync_playwright().start()
        _brave = [os.path.join(os.environ.get("LOCALAPPDATA", ""), "BraveSoftware", "Brave-Browser", "Application", "brave.exe"),
                  r"C:\Program Files\BraveSoftware\Brave-Browser\Application\brave.exe",
                  r"C:\Program Files (x86)\BraveSoftware\Brave-Browser\Application\brave.exe"]
        ctx = None
        for kw in [{"channel": "chrome"}, {"channel": "msedge"}] + [{"executable_path": b} for b in _brave if os.path.exists(b)]:
            try:
                ctx = pw.chromium.launch_persistent_context(
                    os.path.join(DATA_DIR, "browser_profile"), headless=BROWSER_HEADLESS, locale="ar-EG",
                    args=["--start-minimized", "--window-position=-32000,-32000", "--window-size=1100,800"], **kw)
                _BROWSER["which"] = str(kw.get("channel") or kw.get("executable_path"))
                break
            except Exception:
                continue
        if ctx is None:
            raise RuntimeError("no browser")
        page = ctx.new_page()
    except Exception:
        _BROWSER["failed"] = True
    while True:
        kind, url, box = _BROWSER_Q.get()
        res = None
        try:
            if page is None:
                BROWSER_DIAG["unavailable"] += 1
            else:
                from urllib.parse import urlparse
                origin = "{u.scheme}://{u.netloc}/".format(u=urlparse(url))
                if kind == "json" and not page.url.startswith(origin):
                    page.goto(origin, wait_until="domcontentloaded", timeout=45000)
                elif kind == "html":
                    page.goto(url, wait_until="domcontentloaded", timeout=45000)
                t0 = time.time()
                while time.time() - t0 < 30 and _browser_challenge(page.title()):
                    time.sleep(2)
                if _browser_challenge(page.title()):
                    BROWSER_DIAG["challenge_not_cleared"] += 1
                elif kind == "json":
                    res = page.evaluate("(u) => fetch(u).then(r => r.ok ? r.json() : {__http: r.status}).catch(() => null)", url) or None
                    if isinstance(res, dict) and "__http" in res:
                        BROWSER_DIAG["http_" + str(res["__http"])] += 1   # V50.8b: سبب الفراغ (429 = معدل، 404 = لا نتائج)
                        res = None
                else:
                    try:
                        page.wait_for_selector("article.prd", timeout=8000)
                    except Exception:
                        pass
                    res = page.content()
                if res:
                    BROWSER_DIAG["ok_" + kind] += 1
                    _BROWSER["n_ok"] += 1
                elif not _browser_challenge(page.title()):
                    BROWSER_DIAG["empty_" + kind] += 1
        except Exception as _be:
            BROWSER_DIAG["exc_" + type(_be).__name__] += 1
        box.put(res)


def _browser_call(kind: str, url: str):
    if _BROWSER["failed"] and _BROWSER["thread"] is not None:
        return None
    if _BROWSER["thread"] is None:
        _BROWSER["thread"] = threading.Thread(target=_browser_worker, daemon=True)
        _BROWSER["thread"].start()
    box: "queue.Queue" = queue.Queue()
    _BROWSER_Q.put((kind, url, box))
    try:
        return box.get(timeout=150)
    except Exception:
        BROWSER_DIAG["timeout"] += 1
        return None


def _browser_get_json(url: str) -> Optional[dict]:
    r = _browser_call("json", url)
    ARK_DISC_DIAG["browser_ok" if r else "browser_none"] += 1
    return r


def _browser_get_html(url: str) -> str:
    return _browser_call("html", url) or ""


def _ark_get_json_live(url: str) -> Optional[dict]:
    """طلب JSON من «أرخص فين» بخنق وإعادة محاولة عند 429. يرجع None عند أي فشل (= غير معروف، وليس «لا يوجد أرخص»)."""
    if BROWSER_FETCH:
        with _ARK_NET_LOCK:
            if ARK_PAUSE["until"] > time.time():
                ARK_DISC_DIAG["paused_skip"] += 1
                return None
            gap = ARK_MIN_GAP - (time.time() - _ARK_LAST_CALL[0])
            if gap > 0:
                time.sleep(gap)
            _ARK_LAST_CALL[0] = time.time()
            data_b = _browser_get_json(url)
            if data_b is None and BROWSER_DIAG.get("challenge_not_cleared", 0) >= 2 and not BROWSER_DIAG.get("ok_json", 0):
                ARK_PAUSE["until"] = time.time() + ARK_PAUSE_HOURS * 3600
                ARK_DISC_DIAG["paused_after_browser_challenge"] += 1
            return data_b
    for attempt in range(3):
        with _ARK_NET_LOCK:
            if ARK_PAUSE["until"] > time.time():
                ARK_DISC_DIAG["paused_skip"] += 1   # V46.10: تخطّي أثناء الإيقاف يُحسب منفصلاً، لا كفشل
                return None   # إيقاف مفعّل: لا طلبات حتى موعد الفحص الخفيف
            wait_cd = _ARK_COOLDOWN_UNTIL[0] - time.time()
            if wait_cd > 25:
                return None
            if wait_cd > 0:
                time.sleep(wait_cd)
            gap = ARK_MIN_GAP - (time.time() - _ARK_LAST_CALL[0])
            if gap > 0:
                time.sleep(gap)
            _ARK_LAST_CALL[0] = time.time()
            try:
                resp = requests.get(url, headers=ARK_HDR, timeout=12)
            except Exception as _ae:
                ARK_DISC_DIAG["net_exc_" + type(_ae).__name__] += 1
                return None
            ARK_DISC_DIAG[f"http_{resp.status_code}"] += 1
            if resp.status_code == 403:
                _probe = ARK_PAUSE["until"] > 0   # أول طلب بعد انتهاء الإيقاف = الفحص الخفيف
                if _probe or (ARK_DISC_DIAG.get("http_403", 0) >= 3 and not ARK_DISC_DIAG.get("http_200", 0)):
                    ARK_PAUSE["until"] = time.time() + ARK_PAUSE_HOURS * 3600
                    ARK_DISC_DIAG["paused_after_403"] += 1
                return None
            if resp.status_code == 200 and ARK_PAUSE["until"] > 0:
                ARK_PAUSE["until"] = 0.0
                ARK_DISC_DIAG["probe_ok_resumed"] += 1
            if resp.status_code == 429:
                ra = safe_int(resp.headers.get("Retry-After"), default=0)
                _ARK_COOLDOWN_UNTIL[0] = time.time() + min(30, max(8, ra) * (attempt + 1))
                continue
            if resp.status_code != 200:
                return None
            try:
                return resp.json()
            except Exception:
                return None
    return None


# V50.4: «مصدر الإثبات» — حين تكون أرخص فين موقوفة على السحابة، يجلب اللابتوب (بالمتصفح) نفس الاستعلامات التي طلبتها السحابة
# ويحفظها في local/ark_cache.json؛ تقرأها السحابة لو كانت أحدث من ARK_REMOTE_MAX_AGE. نفس البيانات ونفس الفحوص، بلا تخفيف أي شرط.
ARK_QUEUE_FILE = os.path.join(CLOUD_DATA_DIR, "proof_queue.json")
ARK_REMOTE_FILE = os.path.join("local", "ark_cache.json")
ARK_REMOTE_MAX_AGE = 3 * 3600
ARK_REMOTE: Dict[str, dict] = {}
ARK_QUEUE: Dict[str, int] = {}
ARK_ORACLE_DIAG: Counter = Counter()
_ARK_ORACLE_DONE = [False]
_ARK_ORACLE_DIRTY = [False]


def _ark_trim(data: dict) -> dict:
    """يحتفظ فقط بالحقول التي يقرؤها البوت (حجم صغير في المستودع)."""
    out = []
    for p in (data.get("products") or [])[:8]:
        if not isinstance(p, dict):
            continue
        offs = []
        for o in (p.get("offers") or [])[:14]:
            if isinstance(o, dict):
                offs.append({k: o.get(k) for k in ("store_name", "store", "price", "in_stock", "title", "url", "imported") if k in o})
        out.append({"reference_title": p.get("reference_title"), "name": p.get("name"), "store_count": p.get("store_count"),
                    "verdict": {"typical_price": (p.get("verdict") or {}).get("typical_price")}, "offers": offs})
    return {"products": out}


def _ark_get_json(url: str) -> Optional[dict]:
    data = _ark_get_json_live(url)
    if data is not None or SAT or "/api/search" not in url:
        return data
    ent = ARK_REMOTE.get(url)
    if isinstance(ent, dict) and isinstance(ent.get("data"), dict) and time.time() - safe_int(ent.get("ts")) <= ARK_REMOTE_MAX_AGE:
        ARK_ORACLE_DIAG["remote_hit"] += 1
        return ent["data"]
    ARK_ORACLE_DIAG["remote_miss"] += 1
    if len(ARK_QUEUE) < 150:
        ARK_QUEUE[url] = int(time.time())
    return None


def _ark_oracle_load() -> None:
    """السحابة: حمّل ما جلبه اللابتوب."""
    if SAT:
        return
    try:
        d = load_json(ARK_REMOTE_FILE)
        if isinstance(d, dict):
            ARK_REMOTE.clear()
            ARK_REMOTE.update({k: v for k, v in d.items() if isinstance(v, dict)})
            fresh = sum(1 for v in ARK_REMOTE.values() if time.time() - safe_int(v.get("ts")) <= ARK_REMOTE_MAX_AGE)
            log(f"🛰 مصدر الإثبات: {fresh} استعلام حديث من اللابتوب (من {len(ARK_REMOTE)})")
    except Exception:
        pass


def _ark_oracle_finish() -> None:
    """السحابة تكتب قائمة ما طلبته وتعذّر؛ اللابتوب يجلبها ويحفظ الأجوبة (مرة واحدة لكل جولة)."""
    if _ARK_ORACLE_DONE[0]:
        return
    _ARK_ORACLE_DONE[0] = True
    try:
        if not SAT:
            save_json(ARK_QUEUE_FILE, {"ts": int(time.time()), "urls": list(ARK_QUEUE.keys())[:150]})
            if ARK_ORACLE_DIAG:
                log(f"🛰 مصدر الإثبات: {dict(ARK_ORACLE_DIAG)} | في الطابور: {len(ARK_QUEUE)}")
            return
        if not BROWSER_FETCH:
            return
        q = load_json(ARK_QUEUE_FILE)
        urls = [u for u in (q.get("urls") if isinstance(q, dict) else []) or [] if isinstance(u, str) and u.startswith("https://arkhasfeen.com/api/search?q=")]
        cache = load_json(ARK_REMOTE_FILE)
        cache = cache if isinstance(cache, dict) else {}
        now_ = int(time.time())
        todo = [u for u in urls if now_ - safe_int((cache.get(u) or {}).get("ts")) > 3600][:40]
        for u in todo:
            if ARK_PAUSE["until"] > time.time():
                ARK_ORACLE_DIAG["paused"] += 1
                break
            with _ARK_NET_LOCK:
                gap = ARK_MIN_GAP - (time.time() - _ARK_LAST_CALL[0])
                if gap > 0:
                    time.sleep(gap)
                _ARK_LAST_CALL[0] = time.time()
            d = _browser_get_json(u)
            if isinstance(d, dict) and isinstance(d.get("products"), list):
                cache[u] = {"ts": int(time.time()), "data": _ark_trim(d)}
                ARK_ORACLE_DIAG["fetched"] += 1
                _ARK_ORACLE_DIRTY[0] = True
            else:
                ARK_ORACLE_DIAG["failed"] += 1
        cache = {u: v for u, v in cache.items() if now_ - safe_int(v.get("ts")) <= 8 * 3600}
        if len(cache) > 250:
            cache = dict(sorted(cache.items(), key=lambda kv: safe_int(kv[1].get("ts")))[-250:])
        if _ARK_ORACLE_DIRTY[0]:
            os.makedirs("local", exist_ok=True)
            save_json(ARK_REMOTE_FILE, cache)
        log(f"🛰 مصدر الإثبات (لابتوب): طابور {len(urls)} | {dict(ARK_ORACLE_DIAG)}")
    except Exception as e:
        log(f"⚠ مصدر الإثبات: {type(e).__name__}")


def _arkhasfeen_lowest_price(cand: dict) -> Tuple[int, str]:
    """أقل سعر متوفر (in stock) لنفس الموديل الدقيق على مجمّع «أرخص فين» — للموبيلات فقط (طلب المستخدم 1 ديسمبر V47.0).
    يرجع (السعر، المحل) أو (0، '') لو لا يوجد تطابق موثوق، أو (-1، '') لو فشل الاستعلام (غير معروف — لا يُعامل كـ«لا يوجد أرخص»)."""
    if not cand.get("exact_model") or not _is_ark_compare_cat(cand.get("category", ""), cand.get("title", "")):
        return (0, "")
    model_tok = ""
    for lk in cand.get("lookup_keys", []):
        parts_lk = lk.split("|", 2)
        if len(parts_lk) == 3 and len(parts_lk[2]) > len(model_tok):
            model_tok = parts_lk[2]
    if len(model_tok) < 5:
        return (0, "")
    with _ARKHAS_LOCK:
        if model_tok in _ARKHAS_CACHE:
            return _ARKHAS_CACHE[model_tok]
    data = _ark_get_json("https://arkhasfeen.com/api/search?q=" + urllib.parse.quote_plus(model_tok))
    if data is None:
        return (-1, "")
    best_p, best_st = 0, ""
    try:
        cand_keys = set(cand.get("lookup_keys", []))
        for prod in data.get("products") or []:
            ref = prod.get("reference_title") or prod.get("name") or ""
            if not ref:
                continue
            ident = analyze_product_identity(ref)
            if ident.get("category") != cand.get("category"):
                continue
            if not (set(ident.get("lookup_keys", [])) & cand_keys):
                continue
            if not specs_are_compatible(cand.get("specs", {}), ident.get("specs", {}), cand.get("category", "")):
                continue
            for off in prod.get("offers") or []:
                if not off.get("in_stock", True):
                    continue
                p = safe_int(off.get("price"))
                if p >= MIN_PRODUCT_PRICE_GLOBAL and (best_p == 0 or p < best_p):
                    best_p, best_st = p, str(off.get("store_name") or off.get("store") or "")
    except Exception:
        return (-1, "")
    with _ARKHAS_LOCK:
        _ARKHAS_CACHE[model_tok] = (best_p, best_st)
    return (best_p, best_st)


ARK_DISC_MAX = 22
ARK_DISC_DIAG: Counter = Counter()
CAT_DIAG: Counter = Counter()   # تشخيص لكل فئة: seen / hist_ok / سبب الرفض / sent
ARK_MARKET_BUDGET = 110
ARK_MARKET_STORE_CAP = {"amazon": 40, "noon": 35}
ARK_MARKET_STORE_CAP_DEFAULT = 30
_ARK_MKT_CACHE: Dict[str, Any] = {}


def _ark_market_proof_why(it: dict) -> Tuple[Optional[dict], str]:
    """إثبات سوقي لسلعة ممسوحة: هل متجرها هو الأرخص (متوفر) لنفس الموديل بفارق >=7% عن أقرب متجر آخر؟
    مطابقة هوية صارمة. يرجع None لو لا يوجد إثبات أو فشل الاستعلام (غير معروف). للموبيلات فقط (V47.0)."""
    if not it.get("exact_model") or not _is_ark_compare_cat(it.get("category", ""), it.get("title", "")):
        return None, "skip"
    q = (it.get("search_query") or "").strip()
    if len(q) < 5:
        return None, "short_query"
    ckey = it.get("variant_key", q)
    if ckey in _ARK_MKT_CACHE:
        res = _ARK_MKT_CACHE[ckey]
    else:
        res = _ark_get_json("https://arkhasfeen.com/api/search?q=" + urllib.parse.quote_plus(q))
        if res is None:
            return None, "lookup_failed"
        _ARK_MKT_CACHE[ckey] = res
    cand_keys = set(it.get("lookup_keys", []))
    me = it.get("canonical_seller", "")
    for prod in res.get("products") or []:
        ref = prod.get("reference_title") or prod.get("name") or ""
        idr = analyze_product_identity(ref)
        if idr.get("category") != it.get("category") or not (set(idr.get("lookup_keys", [])) & cand_keys):
            continue
        if not specs_are_compatible(it.get("specs", {}), idr.get("specs", {}), it.get("category", "")):
            continue
        mine_p, next_p, next_st = 0, 0, ""
        for off in prod.get("offers") or []:
            if not off.get("in_stock", True):
                continue
            op = safe_int(off.get("price"))
            if op < MIN_PRODUCT_PRICE_GLOBAL:
                continue
            if get_canonical_store_id(str(off.get("store_name", ""))) == me:
                if mine_p == 0 or op < mine_p:
                    mine_p = op
            elif next_p == 0 or op < next_p:
                next_p, next_st = op, str(off.get("store_name", ""))
        typical = safe_int((prod.get("verdict") or {}).get("typical_price"))
        price = it["price"]
        if next_p <= 0 or typical <= 0:
            return None, "no_other_offers"
        if mine_p and abs(mine_p - price) > price * 0.03:
            return None, "price_mismatch"
        if next_p < price * 1.07:
            return None, "not_cheapest_by_7pct"
        if typical < price * 1.08:
            return None, "not_below_typical_8pct"
        return {"next": next_p, "next_store": next_st, "typical": typical, "stores": safe_int(prod.get("store_count")), "mine": mine_p}, "ok"
    return None, "no_identity_match"


def _ark_market_proof(it: dict) -> Optional[dict]:
    return _ark_market_proof_why(it)[0]


def _apply_ark_disc(it: dict, ad: dict, clean_link: str, deal_hash: str, h_stats: dict) -> None:
    it["ark_disc"] = ad
    it["clean_link"] = clean_link
    it["deal_hash"] = deal_hash
    ref = max(ad["next"], ad["typical"])
    it["deal_type"] = "أرخص سعر بين المتاجر (مقارنة أرخص فين + تحقق مباشر)"
    it["ref_price"] = ref
    it["saving_pct"] = round((ref - it["price"]) / ref * 100) if ref > it["price"] else 0
    it["conf_score"] = 78
    it["min_30d"] = h_stats["min_30d"]
    it["median_30d_hist"] = h_stats.get("median_30d", 0)
    it["p25_30d_hist"] = h_stats.get("p25_30d", 0)
    it["obs_days_30d"] = h_stats["obs_days_30d"]
    it["history_strength"] = h_stats["history_strength"]
    it["lowest_other"] = ad["next"]
    it["comp_store_id"] = get_canonical_store_id(ad["next_store"])
    it["needs_live_verify"] = True
    it["live_verified"] = False



def _ark_store_page_url(go_url: str) -> str:
    """يحل رابط /go/ID إلى رابط صفحة المنتج في المتجر (بدون متابعة التحويل)."""
    if not go_url:
        return ""
    try:
        full = go_url if go_url.startswith("http") else "https://arkhasfeen.com" + go_url
        with _ARK_NET_LOCK:
            gap = ARK_MIN_GAP - (time.time() - _ARK_LAST_CALL[0])
            if gap > 0:
                time.sleep(gap)
            _ARK_LAST_CALL[0] = time.time()
            r = requests.get(full, headers={"User-Agent": "Mozilla/5.0"}, timeout=12, allow_redirects=False)
        loc = r.headers.get("Location", "")
        if r.status_code in (301, 302, 303, 307, 308) and loc.startswith("http") and "arkhasfeen.com" not in loc:
            return loc
    except Exception:
        pass
    return ""


ARK_SEARCH_PAIRS: List[str] = []
for _noun, _brands in [
    ("tv", ["samsung", "lg", "sony", "tcl", "hisense", "toshiba", "sharp", "haier", "xiaomi", "fresh", "tornado", "jac", "smart tech"]),
    ("refrigerator", ["samsung", "lg", "toshiba", "sharp", "haier", "midea", "tornado", "fresh", "unionaire", "bosch", "zanussi", "kiriazi", "hisense"]),
    ("washing machine", ["samsung", "lg", "toshiba", "sharp", "haier", "midea", "bosch", "zanussi", "unionaire", "fresh", "hisense"]),
    ("air conditioner", ["carrier", "sharp", "midea", "lg", "samsung", "tornado", "fresh", "gree", "haier", "unionaire", "tcl", "hisense", "toshiba"]),
    ("microwave", ["samsung", "lg", "sharp", "toshiba", "fresh", "tornado", "midea", "bosch"]),
    ("water heater", ["ariston", "tornado", "fresh", "toshiba", "sharp", "unionaire", "olympic"]),
    ("air fryer", ["tefal", "philips", "tornado", "black decker", "kenwood", "xiaomi", "ninja", "fresh", "sharp", "moulinex"]),
    ("vacuum cleaner", ["samsung", "lg", "philips", "bosch", "tornado", "dyson", "xiaomi", "toshiba", "black decker"]),
    ("blender", ["moulinex", "tefal", "philips", "kenwood", "braun", "black decker", "tornado", "fresh"]),
    ("laptop", ["hp", "dell", "lenovo", "asus", "acer", "msi", "apple macbook", "huawei", "infinix"]),
    ("smartphone", ["samsung galaxy", "iphone", "xiaomi", "redmi", "oppo", "realme", "honor", "infinix", "tecno", "vivo", "nokia", "huawei", "poco"]),
    ("earbuds", ["oraimo", "anker", "jbl", "samsung", "xiaomi", "huawei", "apple airpods", "sony", "realme"]),
    ("headphones", ["sony", "jbl", "anker", "samsung", "xiaomi", "huawei", "oraimo", "beats", "bose", "apple airpods"]),
    ("smart watch", ["xiaomi", "huawei", "samsung", "apple", "amazfit", "oraimo", "haylou"]),
    ("tablet", ["samsung", "apple ipad", "lenovo", "xiaomi", "huawei"]),
    ("monitor", ["samsung", "lg", "dell", "hp", "asus", "msi", "acer"]),
    ("playstation", ["sony ps5", "ps4", "xbox", "nintendo"]),
    ("printer", ["hp", "canon", "epson", "brother"]),
    ("ssd", ["samsung", "kingston", "western digital", "crucial"]),
    ("fan", ["tornado", "fresh", "toshiba", "kenwood", "midea"]),
    ("heater", ["tornado", "fresh", "kenwood", "sharp", "olympic"]),
    ("coffee machine", ["delonghi", "nespresso", "philips", "tefal", "kenwood"]),
    ("cooker", ["unionaire", "fresh", "tornado", "bosch", "zanussi", "kiriazi", "universal"]),
    ("dishwasher", ["bosch", "samsung", "lg", "siemens", "beko"]),
]:
    for _b in _brands:
        ARK_SEARCH_PAIRS.append(f"{_b} {_noun}")
# V47.0 (طلب المستخدم 1 ديسمبر): مقارنة/اكتشاف أرخص فين للموبيلات فقط — الاستعلامات تقتصر على مجموعة «smartphone»
# V52.26: نطاق البحث بقى الموبايلات + التابلت + السماعات (إيربودز وهيدفون) زي ما طلب المستخدم 11 ديسمبر
ARK_SEARCH_PAIRS = [q for q in ARK_SEARCH_PAIRS if q.endswith((" smartphone", " tablet", " earbuds", " headphones"))]
ARK_SEARCH_PER_SCAN = 34
ARK_SEARCH_SKIP_STORES = ("amazon", "noon", "jumia")
_ARK_AFF_PARAMS = ("tag", "linkcode", "th", "psc", "language", "utm_source", "utm_medium", "utm_campaign", "ref", "src", "aff", "affiliate")


def _clean_store_url(u: str) -> str:
    try:
        sp = urllib.parse.urlsplit(u)
        q = [(k, v) for k, v in urllib.parse.parse_qsl(sp.query, keep_blank_values=True) if k.lower() not in _ARK_AFF_PARAMS]
        return urllib.parse.urlunsplit((sp.scheme, sp.netloc, sp.path, urllib.parse.urlencode(q), ""))
    except Exception:
        return u


def discover_arkhasfeen_search(run_counter: int, known_links: Set[str], custom_blocked: Set[str], max_out: int = 25) -> List[dict]:
    """اكتشاف متنوع: نبحث في «أرخص فين» (55 متجراً) عن مجموعة استعلامات تتبدل كل جولة؛ أي منتج حكمه great/good ومتجره الأرخص
    بفارق >=7% عن أقرب متجر آخر يصبح مرشحاً، ثم يمر بإعادة فحص صفحة المتجر الحية والفحوص الصارمة نفسها قبل أي إرسال."""
    out: List[dict] = []
    if ARK_PAUSE["until"] > time.time():
        ARK_DISC_DIAG["paused_skip"] += 1   # V46.10: لا عدّادات فشل مضلِّلة أثناء الإيقاف
        return out
    n = len(ARK_SEARCH_PAIRS)
    if n == 0:
        return out
    start = (run_counter * ARK_SEARCH_PER_SCAN) % n
    queries = [ARK_SEARCH_PAIRS[(start + i) % n] for i in range(min(ARK_SEARCH_PER_SCAN, n))]
    seen_ref: Set[str] = set()
    for q in queries:
        if len(out) >= max_out:
            break
        res = _ark_get_json("https://arkhasfeen.com/api/search?q=" + urllib.parse.quote_plus(q))
        if res is None:
            ARK_DISC_DIAG["s_search_failed"] += 1
            continue
        ARK_DISC_DIAG["s_queries"] += 1
        for prod in res.get("products") or []:
            ARK_DISC_DIAG["s_products_seen"] += 1
            v = prod.get("verdict") or {}
            if v.get("label") not in ("great", "good") or not v.get("confident"):
                continue
            ref = prod.get("reference_title") or prod.get("name") or ""
            if not ref or ref in seen_ref or safe_int(prod.get("store_count")) < 3:
                continue
            ident = analyze_product_identity(ref)
            if not _is_ark_compare_cat(ident.get("category", ""), ref):   # V52.26: موبايلات + تابلت + سماعات فقط
                ARK_DISC_DIAG["s_not_mob"] += 1
                continue
            if not ident.get("exact_model"):
                ARK_DISC_DIAG["s_not_exact_model"] += 1
                continue
            if any(w in normalize_text(ref) for w in custom_blocked):
                continue
            keys = set(ident.get("lookup_keys", []))
            best_store = str(v.get("best_store") or "")
            best_off, next_p, next_st = None, 0, ""
            for off in prod.get("offers") or []:
                if not off.get("in_stock", True):
                    continue
                op = safe_int(off.get("price"))
                if op < MIN_PRODUCT_PRICE_GLOBAL:
                    continue
                if str(off.get("store_name", "")) == best_store:
                    if best_off is None or op < safe_int(best_off.get("price")):
                        best_off = off
                elif next_p == 0 or op < next_p:
                    next_p, next_st = op, str(off.get("store_name", ""))
            if not best_off or next_p <= 0:
                continue
            price = safe_int(best_off.get("price"))
            typical = safe_int(v.get("typical_price"))
            if price <= 0 or next_p < price * 1.07 or typical < price * 1.08:
                ARK_DISC_DIAG["s_not_cheap_enough"] += 1
                continue
            canon = get_canonical_store_id(best_store)
            if canon in ARK_SEARCH_SKIP_STORES or best_off.get("imported"):
                ARK_DISC_DIAG["s_skipped_store"] += 1
                continue
            # هوية عرض المتجر نفسه يجب أن تطابق المنتج المرجعي (نفس مفاتيح الموديل والمواصفات)
            oid = analyze_product_identity(str(best_off.get("title") or ""))
            if oid.get("category") != ident.get("category") or not (set(oid.get("lookup_keys", [])) & keys) \
                    or not specs_are_compatible(ident.get("specs", {}), oid.get("specs", {}), ident.get("category", "")):
                ARK_DISC_DIAG["s_offer_identity_mismatch"] += 1
                continue
            link = _clean_store_url(str(best_off.get("url") or ""))
            if not link.startswith("http") or link.split("?")[0].rstrip("/").lower() in known_links:
                continue
            seen_ref.add(ref)
            page_sid = canon if canon in ("2b", "raneen", "dream2000") else "general"
            out.append({
                "title": str(best_off.get("title") or ref), "price": price, "old": 0, "link": link, "store": best_store,
                "canonical_seller": canon, "sid": "arkdisc", "page_sid": page_sid, "via_proxy": False,
                "sig": ident["sig"], "lookup_keys": ident["lookup_keys"], "variant_key": ident["variant_key"],
                "search_query": ident["search_query"], "core_tokens": ident["core_tokens"], "specs": ident["specs"],
                "exact_model": True, "brand": ident["brand"], "category": ident["category"],
                "kw": "arkhasfeen_search", "rating": 0, "reviews": 0,
                "ark_disc": {"next": next_p, "next_store": next_st, "typical": typical, "stores": safe_int(prod.get("store_count"))},
            })
            ARK_DISC_DIAG["s_candidates"] += 1
    log(f"🔭 بحث أرخص فين المتنوع: {len(out)} مرشح من {len(queries)} استعلام (بدءاً من #{start})")
    return out


def discover_arkhasfeen_items(custom_blocked: Set[str], custom_bigrams: Set[str]) -> List[dict]:
    """اكتشاف مرشحين من قوائم «أرخص فين» (deals + gaps). هؤلاء مرشحون فقط: لا يُرسل أي شيء قبل
    إعادة فحص صفحة المتجر الحية + تأكيد أرخص سعر مقابل بقية المتاجر لنفس الموديل بنفس المطابقة الصارمة."""
    out: List[dict] = []
    if ARK_PAUSE["until"] > time.time():
        ARK_DISC_DIAG["paused_skip"] += 1   # V46.10
        return out
    data = _ark_get_json("https://arkhasfeen.com/api/deals")
    ARK_DISC_DIAG["deals_fetch_ok" if data else "deals_fetch_failed"] += 1
    if not data:
        log("🔭 اكتشاف أرخص فين: تعذر جلب القائمة (غير معروف، لا يؤثر على التحقق)")
        return out
    entries = []
    for d in data.get("deals") or []:
        if d.get("label") in ("great", "good"):
            entries.append((d.get("name", ""), safe_int(d.get("best_price")), d.get("best_store", ""), d.get("go_url", ""),
                            safe_int(d.get("typical_price")), safe_int(d.get("store_count"))))
    for g in data.get("gaps") or []:
        entries.append((g.get("name", ""), safe_int(g.get("low_price")), g.get("low_store", ""), g.get("low_go_url", ""),
                        safe_int(g.get("typical_price")), safe_int(g.get("store_count"))))
    seen_names: Set[str] = set()
    tried = 0
    for name, price, store, go_url, typical, n_st in entries:
        if len(out) >= ARK_DISC_MAX or tried >= ARK_DISC_MAX * 2:
            break
        if not name or price < MIN_PRODUCT_PRICE_GLOBAL or name in seen_names or n_st < 3:
            continue
        if get_canonical_store_id(store) == "jumia":
            continue
        seen_names.add(name)
        ident = analyze_product_identity(name)
        if not _is_ark_compare_cat(ident.get("category", ""), name):   # V52.26: موبايلات + تابلت + سماعات فقط
            continue
        if not ident.get("exact_model"):
            continue
        norm_t = normalize_text(name)
        if any(w in norm_t for w in custom_blocked):
            continue
        tried += 1
        # أسعار بقية المتاجر لنفس الموديل (مطابقة هوية صارمة)
        res = _ark_get_json("https://arkhasfeen.com/api/search?q=" + urllib.parse.quote_plus(ident["search_query"] or name))
        if res is None:
            ARK_DISC_DIAG["search_failed"] += 1
            continue
        cand_keys = set(ident.get("lookup_keys", []))
        next_p, next_st, mine_p = 0, "", 0
        matched = False
        for prod in res.get("products") or []:
            ref = prod.get("reference_title") or prod.get("name") or ""
            idr = analyze_product_identity(ref)
            if idr.get("category") != ident.get("category") or not (set(idr.get("lookup_keys", [])) & cand_keys):
                continue
            if not specs_are_compatible(ident.get("specs", {}), idr.get("specs", {}), ident.get("category", "")):
                continue
            matched = True
            for off in prod.get("offers") or []:
                if not off.get("in_stock", True):
                    continue
                op = safe_int(off.get("price"))
                if op < MIN_PRODUCT_PRICE_GLOBAL:
                    continue
                if str(off.get("store_name", "")) == store:
                    if mine_p == 0 or op < mine_p:
                        mine_p = op
                elif next_p == 0 or op < next_p:
                    next_p, next_st = op, str(off.get("store_name", ""))
            break
        if not matched:
            _tok = ""
            for _lk in ident.get("lookup_keys", []):
                _pp = _lk.split("|", 2)
                if len(_pp) == 3 and len(_pp[2]) > len(_tok):
                    _tok = _pp[2]
            if len(_tok) >= 5 and _tok not in (ident["search_query"] or ""):
                _res2 = _ark_get_json("https://arkhasfeen.com/api/search?q=" + urllib.parse.quote_plus(_tok))
                if _res2:
                    res = _res2
                    next_p, next_st, mine_p = 0, "", 0
                    for prod in res.get("products") or []:
                        ref = prod.get("reference_title") or prod.get("name") or ""
                        idr = analyze_product_identity(ref)
                        if idr.get("category") != ident.get("category") or not (set(idr.get("lookup_keys", [])) & cand_keys):
                            continue
                        if not specs_are_compatible(ident.get("specs", {}), idr.get("specs", {}), ident.get("category", "")):
                            continue
                        matched = True
                        for off in prod.get("offers") or []:
                            if not off.get("in_stock", True):
                                continue
                            op = safe_int(off.get("price"))
                            if op < MIN_PRODUCT_PRICE_GLOBAL:
                                continue
                            if str(off.get("store_name", "")) == store:
                                if mine_p == 0 or op < mine_p:
                                    mine_p = op
                            elif next_p == 0 or op < next_p:
                                next_p, next_st = op, str(off.get("store_name", ""))
                        break
        if not matched:
            ARK_DISC_DIAG["d_no_identity_match"] += 1
            continue
        if mine_p <= 0:
            # عرض المتجر غير ظاهر في نتيجة البحث: نعتمد سعر القائمة نفسها، وصفحة المتجر الحية هي الحكم النهائي لاحقاً
            ARK_DISC_DIAG["d_store_offer_from_feed"] += 1
            mine_p = price
        if next_p <= 0:
            ARK_DISC_DIAG["d_no_other_offer"] += 1
            continue
        if abs(mine_p - price) > price * 0.03:
            ARK_DISC_DIAG["d_price_mismatch"] += 1
            continue
        link = _ark_store_page_url(go_url)
        if not link:
            ARK_DISC_DIAG["no_store_link"] += 1
            continue
        canon = get_canonical_store_id(store)
        page_sid = canon if canon in ("amazon", "noon", "2b", "raneen", "dream2000") else "general"
        out.append({
            "title": name, "price": mine_p, "old": 0, "link": link, "store": store,
            "canonical_seller": canon, "sid": "arkdisc", "page_sid": page_sid, "via_proxy": False,
            "sig": ident["sig"], "lookup_keys": ident["lookup_keys"], "variant_key": ident["variant_key"],
            "search_query": ident["search_query"], "core_tokens": ident["core_tokens"], "specs": ident["specs"],
            "exact_model": True, "brand": ident["brand"], "category": ident["category"],
            "kw": "arkhasfeen_discovery", "rating": 0, "reviews": 0,
            "ark_disc": {"next": next_p, "next_store": next_st, "typical": typical, "stores": n_st},
        })
    log(f"🔭 اكتشاف أرخص فين: {len(out)} مرشح بعد مطابقة الهوية من أصل {tried} فُحص")
    return out


def _google_lowest_price_egp(query: str, cur_price: int) -> int:
    """فحص سريع لأسعار المنتج في جوجل (EGP) لاكتشاف وجود سعر أقل في متاجر أخرى."""
    key = query.lower().strip()
    if len(key) < 4:
        return 0
    with _LIVE_CACHE_LOCK:
        if key in _GOOGLE_PRICE_CACHE:
            return _GOOGLE_PRICE_CACHE[key]

    q_egp = urllib.parse.quote_plus(f"{query} جنيه مصر")
    url = f"https://html.duckduckgo.com/html/?q={q_egp}"
    found_prices: List[int] = []
    try:
        h = {"User-Agent": random.choice(UA_LIST), "Accept-Language": AR_LANG}
        r = cffi_requests.get(url, headers=h, impersonate="chrome120", timeout=10) if HAS_CFFI else requests.get(url, headers=h, timeout=10)
        if r.status_code == 200 and r.text:
            txt = r.text.translate(_TRANS)
            for m in _CUR_PRICE_RE.finditer(txt):
                raw = (m.group(1) or m.group(2) or "").replace(",", "")
                p = safe_int(raw)
                if cur_price * 0.45 <= p <= cur_price * 1.30:
                    found_prices.append(p)
    except Exception:
        pass

    lowest_g = min(found_prices) if found_prices else 0
    with _LIVE_CACHE_LOCK:
        _GOOGLE_PRICE_CACHE[key] = lowest_g
    return lowest_g


def _jsonld_prices(html_text: str) -> List[int]:
    """استخراج أسعار عروض JSON-LD (schema.org) من صفحة منتج."""
    soup = BeautifulSoup(html_text, "html.parser")
    found: List[int] = []
    for s in soup.find_all("script", attrs={"type": re.compile(r"ld\+json", re.I)}):
        try:
            data = json.loads(s.string or s.get_text() or "")
        except Exception:
            continue
        stack = [data]
        while stack:
            node = stack.pop()
            if isinstance(node, dict):
                offers = node.get("offers")
                if isinstance(offers, dict):
                    offers = [offers]
                if isinstance(offers, list):
                    for off in offers:
                        if not isinstance(off, dict):
                            continue
                        curr = str(off.get("priceCurrency") or "").upper()
                        if curr and curr != "EGP":
                            continue
                        pv = safe_float(off.get("price"))
                        if MIN_PRODUCT_PRICE_GLOBAL <= pv <= 500000:
                            found.append(int(round(pv)))
                for v in node.values():
                    if isinstance(v, (dict, list)):
                        stack.append(v)
            elif isinstance(node, list):
                stack.extend(x for x in node if isinstance(x, (dict, list)))
    return found


def extract_price_from_product_page(html_text: str, store_id: str) -> int:
    """السعر الحالي من صفحة المنتج نفسها: JSON-LD أولاً ثم محددات خاصة بالمتجر."""
    if not html_text:
        return 0
    prices = _jsonld_prices(html_text)
    if prices:
        return min(prices)
    if store_id == "amazon":
        soup = BeautifulSoup(html_text, "html.parser")
        el = soup.select_one(
            "#corePriceDisplay_desktop_feature_div span.a-offscreen, "
            "#corePrice_feature_div span.a-offscreen, "
            "span.apexPriceToPay span.a-offscreen, "
            "#priceblock_dealprice, #priceblock_ourprice, "
            "#buyNewSection span.a-offscreen"
        )
        if el is not None:
            return parse_price(el.get_text(" ", strip=True), set(), explicit_egp=True)
    if store_id == "noon":
        m = re.search(r'"sale_price"\s*:\s*"?(\d{2,6})"?', html_text)
        if m:
            return safe_int(m.group(1))
    # محددات عامة لصفحات المنتج (PrestaShop/Magento وغيرها)
    soup_g = BeautifulSoup(html_text, "html.parser")
    for sel in ("#our_price_display", "#buy-price", ".current-price", ".product-price",
                ".special-price", "[data-price-type='finalPrice']", ".final-price .price",
                ".product-info-price .price"):
        el = soup_g.select_one(sel)
        if el is not None:
            v = parse_price(el.get_text(" ", strip=True), set(), explicit_egp=_element_has_egp(el))
            if v:
                return v
    return 0


def extract_old_price_from_product_page(html_text: str, store_id: str) -> int:
    """السعر المشطوب من صفحة المنتج الحية — دليل وجود خصم حقيقي معلن من المتجر نفسه."""
    if not html_text:
        return 0
    soup = BeautifulSoup(html_text, "html.parser")
    if store_id == "amazon":
        el = soup.select_one(
            "#priceblock_listprice, .priceBlockStrikePriceString, "
            "span.a-text-price span.a-offscreen, .basisPrice span.a-offscreen"
        )
        if el is not None:
            return parse_price(el.get_text(" ", strip=True), set(), explicit_egp=True)
        return 0
    if store_id == "noon":
        m = re.search(r'"price"\s*:\s*"?(\d{2,6})"?', html_text)
        if m:
            return safe_int(m.group(1))
        return 0
    for sel in ("#old_price_display", ".old-price .price", ".old-price",
                ".regular-price", "del .price", "del", ".price-discount",
                "[data-price-type='oldPrice'] .price", "[data-price-type='oldPrice']"):
        el = soup.select_one(sel)
        if el is not None:
            v = parse_price(el.get_text(" ", strip=True), set(), explicit_egp=True)
            if v:
                return v
    return 0


# ================= Amazon Associates / Creators API (معطّل افتراضياً حتى توفر بيانات الاعتماد) =================
AMAZON_PARTNER_TAG = os.environ.get("AMAZON_PARTNER_TAG", "").strip()
CREATORS_CLIENT_ID = os.environ.get("CREATORS_API_CLIENT_ID", "").strip()
CREATORS_CLIENT_SECRET = os.environ.get("CREATORS_API_CLIENT_SECRET", "").strip()
CREATORS_ENABLED = bool(CREATORS_CLIENT_ID and CREATORS_CLIENT_SECRET and AMAZON_PARTNER_TAG)
_CREATORS_TOKEN = {"tok": "", "exp": 0.0}
CREATORS_STATE = {"calls": 0, "ok": 0, "fail": 0}


def add_partner_tag(link: str, sid: str = "") -> str:
    """يضيف وسم الشريك إلى روابط أمازون مصر فقط، وفقط إذا ضبط المستخدم AMAZON_PARTNER_TAG."""
    if not AMAZON_PARTNER_TAG or "amazon.eg" not in link:
        return link
    base = link.split("#")[0]
    if re.search(r"[?&]tag=", base):
        return base
    return base + ("&" if "?" in base else "?") + "tag=" + urllib.parse.quote(AMAZON_PARTNER_TAG, safe="")


def _creators_token() -> str:
    if _CREATORS_TOKEN["tok"] and time.time() < _CREATORS_TOKEN["exp"] - 60:
        return _CREATORS_TOKEN["tok"]
    r = requests.post("https://api.amazon.co.uk/auth/o2/token", json={
        "grant_type": "client_credentials", "client_id": CREATORS_CLIENT_ID,
        "client_secret": CREATORS_CLIENT_SECRET, "scope": "creatorsapi::default"}, timeout=15)
    d = r.json()
    _CREATORS_TOKEN["tok"] = d.get("access_token", "")
    _CREATORS_TOKEN["exp"] = time.time() + float(d.get("expires_in", 3000))
    return _CREATORS_TOKEN["tok"]


def creators_get_price(asin: str) -> Tuple[int, int]:
    """السعر الرسمي (الحالي، السعر المرجعي المشطوب) لمنتج أمازون مصر عبر Creators API. (0,0) إن تعذر."""
    if not CREATORS_ENABLED or not asin:
        return (0, 0)
    try:
        CREATORS_STATE["calls"] += 1
        tok = _creators_token()
        if not tok:
            CREATORS_STATE["fail"] += 1
            return (0, 0)
        r = requests.post("https://creatorsapi.amazon/catalog/v1/getItems", json={
            "itemIds": [asin], "itemIdType": "ASIN", "marketplace": "www.amazon.eg",
            "partnerTag": AMAZON_PARTNER_TAG,
            "resources": ["itemInfo.title", "offersV2.listings.price", "offersV2.listings.isBuyBoxWinner",
                          "offersV2.listings.availability"]},
            headers={"Authorization": f"Bearer {tok}", "x-marketplace": "www.amazon.eg"}, timeout=15)
        items = (r.json().get("itemsResult") or {}).get("items") or []
        if not items:
            CREATORS_STATE["fail"] += 1
            return (0, 0)
        lst = (items[0].get("offersV2") or {}).get("listings") or []
        lst = sorted(lst, key=lambda x: 0 if x.get("isBuyBoxWinner") else 1)
        if not lst:
            CREATORS_STATE["fail"] += 1
            return (0, 0)
        pr = lst[0].get("price") or {}
        cur = safe_int(round(safe_float((pr.get("money") or {}).get("amount"))))
        old = safe_int(round(safe_float(((pr.get("savingBasis") or {}).get("money") or {}).get("amount"))))
        if cur > 0:
            CREATORS_STATE["ok"] += 1
        else:
            CREATORS_STATE["fail"] += 1
        return (cur, old)
    except Exception:
        CREATORS_STATE["fail"] += 1
        return (0, 0)


# V52.75: سبب إن عرض متجرنا مش موجود في «أرخص فين» — قياس فقط، مفيش تغيير في أي قرار.
ARK_OWN_WHY = {"r": ""}


def _ark_own_offer_price(it: dict) -> int:
    """سعر عرض المتجر نفسه (متوفر) في «أرخص فين» لنفس الموديل بمطابقة هوية صارمة. 0 إن لم يوجد/فشل. للموبيلات فقط (V47.0)."""
    if not it.get("exact_model"):
        ARK_OWN_WHY["r"] = "not_exact_model"
        return 0
    if not _is_ark_compare_cat(it.get("category", ""), it.get("title", "")):
        ARK_OWN_WHY["r"] = "not_compare_cat"
        return 0
    q = (it.get("search_query") or "").strip()
    if len(q) < 5:
        ARK_OWN_WHY["r"] = "query_short"
        return 0
    ckey = it.get("variant_key", q)
    res = _ARK_MKT_CACHE.get(ckey)
    _cached = res is not None
    if res is None:
        res = _ark_get_json("https://arkhasfeen.com/api/search?q=" + urllib.parse.quote_plus(q))
        if res is None:
            ARK_OWN_WHY["r"] = "request_failed"
            return 0
        _ARK_MKT_CACHE[ckey] = res
    cand_keys = set(it.get("lookup_keys", []))
    me = it.get("canonical_seller", "")
    for prod in res.get("products") or []:
        idr = analyze_product_identity(prod.get("reference_title") or prod.get("name") or "")
        if idr.get("category") != it.get("category") or not (set(idr.get("lookup_keys", [])) & cand_keys):
            continue
        if not specs_are_compatible(it.get("specs", {}), idr.get("specs", {}), it.get("category", "")):
            continue
        best = 0
        for off in prod.get("offers") or []:
            if not off.get("in_stock", True):
                continue
            if get_canonical_store_id(str(off.get("store_name", ""))) == me:
                op = safe_int(off.get("price"))
                if op >= MIN_PRODUCT_PRICE_GLOBAL and (best == 0 or op < best):
                    best = op
        if best:
            return best
    ARK_OWN_WHY["r"] = "cached_no_offer" if _cached else "looked_no_offer"
    return 0


# ================= «لقطة» (lowqta) — متتبع أسعار مصري مستقل (V49.0) =================
# يُقرأ قراءة عادية (200 وملف robots.txt يسمح بكل ما نستخدمه). بديل إثبات سعر المتجر نفسه لأمازون/نون
# عندما تُحجب صفحة المنتج — نفس نمط موافقة المستخدم (27/28 نوفمبر) ونفس شرط الـ2%، عبر موقع يفتح بشكل طبيعي.
LQ_MIN_GAP = 3.0
LQ_MAX_FRESH_H = 47.0   # اختيار المستخدم (2 ديسمبر 7:36ص): حد حداثة مراجعة «لقطة» 47 ساعة
_LQ_LAST = [0.0]
_LQ_CACHE: Dict[str, Optional[dict]] = {}
LQ_DIAG: Counter = Counter()
LQ_PAUSE = {"until": 0.0}
LQ_PAUSE_HOURS = 4
_LQ_PREFIX = {"amazon": "amz", "noon": "noon"}


def _store_product_id(cand: dict) -> Tuple[str, str]:
    """(المتجر، معرّف المنتج) من رابط المرشح: ASIN لأمازون، SKU لنون."""
    link = str(cand.get("link") or cand.get("clean_link") or "")
    st = cand.get("canonical_seller", "")
    if st == "amazon":
        m = re.search(r"/(?:dp|gp/product)/([A-Z0-9]{10})", link)
        return (("amazon", m.group(1)) if m else ("", ""))
    if st == "noon":
        m = re.search(r"noon\.com/[^/]+/[^/]+/([A-Za-z0-9]+)/p", link)
        return (("noon", m.group(1)) if m else ("", ""))
    return ("", "")


def _lq_parse(html_t: str, store: str, pid: str) -> Optional[dict]:
    """يفك صفحة «لقطة» ويقبل السعر فقط بعد تأكيد أن الصفحة لنفس المتجر ونفس معرّف المنتج (V48.2).
    الهوية من JSON-LD: sku يساوي store:pid ورابط العرض يشير لنطاق المتجر ويحوي نفس المعرّف. بغير ذلك = لا إثبات."""
    pref = _LQ_PREFIX.get(store, "")
    want_sku = f"{pref}:{pid}".lower()
    price = 0
    avail = True
    ident_ok = False
    for _m in re.finditer(r'<script type="application/ld\+json">(.*?)</script>', html_t, re.S):
        try:
            _d = json.loads(_m.group(1))
        except Exception:
            continue
        for _it in (_d if isinstance(_d, list) else [_d]):
            if not isinstance(_it, dict):
                continue
            _me = _it.get("mainEntity")
            _prod = _it if _it.get("@type") == "Product" else (_me if isinstance(_me, dict) and _me.get("@type") == "Product" else None)
            if not _prod:
                continue
            _sku = str(_prod.get("sku") or _prod.get("productID") or "").lower()
            _off = _prod.get("offers")
            if isinstance(_off, list):
                _off = _off[0] if _off else None
            if not isinstance(_off, dict):
                continue
            _ourl = str(_off.get("url") or "").lower()
            _dom_ok = ("amazon." in _ourl) if store == "amazon" else ("noon.com" in _ourl)
            if _sku == want_sku and _dom_ok and pid.lower() in _ourl:
                ident_ok = True
                if safe_int(_off.get("price")) > 0:
                    price = safe_int(_off.get("price"))
                    avail = "InStock" in str(_off.get("availability", ""))
                break
        if ident_ok:
            break
    fresh_h = -1.0
    tracked_d = 0
    _now_utc = time.time()
    for _tm in re.finditer(r'<time([^>]*)>(.*?)</time>', html_t, re.S):
        _attrs, _inner = _tm.group(1), _tm.group(2)
        _dm = re.search(r'dateTime="([^"]+)"', _attrs)
        if not _dm:
            continue
        _ttm = re.search(r'title="([^"]*)"', _attrs)
        _ttl = _ttm.group(1) if _ttm else ""
        try:
            _ts = datetime.fromisoformat(_dm.group(1).replace("Z", "+00:00").replace(" ", "T", 1)).timestamp()
        except Exception:
            continue
        _age_h = (_now_utc - _ts) / 3600.0
        if "آخر مراجعة" in _inner:
            fresh_h = _age_h
        elif "بدأنا نتابعه" in _ttl and tracked_d == 0:
            tracked_d = int(_age_h // 24)
    if fresh_h < 0:
        _plain = re.sub(r"<!-- -->", "", html_t)
        _fm = re.search(r"آخر مراجعة\s*قبل (\d+)\s*(دقيقة|دقائق|ساعة|ساعات|يوم|أيام|ايام|يومًا|يوماً)", _plain)
        if _fm:
            _n = safe_int(_fm.group(1))
            _u = _fm.group(2)
            fresh_h = _n / 60.0 if "دق" in _u else (_n if "ساع" in _u else _n * 24.0)
    if not ident_ok:
        # V48.6: الصفحات القديمة لا تحمل JSON-LD للمنتج أصلًا — تُحسب «قديمة» لا «فشل هوية»
        if fresh_h > LQ_MAX_FRESH_H:
            LQ_DIAG["stale"] += 1
        else:
            LQ_DIAG["ident_fail"] += 1
        return None
    if price <= 0:
        LQ_DIAG["no_price"] += 1
        return None
    if price >= MIN_PRODUCT_PRICE_GLOBAL:
        return {"price": price, "in_stock": avail, "fresh_h": fresh_h, "tracked_d": tracked_d}
    return None


def _lowqta_fetch(store: str, pid: str) -> Optional[dict]:
    """صفحة منتج «لقطة» لنفس معرّف المتجر: السعر الحالي + حداثة المراجعة (ساعات) + مدة التتبع.
    None = غير متتبع أو فشل الجلب (= غير معروف، لا يُعامل كسلب)."""
    pref = _LQ_PREFIX.get(store)
    if not pref or not pid:
        return None
    ckey = f"{pref}:{pid}"
    if ckey in _LQ_CACHE:
        return _LQ_CACHE[ckey]
    out = None
    with _ARK_NET_LOCK:
        if LQ_PAUSE["until"] > time.time():
            LQ_DIAG["paused_skip"] += 1
            _LQ_CACHE[ckey] = None
            return None
        gap = LQ_MIN_GAP - (time.time() - _LQ_LAST[0])
        if gap > 0:
            time.sleep(gap)
        _LQ_LAST[0] = time.time()
        try:
            resp = requests.get(f"https://www.lowqta.com/ar/deal/{pref}-{pid}/x", headers=ARK_HDR, timeout=12)
        except Exception as _le:
            LQ_DIAG["net_exc_" + type(_le).__name__] += 1
            _LQ_CACHE[ckey] = None
            return None
        LQ_DIAG[f"http_{resp.status_code}"] += 1
        if resp.status_code == 200 and f"/deal/{pref}-{pid.lower()}/" not in str(resp.url).lower():
            # تحويل لصفحة أخرى (غالبًا الرئيسية) = المنتج غير متتبع — لا يُفك ولا يُحسب نجاحًا (V48.3)
            LQ_DIAG["redir_not_deal"] += 1
            _LQ_CACHE[ckey] = None
            return None
        if resp.status_code == 403:
            LQ_PAUSE["until"] = time.time() + LQ_PAUSE_HOURS * 3600
            LQ_DIAG["paused_after_403"] += 1
        elif resp.status_code == 404:
            LQ_DIAG["untracked"] += 1
        elif resp.status_code == 200:
            try:
                out = _lq_parse(resp.text, store, pid)
            except Exception:
                out = None
    _LQ_CACHE[ckey] = out
    return out


def _lowqta_own_price(cand: dict) -> int:
    """سعر المتجر نفسه من «لقطة» لنفس المنتج (بمعرّفه الدقيق)، بمراجعة حديثة (≤47 ساعة — اختيار المستخدم) ومتوفر. 0 إن لم يوجد/قديم/فشل."""
    store, pid = _store_product_id(cand)
    if not pid:
        return 0
    if store == "noon" and pid.lower().startswith("z"):
        # V48.7: «لقطة» يتابع نون بأرقام N فقط؛ معرّفات z الجديدة تُرجع 404 دائمًا (تحقق 2 ديسمبر) — لا طلب بلا فائدة
        LQ_DIAG["noon_zid_skip"] += 1
        return 0
    d = _lowqta_fetch(store, pid)
    if not d:
        return 0
    if d["fresh_h"] < 0 or d["fresh_h"] > LQ_MAX_FRESH_H:
        LQ_DIAG["stale"] += 1
        return 0
    if not d["in_stock"]:
        LQ_DIAG["out_of_stock"] += 1
        return 0
    LQ_DIAG["used"] += 1
    _fh = float(d["fresh_h"])
    cand["lq_fresh_h"] = round(_fh, 1)   # V48.2: عمر المراجعة يظهر في التنبيه
    LQ_DIAG["age_lt6h" if _fh < 6 else ("age_6_24h" if _fh < 24 else "age_24_48h")] += 1   # V48.2: توزيع أعمار المراجعات في الإحصائيات
    return int(d["price"])


def sid_is_walled_fallback(cand: dict) -> bool:
    """موافقة المستخدم (27 نوفمبر): لأمازون/نون فقط، سعر «أرخص فين» للمتجر نفسه (<=2% من السعر المعروض، متوفر، موديل دقيق) كفحص أخير حين تُحجب صفحة المنتج."""
    return (cand.get("canonical_seller") in ("amazon", "noon") or cand.get("page_sid") in ("amazon", "noon")) \
        and bool(cand.get("exact_model")) and bool(cand.get("ark_disc"))


# ================= كارفور مصر: مرجع أسعار السوبرماركت (بحث عادي، بدون أي التفاف) =================
CARREFOUR_BUDGET_PER_SCAN = 60
_CARREFOUR_CACHE: Dict[str, List[Tuple[str, int]]] = {}
_CARREFOUR_STATE = {"used": 0}
_CARREFOUR_LOCK = threading.Lock()
_CARREFOUR_LAST = [0.0]
_UNIT_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(كجم|كيلو|كغ|kg|جم|جرام|غرام|gm|g|مل|ml|لتر|ltr|l)(?![a-z])", re.I)
_CARR_ITEM_RE = re.compile(r'href="(/mafegy/ar/[^"]+/p/\d+)[^"]*"><span[^>]*>([^<]{3,200})</span></a>(.{0,900}?)EGP</span><span[^>]*>([\d,\.]+)</span>', re.S)


def _grocery_size_sig(text: str) -> Tuple[float, int]:
    """(الحجم بالجرام/مل، عدد العبوات) من عنوان. (0,1) إن لم يوجد حجم."""
    t = normalize_text(text.translate(_TRANS)) if text else ""
    t = text.translate(_TRANS).lower() if text else ""
    size = 0.0
    for m in _UNIT_RE.finditer(t):
        v = float(m.group(1))
        u = m.group(2).lower()
        if u in ("كجم", "كيلو", "كغ", "kg", "لتر", "ltr", "l"):
            v *= 1000
        if v > 0:
            size = v
            break
    cnt = 1
    mc = re.search(r"(?:[x×*]\s*(\d{1,2})\b)|(?:\b(\d{1,2})\s*[x×*])|(?:(\d{1,2})\s*(?:قطع|قطعه|قطعة|علب|عبوات|عبوة|pcs|pack))", t)
    if mc:
        cnt = safe_int(next(g for g in mc.groups() if g), default=1) or 1
    return size, cnt


def _grocery_tokens(text: str) -> Set[str]:
    t = normalize_text(text.translate(_TRANS)) if text else ""
    return {w for w in re.findall(r"[a-z\u0600-\u06ff]{2,}", t) if w not in ("من", "في", "مع", "جم", "كجم", "مل", "لتر", "ml", "gm", "kg", "pack", "جرام")}


_G_VARIANT_WORDS = {
    "اتوماتيك", "اوتوماتيك", "أوتوماتيك", "automatic", "يدوي", "يدوى", "سائل", "liquid", "مسحوق", "بودره", "بودرة", "powder", "جل", "gel",
    "كبسولات", "capsules", "اقراص", "أقراص", "tablets", "لافندر", "lavender", "ليمون", "lemon", "ورد", "rose", "فانيليا", "vanilla",
    "شوكولاتة", "شوكولاته", "chocolate", "فراولة", "فراوله", "strawberry", "موز", "banana", "بدون", "خالي", "light", "لايت", "diet", "زيرو", "zero",
    "اصلي", "original", "كلاسيك", "classic", "ذهبي", "gold", "سادة", "مملح", "salted", "حار", "hot", "مدخن", "تونة", "دجاج", "لحم", "جبنة",
    "اوسيان", "ocean", "فلاور", "flower", "مسك", "musk", "عطري", "منعم", "softener", "مركز", "concentrated", "للملابس", "للصحون", "صحون",
    "اطفال", "أطفال", "baby", "نسائي", "رجالي", "حساسة", "sensitive", "ازرق", "أزرق", "اخضر", "أخضر", "احمر", "أحمر", "اصفر", "أصفر",
    "كريمي", "ناعم", "خشن", "كامل", "منزوع", "قليل", "كبير", "صغير", "ميني", "mini", "maxi", "ماكسي", "جامبو", "jumbo",
}


def _grocery_ident(text: str) -> Tuple[str, float, int, bool]:
    """(البعد: m وزن / v حجم / '' غير معروف، الحجم، عدد العبوات، هل العدد مذكور صراحة)."""
    t = text.translate(_TRANS).lower() if text else ""
    dim, size = "", 0.0
    for m in _UNIT_RE.finditer(t):
        v = float(m.group(1))
        u = m.group(2).lower()
        d = "v" if u in ("مل", "ml", "لتر", "ltr", "l") else "m"
        if u in ("كجم", "كيلو", "كغ", "kg", "لتر", "ltr", "l"):
            v *= 1000
        if v > 0:
            dim, size = d, v
            break
    cnt, explicit = 1, False
    mc = re.search(r"(?:[x×*]\s*(\d{1,2})\b)|(?:\b(\d{1,2})\s*[x×*])|(?:(\d{1,2})\s*(?:قطع|قطعه|قطعة|علب|عبوات|عبوة|pcs|pack))", t)
    if mc:
        c = safe_int(next(g for g in mc.groups() if g), default=1) or 1
        cnt, explicit = c, True
    return dim, size, cnt, explicit


def _grocery_same_product(t1: str, t2: str) -> bool:
    """مطابقة صارمة: نفس بعد الوحدة والحجم والعدد، ولا اختلاف في كلمات النوع/الرائحة، وتشابه أسماء عالٍ. أي شك = لا."""
    d1, s1, c1, e1 = _grocery_ident(t1)
    d2, s2, c2, e2 = _grocery_ident(t2)
    if not d1 or d1 != d2 or s1 <= 0 or s1 != s2 or c1 != c2:
        return False
    if e1 != e2 and c1 > 1:
        return False
    k1, k2 = _grocery_tokens(t1), _grocery_tokens(t2)
    if len(k1) < 2 or len(k2) < 2:
        return False
    if (k1 & _G_VARIANT_WORDS) != (k2 & _G_VARIANT_WORDS):
        return False
    inter = len(k1 & k2)
    if inter < 2 or inter / len(k1 | k2) < 0.6:
        return False
    return True


# V52.41 (طلب main 17 ديسمبر): إثبات منافس مستهدف — بدل ما نستنى نفس الموديل يظهر عندنا في متجرين،
# بنسأل كارفور عن الموديل نفسه لسلعة عندنا. القبول بمطابقة هوية صارمة (نفس الفئة + نفس مفاتيح الموديل
# + توافق المواصفات)، والسعر اللي بيرجع يدخل نفس قاعدة الـ7% زي أي دليل منافس. أي شك = مفيش إثبات.
# V52.52 (قرار main 17 ديسمبر): robots بتاع كارفور بيمنع /*keyword=* و/*search=* — يعني البحث عندهم
# ممنوع علينا. أوقفنا مسار البحث بالكامل (المسح + استعلام المنافس + مرجع البقالة) ونقلنا المسح
# لصفحات الأقسام المسموحة من plp_ar.xml. لو مطلعش منها حاجة مفيدة، كارفور يتوقف خالص.
CARR_SEARCH_ALLOWED = False
CARR_PLP_CATS = ["FEGY1000000", "FEGY1020000", "FEGY1020100", "FEGY1020200", "FEGY1020300",
                 "FEGY1020400", "FEGY1020500", "FEGY1020600", "FEGY1020700", "FEGY1020900",
                 "NFEGY3040302", "NFEGY3040301"]
CARR_PLP_PER_SCAN = 5
COMP_LOOKUP_PER_SCAN = 5   # V52.46: نص الميزانية — 130 استعلام طلّع تنبيه واحد النهاردة، والباقي يفضل للجروسري
COMP_LOOKUP_DIAG: Counter = Counter()
_COMP_LOOKUP_CACHE: Dict[str, int] = {}


# V52.47 (طلب main 17 ديسمبر، وصاحب الموقع بيقول إن عنده إذن): متتبع صديق كمصدر اكتشاف.
# robots.txt بتاع m-alaa.co بيسمح بصفحات الزائر (/amazontrack/c/<قسم> و /amazontrack/p/<asin>)،
# والممنوع بس /amazontrack/go/ و data.php و p.php. الصفحة بترد على طلب عادي بدون تمثيل متصفح
# (200، والعروض نفسها جوه الـHTML). الدور هنا **اكتشاف فقط**: بناخد كود أمازون (ASIN) وحكمهم،
# وبعدين بنجيب السعر بأنفسنا من صفحة أمازون ونحسب وسيطنا إحنا. مفيش رقم منهم بيدخل تيليجرام.
FRIENDSITE_ENABLED = True
FRIENDSITE_URL = "https://m-alaa.co/amazontrack/c/"
FRIENDSITE_CATS = ["beauty", "car", "creator_gear", "gaming", "headphones", "health_care", "home_kitchen",
                   "islamic_gadgets", "laptops", "large_appliances", "mobiles", "networking", "office",
                   "pc_accessories", "perfumes", "power", "smart_home", "speakers", "storage", "tablets",
                   "tools", "tv", "wearables"]
FRIENDSITE_MAX_ITEMS = 4        # كام منتج نجيب سعره بأنفسنا في المسحة
FRIENDSITE_BUDGET_S = 45.0      # سقف وقت المصدر في المسحة
FRIENDSITE_UA = "MozillaFreeDealsBot/1.0 (+price tracker; plain request, no impersonation)"
FRIENDSITE_DIAG: Counter = Counter()
FRIENDSITE_OK = [False]   # V52.62: هل المصدر رد في المسحة دي (مستقل عن عدد المرشحين)
FRIENDSITE_ATTEMPT = [False]   # V52.62: هل حاولنا طلب فعلًا في المسحة دي (إيقاف/ميزانية = مش فشل)

_FS_CARD = re.compile(r'<a class="pc" href="(/amazontrack/p/([A-Z0-9]{10})/[^"]*)">(.*?)</a>', re.S)
_FS_T = re.compile(r'<div class="t"[^>]*>(.*?)</div>', re.S)
_FS_L = re.compile(r'<span class="v[^"]*">(.*?)</span>', re.S)
_FS_P = re.compile(r'<bdi>([^<]*)</bdi>', re.S)
_FS_I = re.compile(r'<img src="([^"]+)"')


def _fs_num(t: str) -> int:
    try:
        m = re.search(r'([\d,]+)', htmllib.unescape(str(t or "")))
        return int(re.sub(r'[^\d]', '', m.group(1))) if m else 0
    except Exception:
        return 0


def _fs_parse(page: str) -> List[dict]:
    """كل كارت في صفحة القسم: ASIN + عنوان + سعرهم + حكمهم. تحليل نصوص فقط، مفيش تشغيل جافاسكريبت."""
    out: List[dict] = []
    try:
        for href, asin, body in _FS_CARD.findall(page or ""):
            _t, _l, _p, _i = _FS_T.search(body), _FS_L.search(body), _FS_P.search(body), _FS_I.search(body)
            if not (_t and _p):
                continue
            label = htmllib.unescape(_l.group(1)).strip() if _l else ""
            price = _fs_num(_p.group(1))
            title = re.sub(r'\s+', ' ', htmllib.unescape(_t.group(1))).strip()
            if not title or price <= 0:
                continue
            drop = 0
            _dm = re.search(r'(\d{1,2})\s*%', label)
            if _dm:
                drop = safe_int(_dm.group(1))
            out.append({"asin": asin, "title": title, "their_price": price, "label": label,
                        "real_drop": label.startswith("نزول فعلي"), "claimed_drop": label.startswith("أمازون كاتبة خصم"),
                        "drop_pct": drop, "img": (_i.group(1) if _i else "")})
    except Exception as e:
        FRIENDSITE_DIAG["parse_err"] += 1
        log(f"⚠ تحليل صفحة المتتبع الخارجي: {type(e).__name__}")
    return out


def discover_friendsite(rules: dict, now: int) -> List[dict]:
    """مرشحون من متتبع صديق (اكتشاف فقط). كل عنصر لازم يعدي تحققنا إحنا: بنجيب السعر من صفحة أمازون
    بنفسنا، وتاريخنا إحنا هو المرجع، ومفيش إرسال قبل نفس الفحوص الصارمة."""
    out: List[dict] = []
    if not FRIENDSITE_ENABLED:
        FRIENDSITE_DIAG["disabled"] += 1
        return out
    t_start = time.time()
    try:
        idx = safe_int(rules.get("fs_cat_idx")) % max(1, len(FRIENDSITE_CATS))
        cat = FRIENDSITE_CATS[idx]
        rules["fs_cat_idx"] = (idx + 1) % max(1, len(FRIENDSITE_CATS))
        FRIENDSITE_DIAG["cat_" + cat] += 1
        FRIENDSITE_DIAG["scans"] += 1
        page = ""
        try:
            FRIENDSITE_ATTEMPT[0] = True   # V52.62: من هنا بقى فيه محاولة حقيقية
            _r = requests.get(FRIENDSITE_URL + cat, headers={"User-Agent": FRIENDSITE_UA}, timeout=20)
            FRIENDSITE_DIAG["req_ok" if _r.status_code == 200 else f"req_http_{_r.status_code}"] += 1
            if _r.status_code == 200:
                page = _r.text or ""
                FRIENDSITE_OK[0] = True   # V52.62: المصدر رد فعلًا — ده نجاح حتى لو مالقاش مرشحين
        except Exception as e:
            FRIENDSITE_DIAG["req_err"] += 1
            log(f"⚠ المتتبع الخارجي: فشل الطلب ({type(e).__name__})")
        if not page:
            return out
        cards = _fs_parse(page)
        FRIENDSITE_DIAG["items_parsed"] += len(cards)
        if not cards:
            # V52.65: تشخيص الصفحة الفاضية — طولها وعدد روابط المنتجات وعلامات الكارت، بدل تخمين
            FRIENDSITE_DIAG["empty_page"] += 1
            try:
                _cls_t = 'class="t"'
                log(f"⚠ المتتبع الخارجي: صفحة {cat} بلا كروت — طول {len(page)} | روابط أمازون {page.count('amazon.eg/dp/')} "
                    f"| كروت {page.count(_cls_t)} | حالة {FRIENDSITE_DIAG.get('req_ok', 0)}")
            except Exception:
                pass
            return out
        # أولوية: «نزول فعلي» عندهم، وبعدها اللي أمازون كاتبة عليه خصم (لسه مش متأكدين منه)
        real = sorted([c for c in cards if c["real_drop"]], key=lambda c: -c["drop_pct"])
        claimed = sorted([c for c in cards if c["claimed_drop"]], key=lambda c: -c["drop_pct"])
        FRIENDSITE_DIAG["real_drop_seen"] += len(real)
        FRIENDSITE_DIAG["real|" + cat] += len(real)   # V52.59: كم «نزول فعلي» في كل قسم — عشان نعرف مين بيجيب نتيجة
        FRIENDSITE_DIAG["claimed_seen"] += len(claimed)
        picks = (real + claimed)[:FRIENDSITE_MAX_ITEMS * 2]
        checked = 0
        for c in picks:
            if checked >= FRIENDSITE_MAX_ITEMS or (time.time() - t_start) > FRIENDSITE_BUDGET_S:
                FRIENDSITE_DIAG["budget_stop"] += 1
                break
            amz_url = "https://www.amazon.eg/dp/" + c["asin"]
            ident = analyze_product_identity(c["title"])
            if any(w in normalize_text(c["title"]) for w in (rules.get("blocked_keywords") or [])):
                FRIENDSITE_DIAG["blocked_kw"] += 1
                continue
            checked += 1
            own_p, own_old = recheck_own_prices({"link": amz_url, "sid": "friendsite", "page_sid": "amazon"})
            if own_p <= 0:
                FRIENDSITE_DIAG["own_price_fail"] += 1
                if c["real_drop"] and FRIENDSITE_DIAG["tab_added"] < 2:
                    if _add_possible(amz_url, c["title"], "أمازون مصر (Amazon)", ident.get("category", "GEN"),
                                     c["their_price"], 0,
                                     "السعر المعروض من متتبع خارجي مش من عندنا — لم نتأكد من أرخص سعر بأنفسنا (أمازون حجبتنا)",
                                     now=now):
                        FRIENDSITE_DIAG["tab_added"] += 1
                continue
            FRIENDSITE_DIAG["own_price_ok"] += 1
            if c["real_drop"]:
                FRIENDSITE_DIAG["real_drop_checked"] += 1
                if c["their_price"] > 0 and abs(own_p - c["their_price"]) <= max(50, c["their_price"] * 0.03):
                    FRIENDSITE_DIAG["their_drop_confirmed"] += 1
                else:
                    FRIENDSITE_DIAG["their_drop_mismatch"] += 1
            if c["img"]:
                _note_img(amz_url, c["img"])
            out.append({
                "title": c["title"], "price": own_p, "old": own_old if own_old > own_p else 0,
                "link": amz_url, "store": "أمازون مصر (Amazon)", "canonical_seller": "amazon",
                "sid": "friendsite", "page_sid": "amazon", "via_proxy": False,
                "sig": ident["sig"], "lookup_keys": ident["lookup_keys"], "variant_key": ident["variant_key"],
                "search_query": ident["search_query"], "core_tokens": ident["core_tokens"], "specs": ident["specs"],
                "exact_model": ident["exact_model"], "brand": ident["brand"], "category": ident["category"],
                "kw": "friendsite", "rating": 0, "reviews": 0,
            })
            FRIENDSITE_DIAG["candidates"] += 1
        log(f"🔭 متتبع خارجي [{cat}]: {len(cards)} منتج في الصفحة، {len(real)} نزول فعلي عندهم، "
            f"جيبنا سعر {FRIENDSITE_DIAG['own_price_ok']} بأنفسنا، مرشحين {len(out)}، "
            f"وقت {time.time() - t_start:.1f}ث")
    except Exception as e:
        FRIENDSITE_DIAG["err"] += 1
        log(f"⚠ خطأ المتتبع الخارجي: {type(e).__name__}: {e}")
    return out


# V52.48 (قرار المستخدم 17 ديسمبر، أول بند في قائمته): وسيط سوق على مستوى الموديل.
# 64% من الرفض سببه «مفيش إثبات مستقل». فهرسنا فيه أسعار لنفس المفتاح الدقيق من متاجر تانية،
# فبنبني منها وسيط سوق بدل المتوسط التشغيلي (اللي بيتلوث بسعرنا نفسه). الشروط: هوية دقيقة،
# متجرين مختلفين على الأقل غير متجرنا، عمر ≤ 14 يوم مع سعر واحد ≤ 3 أيام، ونطاق سعر معقول.
# ده مرجع تاريخي مش مقارنة حية، فشرطه أصعب: 10% تحت الوسيط مش 7%.
MODEL_MEDIAN_MAX_AGE = 14 * DAY
MODEL_MEDIAN_FRESH_AGE = 7 * DAY   # قياس 17 ديسمبر: 7 أيام = نفس عائد 10 أيام، فمفيش داعي نرخي أكتر
MODEL_MEDIAN_MIN_STORES = 2
MODEL_MEDIAN_MIN_DROP_PCT = 10
MODEL_MEDIAN_DIAG: Counter = Counter()

# V52.50 (طلب main 17 ديسمبر، البند 3): قياس نجاح أمازون لكل نوع صفحة — عشان نصرف الميزانية
# على الأنواع اللي بترد ونبطل اللي بترفض. قياس فقط، مفيش تغيير سلوك هنا.
AMZ_PAGE_DIAG: Counter = Counter()

# V52.53 (قرار main 17 ديسمبر، البند 2): وزن الساعات. قياسنا: 00:00-08:00 = 1.65 تنبيه/مسحة
# مقابل 1.01 لبقية اليوم، ونجاح أمازون بينهم 45-64% مقابل 16-25% من 13:00 لـ21:00.
# فالنهار (12:00-22:00 بتوقيت القاهرة) بنشتري طلبات أمازون أقل: صفحات العائد العالي بس،
# وبالليل بنكمل القائمة كاملة. إجمالي الطلبات بينزل، وعدد المسحات ما بيتغيرش.
# V52.63: وزن الساعات اتشال (كان AMZ_DAY_HOURS / AMZ_DAY_KEEP_CATS) — الضغط وحده بيحكم ميزانية أمازون
AMZ_HOUR_DIAG: Counter = Counter()


IMPACT_WINDOW_SCANS = int(os.environ.get("IMPACT_WINDOW_SCANS", 12))


def run_discovery_sources(stores: list, store_diag: dict, all_raw_items: list, rules: dict, now: int,
                          custom_blocked: Set[str], custom_bigrams: Set[str],
                          ark_items_fn=None, ark_search_fn=None, friendsite_fn=None) -> None:
    """V52.62: تشغيل مصادر الاكتشاف من مكان واحد.
    - المصدر الموقوف مؤقتًا مش موجود في stores، فمابننداهش خالص (كان بيتنده قبل كده حتى وهو موقوف).
    - «opened» معناها إن المصدر رد فعلًا، مش إنه طلّع منتجات — عشان صفر مرشحين ما يتحسبش فشل."""
    active = {str(s.get("id")) for s in (stores or []) if isinstance(s, dict)}
    if "arkdisc" in active:
        _items_fn = ark_items_fn or discover_arkhasfeen_items
        _search_fn = ark_search_fn or discover_arkhasfeen_search
        _ark_before = {k: safe_int(ARK_DISC_DIAG.get(k)) for k in
                       ("deals_fetch_ok", "deals_fetch_failed", "s_queries", "s_search_failed")}
        try:
            _disc = _items_fn(custom_blocked, custom_bigrams) or []
            try:
                _known = {d_["link"].split("?")[0].rstrip("/").lower() for d_ in _disc}
                _disc.extend(_search_fn(safe_int(rules.get("run_counter")), _known, custom_blocked) or [])
            except Exception as e:
                log(f"⚠ خطأ بحث أرخص فين المتنوع: {e}")
            # V52.62: «رد» و«حاول» و«اتخطّى» تلات حالات مختلفة — العدّادات تراكمية فبنقيس الفرق
            _answered = (safe_int(ARK_DISC_DIAG.get("deals_fetch_ok")) > _ark_before["deals_fetch_ok"]
                         or safe_int(ARK_DISC_DIAG.get("s_queries")) > _ark_before["s_queries"])
            _tried = (_answered
                      or safe_int(ARK_DISC_DIAG.get("deals_fetch_failed")) > _ark_before["deals_fetch_failed"]
                      or safe_int(ARK_DISC_DIAG.get("s_search_failed")) > _ark_before["s_search_failed"])
            if _answered:
                store_diag["arkdisc"]["opened"] = True
            elif not _tried:
                store_diag["arkdisc"]["skipped"] = True   # إيقاف داخلي/ميزانية: ما حاولناش، مش فشل متجر
            if _disc:
                store_diag["arkdisc"]["raw"] += len(_disc)
                all_raw_items.extend(_disc)
        except Exception as e:
            log(f"⚠ خطأ اكتشاف أرخص فين: {e}")
    if "friendsite" in active:
        _fs_fn = friendsite_fn or discover_friendsite
        FRIENDSITE_ATTEMPT[0] = False
        FRIENDSITE_OK[0] = False   # V52.62: علم المسحة، مش علم العمر
        try:
            _fs = _fs_fn(rules, now) or []
            if FRIENDSITE_OK[0]:
                store_diag["friendsite"]["opened"] = True
            elif not FRIENDSITE_ATTEMPT[0]:
                store_diag["friendsite"]["skipped"] = True   # ما حاولناش (معطّل/ميزانية) → مش فشل متجر
            if _fs:
                store_diag["friendsite"]["raw"] += len(_fs)
                all_raw_items.extend(_fs)
        except Exception as e:
            log(f"⚠ خطأ متتبع الاكتشاف الخارجي: {e}")


def filter_active_stores(stores: list, blocked_stores: dict, now: int) -> list:
    """V52.61: استبعاد المتاجر الموقوفة مؤقتًا — دالة منفصلة عشان تتختبر بلا شبكة."""
    active: list = []
    for st in stores:
        b_until = safe_int(blocked_stores.get(st.get("id"), 0))
        if b_until > now:
            log(f"⏸ {st.get('name', st.get('id'))}: موقوف مؤقتاً (حجب متكرر) لمدة {(b_until - now) // 3600} ساعة متبقية")
            continue
        active.append(st)
    return active


def apply_store_cooldown(stores: list, store_diag: dict, fail_counts: dict, blocked_stores: dict, now: int) -> None:
    """V52.61: إيقاف المتجر بعد 5 جولات فاشلة.
    - النجاح بيصفّر العدّاد ويشيل أي إيقاف.
    - الفشل بيزوّد العدّاد، وبيتسلّح إيقاف جديد لو العدّاد وصل الحد و**الإيقاف القديم انتهى** (كان قبل كده ما بيتسلّحش تاني أبدًا).
    - مصادر الاكتشاف (أرخص فين / المتتبع) نجاحها = إن المصدر رد، لأن صفر مرشحين نتيجة طبيعية مش فشل متجر."""
    for st in stores:
        sid_f = str(st.get("id") or "")
        if not sid_f:
            continue
        d_f = store_diag.get(sid_f) or {}
        if d_f.get("skipped"):
            continue   # V52.62: مصدر ما حاولناش (إيقاف داخلي/ميزانية) — لا نجاح ولا فشل
        _until = safe_int(blocked_stores.get(sid_f))
        ok = bool(d_f.get("opened")) and (sid_f in DISCOVERY_SIDS or safe_int(d_f.get("unique")) > 0)
        if ok:
            fail_counts[sid_f] = 0
            blocked_stores.pop(sid_f, None)
            continue
        fail_counts[sid_f] = safe_int(fail_counts.get(sid_f)) + 1
        if fail_counts[sid_f] >= STORE_FAIL_THRESHOLD and _until <= now:
            blocked_stores[sid_f] = now + STORE_COOLDOWN
            log(f"🚫 {st.get('name', sid_f)}: فشل {fail_counts[sid_f]} جولات متتالية — إيقاف مؤقت {STORE_COOLDOWN // 3600} ساعات")


def _impact_note(rules: dict, name: str, checked: int, sent: int, window: int = 0) -> dict:
    """V52.61 (بعد مراجعة main): الأثر بيتقاس على **نافذة متحركة** مش تراكمي، وبعددين منفصلين:
    checked = مرشحين اتأكد سعرهم من عندنا إحنا، sent = تنبيهات اتبعتت من المصدر.
    التحذير بيطلع لما آخر N مسحة كلهم صفر — مش لما الإجمالي التراكمي صفر (اللي كان بيخلي التحذير مستحيل بعد أول نجاح)."""
    win = window or IMPACT_WINDOW_SCANS
    imp = rules.setdefault("impact", {})
    prev = imp.get(name) if isinstance(imp.get(name), dict) else {}
    rows = [r for r in (prev.get("win") or []) if isinstance(r, list) and len(r) >= 3]
    rows.append([int(time.time()), max(0, safe_int(checked)), max(0, safe_int(sent))])
    rows = rows[-win:]
    tot_c = sum(safe_int(r[1]) for r in rows)
    tot_s = sum(safe_int(r[2]) for r in rows)
    warned = 1 if (len(rows) >= win and tot_c == 0 and tot_s == 0) else 0
    if warned and not safe_int(prev.get("warned")):
        EXP_AUDIT[f"WARN_zero_effect_{name}"] += 1
        log(f"⚠ صفر أثر: {name} آخر {len(rows)} مسحة بدون أي مرشح مؤكد ولا إرسال — راجعه أو شيله")
    imp[name] = {"win": rows, "scans": len(rows), "checked": tot_c, "sent": tot_s, "warned": warned}
    return imp[name]


def _cairo_hour() -> int:
    """الساعة الحالية بتوقيت القاهرة (UTC+2 في ديسمبر). دالة منفصلة عشان تتختبر بسهولة."""
    return (time.gmtime().tm_hour + 2) % 24


def _seasonal_active() -> bool:
    """V52.78: هل طبقة العروض الموسمية شغالة النهاردة؟ بتقفل لوحدها بعد SEASONAL_UNTIL (بتوقيت القاهرة).
    تاريخ مش مفهوم = مقفول: ما نضيفش صفحات مش عارفين نقفلها بعد كده."""
    raw = str(SEASONAL_UNTIL or "").strip()
    try:
        until = datetime.strptime(raw, "%Y-%m-%d").date()   # datetime هنا هو الكلاس نفسه، مش الموديول
    except Exception:
        SEASONAL_DIAG["bad_until"] += 1
        return False
    today = datetime.utcfromtimestamp(time.time() + 7200).date()   # القاهرة = UTC+2 في الشتا
    return today <= until


_LOOSE_MODEL_CODE_RE = re.compile(r"^(?=.*[a-z])(?=.*\d)[a-z0-9]{3,}$")
_LOOSE_TV_PREFIX_RE = re.compile(r"^(?:32|40|42|43|48|50|55|58|60|65|70|75|77|83|85|86|98|100)([a-z][a-z0-9]{3,})$")
_LOOSE_SKIP_TIERS = {"", "plus", "mini", "se", "air"}
LOOSE_PRICE_BAND = (0.72, 1.38)


def loose_model_key(vk: str) -> str:
    """مفتاح مطابقة ثانوي مرن للمقارنة بين المتاجر فقط (لا يكتب في التاريخ).
    بيشترط كود موديل إنجليزي فيه حروف وأرقام (≥4) وبيحافظ على المقاس/السعة/الرام/المعالج.
    بيتعامل مع فروقات تجميلية زي 'plus' أو غياب '1.5l' في الأجهزة المنزلية أو بادئة البوصة في الشاشات."""
    if not vk or "|" not in vk:
        return ""
    parts = vk.split("|")
    if len(parts) < 9:
        return ""
    cat, brand, model, tiers, storage, inch, vw, cpu, gpu = parts[:9]
    ram = parts[9] if len(parts) > 9 else ""
    if cat not in ("TV", "APPL", "TOOLS", "MOB", "LAP", "WATCH"):
        return ""
    if not brand or not model or model.startswith("W:") or "-" in model:
        return ""
    if cat == "TV" and inch:
        m_tv = _LOOSE_TV_PREFIX_RE.match(model)
        if m_tv:
            model = m_tv.group(1)
    if not _LOOSE_MODEL_CODE_RE.match(model):
        return ""
    if cat == "TV":
        if not inch:
            return ""
        # احتفظ بالمقاس وبالمستويات الجوهرية (pro/ultra/max/lite) فقط
        kept_tier = "" if tiers in _LOOSE_SKIP_TIERS else tiers
        return f"{cat}|{brand}|{model}|{inch}|{kept_tier}"
    if cat == "MOB":
        if not storage:
            return ""
        return f"{cat}|{brand}|{model}|{storage}|{ram}|{tiers}"
    if cat == "LAP":
        return f"{cat}|{brand}|{model}|{cpu}|{storage}|{gpu}"
    if cat in ("APPL", "TOOLS"):
        kept_tier = "" if tiers in _LOOSE_SKIP_TIERS else tiers
        return f"{cat}|{brand}|{model}|{kept_tier}"
    return f"{cat}|{brand}|{model}|{tiers}"


def build_loose_market_index(market_index: dict, now: int, max_age: int = PROOF_MAX_AGE) -> dict:
    """يبني فهرس ثانوي مرن {loose_key: {canon_store: (price, ts, link, title)}} من market_index."""
    out: Dict[str, Dict[str, Tuple[int, int, str, str]]] = {}
    if not isinstance(market_index, dict):
        return out
    for vk, store_map in market_index.items():
        if not isinstance(store_map, dict):
            continue
        lk = loose_model_key(vk)
        if not lk:
            continue
        bucket = out.setdefault(lk, {})
        for sid, rec in store_map.items():
            if not isinstance(rec, (list, tuple)) or len(rec) < 2:
                continue
            pr, ts = safe_int(rec[0]), safe_int(rec[1])
            if pr <= 0 or now - ts > max_age:
                continue
            prev = bucket.get(sid)
            if not prev or ts > prev[1] or (ts == prev[1] and pr < prev[0]):
                bucket[sid] = (pr, ts, str(rec[2]) if len(rec) > 2 else "", str(rec[3]) if len(rec) > 3 else "")
    return out


def build_model_price_index(history: dict, now: int) -> dict:
    """فهرس مفتاح الموديل → [(متجر, آخر سعر, وقت, لينك)] من قراءات سابقة فقط.
    بيتبني مرة واحدة في أول المسحة قبل ما نسجل أي سعر النهاردة، فسعر السلعة نفسها مايدخلش في وسيطها."""
    idx: Dict[str, list] = {}
    if not isinstance(history, dict):
        return idx
    for link, rec in history.items():
        if not isinstance(rec, dict):
            continue
        vk_h = str(rec.get("vk") or "")
        st_h = str(rec.get("st") or "")
        pts = rec.get("pts")
        if not vk_h or not st_h or not isinstance(pts, list) or not pts:
            continue
        last_ts, last_p = 0, 0
        for pt in pts:
            try:
                ts_h, p_h = safe_int(pt[0]), safe_int(pt[1])
            except Exception:
                continue
            if p_h > 0 and ts_h >= last_ts:
                last_ts, last_p = ts_h, p_h
        if last_p <= 0 or now - last_ts > MODEL_MEDIAN_MAX_AGE:
            continue
        idx.setdefault(vk_h, []).append((st_h, last_p, last_ts, link))
    return idx


def model_median_from_index(idx: dict, vk: str, cur: int, my_canon: str, now: int) -> Tuple[int, int, int, int]:
    """(وسيط, عدد المتاجر, عمر أقدم سعر بالأيام, عدد القراءات اللي نطاق السعر رفضها)."""
    rows = (idx or {}).get(vk) or []
    if not rows or cur <= 0:
        return (0, 0, 0, 0)
    prices: List[int] = []
    stores: Set[str] = set()
    oldest = now
    fresh = False
    band_rejected = 0
    for st_h, p_h, ts_h, _link in rows:
        if not st_h or st_h == my_canon:
            continue
        if not (cur * 0.45 <= p_h <= cur * 2.25):
            band_rejected += 1
            continue
        prices.append(p_h)
        stores.add(st_h)
        oldest = min(oldest, ts_h)
        if now - ts_h <= MODEL_MEDIAN_FRESH_AGE:
            fresh = True
    if len(stores) < MODEL_MEDIAN_MIN_STORES or not fresh:
        return (0, 0, 0, band_rejected)
    return (int(statistics.median(prices)), len(stores), max(0, (now - oldest) // DAY), band_rejected)


def model_market_median(market_index: dict, vk: str, cur: int, my_canon: str, now: int) -> Tuple[int, int, int]:
    """(وسيط سوق الموديل, عدد المتاجر, عمر أقدم سعر بالأيام). 0 لو الشروط مش مكتملة."""
    if not vk or cur <= 0 or not isinstance(market_index, dict):
        return (0, 0, 0)
    bucket = market_index.get(vk)
    if not isinstance(bucket, dict):
        return (0, 0, 0)
    prices: List[int] = []
    oldest = now
    fresh = False
    for st, rec in bucket.items():
        if not st or st == my_canon:
            continue
        try:
            p_v, ts_v = safe_int(rec[0]), safe_int(rec[1])
        except Exception:
            continue
        age = now - ts_v
        if p_v <= 0 or age > MODEL_MEDIAN_MAX_AGE:
            continue
        if not (cur * 0.45 <= p_v <= cur * 2.25):
            continue
        prices.append(p_v)
        oldest = min(oldest, ts_v)
        if age <= MODEL_MEDIAN_FRESH_AGE:
            fresh = True
    if len(prices) < MODEL_MEDIAN_MIN_STORES or not fresh:
        return (0, 0, 0)
    return (int(statistics.median(prices)), len(prices), max(0, (now - oldest) // DAY))


def _comp_query_from_item(it: dict) -> str:
    try:
        vk = str(it.get("variant_key") or "")
        parts = vk.split("|")
        brand = parts[1].replace("-", " ") if len(parts) > 1 else ""
        model = parts[2].replace("-", " ") if len(parts) > 2 else ""
        extra = " ".join(x.replace("-", " ") for x in parts[3:6] if x)
        q = " ".join(x for x in (brand, model, extra) if x).strip()
        q = re.sub(r"\s+", " ", q)
        if len(q) < 6 or len(q) > 90:
            return ""
        return q
    except Exception:
        return ""


def competitor_price_lookup(it: dict, budget: list) -> int:
    """أقل سعر لكارفور لمنتج مطابق هويته لمنتجنا. 0 لو مش موجود/مش متطابق/انتهت الميزانية."""
    if not CARR_SEARCH_ALLOWED:   # V52.52: بحث كارفور ممنوع في robots
        COMP_LOOKUP_DIAG["disabled_robots"] += 1
        return 0
    if budget[0] <= 0:
        return 0
    q = _comp_query_from_item(it)
    if not q:
        COMP_LOOKUP_DIAG["no_query"] += 1
        return 0
    key = q.lower()
    if key in _COMP_LOOKUP_CACHE:
        return _COMP_LOOKUP_CACHE[key]
    with _CARREFOUR_LOCK:
        if _CARREFOUR_STATE["used"] >= CARREFOUR_BUDGET_PER_SCAN:
            COMP_LOOKUP_DIAG["budget_out"] += 1
            return 0
        _CARREFOUR_STATE["used"] += 1
        budget[0] -= 1
        gap = 1.2 - (time.time() - _CARREFOUR_LAST[0])
        if gap > 0:
            time.sleep(gap)
        _CARREFOUR_LAST[0] = time.time()
    best = 0
    try:
        url = "https://www.carrefouregypt.com/mafegy/ar/search?keyword=" + urllib.parse.quote(q)
        r = cffi_requests.get(url, headers={"Accept-Language": AR_LANG}, impersonate="chrome131", timeout=15) if HAS_CFFI else requests.get(url, headers={"User-Agent": random.choice(UA_LIST)}, timeout=15)
        COMP_LOOKUP_DIAG["requests"] += 1
        if r.status_code != 200 or len(r.text) < 20000:
            FETCH_FAIL["carrefour"][f"comp_status_{r.status_code}"] += 1
            return 0
        my_keys = set(it.get("lookup_keys") or [])
        my_specs = it.get("specs") or {}
        my_cat = it.get("category", "GEN")
        my_price = safe_int(it.get("price"))
        for m in _CARR_ITEM_RE.finditer(r.text):
            title = m.group(2).strip()
            pr = safe_float(m.group(4).replace(",", ""))
            if pr <= 0 or not title:
                continue
            idr = analyze_product_identity(title)
            if idr.get("category") != my_cat:
                continue
            if not (set(idr.get("lookup_keys") or []) & my_keys):
                continue
            if not specs_are_compatible(my_specs, idr.get("specs", {}), my_cat):
                continue
            pi = int(round(pr))
            if my_price and not (my_price * 0.45 <= pi <= my_price * 2.25):
                continue
            if best == 0 or pi < best:
                best = pi
        COMP_LOOKUP_DIAG["matched" if best else "no_match"] += 1
    except Exception as _ce:
        COMP_LOOKUP_DIAG["err"] += 1
        FETCH_FAIL["carrefour"]["comp_exc_" + type(_ce).__name__] += 1
        return 0
    _COMP_LOOKUP_CACHE[key] = best
    return best


def carrefour_reference_price(it: dict) -> int:
    """أقل سعر في كارفور لنفس المنتج (نفس الحجم وعدد العبوات وكلمات الاسم). 0 إن لم يوجد/لم يُفحص."""
    if not CARR_SEARCH_ALLOWED:   # V52.52: بحث كارفور ممنوع في robots — المرجع ده اتوقف
        FETCH_FAIL["carrefour"]["ref_disabled_robots"] += 1
        return 0
    title = str(it.get("title", ""))
    _d0, size, cnt, _e0 = _grocery_ident(title)
    toks = _grocery_tokens(title)
    if not _d0 or size <= 0 or len(toks) < 2:
        return 0
    qwords = [w for w in re.findall(r"[a-z\u0600-\u06ff]{2,}", normalize_text(title.translate(_TRANS))) if w in toks][:5]
    key = " ".join(qwords)
    with _CARREFOUR_LOCK:
        res = _CARREFOUR_CACHE.get(key)
    if res is None:
        with _CARREFOUR_LOCK:
            if _CARREFOUR_STATE["used"] >= CARREFOUR_BUDGET_PER_SCAN:
                return 0
            _CARREFOUR_STATE["used"] += 1
            gap = 1.2 - (time.time() - _CARREFOUR_LAST[0])
            if gap > 0:
                time.sleep(gap)
            _CARREFOUR_LAST[0] = time.time()
        res = []
        try:
            url = "https://www.carrefouregypt.com/mafegy/ar/search?keyword=" + urllib.parse.quote(key)
            r = cffi_requests.get(url, headers={"Accept-Language": AR_LANG}, impersonate="chrome131", timeout=15) if HAS_CFFI else requests.get(url, headers={"User-Agent": random.choice(UA_LIST)}, timeout=15)
            if r.status_code == 200 and len(r.text) > 20000:
                for m in _CARR_ITEM_RE.finditer(r.text):
                    pr = safe_float(m.group(4).replace(",", ""))
                    if pr > 0:
                        res.append((m.group(2).strip(), int(round(pr))))
            else:
                FETCH_FAIL["carrefour"][f"status_{r.status_code}"] += 1
        except Exception as _e:
            FETCH_FAIL["carrefour"]["exc_" + type(_e).__name__] += 1
            return 0
        with _CARREFOUR_LOCK:
            _CARREFOUR_CACHE[key] = res
    best = 0
    for t2, p2 in res:
        if _grocery_same_product(title, t2):
            if best == 0 or p2 < best:
                best = p2
    return best


_CARR_LIST_RE = re.compile(r'href="(/mafegy/ar/[^"]+/p/\d+)[^"]*"><span[^>]*>([^<]{3,200})</span></a>(.{0,900}?)EGP</span><span[^>]*>([\d,\.]+)</span>(?:<div[^>]*line-through[^>]*>([\d,\.]+)</div>)?', re.S)


def extract_carrefour_items(html_text: str, custom_blocked: Set[str], custom_bigrams: Set[str], hint_cat: str = "", kw_tag: str = "") -> List[dict]:
    items: List[dict] = []
    seen = set()
    for m in _CARR_LIST_RE.finditer(html_text or ""):
        link = "https://www.carrefouregypt.com" + m.group(1)
        if link in seen:
            continue
        title = clean_title(m.group(2).strip())
        if len(title) < 5 or has_installment_or_blocked(title, custom_blocked, custom_bigrams):
            continue
        cur = int(round(safe_float(m.group(4).replace(",", ""))))
        old = int(round(safe_float((m.group(5) or "0").replace(",", ""))))
        if cur < MIN_PRODUCT_PRICE_GLOBAL:
            continue
        seen.add(link)
        items.append({"title": title, "price": cur, "old": old if old > cur else 0, "link": link, "coupon": "",
                      "has_event_badge": False, "rating": 0.0, "reviews": 0, "hint_cat": hint_cat, "kw": kw_tag})
    return items


def recheck_own_prices(cand: dict) -> Tuple[int, int]:
    """إعادة فحص صفحة المنتج نفسها مباشرة (بدون بروكسي/كاش) قبل أي إرسال. يرجع (السعر الحالي، السعر المشطوب)."""
    link = cand.get("clean_link") or cand.get("link", "")
    sid = cand.get("page_sid") or cand.get("sid", "")
    if not link:
        return (0, 0)
    price_v, old_v = 0, 0
    if sid == "amazon" and CREATORS_ENABLED:
        _m = re.search(r"/(?:dp|gp/product)/([A-Z0-9]{10})", link, re.I)
        if _m:
            price_v, old_v = creators_get_price(_m.group(1).upper())
            if price_v > 0:
                return (price_v, old_v)
    for _attempt in range(3):
        html_txt, _vp = smart_fetch(link, sid, is_amazon=(sid == "amazon"), fast_mode=False, allow_proxy=False)
        if html_txt:
            if cand.get("ark_disc"):
                _tok = ""
                for _lk in cand.get("lookup_keys", []):
                    _pp = _lk.split("|", 2)
                    if len(_pp) == 3 and len(_pp[2]) > len(_tok):
                        _tok = _pp[2]
                _norm = lambda t: re.sub(r"[^a-z0-9]", "", t.lower())
                cand["page_has_model"] = bool(_tok) and _norm(_tok) in _norm(html_txt)
            price_v = extract_price_from_product_page(html_txt, sid)
            old_v = extract_old_price_from_product_page(html_txt, sid)
            if price_v > 0:
                break
        if sid in ("amazon", "noon") or _attempt >= 2:
            break   # متاجر بجدار حماية: لا إعادة محاولة (تزيد الحجب)
        time.sleep(random.uniform(4, 9))
    return (price_v, old_v)


def live_verify_candidate(cand: dict) -> Tuple[int, str, str, int, bool]:
    """
    يرجع: (أقل سعر مطابق لدى المنافس المباشر، اسم المتجر المنافس، رابط المنافس، أقل سعر مرصود في جوجل،
    هل المطابقة بمفتاح موديل دقيق؟، أقل سعر مطابق في «أرخص فين»، اسم المحل الأرخص هناك)
    """
    query = cand.get("search_query", "").strip()
    if len(query) < 4:
        return (0, "", "", 0, False)

    my_canon = cand.get("canonical_seller", "")
    # V46.5 (بطلب المستخدم): لا نفتح أمازون كمرجع تحقق لعروض المتاجر الأخرى. عروض أمازون تُقارن بنون فقط؛ وعروض غيرها تُقارن بنون.
    targets = ["noon"] if my_canon != "noon" else []

    cand_cat = cand.get("category", "GEN")
    cand_brand = cand.get("brand", "")
    cand_specs = cand.get("specs", {})
    cand_keys = set(cand.get("lookup_keys", []))
    cand_tokens = set(cand.get("core_tokens", set()))
    cur_p = cand["price"]

    best_comp_price = 0
    best_comp_store = ""
    best_comp_link = ""
    any_key_match = False
    strict_cat = cand_cat in STRICT_MATCH_CATS and bool(cand_brand)

    for t_store in targets:
        results = _live_search_store(t_store, query)
        for item in results:
            p = item["price"]
            if not (cur_p * 0.45 <= p <= cur_p * 2.25):
                continue
            if item["category"] != cand_cat:
                continue
            if cand_brand and item["brand"] and item["brand"] != cand_brand:
                continue
            # في الإلكترونيات ذات الماركات: المواصفات الناقصة = غير متوافقة
            if strict_cat and (not cand_specs or not item.get("specs")):
                continue
            if not specs_are_compatible(cand_specs, item["specs"], cand_cat):
                continue

            item_keys = set(item.get("lookup_keys", []))
            matched = False
            key_hit = False
            if cand_keys and item_keys and (cand_keys & item_keys):
                matched = True
                key_hit = True
            elif not strict_cat and cand_tokens and item.get("core_tokens"):
                overlap = len(cand_tokens & item["core_tokens"])
                union = len(cand_tokens | item["core_tokens"])
                if union > 0 and (overlap / union) >= 0.50 and overlap >= 2:
                    matched = True

            if matched:
                if key_hit:
                    any_key_match = True
                if best_comp_price == 0 or p < best_comp_price:
                    best_comp_price = p
                    best_comp_store = t_store
                    best_comp_link = item["link"]

    google_p = _google_lowest_price_egp(query, cur_p) if cand.get("exact_model") else 0
    ark_p, ark_st = _arkhasfeen_lowest_price(cand)
    return (best_comp_price, best_comp_store, best_comp_link, google_p, any_key_match, ark_p, ark_st)


# ================= سجل الأسعار وذاكرة الموديل =================

def update_and_get_model_baseline(rules: dict, variant_key: str, cur_price: int, exact_model: bool, now: int) -> int:
    if not exact_model or not variant_key or cur_price < MIN_PRODUCT_PRICE_GLOBAL:
        return 0
    baselines = rules.setdefault("model_baselines", {})
    rec = baselines.get(variant_key)
    if isinstance(rec, dict):
        old_med = safe_int(rec.get("med"))
        cnt = safe_int(rec.get("cnt"))
        if old_med > 0:
            new_med = int(round((old_med * min(cnt, 10) + cur_price) / (min(cnt, 10) + 1)))
            baselines[variant_key] = {"med": new_med, "cnt": min(150, cnt + 1), "ts": now}
            return old_med if cnt >= 2 else 0
    baselines[variant_key] = {"med": cur_price, "cnt": 1, "ts": now}
    return 0


def record_and_analyze_history(
    history: dict,
    state: dict,
    rules: dict,
    deal_hash: str,
    clean_link: str,
    cur_price: int,
    now: int,
    allow_write: bool = True,
    variant_key: str = "",
    store_canon: str = ""
) -> Dict[str, Any]:
    prev_sent = state.get(deal_hash)
    if isinstance(prev_sent, dict) and not prev_sent.get("auto_rewarded"):
        sent_price = safe_int(prev_sent.get("price"))
        if sent_price > 0 and cur_price >= sent_price * 1.10:
            prev_sent["auto_rewarded"] = True
            b_name = prev_sent.get("brand", "")
            c_name = prev_sent.get("category", "")
            kw_used = prev_sent.get("kw", "")
            st_canon = get_canonical_store_id(prev_sent.get("store", ""))
            if b_name:
                rules.setdefault("liked_brands", {})[b_name] = rules.get("liked_brands", {}).get(b_name, 0) + 1
            if c_name:
                rules.setdefault("category_affinity", {})[c_name] = min(10, rules.get("category_affinity", {}).get(c_name, 0) + 1)
            if kw_used:
                rules.setdefault("keyword_scores", {})[kw_used] = min(100, rules.get("keyword_scores", {}).get(kw_used, 0) + 3)
            if st_canon:
                rules.setdefault("store_discount_modifiers", {})[st_canon] = max(-3, rules.get("store_discount_modifiers", {}).get(st_canon, 0) - 1)
            rules.setdefault("stats", {})["auto_verified_wins"] = safe_int(rules.get("stats", {}).get("auto_verified_wins")) + 1

    rec = history.get(clean_link)
    daily_buckets: Dict[int, Tuple[int, int]] = {}

    if isinstance(rec, dict):
        raw_pts = rec.get("pts")
        if isinstance(raw_pts, list):
            for item in raw_pts:
                if isinstance(item, (list, tuple)) and len(item) == 2:
                    ts_v = safe_int(item[0])
                    p_v = safe_int(item[1])
                    if p_v >= MIN_PRODUCT_PRICE_GLOBAL and 1600000000 < ts_v <= now:
                        day_key = ts_v // DAY
                        if day_key not in daily_buckets or ts_v >= daily_buckets[day_key][0]:
                            daily_buckets[day_key] = (ts_v, p_v)

    cutoff_90 = now - 90 * DAY
    cutoff_30 = now - 30 * DAY

    sorted_pts_90 = sorted((ts, p) for ts, p in daily_buckets.values() if ts >= cutoff_90)
    sorted_pts_30 = [(ts, p) for ts, p in sorted_pts_90 if ts >= cutoff_30]

    prices_30d = [p for _, p in sorted_pts_30]
    prices_90d = [p for _, p in sorted_pts_90]
    obs_30 = len(sorted_pts_30)
    span_days_30 = ((sorted_pts_30[-1][0] - sorted_pts_30[0][0]) // DAY) if obs_30 >= 2 else 0

    if obs_30 >= 5 and span_days_30 >= 5:
        strength = "strong"
    elif obs_30 >= 3 and span_days_30 >= 2:
        strength = "medium"
    elif obs_30 >= 2 and span_days_30 >= 1:
        strength = "weak"
    else:
        strength = "none"

    stats: Dict[str, Any] = {
        "min_30d": min(prices_30d) if prices_30d else 0,
        "median_30d": int(statistics.median(prices_30d)) if prices_30d else 0,
        "p25_30d": int(statistics.quantiles(prices_30d, n=4, method="inclusive")[0]) if len(prices_30d) >= 4 else 0,
        "min_90d": min(prices_90d) if prices_90d else 0,
        "obs_days_30d": obs_30,
        "span_days_30d": span_days_30,
        "history_strength": strength
    }

    today_key = now // DAY
    daily_buckets[today_key] = (now, cur_price)
    if allow_write:
        # صفحات البروكسي المخزنة لا تُكتب كنقاط سعر جديدة حتى لا تلوث قاعدة المقارنة
        updated_pts = sorted((ts, p) for ts, p in daily_buckets.values() if 1600000000 < ts <= now and ts >= cutoff_90)
        _rec = {"pts": [[ts, p] for ts, p in updated_pts], "ts": now}
        # V52.49: بنحفظ مفتاح الموديل والمتجر مع كل قراءة جديدة (من هنا ورايح فقط).
        # ممنوع نستنتج مفتاح لقراءة قديمة — تخمين واحد بيسمم الوسيط كله.
        _prev = history.get(clean_link) if isinstance(history.get(clean_link), dict) else {}
        _vk_new = str(variant_key or _prev.get("vk") or "")
        _st_new = str(store_canon or _prev.get("st") or "")
        if _vk_new:
            _rec["vk"] = _vk_new
        if _st_new:
            _rec["st"] = _st_new
        history[clean_link] = _rec
    return stats


# ================= محرك التقييم الصارم (لا يُرسل عرض غير موثق!) =================

CATEGORY_LABELS_AR = {
    "GROC": "🛒 بقالة وسوبرماركت",
    "PERF": "✨ عطور وتجميل",
    "FASH": "👕 ملابس وأحذية",
    "WATCH": "⌚ ساعات",
    "TOOLS": "🛠 عدد وأدوات",
    "MOB": "📱 موبايلات وتابلت",
    "LAP": "💻 لابتوب وكمبيوتر",
    "TV": "📺 شاشات وتلفزيونات",
    "APPL": "🏠 أجهزة منزلية ومطبخ",
    "GEN": "🛍 عروض متنوعة"
}


def evaluate_deal_strict(
    cur: int,
    old: int,
    cat: str,
    brand: str,
    title: str,
    h_stats: Dict[str, Any],
    market_lowest_other: int,
    market_comp_store: str,
    model_baseline_med: int,
    exact_model: bool,
    has_coupon: bool = False,
    has_event_badge: bool = False,
    brand_liked: bool = False,
    cat_bonus: int = 0,
    store_disc_mod: int = 0,
    rating: float = 0.0,
    reviews: int = 0,
    model_market_med: int = 0,
    model_market_stores: int = 0
) -> Tuple[bool, str, int, int, int, str, bool]:
    """
    ترجع: (هل مقبول؟, نوع الصفقة, السعر المرجعي, نسبة التوفير, درجة الثقة, سبب الرفض, هل يحتاج تحقق مباشر؟)
    """
    if 0.1 <= rating < 3.7:
        return (False, "", 0, 0, 0, "low_product_rating", False)

    if is_generic_product(title, brand) and not (reviews >= 25 and rating >= 4.2):
        return (False, "", 0, 0, 0, "generic_unbranded_junk", False)

    if cat == "GROC":
        min_price_cat, min_saving = 50, 25
    elif cat in ("PERF", "FASH", "TOOLS", "WATCH"):
        min_price_cat, min_saving = 100, 60
    else:
        min_price_cat, min_saving = 150, 150

    if cur < min_price_cat:
        return (False, "", 0, 0, 0, "below_min_price", False)

    median_30d = safe_int(h_stats.get("median_30d"))
    min_30d = safe_int(h_stats.get("min_30d"))
    obs_days_30d = safe_int(h_stats.get("obs_days_30d"))
    strength = str(h_stats.get("history_strength") or "none")

    has_competitor = market_lowest_other > 0
    if has_competitor and market_lowest_other <= cur * 1.04:
        return (False, "", 0, 0, 0, "competitor_is_cheaper_or_equal", False)

    has_market_proof = has_competitor and (cur * 1.07 <= market_lowest_other <= cur * 1.90)
    has_strong_history = strength in ("strong", "medium") and median_30d > 0 and obs_days_30d >= 3

    rating_bonus = 5 if (rating >= 4.3 and reviews >= 15) else (3 if (rating >= 4.0 and reviews >= 6) else 0)
    c_extra = (4 if brand_liked else 0) + min(4, max(-3, cat_bonus)) + rating_bonus

    # 1. أرخص فعلياً من المنافسين (أقوى دليل)
    if has_market_proof:
        gap_pct = round((market_lowest_other - cur) / market_lowest_other * 100)
        saving = market_lowest_other - cur
        if gap_pct >= 7 and (saving >= min_saving or cur < 800):
            if median_30d > 0 and cur > median_30d * 1.03:
                return (False, "", 0, 0, 0, "above_own_history_median", False)
            c_score = min(99, 66 + min(22, gap_pct) + (8 if has_strong_history else 0) + c_extra)
            if c_score >= MIN_CONF_VERIFIED:
                return (True, "أرخص من المنافسين", market_lowest_other, gap_pct, c_score, "ok", True)

    # 2. هبوط تاريخي موثق في الذاكرة (3+ أيام رصد منفصلة) + تحقق مباشر
    if has_strong_history and median_30d > cur and (min_30d == 0 or cur <= min_30d):
        drop_pct = round((median_30d - cur) / median_30d * 100)
        saving = median_30d - cur
        if 10 <= drop_pct <= 55 and (saving >= min_saving or drop_pct >= 14):
            c_score = min(96, 62 + min(18, drop_pct) + (7 if strength == "strong" else 4) + c_extra)
            if c_score >= MIN_CONF_VERIFIED:
                return (True, "هبوط تاريخي صامت موثق", median_30d, drop_pct, c_score, "ok", True)

    # 3. أقل من متوسط سعر الموديل في الذاكرة السوقية + تحقق مباشر
    # V52.48: وسيط سوق الموديل من فهرسنا — مرجع تاريخي بشرط أصعب (10% تحت الوسيط) + تحقق حي قبل الإرسال
    if (not has_market_proof) and exact_model and model_market_stores >= MODEL_MEDIAN_MIN_STORES \
            and model_market_med >= cur * 1.11:
        mm_drop = round((model_market_med - cur) / model_market_med * 100)
        mm_saving = model_market_med - cur
        if MODEL_MEDIAN_MIN_DROP_PCT <= mm_drop <= 50 and mm_saving >= min_saving:
            mm_score = min(90, 58 + min(16, mm_drop) + (6 if has_strong_history else 0) + c_extra)
            if mm_score >= MIN_CONF_VERIFIED:
                return (True, "أقل من وسيط سوق الموديل", model_market_med, mm_drop, mm_score, "ok", True)

    if exact_model and model_baseline_med >= cur * 1.14:
        drop_pct = round((model_baseline_med - cur) / model_baseline_med * 100)
        saving = model_baseline_med - cur
        if 13 <= drop_pct <= 50 and saving >= min_saving:
            c_score = min(92, 60 + min(16, drop_pct) + c_extra)
            if c_score >= MIN_CONF_VERIFIED:
                return (True, "أقل من متوسط سعر السوق للموديل", model_baseline_med, drop_pct, c_score, "ok", True)

    # 4. أي عرض يعتمد على السعر المشطوب يُرسل فقط للتحقق المباشر الحي أولاً (ولا يُقبل إلا إذا أثبته التحقق المباشر أو التاريخ!)
    if old > cur:
        if median_30d > 0 and cur > median_30d * 1.01:
            return (False, "", 0, 0, 0, "fake_inflated_old_price", False)
        effective_old = int(median_30d * 1.05) if (median_30d > 0 and old > median_30d * 1.18) else old
        if effective_old <= cur:
            return (False, "", 0, 0, 0, "fake_inflated_old_price", False)
        disc = round((effective_old - cur) / effective_old * 100)
        saving = effective_old - cur
        if disc > MAX_REALISTIC_DISC:
            return (False, "", 0, 0, 0, "unrealistic_or_inflated_disc", False)
        min_disc_req = max(18, 20 + store_disc_mod)
        if brand and exact_model and disc >= min_disc_req and saving >= min_saving:
            c_score = min(82, 56 + min(14, disc // 2) + (5 if has_coupon else 0) + (4 if has_event_badge else 0) + c_extra)
            return (True, "مرشح خصم (يشترط إثبات مباشر)", effective_old, disc, c_score, "ok", True)

    return (False, "", 0, 0, 0, "no_real_proof", False)


# ================= بناء الروابط وتوسيع الاستكشاف =================

SINGLE_KEYWORD_POOLS: Dict[str, List[str]] = {   # V52.5: 3 كلمات إضافية لكل قسم، ونفس 3 لكل مسحة
    "GROC": ["نسكافيه", "قهوة", "زيت كريستال", "اريال", "برسيل", "داوني", "فيري", "شاي ليبتون", "عسل نحل", "حفاضات بامبرز", "تونة", "مكرونة", "جبنة رومي", "لبن جهينة", "مياه معدنية"],
    "PERF": ["lattafa perfume", "armaf perfume", "afnan perfume", "rasasi perfume", "عطر رجالي اصلي", "لوريال سيروم", "نيفيا", "ماكينة حلاقة براون", "عطر نسائي", "عطر ديور", "عطر فيرساتشي", "عطر جيفنشي", "سيرافي", "لاروش بوزيه"],
    "WATCH": ["casio watch", "seiko watch", "citizen watch", "fossil watch", "huawei watch", "xiaomi band", "ساعة يد رجالي", "garmin watch", "apple watch", "ساعة ذكية", "amazfit watch"],
    "FASH": ["adidas shoes", "nike shoes", "skechers", "puma shoes", "defacto", "شنطة ظهر لابتوب", "كوتشي رجالي", "crocs egypt", "converse shoes", "new balance", "reebok shoes"],
    "TOOLS": ["شنيور بوش", "شنيور توتال", "شنيور انجكو", "طقم عدة ستانلي", "غسالة ضغط كارتشر", "منفاخ اطارات سيارة", "صاروخ كهربائي", "ماكينة لحام", "هلتي", "طقم مفكات"],
    "MOB": ["samsung galaxy a55", "samsung galaxy s24", "iphone 15", "iphone 16", "xiaomi redmi note 13", "realme", "oppo reno", "anker powerbank", "soundcore", "poco", "iphone 17", "samsung galaxy a56", "honor x9", "airpods", "sony headphones", "samsung tab", "playstation 5"],
    "LAP": ["laptop lenovo", "laptop hp", "laptop dell", "laptop asus", "macbook air", "logitech mouse", "lenovo loq", "hp victus", "laptop acer", "laptop msi", "laptop lenovo ideapad", "gaming monitor", "ssd 1tb"],
    "TV": ["شاشة سامسونج سمارت", "شاشة ال جي 4k", "شاشة توشيبا", "شاشة شارب", "شاشة تورنيدو", "شاشة 55 بوصة", "شاشة 43 بوصة", "شاشة 65 بوصة", "شاشة سوني", "شاشة هايسنس", "بروجيكتور"],
    "APPL": ["قلاية هوائية فيليبس", "قلاية هوائية تيفال", "ميكروويف شارب", "خلاط مولينكس", "مكنسة كهربائية", "مكنسة بوش", "مكواة بخار تيفال", "تكييف كاريير", "غسالة اطباق", "غسالة اطباق بيكو", "ثلاجة توشيبا", "غسالة ال جي", "سخان مياه", "شفاط مطبخ"]
}


def _next_page_bounded(cursors: Dict[str, int], cursor_key: str, max_page: int = 7) -> Tuple[int, int]:
    cur_p = safe_int(cursors.get(cursor_key), default=1)
    if cur_p < 1 or cur_p > max_page:
        cur_p = 1
    p1 = cur_p
    p2 = (cur_p % max_page) + 1
    cursors[cursor_key] = (p2 % max_page) + 1
    return p1, p2


def _select_evolving_keywords(pool: List[str], kw_scores: Dict[str, int], count: int, run_counter: int) -> List[str]:
    if len(pool) <= count:
        return list(pool)
    scored = []
    for idx, kw in enumerate(pool):
        base_score = kw_scores.get(kw, 0)
        explore_wave = ((idx + run_counter * 3) % len(pool)) * 0.7
        scored.append((base_score + explore_wave + random.uniform(0, 1.5), kw))
    scored.sort(key=lambda x: x[0], reverse=True)
    return [kw for _, kw in scored[:count]]


# V50.6: قنوات تليجرام العامة كـ«أدلة بحث» فقط (t.me/s/<channel> بلا تسجيل دخول): نأخذ اسم المنتج من المنشور ونبحث عنه في أمازون/نون،
# فتدخل النتائج خط المعالجة العادي بنفس شروط الإثبات والتحقق. لا يُصدَّق سعر القناة ولا خصمها ولا يُرسل أي شيء بناءً عليها.
TG_LEAD_CHANNELS = {"amazon": ("OffersEgyptofficial", "amazonegyptoffers", "offersalah", "EgyDiscounts"), "noon": ("NoonEgyptoffers",)}
TG_LEAD_MAX = {"amazon": 4, "noon": 2}
TG_LEAD_DIAG: Counter = Counter()


def _tg_lead_query(text: str) -> str:
    first = re.split(r"[\n|]", text.strip())[0]
    first = re.sub(r"^\s*\d+\s*[.)\-]\s*", "", first)
    if any(x in first for x in ("اكوادنا", "ماركات مختلف", "كوبون", "تابعنا")):
        return ""
    first = re.sub(r"^\s*(?:\d+\.\s*)?(?:عرض\s+(?:علي|على|ع)|خصم\s+(?:علي|على|ع)|تخفيض\s+(?:علي|على))\s+", "", first)
    first = re.split(r"\s+(?:بسعر|بـ|ب\d|بس\b|حتى|عند)|[⚡🔥✔️💥🔻]|\s-\s", first)[0]
    first = re.sub(r"[^\w\s.\-/+]", " ", first)
    words = first.split()[:9]
    return " ".join(words) if len(words) >= 2 and len(" ".join(words)) >= 8 else ""


def _tg_leads(rules: dict) -> Dict[str, List[str]]:
    out: Dict[str, List[str]] = {"amazon": [], "noon": []}
    if SAT:
        return out
    seen = rules.setdefault("tg_leads_seen", [])
    seen_set = set(seen)
    now_ = time.time()
    for store, chans in TG_LEAD_CHANNELS.items():
        for ch in chans:
            if len(out[store]) >= TG_LEAD_MAX[store]:
                break
            try:
                r = requests.get(f"https://t.me/s/{ch}", headers={"User-Agent": "Mozilla/5.0"}, timeout=10)
                if r.status_code != 200:
                    TG_LEAD_DIAG[f"http_{r.status_code}"] += 1
                    continue
                for blk in re.findall(r'<div class="tgme_widget_message_wrap.*?(?=<div class="tgme_widget_message_wrap|\Z)', r.text, re.S)[-8:]:
                    pid = (re.search(r'data-post="([^"]+)"', blk) or [None, ""])[1]
                    tm = re.search(r'<time[^>]*datetime="([^"]+)"', blk)
                    txt = re.search(r'tgme_widget_message_text[^>]*>(.*?)</div>', blk, re.S)
                    if not pid or not txt or pid in seen_set:
                        continue
                    seen_set.add(pid)
                    seen.append(pid)
                    try:
                        age_h = (now_ - datetime.fromisoformat(tm.group(1)).timestamp()) / 3600 if tm else 99
                    except Exception:
                        age_h = 99
                    if age_h > 12:
                        continue
                    q = _tg_lead_query(htmllib.unescape(re.sub(r"<[^>]+>", "\n", re.sub(r"<br\s*/?>", "\n", txt.group(1)))))
                    if q and q not in out[store] and len(out[store]) < TG_LEAD_MAX[store]:
                        out[store].append(q)
                        TG_LEAD_DIAG["leads_" + store] += 1
            except Exception as _te:
                TG_LEAD_DIAG["exc_" + type(_te).__name__] += 1
    rules["tg_leads_seen"] = seen[-400:]
    return out


# V52.72: أسباب الرفض النهائية في مرحلة التحقق (العدّادات المعلوماتية زي fallback_used و mp_ مستثناة).
VERIFY_TERMINAL_REASONS = frozenset({
    "fb_n/a_not_amazon_noon_exact", "fb_n/a_no_store_offer_on_ark", "fb_n/a_price_gap_over_2pct",
    "listing_fb_title_too_short", "own_page_unreachable", "page_unreachable_to_possible",
    "price_increased_since_scan", "cheaper_on_google", "caught_cheaper_on_competitor_live",
    "ark_disc_page_model_mismatch", "ark_disc_not_confirmed", "unverified_discount_rejected",
    "model_avg_to_possible", "strike_only_to_possible", "carried_price_unconfirmed",
    "near_duplicate_suppressed", "low_product_rating", "below_min_price",
})


class RejectCounter(Counter):
    """V52.72: عدّاد أسباب الرفض، وبيعرف كمان أول سبب **نهائي** للمرشح اللي بيتحقق منه دلوقتي.
    السبب الأول النهائي هو اللي بيتحسب في reasons المرحلة الثانية؛ العدّادات المعلوماتية بتتخطى."""
    _ctx = None

    def __setitem__(self, key, value):
        super().__setitem__(key, value)
        c = RejectCounter._ctx
        if isinstance(c, dict) and not c.get("_v_reason") and str(key) in VERIFY_TERMINAL_REASONS:
            c["_v_reason"] = str(key)


MDL_NOOFFER_DIAG: Counter = Counter()   # V52.74: قياس فقط — ليه «مفيش عرض مستقل للموديل»


def measure_no_offer(cand: dict, idx: dict = None) -> None:
    """V52.74 (قياس فقط، مفيش أي تغيير في السلوك أو في معيار التحقق):
    - تغطية فهرسنا: index_missing / index_1store / index_2plus / no_variant_key
    - هل عندنا رد من أرخص فين: ark_no_response / ark_absent / ark_products_no_own
    (ark_no_response = مفيش رد محفوظ — مش دليل إن مفيش طلب: الطلب الفاشل مش بيتحفظ، فده «مفيش رد»
     مش «مطلبش». اللي يفرّق بينهم هو why_* من V52.75: why_request_failed مقابل why_not_compare_cat...)
    (ark_products_no_own = فيه منتجات بس مفيش عرض لمتجرنا ⇒ مطابقة فشلت، مش السوق فاضي)."""
    try:
        vk = str(cand.get("variant_key") or "")
        if not vk:
            MDL_NOOFFER_DIAG["no_variant_key"] += 1
        else:
            rows = (idx or {}).get(vk) or []
            stores = {r[0] for r in rows if r and r[0]}
            if not rows:
                MDL_NOOFFER_DIAG["index_missing"] += 1
            elif len(stores) <= 1:
                MDL_NOOFFER_DIAG["index_1store"] += 1
            else:
                MDL_NOOFFER_DIAG["index_2plus"] += 1
        ckey = str(cand.get("variant_key") or cand.get("search_query") or "")
        res = _ARK_MKT_CACHE.get(ckey)
        if res is None:
            MDL_NOOFFER_DIAG["ark_no_response"] += 1
        elif not (res.get("products") or []):
            MDL_NOOFFER_DIAG["ark_absent"] += 1
        else:
            MDL_NOOFFER_DIAG["ark_products_no_own"] += 1
    except Exception:
        MDL_NOOFFER_DIAG["measure_err"] += 1


VERIFY_DIAG: Counter = Counter()   # V52.71: المرحلة الثانية — من التقييم للتحقق للإرسال، بأرقام بتتجمع


def verify_tally_from_scan(pre_candidates: list, deduped_pool: list, to_verify: list,
                           sent_n: int, deferred_n: int, suppressed_n: int) -> dict:
    """V52.73: نقطة النداء الحقيقية الوحيدة. بتبني القوائم من المرشحين وتنده verify_tally **بأسماء**،
    فالترتيب ما يختلش زي ما حصل في V52.72 (القائمة دخلت مكان العدد ووقّعت التجميع كله)."""
    verdicts = [c.get("_v_verdict") or "rejected" for c in to_verify]
    reasons = [str(c.get("_v_reason") or "unrecorded") for c in to_verify
               if (c.get("_v_verdict") or "rejected") == "rejected"]
    return verify_tally(pre_n=len(pre_candidates), deduped_n=len(deduped_pool),
                        attempted_n=len(to_verify), verdicts=verdicts, sent_n=sent_n,
                        deferred_n=deferred_n, suppressed_n=suppressed_n, reasons=reasons)


def verify_tally(*, pre_n: int, deduped_n: int, attempted_n: int, verdicts: list, sent_n: int,
                 deferred_n: int, suppressed_n: int, reasons: list = None) -> dict:
    """V52.71 (طلب main): فصل «خرج من التجميع» و«خرج بميزانية التحقق» عن «اتجرّب فعلًا»،
    وفصل المُرسل عن المُؤجَّل والمحجوب، عشان قطع الميزانية ما يبانش فشل.
    كل مجموعة تتجمع على أصلها: التقييم = الثلاثة، المحاولات = accepted+rejected+error،
    المقبول = مُرسل+مؤجَّل+محجوب+محتجز."""
    acc = sum(1 for v in verdicts if v == "accepted")
    err = sum(1 for v in verdicts if v == "error")
    rej = max(0, attempted_n - acc - err)
    held = max(0, acc - sent_n - deferred_n - suppressed_n)
    return {
        "grouped_out": max(0, pre_n - deduped_n),
        "budget_cut": max(0, deduped_n - attempted_n),
        "attempted": attempted_n,
        "accepted": acc,
        "rejected": rej,
        "error": err,
        "sent": sent_n,
        "deferred": deferred_n,
        "suppressed": suppressed_n,
        "held": held,
        "reasons": dict(Counter(reasons or [])),
    }


def _out(diag: dict, reason: str, it=None, count_reject: bool = True) -> None:
    """V52.69: سبب نهائي **واحد** لكل منتج اتقيّم — مقام صادق لمقارنة أسباب الرفض.
    العدّاد القديم (reject_reasons) بيفضل زي ما هو: بيعد أكتر من سبب للمنتج الواحد (mp_*, fb/n-a*, fallback_used).
    count_reject=False لما المكان اللي بيتنده منه بيعد السبب في reject_reasons بنفسه (تجنّب العد المزدوج)."""
    if isinstance(it, dict):
        if it.get("_out_done"):
            return
        it["_out_done"] = True
    diag.setdefault("outcome", Counter())[reason] += 1
    if count_reject:
        diag["reject_reasons"][reason] += 1


def outcome_snapshot(diag: dict) -> dict:
    """V52.69: نسخة جاهزة للحفظ — بتقفل unaccounted الأول عشان المقام يطابق الإجمالي."""
    finalize_outcome(diag)
    return dict(diag.get("outcome") or {})


def finalize_outcome(diag: dict) -> int:
    """V52.69: أي منتج اتقيّم ومااتسجلش له سبب نهائي يتحسب unaccounted — المجموع لازم يساوي evaluated دايمًا."""
    ev = safe_int(diag.get("evaluated"))
    got = sum((diag.get("outcome") or {}).values())
    gap = ev - got
    if gap > 0:
        diag.setdefault("outcome", Counter())["unaccounted"] += gap
    elif gap < 0:
        diag.setdefault("outcome", Counter())["overcount"] += -gap
    return gap


DUP_WINDOW_S = 3 * 3600   # V52.67: نافذة التكرار القريب


def dup_brand_token(it: dict) -> str:
    """البراند المطبَّع، ولو مش موجود نأخد أول كلمة حقيقية في العنوان."""
    b = normalize_text(str(it.get("brand") or ""))
    if b:
        return b
    for tok in normalize_text(str(it.get("title") or "")).split():
        if len(tok) >= 3 and tok.isalpha():
            return tok
    return ""


# V52.67b: نسبة تشابه العنوان المطلوبة فوق باقي الشروط. الغرض: إعادة إدراج نفس المنتج، مش تجميع موديلات.
# الأرقام بتتحفظ في التشابه عشان «1 لتر» ما يتطابقش مع «4 لتر».
DUP_TITLE_JACCARD = 0.8


def title_similarity(a: str, b: str) -> float:
    """تشابه Jaccard على كلمات العنوان (بعد التطبيع، والأرقام محفوظة عشان الإصدارات تختلف)."""
    # V52.67b: الأرقام بتتحفظ حتى لو رقم واحد — «1 لتر» مش «4 لتر»
    ta = {t for t in normalize_text(a).split() if len(t) >= 2 or t.isdigit()}
    tb = {t for t in normalize_text(b).split() if len(t) >= 2 or t.isdigit()}
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / float(len(ta | tb))


def near_duplicate(it: dict, sid: str, sent_now: list, state: dict, now: int):
    """V52.67/V52.67b: حارس **إعادة إدراج** — مش حارس تكرار للأزياء.

    الشروط كلها لازم تتحقق مع بعض: نفس المتجر + نفس البراند + نفس السعر الحالي + نفس وسيط المرجع
    + تشابه عنوان ≥ DUP_TITLE_JACCARD. بيرجع العنصر الأصلي لو اتلاقى، أو None.

    تاريخ القرار (20 ديسمبر، main): أول نسخة حجبت 3 حالات، اثنتان منهم كتب مختلفة في سلسلة Dog Man
    بسعر ووسيط واحد (السلسلة مسعّرة بشكل موحد) — فاتضاف شرط تشابه العنوان. والزوج اللي بدأ الفكرة
    (Adidas Adilette Shower مقابل Adilette Flow) اتضح إنه **موديلين مختلفين**، فعدّى صح: الحارس ده
    بيمسك إعادة إدراج لنفس المنتج بعنوان شبه متطابق، و**مش** بديل لخريطة هوية للأزياء.
    ممنوع توسيعه تاني من غير ما نعرض الأزواج على main الأول."""
    price = safe_int(it.get("price"))
    med = safe_int(it.get("ref_price"))
    if price <= 0 or med <= 0:
        return None
    brand = dup_brand_token(it)
    if not brand:
        return None

    def _same(o: dict) -> bool:
        if str(o.get("sid") or "") != str(sid):
            return False
        if safe_int(o.get("price")) != price or safe_int(o.get("ref_price")) != med:
            return False
        if dup_brand_token({"brand": o.get("brand"), "title": o.get("title")}) != brand:
            return False
        # V52.67b: لازم العنوانين يكونوا شبه متطابقين — البراند + السعر + الوسيط لوحدهم كانوا بيحجبوا كتب مختلفة
        # في نفس السلسلة (Dog Man #4 و Lord of the Fleas مقابل A Tale of Two Kitties، كلهم 643/715).
        return title_similarity(str(it.get("title") or ""), str(o.get("title") or "")) >= DUP_TITLE_JACCARD

    for o in (sent_now or []):
        if isinstance(o, dict) and _same(o):
            return o
    for o in (state or {}).values():
        if not isinstance(o, dict):
            continue
        if now - safe_int(o.get("ts")) > DUP_WINDOW_S:
            continue
        if _same({"sid": o.get("sid"), "price": o.get("price"), "ref_price": o.get("ref_price"),
                  "brand": o.get("brand"), "title": o.get("title")}):
            return o
    return None


def carried_price_blocked(cand: dict, own_p: int) -> bool:
    """V52.66: سعر مُرحَّل مايتبعتش بأسعار بديلة (أرخص فين/لقطة/صفحة قائمة) — لازم تأكيد من صفحة المنتج نفسها.
    السعر القديم اللي بيتبعت كأنه «من دقايق» هو أسوأ حاجة ممكن تطلع منه."""
    return bool(cand.get("carried")) and own_p > 0 and bool(
        cand.get("price_via_ark_only") or cand.get("price_via_lowqta") or cand.get("price_via_listing"))


def carry_trim(carry: list, now: int) -> Tuple[list, dict]:
    """V52.64: تنضيف طابور الترحيل — الأقدم من TTL بيتشال (سعره بايت)، والزائد عن سقف اليوم بيتشال من الأقدم."""
    kept: list = []
    dropped_age = 0
    for e in (carry or []):
        if not isinstance(e, dict) or not isinstance(e.get("it"), dict):
            continue
        if now - safe_int(e.get("ts")) > CARRY_TTL_S:
            dropped_age += 1
            continue
        kept.append(e)
    dropped_oldest = max(0, len(kept) - CARRY_MAX)
    if dropped_oldest:
        kept = kept[dropped_oldest:]
    return kept, {"age": dropped_age, "oldest": dropped_oldest}


def carry_inject(rules: dict, items_by_store, now: int, active_sids=None) -> int:
    """V52.64/V52.66: إعادة حقن المُرحَّل في قائمة منتجات متجره — بيتقيّم ويتحقق من جديد بنفس المسار.
    المتجر الموقوف مؤقتًا مالوش دورة تقييم في المسحة دي، فالمُرحَّل بتاعه يفضل في الطابور (مايتحسبش محقون ولا يضيع)."""
    carry = rules.get("send_carry") if isinstance(rules.get("send_carry"), list) else []
    kept, dropped = carry_trim(carry, now)
    active = set(active_sids) if active_sids is not None else None
    n = 0
    rest: list = []
    for e in kept:
        sid = str(e.get("sid") or "")
        it = e.get("it")
        if not sid or not isinstance(it, dict):
            continue
        if active is not None and sid not in active:
            rest.append(e)          # متجر موقوف: يفضل مستني لحد ما يرجع (وTTL هو اللي بيحكم عليه)
            CARRY_DIAG["held_inactive"] += 1
            continue
        try:
            it["carried"] = True
            items_by_store[sid].append(it)
            n += 1
        except Exception:
            CARRY_DIAG["inject_failed"] += 1
    rules["send_carry"] = rest
    CARRY_DIAG["injected"] += n
    CARRY_DIAG["dropped_age"] += dropped["age"]
    CARRY_DIAG["dropped_oldest"] += dropped["oldest"]
    return n


def carry_defer(rules: dict, sid: str, it: dict, now: int) -> bool:
    """V52.64: زيادة عن سقف المسحة بتترحّل للمسحة الجاية (مش بتتشال).
    بترجع False لو العنصر مش قابل للحفظ (JSON) — ساعتها يتشال ويتحسب، أحسن من إن المسحة تقع."""
    # V52.66: وقت الاقتباس الأصلي هو اللي بيتحفظ — إعادة الترحيل ما بتجددش الوقت ولا بتخلي السعر يبان طازة
    _qts = safe_int(it.get("quote_ts")) or now
    it["quote_ts"] = _qts
    try:
        _copy = json.loads(json.dumps(it))
    except Exception:
        return False
    carry = rules.get("send_carry") if isinstance(rules.get("send_carry"), list) else []
    carry.append({"sid": str(sid), "ts": _qts, "it": _copy})
    kept, dropped = carry_trim(carry, now)
    rules["send_carry"] = kept
    CARRY_DIAG["deferred"] += 1
    CARRY_DIAG["dropped_age"] += dropped["age"]
    CARRY_DIAG["dropped_oldest"] += dropped["oldest"]
    return True


def build_dynamic_stores(rules: dict) -> List[dict]:
    run_counter = safe_int(rules.get("run_counter")) + 1
    rules["run_counter"] = run_counter
    cursors = rules.setdefault("page_cursors", {})
    kw_scores = rules.setdefault("keyword_scores", {})

    amz_sorts = ["exact-aware-popularity-rank", "featured", "review-rank", "date-desc-rank"]   # V51.9: + الأحدث (ثبت حيًا: 46 منتجًا بلا أي تقاطع مع featured)
    amz_sort = amz_sorts[run_counter % len(amz_sorts)]
    noon_sort = "sort[by]=popularity&sort[dir]=desc" if run_counter % 2 == 0 else "sort[by]=discount&sort[dir]=desc"

    log(f"🧭 جولة التحقق الصارم #{run_counter} | ترتيب أمازون=({amz_sort}) | نون=({noon_sort.split('&')[0]})")

    # V51.9: الصفحات الأربع لم تعد ثابتة: المؤشر يتقدم كل جولة (برق 1..8، عروض اليوم 1..6) والترتيب يدور بين 4 أنواع. نفس عدد الطلبات.
    # V52.6: قرار الميزانية من ضغط الحجب المقاس في المسحة السابقة (محفوظ في rules)
    _prev_pressure = float(rules.get("amz_block_pressure") or 0.0)
    _amz_tier = str(rules.get("amz_budget_tier") or "normal")
    if _prev_pressure >= AMZ_BUDGET_CRITICAL_PRESSURE:
        _amz_tier = "minimal"
    elif _prev_pressure >= AMZ_BUDGET_HIGH_PRESSURE:
        _amz_tier = "low"
    elif _prev_pressure <= AMZ_BUDGET_LOW_PRESSURE:
        _amz_tier = "normal"
    rules["amz_budget_tier"] = _amz_tier
    _amz_low = (_amz_tier in ("low", "minimal"))
    _amz_min = (_amz_tier == "minimal")
    if _amz_min:
        log(f"🧊 أمازون في وضع الحد الأدنى هذه المسحة (ضغط حجب {_prev_pressure:.1f}) — طلبات قليلة جدًا لحد ما يهدى، ومعيار التحقق كما هو")
    if _amz_low:
        log(f"🧊 ميزانية أمازون مخفّضة هذه المسحة (ضغط الحجب {_prev_pressure:.1f} حجب لكل صفحة ناجحة) — طلبات أقل، ومعيار التحقق كما هو")

    _lp1, _lp2 = _next_page_bounded(cursors, "amz_lightning_pg", max_page=8)
    _tp1, _tp2 = _next_page_bounded(cursors, "amz_today_pg", max_page=6)
    amazon_urls: List[Tuple[str, str, str]] = [
        (f"https://www.amazon.eg/s?rh=p_n_deal_type%3A26901099031&page={_lp1}&language=ar_AE", "GEN", "amz_lightning"),
        (f"https://www.amazon.eg/s?rh=p_n_deal_type%3A26901098031&s={amz_sort}&page={_tp1}&language=ar_AE", "GEN", "amz_today_deals"),
    ]
    if not _amz_low:
        amazon_urls += [
            (f"https://www.amazon.eg/s?rh=p_n_deal_type%3A26901099031&page={_lp2}&language=ar_AE", "GEN", "amz_lightning"),
            (f"https://www.amazon.eg/s?rh=p_n_deal_type%3A26901098031&s={amz_sort}&page={_tp2}&language=ar_AE", "GEN", "amz_today_deals"),
        ]

    # V52.77 (تحليل 23 ديسمبر): ميزانية صفحات أمازون تروح للصفحات اللي بترجّع فعلًا.
    # القياس: شهر كامل (25 نوفمبر - 23 ديسمبر، 968,340 منتجًا)، تنبيه لكل 1,000 منتج:
    #   PERF 3.2 | FASH 2.8 | GROC 2.0 | WATCH 1.9 | LAP 1.3 | APPL 1.3 | TOOLS 1.0 | MOB 0.7 | TV 0.6
    # وصفحتان رجّعتا صفر منتج في 435 محاولة (amz_appl_wf 225 محاولة/0 منتج، amz_watch_wf 210/0) فاتشالتا.
    # الترتيب بقى بالأعلى عائدًا أولًا، فوضع «الحد الأدنى» (3 صفحات) ياخد بيرفيوم/فاشن/بقالة
    # بدل إلكترونيات/كمبيوتر/مطبخ — نفس عدد الطلبات بالظبط، صفحات مختلفة.
    amz_cat_bases = [
        ("amz_perf_wf", "https://www.amazon.eg/s?i=beauty&rh=p_n_deal_type%3A26901098031", "PERF"),
        ("amz_fash_wf", "https://www.amazon.eg/s?i=fashion&rh=p_n_deal_type%3A26901098031", "FASH"),
        ("amz_groc_wf", "https://www.amazon.eg/s?i=grocery&rh=p_n_deal_type%3A26901098031", "GROC"),
        ("amz_kit_wf", "https://www.amazon.eg/s?i=kitchen&rh=p_n_deal_type%3A26901098031", "APPL"),
        ("amz_tools_wf", "https://www.amazon.eg/s?i=hi&rh=p_n_deal_type%3A26901098031", "TOOLS"),
        ("amz_comp_wf", "https://www.amazon.eg/s?i=computers&rh=p_n_deal_type%3A26901098031", "LAP"),
        ("amz_elec_wf", "https://www.amazon.eg/s?i=electronics&rh=p_n_deal_type%3A26901098031", "MOB")
    ]
    for _ci, (c_key, base_u, cat_code) in enumerate(amz_cat_bases):
        if _amz_min and _ci >= 3:
            continue
        p1, p2 = _next_page_bounded(cursors, c_key, max_page=12)   # V51.6: كان 7
        amazon_urls.append((f"{base_u}&s={amz_sort}&page={p1}&language=ar_AE", cat_code, c_key))
        # V52.6: الصفحة الثانية تُترك في وضع الضغط العالي — V52.77: إلا لأعلى قسمين عائدًا،
        # بدل الصفحتين الميتتين اللي اتشالوا. عدد صفحات الأقسام زي ما هو: 3 / 9 / 14.
        if (not _amz_low) or ((not _amz_min) and _ci < AMZ_LOW_SECOND_PAGES):
            amazon_urls.append((f"{base_u}&s=featured&page={p2}&language=ar_AE", cat_code, c_key))

    # V52.78: الطبقة الموسمية بتدفع من صفحات الكلمات المفتاحية (كلمة واحدة أقل لكل قسم وقت الموسم)،
    # فمجموع طلبات أمازون+نون ما يزيدش. لما الموسم يقفل، الكلمة ترجع لوحدها — مفيش صفحة ميتة تفضل ورا.
    _seasonal = _seasonal_active()
    SEASONAL_DIAG["active" if _seasonal else "off"] += 1
    _kw_count = 1 if _amz_min else (2 if _amz_low else 3)
    if _seasonal and not _amz_min:
        _kw_count -= 1
    if _seasonal and _amz_min:
        SEASONAL_DIAG["off_minimal"] += 1
    _kw_items = list(SINGLE_KEYWORD_POOLS.items())
    if _amz_min:
        _kw_items = _kw_items[:2]
    for cat_code, kw_pool in _kw_items:
        chosen_kws = _select_evolving_keywords(kw_pool, kw_scores, count=_kw_count, run_counter=run_counter)
        for kw in chosen_kws:
            enc_kw = urllib.parse.quote_plus(kw)
            _kpg = (safe_int(cursors.get("kwp_" + kw), default=0) % 3) + 1   # V51.9: كل مرة يُستخدم فيها المصطلح يفتح صفحة مختلفة (1..3)
            cursors["kwp_" + kw] = _kpg
            amazon_urls.append((f"https://www.amazon.eg/s?k={enc_kw}&rh=p_n_pct-off-with-tax%3A10-&s={amz_sort}&page={_kpg}&language=ar_AE", cat_code, kw))

    # V52.9: مصدر اكتشاف للتابلت — بحث «ipad» بنفس فلتر 10% ونفس الترتيب المتغيّر، والصفحة تدور 1..3 (طلب واحد لكل مسحة)
    _ipad_pg = (safe_int(cursors.get("kwp_ipad"), default=0) % 3) + 1
    cursors["kwp_ipad"] = _ipad_pg
    # V52.16: بحث «ipad» وحده كان يرجّع جرابات وأقلام. «ipad 128gb» يُرجّع أجهزة iPad فعلية (بروب: A16 128GB بأسعار 26,888-28,500).
    # V52.19: مصدر التابلت صار يستخدم ترتيب الصلة الثابت بدل الترتيب المتغيّر: بنفس الطلب الواحد، ترتيب الصلة
    # أظهر تابلت حقيقية في كل مرة قاسيناه (A16 128GB)، بينما الترتيب المتغيّر أعاد صفحة جرابات (4 مطابقات بمتوسط 1,232).
    # الفحص اليومي للتابلت يحتاج رؤية نفس الإعلان كل مسحة لتتراكم له 3 أيام رصد، فالترتيب الثابت يخدم ذلك.
    if not _amz_min:
        amazon_urls.append((f"https://www.amazon.eg/s?k=ipad+128gb&rh=p_n_pct-off-with-tax%3A10-&s=exact-aware-popularity-rank&page={_ipad_pg}&language=ar_AE", "MOB", "amz_ipad"))

    # V52.78: صفحات البحث الموسمية على أمازون — نفس فلتر 10% ونفس الترتيب المتغيّر، الصفحة تدور 1..3.
    # التاج ثابت لكل استعلام (برقمه) فالعائد لكل استعلام يبان لوحده في AMZ_PAGE_DIAG (items|/ok|/sent|).
    if _seasonal and not _amz_min:
        _n_seas_amz = SEASONAL_AMZ_PAGES if not _amz_low else max(1, SEASONAL_AMZ_PAGES // 2)
        for _si in range(min(_n_seas_amz, len(SEASONAL_QUERIES))):
            _qi = (_si + run_counter) % len(SEASONAL_QUERIES)
            _q, _qc = SEASONAL_QUERIES[_qi]
            _skey = f"seas_amz_{_qi}"
            _spg = (safe_int(cursors.get(_skey), default=0) % 3) + 1
            cursors[_skey] = _spg
            amazon_urls.append((f"https://www.amazon.eg/s?k={urllib.parse.quote_plus(_q)}&rh=p_n_pct-off-with-tax%3A10-&s={amz_sort}&page={_spg}&language=ar_AE", _qc, _skey))
            SEASONAL_DIAG["amz_page"] += 1

    try:
        _leads = _tg_leads(rules)
    except Exception:
        _leads = {"amazon": [], "noon": []}
    for _q in _leads["amazon"]:
        amazon_urls.append((f"https://www.amazon.eg/s?k={urllib.parse.quote_plus(_q)}&language=ar_AE", "GEN", "tg_lead"))

    if AMZ_LAPTOP:
        amazon_urls = amazon_urls[:AMZ_LAPTOP_LIST_PAGES]

    _nd1, _nd2 = _next_page_bounded(cursors, "noon_deals_pg", max_page=6)
    noon_urls: List[Tuple[str, str, str]] = [
        (f"https://www.noon.com/egypt-ar/deals/?limit=50&page={_nd1}", "GEN", "noon_deals"),
        (f"https://www.noon.com/egypt-ar/deals/?limit=50&page={_nd2}", "GEN", "noon_deals"),
        ("https://www.noon.com/egypt-ar/yellow-friday/?limit=50&page=1", "GEN", "noon_yf"),
    ]
    _noon_extra_cats = [
        ("noon_tab", "https://www.noon.com/egypt-ar/search/?q=tablet", "MOB"),
        ("noon_audio", "https://www.noon.com/egypt-ar/search/?q=headphones", "MOB"),
        ("noon_game", "https://www.noon.com/egypt-ar/search/?q=playstation", "GEN"),
        ("noon_care", "https://www.noon.com/egypt-ar/search/?q=skincare", "PERF"),
        ("noon_baby", "https://www.noon.com/egypt-ar/search/?q=diapers", "GROC"),
        ("noon_sport", "https://www.noon.com/egypt-ar/search/?q=sneakers", "FASH"),
        ("noon_auto", "https://www.noon.com/egypt-ar/search/?q=car+accessories", "TOOLS"),
    ]
    _ne_key, _ne_url, _ne_cat = _noon_extra_cats[run_counter % len(_noon_extra_cats)]
    _ne_pg = (safe_int(cursors.get(_ne_key), default=0) % 4) + 1
    cursors[_ne_key] = _ne_pg
    noon_urls.append((f"{_ne_url}&{noon_sort}&limit=50&page={_ne_pg}", _ne_cat, _ne_key))
    for _q in _leads["noon"]:
        noon_urls.append((f"https://www.noon.com/egypt-ar/search/?q={urllib.parse.quote_plus(_q)}&limit=24", "GEN", "tg_lead"))
    noon_cat_bases = [
        ("noon_mob", "https://www.noon.com/egypt-ar/electronics-and-mobiles/mobiles-and-accessories/mobiles-20905/", "MOB"),
        ("noon_lap", "https://www.noon.com/egypt-ar/electronics-and-mobiles/computers-and-accessories/laptops-16014/", "LAP"),
        ("noon_tv", "https://www.noon.com/egypt-ar/electronics-and-mobiles/television-and-video/televisions/", "TV"),
        ("noon_appl", "https://www.noon.com/egypt-ar/appliances/", "APPL"),
        ("noon_kit", "https://www.noon.com/egypt-ar/home-and-kitchen/", "APPL"),
        ("noon_groc", "https://www.noon.com/egypt-ar/grocery/", "GROC"),
        ("noon_perf", "https://www.noon.com/egypt-ar/beauty-and-health/fragrance/", "PERF"),
        ("noon_watch", "https://www.noon.com/egypt-ar/watches/", "WATCH"),
        ("noon_fash", "https://www.noon.com/egypt-ar/fashion/", "FASH"),
        ("noon_tools", "https://www.noon.com/egypt-ar/tools-and-home-improvement/", "TOOLS")
    ]
    # V52.59 (قرار main 18 ديسمبر): تجربة التقطير/العمق اتوقفت نهائيًا بعد 7 ساعات بلا إشارة قابلة للنسبة.
    # المسح دايمًا على خط الأساس. حارس EXP_AUDIT بيفضل موجود لأي تجربة مستقبلية.
    rules["exp_mode"] = "baseline"
    rules["depth_boost"] = False
    rules["exp_depth_req"] = False
    rules["exp_depth_applied"] = False
    for c_key, base_u, cat_code in noon_cat_bases:
        p1, p2 = _next_page_bounded(cursors, c_key, max_page=7)
        noon_urls.append((f"{base_u}?{noon_sort}&limit=50&page={p1}", cat_code, c_key))
        noon_urls.append((f"{base_u}?sort[by]=popularity&sort[dir]=desc&limit=50&page={p2}", cat_code, c_key))

    # V52.78: صفحات البحث الموسمية على نون — نفس شكل بحث نون اللي شغال في مسار الأدلة (search/?q=).
    if _seasonal and not _amz_min:
        _n_seas_noon = SEASONAL_NOON_PAGES if not _amz_low else max(1, SEASONAL_NOON_PAGES // 2)
        for _si in range(min(_n_seas_noon, len(SEASONAL_QUERIES))):
            _qi = (_si + run_counter + 3) % len(SEASONAL_QUERIES)
            _q, _qc = SEASONAL_QUERIES[_qi]
            noon_urls.append((f"https://www.noon.com/egypt-ar/search/?q={urllib.parse.quote_plus(_q)}&limit=24", _qc, f"seas_noon_{_qi}"))
            SEASONAL_DIAG["noon_page"] += 1

    p_jm1, p_jm2 = _next_page_bounded(cursors, "store_jumia", max_page=5)
    jumia_urls: List[Tuple[str, str, str]] = [
        (f"https://www.jumia.com.eg/ar/flash-sales/?page={p_jm1}", "GEN", "jum_flash"),
        (f"https://www.jumia.com.eg/ar/mlp-black-friday/?page={p_jm1}", "GEN", "jum_bf"),
        (f"https://www.jumia.com.eg/ar/phones-tablets/?sort=popularity&page={p_jm1}", "MOB", "jum_mob"),
        (f"https://www.jumia.com.eg/ar/computing/?sort=popularity&page={p_jm2}", "LAP", "jum_lap"),
        (f"https://www.jumia.com.eg/ar/home-office-appliances/?sort=popularity&page={p_jm1}", "APPL", "jum_appl"),
        (f"https://www.jumia.com.eg/ar/groceries/?sort=popularity&page={p_jm2}", "GROC", "jum_groc"),
        (f"https://www.jumia.com.eg/ar/health-beauty/?sort=popularity&page={p_jm1}", "PERF", "jum_perf"),
        ("https://www.jumia.com.eg/ar/watches-sunglasses/?sort=popularity&page=1", "WATCH", "jum_watch"),
        ("https://www.jumia.com.eg/ar/home-improvement-tools/?sort=popularity&page=1", "TOOLS", "jum_tools")
    ]
    # V52.15: جوميا محجوب على السيرفر السحابي — 84 محاولة محجوبة مقابل صفحة واحدة ناجحة في المسحة الواحدة.
    # نحاول صفحة واحدة فقط كل خمس مسحات بدل تسع صفحات كل مسحة: يبقى حياً ويلتقط تلقائياً لو رُفع الحجب،
    # ولا نضيّع طلبات على حجب مؤكد. الطلبات الموفَّرة لا تُحوَّل إلى أمازون (الحجب هناك هو القيد أصلاً).
    # العدّاد يبقى دائماً بين 1 و5 (تحميل page_cursors يرفض القيم خارج 1..14، فلو تجاوزناها لعاد صفراً)
    _jm_scan = (safe_int(cursors.get("jumia_scan"), default=0) % 5) + 1
    cursors["jumia_scan"] = _jm_scan
    if _jm_scan == 5:
        _jm_rot = (safe_int(cursors.get("jumia_rot"), default=0) % len(jumia_urls)) + 1
        cursors["jumia_rot"] = _jm_rot
        jumia_urls = [jumia_urls[_jm_rot - 1]]
    else:
        jumia_urls = []

    p_cs1, p_cs2 = _next_page_bounded(cursors, "store_cairosales", max_page=5)
    p_2b1, p_2b2 = _next_page_bounded(cursors, "store_2b", max_page=7)
    p_ran1, p_ran2 = _next_page_bounded(cursors, "store_raneen", max_page=7)
    p_drm1, p_drm2 = _next_page_bounded(cursors, "store_dream", max_page=7)

    # V52.63 (قرار main 19 ديسمبر): وزن الساعات اتشال نهائيًا — ميزانية أمازون بتحكمها درجة الضغط المقاسة وحدها.
    # القياس: 24 ساعة على عدد التنبيهات، نسبة النجاح، والمنتجات في كل مسحة.
    rules["amz_hour_mode"] = "uniform"
    AMZ_HOUR_DIAG["uniform"] += 1
    AMZ_HOUR_DIAG["tier|" + _amz_tier] += 1
    AMZ_HOUR_DIAG["urls_after"] += len(amazon_urls)
    log(f"🕒 ميزانية أمازون موحّدة (الساعة {_cairo_hour():02d}) — ضغط {_prev_pressure:.1f} → {_amz_tier} — {len(amazon_urls)} رابط")

    return [
        {"id": "amazon", "name": "أمازون مصر (Amazon)", "domain": "https://www.amazon.eg", "type": "amazon", "max_deals": MAX_DEALS_AMAZON, "urls": amazon_urls},
        {"id": "noon", "name": "نون مصر (Noon)", "domain": "https://www.noon.com", "type": "noon", "max_deals": MAX_DEALS_NOON, "urls": noon_urls},
        {"id": "jumia", "name": "جوميا مصر (Jumia)", "domain": "https://www.jumia.com.eg", "type": "jumia", "max_deals": MAX_DEALS_JUMIA, "urls": jumia_urls},
        {
            "id": "2b", "name": "2B Egypt", "domain": "https://2b.com.eg", "type": "general", "max_deals": MAX_DEALS_OTHER,
            "urls": [
                (f"https://2b.com.eg/ar/deals.html?p={p_2b1}", "GEN", "2b_deals"),
                (f"https://2b.com.eg/ar/deals.html?p={p_2b2}", "GEN", "2b_deals"),
                (f"https://2b.com.eg/ar/mobiles-tablets.html?p={p_2b1}", "MOB", "2b_mob"),
                (f"https://2b.com.eg/ar/computers.html?p={p_2b1}", "LAP", "2b_lap"),
                (f"https://2b.com.eg/ar/tvs.html?p={p_2b1}", "TV", "2b_tv"),
                (f"https://2b.com.eg/ar/home-appliances.html?p={p_2b2}", "APPL", "2b_appl")
            ]
        },
        {
            "id": "raneen", "name": "رنين (Raneen)", "domain": "https://www.raneen.com", "type": "general", "max_deals": MAX_DEALS_OTHER,
            "urls": [
                (f"https://www.raneen.com/ar/deals?p={p_ran1}", "APPL", "ran_deals"),
                (f"https://www.raneen.com/ar/deals?p={p_ran2}", "APPL", "ran_deals"),
                ("https://www.raneen.com/ar/deals/appliances-electronics-offers", "APPL", "ran_elec"),
                ("https://www.raneen.com/ar/deals/home-kitchen-offers", "APPL", "ran_kit")
            ]
        },
        {
            "id": "cairosales", "name": "كايرو سيلز (Cairo Sales)", "domain": "https://cairosales.com", "type": "general", "max_deals": MAX_DEALS_OTHER,
            "urls": [
                (f"https://cairosales.com/tv.html?p={p_cs1}", "TV", "cs_tv"),
                (f"https://cairosales.com/home-appliances.html?p={p_cs1}", "APPL", "cs_appl"),
                (f"https://cairosales.com/small-appliances.html?p={p_cs2}", "APPL", "cs_small"),
                (f"https://cairosales.com/mobiles.html?p={p_cs2}", "MOB", "cs_mob"),
                (f"https://cairosales.com/computers.html?p={p_cs1}", "LAP", "cs_lap")
            ]
        },
        {
            "id": "dream2000", "name": "دريم 2000 (Dream 2000)", "domain": "https://dream2000.com", "type": "general", "max_deals": MAX_DEALS_OTHER,
            "urls": [
                (f"https://dream2000.com/mobiles.html?p={p_drm1}", "MOB", "drm_mob"),
                (f"https://dream2000.com/mobiles.html?p={p_drm2}", "MOB", "drm_mob"),
                (f"https://dream2000.com/home-appliances.html?p={p_drm1}", "APPL", "drm_appl"),
                (f"https://dream2000.com/laptops-and-ipads.html?p={p_drm1}", "LAP", "drm_lap")
            ]
        }
    ]


# ================= دالة العامل المتوازي =================

def _fetch_and_extract_task(
    task: Tuple[dict, str, str, str],
    custom_blocked: Set[str],
    custom_bigrams: Set[str]
) -> Tuple[str, bool, List[dict]]:
    st, url, hint_cat, kw_tag = task
    sid, sname, stype = st["id"], st["name"], st["type"]
    is_amz = (stype == "amazon")

    # V52.39: لو المتجر حجب 5 صفحات ورا بعض في نفس المسحة، منكملش نضرب عليه — الطلبات الفاشلة
    # بتكلّف وقت حقيقي (فاصل 4 ثواني لأمازون) وما بترجّعش حاجة.
    if FETCH_FAIL[sid]["consec_block"] >= 5:
        FETCH_FAIL[sid]["skipped_after_blocks"] += 1
        return (sid, False, [])
    FETCH_FAIL[sid]["pages_tried"] += 1   # V52.6: صفحات القوائم المطلوبة (لقياس ضغط الحجب)
    _amz_tag = str(kw_tag or "")
    if is_amz and _amz_tag:
        AMZ_PAGE_DIAG["tried|" + _amz_tag] += 1
    html_txt, via_proxy = smart_fetch(url, sid, is_amazon=is_amz)
    if not html_txt and sid not in ("jumia", "amazon", "noon"):
        # حجب متقطع (403/مهلة): محاولة ثانية بعد انتظار عشوائي
        time.sleep(random.uniform(5, 10))
        html_txt, via_proxy = smart_fetch(url, sid, is_amazon=is_amz)
    if not html_txt:
        FETCH_FAIL[sid]["consec_block"] += 1
        return (sid, False, [])
    FETCH_FAIL[sid]["consec_block"] = 0
    FETCH_FAIL[sid]["pages_ok"] += 1
    if is_amz and _amz_tag:
        AMZ_PAGE_DIAG["ok|" + _amz_tag] += 1

    if is_amz:
        ext = extract_amazon_items(html_txt, custom_blocked, custom_bigrams, hint_cat=hint_cat, kw_tag=kw_tag)
    elif stype == "noon":
        ext = extract_noon_items(html_txt, custom_blocked, custom_bigrams, hint_cat=hint_cat, kw_tag=kw_tag)
    elif stype == "jumia":
        ext = extract_jumia_items(html_txt, custom_blocked, custom_bigrams, hint_cat=hint_cat, kw_tag=kw_tag)
    elif stype == "carrefour":
        ext = extract_carrefour_items(html_txt, custom_blocked, custom_bigrams, hint_cat=hint_cat, kw_tag=kw_tag)
    else:
        ext = extract_general_items(html_txt, st["domain"], custom_blocked, custom_bigrams, hint_cat=hint_cat, kw_tag=kw_tag)

    for item in ext:
        item["via_proxy"] = via_proxy
        item["store"] = sname
        item["canonical_seller"] = get_canonical_store_id(sname)
        item["sid"] = sid
        ident = analyze_product_identity(item["title"], hint_cat=item.get("hint_cat", ""))
        item["sig"] = ident["sig"]
        item["lookup_keys"] = ident["lookup_keys"]
        item["variant_key"] = ident["variant_key"]
        item["search_query"] = ident["search_query"]
        item["core_tokens"] = ident["core_tokens"]
        item["specs"] = ident["specs"]
        item["exact_model"] = ident["exact_model"]
        item["brand"] = ident["brand"]
        item["category"] = ident["category"]

    if is_amz and _amz_tag:
        AMZ_PAGE_DIAG["items|" + _amz_tag] += len(ext)
    if stype == "noon" and str(kw_tag or "").startswith("seas_"):
        SEASONAL_DIAG["noon_items"] += len(ext)
    return (sid, True, ext)


# ================= الحلقة التنفيذية الرئيسية =================

# V50.5: قائمة المتابعة — منتجات يبحث عنها المستخدم + حد سعر. الإعداد كله من سرّ WATCHLIST (JSON) فلا شيء شخصي في المستودع العلني.
# المنطق: العنوان يطابق كل مجموعات الكلمات (all) ولا يحتوي أي كلمة استبعاد (none)، والسعر ضمن min/max، وإن وُجد drop_pct يجب أن يكون
# السعر أقل من وسيط 30 يوماً لنفس الرابط بهذه النسبة (3+ أيام رصد). لا يُرسل شيء قبل إعادة فحص صفحة المتجر نفسها (حجب = غير مؤكد = لا إرسال).
WATCH_MAX_PER_RUN = 6
# V52.28 (قرار المستخدم 13 ديسمبر، تنفيذ 14 ديسمبر): قاعدة واحدة لكل المنتجات بدل قوائم منفصلة
WL_ALL_MIN = 500      # أرضية واحدة لكل المنتجات (جنيه)
WL_ALL_DROP = 7       # نسبة الهبوط المطلوبة عن وسيط سعرنا لنفس المنتج
WATCH_DIAG: Counter = Counter()


def _wl_norm(s: str) -> str:
    s = (s or "").lower()
    for a, b in (("أ", "ا"), ("إ", "ا"), ("آ", "ا"), ("ة", "ه"), ("ى", "ي"), ("،", " "), ("٫", "."), ("١", "1"), ("٢", "2"), ("٥", "5")):
        s = s.replace(a, b)
    # V52.17: أمازون تكتب «اي باد» مفصولة، وقواعد المتابعة فيها «ايباد» موصولة، فكانت التابلت الحقيقية
    # لا تطابق أبداً بينما الجرابات (بعنوان لاتيني iPad) تطابق. توحيد الإملاء هنا فقط — لا يغيّر أي كلمة موديل
    # ولا الأرضية ولا العتبة، ولا يوسّع نطاق الموديلات: هو إصلاح إملائي داخل المطابقة نفسها.
    s = s.replace("اي باد", "ايباد").replace("ايباد", "ايباد")
    return s


def _wl_load() -> List[dict]:
    raw = os.environ.get("WATCHLIST", "").strip()
    if not raw:
        return []
    try:
        data = json.loads(raw)
        return [w for w in data if isinstance(w, dict) and w.get("name") and isinstance(w.get("all"), list)] if isinstance(data, list) else []
    except Exception:
        return []


def _wl_match_detail(w: dict, title_n: str) -> Tuple[bool, int, bool]:
    """V52.22: قياس فقط — يرجع (هل طابقت؟، رقم أول مجموعة شروط فشلت أو -1، هل أوقفتها قائمة الاستبعاد؟).
    الأرقام فقط تُسجَّل في stats.json، ولا يُكتب أي محتوى من قواعد المتابعة."""
    for i, grp in enumerate(w.get("all", [])):
        alts = grp if isinstance(grp, list) else [grp]
        if not any(_wl_norm(str(a)) in title_n for a in alts):
            return (False, i, False)
    if any(_wl_norm(str(n)) in title_n for n in w.get("none", [])):
        return (False, -1, True)
    return (True, -1, False)


def _wl_match(w: dict, title_n: str) -> bool:
    return _wl_match_detail(w, title_n)[0]


def _watchlist_run(items: List[dict], history: dict, state: dict, rules: dict, now: int) -> int:
    if SAT:
        return 0
    wl = _wl_load()
    # V52.28: قاعدة «كل المنتجات» مبنية في الكود لا في السرّ، فتفضل شغالة مهما كانت قوائمه الخاصة.
    # أي منتج من 500 جنيه وطالع، أقل من وسيط سعره عندنا بـ7% أو أكتر، وعنده 3 أيام رصد على الأقل.
    if not any(str(w.get("id")) == "all" for w in wl):
        wl = list(wl) + [{"id": "all", "name": "كل المنتجات", "all": [], "none": [], "min": WL_ALL_MIN, "drop_pct": WL_ALL_DROP}]
    WATCH_DIAG["configured"] = len(wl)   # V51.2: يظهر في stats.json للتأكد أن السرّ محمَّل والمنطق يعمل
    WATCH_DIAG["scanned"] = len(items)
    if not wl:
        return 0
    cands: List[Tuple[float, dict, dict]] = []
    seen_links: Set[str] = set()
    for it in items:
        try:
            p = safe_int(it.get("price"))
            link = str(it.get("link") or "")
            if p <= 0 or not link.startswith("http") or it.get("via_proxy"):
                # V52.21: قياس فقط — كم سلعة يستبعدها فحص المتابعة لأنها جاءت من صفحة بروكسي/كاش (قد تكون قديمة).
                if it.get("via_proxy"):
                    WATCH_DIAG["skipped_proxy"] += 1
                continue
            tn = _wl_norm(str(it.get("title") or ""))
            clean = link.split("?")[0].rstrip("/").lower()
            if clean in seen_links:
                continue
            if "ايباد" in tn or "ipad" in tn:
                WATCH_DIAG["ipadish"] += 1   # V52.22: قياس فقط — كم سلعة تابلت مرّت على الفحص أصلاً
            for w in wl:
                _ok_, _gi_, _nx_ = _wl_match_detail(w, tn)
                if not _ok_:
                    _wid0 = str(w.get("id", "w"))
                    if _nx_:
                        WATCH_DIAG["wl_excl_" + _wid0] += 1
                    else:
                        WATCH_DIAG[f"wl_g{_gi_}_" + _wid0] += 1
                        # V52.23: قياس فقط على عنوان السلعة — هل فيه كلمة iPad بحروف لاتينية أم لا.
                        # الغرض: التمييز بين «شرط ثانٍ يحتاج كلمة بأحرف لاتينية» و«شرط ثانٍ يحتاج كلمة موديل أخرى».
                        if _wid0 == "ipad" and _gi_ == 1:
                            WATCH_DIAG["g1_latin" if "ipad" in tn else "g1_nolatin"] += 1
                    continue
                # V52.12: قياس فقط — فصل العدّادات لكل قائمة متابعة على حدة (المطابقات، تحت الأرضية، فوق السقف)
                # لأن العدّاد المشترك out_of_price_range كان يخلط بين الأرضية والسقف ولا يفرّق بين قائمة وأخرى.
                _wid = str(w.get("id", "w"))
                if _wid == "ipad":
                    WATCH_DIAG["m_latin" if "ipad" in tn else "m_nolatin"] += 1
                WATCH_DIAG["matched_" + _wid] += 1
                WATCH_DIAG["psum_" + _wid] += p
                mn, mx = safe_int(w.get("min")), safe_int(w.get("max"))
                if (mn and p < mn) or (mx and p > mx):
                    WATCH_DIAG["out_of_price_range"] += 1
                    if mn and p < mn:
                        WATCH_DIAG["below_floor_" + _wid] += 1
                    elif mx and p > mx:
                        WATCH_DIAG["above_max_" + _wid] += 1
                    continue
                hs = {}
                med = 0
                if safe_int(w.get("drop_pct")) > 0:
                    hs = record_and_analyze_history(history, state, rules, hashlib.md5(clean.encode()).hexdigest()[:16], clean, p, now, allow_write=False)
                    med, od = safe_int(hs.get("median_30d")), safe_int(hs.get("obs_days_30d"))
                    if med <= 0 or od < 3:
                        WATCH_DIAG["no_history_yet"] += 1
                        WATCH_DIAG["no_history_" + _wid] += 1
                        continue
                    # V52.10: قياس فقط — توزيع الهبوط الفعلي عن وسيط 30 يوماً لكل مطابقة لها تاريخ كافٍ،
                    # حتى نعرف كم مطابقة كانت ستمرّ عند كل عتبة (3/5/7/10%). لا يغيّر أي قرار.
                    _act_drop = (med - p) * 100.0 / med
                    if _act_drop < 3:
                        WATCH_DIAG["drop_lt3"] += 1
                        WATCH_DIAG["drop_lt3_" + _wid] += 1
                    elif _act_drop < 5:
                        WATCH_DIAG["drop_3to5"] += 1
                        WATCH_DIAG["drop_3to5_" + _wid] += 1
                    elif _act_drop < 7:
                        WATCH_DIAG["drop_5to7"] += 1
                        WATCH_DIAG["drop_5to7_" + _wid] += 1
                    elif _act_drop < 10:
                        WATCH_DIAG["drop_7to10"] += 1
                        WATCH_DIAG["drop_7to10_" + _wid] += 1
                    else:
                        WATCH_DIAG["drop_ge10"] += 1
                        WATCH_DIAG["drop_ge10_" + _wid] += 1
                    if p > med * (1 - safe_int(w.get("drop_pct")) / 100.0):
                        WATCH_DIAG["drop_too_small"] += 1
                        WATCH_DIAG["drop_too_small_" + _wid] += 1
                        continue
                    # V52.12: عدد المطابقات التي تمرّ عتبة الهبوط الخاصة بهذه القائمة نفسها (measurement only)
                    WATCH_DIAG["pass_drop_" + _wid] += 1
                wh = "w" + hashlib.md5(clean.encode()).hexdigest()[:15]
                prev = state.get(wh)
                if prev and p >= safe_int(prev.get("price")) * REALERT_MIN_EXTRA_DROP_RATIO:
                    WATCH_DIAG["recently_alerted"] += 1
                    WATCH_DIAG["recently_alerted_" + _wid] += 1
                    continue
                if state.get(hashlib.md5(clean.encode()).hexdigest()[:16]):
                    WATCH_DIAG["already_sent_as_deal"] += 1
                    WATCH_DIAG["already_sent_" + _wid] += 1
                    continue
                # V52.28: قوائمه الخاصة أولاً دائمًا (أسبقية −1)، وبعدها «كل المنتجات» بترتيب أكبر هبوط أولاً
                if _wid == "all":
                    score = (p / med) if med > 0 else 0.5
                else:
                    score = ((p / mx) if mx else 0.5) - 1.0
                cands.append((score, it, {"w": w, "wh": wh, "clean": clean, "hs": hs}))
                seen_links.add(clean)
                break
        except Exception:
            continue
    cands.sort(key=lambda x: x[0])
    sent = 0
    # V52.30: بعد ما دخلت قاعدة «كل المنتجات»، أول ١٢ مرشح بقوا كلهم من متاجر بتحجب الفحص (2B/رنين)،
    # فالمسحة كانت بتحاول ١٢ مرة كلهم غير مؤكدين وما ترسلش حاجة أبدًا. الحل: نجرب ٣٠ مرشح بدل ١٢،
    # وأول ما متجر يفشل في التحقق نتخطى باقي مرشحيه في نفس المسحة — فنوصل للمتاجر اللي بترد فعلًا.
    _dead_stores: Set[str] = set()
    attempts = 0
    for _s, it, meta in cands[:30]:
        if sent >= WATCH_MAX_PER_RUN:
            break
        w = meta["w"]
        _st = str(it.get("store", ""))
        if _st and _st in _dead_stores:
            WATCH_DIAG["skipped_dead_store"] += 1
            continue
        probe = dict(it)
        probe["clean_link"] = meta["clean"]
        attempts += 1
        own_p, _old = recheck_own_prices(probe)
        if own_p <= 0:
            WATCH_DIAG["own_page_unreachable"] += 1
            if _st:
                _dead_stores.add(_st)
            continue
        mx = safe_int(w.get("max"))
        if own_p > safe_int(it["price"]) * 1.03 or (mx and own_p > mx):
            WATCH_DIAG["price_changed_on_page"] += 1
            continue
        price = own_p
        hs = meta["hs"]
        _is_all = str(w.get("id")) == "all"
        lines = [f"🎯 <b>{'انخفاض سعر' if _is_all else 'قائمة المتابعة'} — {htmllib.escape(str(it.get('store', '')))}</b>",
                 f"📦 {htmllib.escape(str(it['title']))}",
                 f"💰 السعر الآن (مؤكد من صفحة المتجر): <b>{price:,} ج.م</b>"]
        if mx:
            lines.append(f"📏 تحت حدك: {mx:,} ج.م")
        if hs and safe_int(hs.get("median_30d")) > price:
            lines.append(f"📉 وسيط آخر 30 يوم ({safe_int(hs.get('obs_days_30d'))} أيام رصد): {safe_int(hs.get('median_30d')):,} ج.م (نزل {round((safe_int(hs['median_30d']) - price) * 100 / safe_int(hs['median_30d']))}%)")
        if _is_all:
            lines.append("⚠️ <i>انخفاض عن وسيط سجل أسعارنا لنفس المنتج (٣ أيام رصد أو أكتر). مش مقارنة بمتاجر تانية — راجع المواصفات قبل الشراء.</i>")
        else:
            lines.append("⚠️ <i>تنبيه سعر لمنتج تتابعه، لم نقارنه بمتاجر أخرى. راجع المواصفات قبل الشراء.</i>")
        lines.append(f"🔗 {sanitize_url(it['link'])}")
        # V52.66 (قرار main): تنبيهات المتابعة بتتحسب من نفس سقف المسحة — مش مستثناة، ومابتتسجلش كمُرسلة لو السقف خلص
        if safe_int(SEND_BUDGET.get("left")) <= 0:
            WATCH_DIAG["budget_hold"] += 1
            break
        msg_id = send_telegram_deal("\n".join(lines), meta["wh"])
        if msg_id is not None:
            state[meta["wh"]] = {"price": price, "ts": now, "title": it["title"], "brand": it.get("brand", ""), "category": it.get("category", "GEN"),
                                 "variant_key": "", "store": it.get("store", ""), "link": meta["clean"], "url": it["link"].split("?")[0].rstrip("/"),
                                 "message_id": msg_id, "auto_rewarded": False, "rated_by": [], "via": "watch"}
            sent += 1
            SEND_BUDGET["left"] = max(0, safe_int(SEND_BUDGET.get("left")) - 1)
            WATCH_DIAG["sent_" + str(w.get("id", "w"))] += 1
            save_json(STATE_FILE, state)
            time.sleep(1.1)
    if WATCH_DIAG:
        log(f"🎯 قائمة المتابعة: {dict(WATCH_DIAG)}")
    return sent


# V50.7: تقرير يومي قصير (سطران) حوالي الساعة 22:00 بتوقيت القاهرة: كم صفقة أُرسلت وكم سلعة رُفضت ولماذا — من stats.json نفسه.
DAILY_REJECT_LABELS = {
    "no_real_proof": "بلا إثبات مستقل", "fake_inflated_old_price": "سعر قديم مشكوك", "low_product_rating": "تقييم منخفض",
    "below_min_price": "أقل من الحد الأدنى للسعر", "recently_sent_14d": "أُرسلت مؤخراً", "recently_sent_variant_14d": "أُرسلت مؤخراً",
    "competitor_is_cheaper_or_equal": "متجر آخر أرخص أو مساوٍ", "unrealistic_or_inflated_disc": "خصم غير واقعي",
    "above_own_history_median": "فوق وسيطه التاريخي", "own_page_unreachable": "تعذر تأكيد سعر صفحة المنتج",
    "cheaper_on_google": "أرخص في جوجل", "caught_cheaper_on_competitor_live": "أرخص عند منافس (تحقق مباشر)",
    "arkhasfeen_unknown_deferred": "أرخص فين غير متاح (مؤجل)", "price_increased_since_scan": "السعر ارتفع",
}
DAILY_STORE_AR = {"amazon": "أمازون", "noon": "نون", "carrefour": "كارفور", "arkdisc": "اكتشاف أرخص فين", "cairosales": "كايرو سيلز"}


def _daily_report(rules: dict, runs: List[dict], now: int) -> None:
    if SAT or not BOT_TOKEN:
        return
    try:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo("Africa/Cairo")
    except Exception:
        return
    nowl = datetime.fromtimestamp(now, tz)
    today = nowl.strftime("%Y-%m-%d")
    if nowl.hour < 22 or rules.get("daily_report_date") == today:
        return
    day = [r for r in runs if isinstance(r, dict) and datetime.fromtimestamp(safe_int(r.get("ts")), tz).strftime("%Y-%m-%d") == today]
    if not day:
        return
    sent_by: Counter = Counter()
    rej: Counter = Counter()
    seen_total = 0
    for r in day:
        for sid, d in (r.get("stores") or {}).items():
            sent_by[sid] += safe_int(d.get("sent"))
            seen_total += safe_int(d.get("unique")) if d.get("unique") is not None else safe_int(d.get("raw"))
            for k, v in (d.get("rejects") or {}).items():
                if k in DAILY_REJECT_LABELS:
                    rej[DAILY_REJECT_LABELS[k]] += safe_int(v)
    tot_sent = sum(sent_by.values())
    parts = [f"{DAILY_STORE_AR.get(s, s)} {n}" for s, n in sent_by.most_common() if n > 0][:5]
    tot_rej = sum(rej.values())
    top = " | ".join(f"{k} {round(v * 100 / tot_rej)}%" for k, v in rej.most_common(4)) if tot_rej else "لا يوجد"
    msg = (f"📅 <b>تقرير اليوم</b>: أُرسلت <b>{tot_sent}</b> صفقة ({' | '.join(parts) if parts else 'لا شيء'}) على {len(day)} جولة.\n"
           f"🔎 فُحصت نحو {seen_total:,} سلعة (مع التكرار بين الجولات) ورُفضت {tot_rej:,} لعدم استيفاء الشروط، أكبر الأسباب: {top}.")
    if send_telegram_summary(msg):
        rules["daily_report_date"] = today
        try:   # V51.4: ثبّت التاريخ فوراً على القرص، وإلا تكرر التقرير في كل جولة بعد 22:00
            save_rules(rules)
        except Exception:
            pass
        log(f"📅 تقرير اليوم أُرسل ({tot_sent} صفقة، {len(day)} جولة)")
    else:
        log("⚠ تقرير اليوم: فشل الإرسال")


_LOCK_FH = [None]


OUTAGE_WATCH_STORES = ("amazon", "noon", "2b", "carrefour", "cairosales", "raneen", "dream2000")
OUTAGE_ALERT_STREAK = 3


def check_store_outage_alerts(rules: dict, store_diag: dict, now: int) -> List[str]:
    """ينبّه على تيليجرام مرة واحدة لو متجر أساسي رجّع 0 منتجات 3 مسحات متتالية، ومرة عند التعافي."""
    streaks = rules.setdefault("store_zero_streak", {})
    if not isinstance(streaks, dict):
        streaks = {}
        rules["store_zero_streak"] = streaks
    sent_msgs: List[str] = []
    for sid in OUTAGE_WATCH_STORES:
        d = (store_diag or {}).get(sid)
        if not isinstance(d, dict):
            continue
        raw_n = safe_int(d.get("raw"))
        prev = safe_int(streaks.get(sid))
        label = CANONICAL_AR_NAMES.get(sid, sid)
        if raw_n <= 0:
            cur = prev + 1
            streaks[sid] = cur
            if cur == OUTAGE_ALERT_STREAK:
                msg = f"⚠️ <b>تنبيه صحة الرادار</b>: متجر <b>{label}</b> رجّع 0 منتجات لمدة {OUTAGE_ALERT_STREAK} مسحات متتالية — راجع الحجب أو تصميم الصفحة."
                sent_msgs.append(msg)
                if not SAT and BOT_TOKEN:
                    try:
                        send_telegram_summary(msg)
                    except Exception:
                        pass
        else:
            if prev >= OUTAGE_ALERT_STREAK:
                msg = f"✅ <b>تعافى متجر {label}</b>: رجع يسحب <b>{raw_n:,}</b> منتج بعد {prev} مسحات فاضية."
                sent_msgs.append(msg)
                if not SAT and BOT_TOKEN:
                    try:
                        send_telegram_summary(msg)
                    except Exception:
                        pass
            if sid in streaks:
                streaks.pop(sid, None)
    return sent_msgs


def _sat_single_instance(wait_s: int = 900) -> None:
    """V50.8: قفل نظام التشغيل على اللابتوب: نسخة واحدة تعمل في كل لحظة؛ النسخة الثانية تنتظر ثم تخرج. يُحرَّر القفل تلقائياً بموت العملية."""
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        fh = open(os.path.join(DATA_DIR, "instance.lock"), "a+")
        t_end = time.time() + wait_s
        warned = False
        while True:
            try:
                if os.name == "nt":
                    import msvcrt
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                _LOCK_FH[0] = fh
                return
            except OSError:
                if not warned:
                    log("⛔ نسخة أخرى من البوت تعمل الآن على هذا اللابتوب، أنتظر دوري (قفل النسخة الواحدة)")
                    warned = True
                if time.time() > t_end:
                    log("⛔ انتهى الانتظار، أخرج دون مسح (النسخة الأخرى ما زالت تعمل)")
                    sys.exit(0)
                time.sleep(20)
    except SystemExit:
        raise
    except Exception as e:
        log(f"⚠ تعذر القفل: {e}")


def main() -> None:
    t0 = time.time()
    now = int(t0)

    if SAT:
        _sf = os.environ.get("STOP_FILE", os.path.join("..", "stop"))
        if os.path.exists(_sf):   # V50.9: ملف إيقاف نظيف: لا مسح جديد
            log("⏹ ملف الإيقاف موجود، لا مسح جديد")
            sys.exit(0)
        _sat_single_instance()
        _sat_prepare()
    _ark_oracle_load()
    state = sanitize_state(load_json(STATE_FILE))
    _m = _merge_local_sent(state)
    if SAT:
        SAT_BASE_KEYS.update(state.keys())
        log(f"🛰 وضع اللابتوب: أرخص فين فقط | ذاكرة مشتركة {len(state)} (منها {_m} من قائمة اللابتوب)")
    history = sanitize_history(load_json(HISTORY_FILE), now)
    MODEL_PRICE_IDX = build_model_price_index(history, now)   # V52.49: فهرس وسيط السوق (قراءات سابقة فقط)
    MODEL_MEDIAN_DIAG["hist_keys"] = len(MODEL_PRICE_IDX)
    MODEL_MEDIAN_DIAG["hist_keys_2stores"] = sum(1 for _v in MODEL_PRICE_IDX.values() if len({r[0] for r in _v}) >= 2)
    rules = sanitize_rules(load_rules())
    BOT_BACKOFF.update({str(k): safe_float(v) for k, v in (rules.get("fetch_backoff") or {}).items() if safe_float(v) > 0})   # V48.1: تراجع الجلب يستمر بين الجولات
    market_index = sanitize_market_index(load_json(MARKET_FILE), now)
    blocked_raw = load_json(BLOCKED_FILE)
    blocked_stores: Dict[str, int] = {str(k): safe_int(v) for k, v in blocked_raw.items() if safe_int(v) > 0}
    ARK_PAUSE["until"] = float(blocked_stores.get("arkhasfeen", 0))
    if BROWSER_FETCH:   # V50.5: الإيقاف المخزَّن ناتج عن 403 للطلب العادي؛ المتصفح ناقل مختلف ثبت نجاحه فلا يخضع له
        ARK_PAUSE["until"] = 0.0
        blocked_stores.pop("arkhasfeen", None)
    if ARK_PAUSE["until"] > 0:
        ARK_DISC_DIAG["pause_loaded_remaining_min" if ARK_PAUSE["until"] > t0 else "probe_due"] += int(max(0, ARK_PAUSE["until"] - t0) // 60) or 1

    git_ok = False
    stores: List[dict] = []
    store_diag: Dict[str, dict] = {}
    total_sent = 0
    SEND_BUDGET["left"] = SEND_CAP_PER_SCAN   # V52.64: سقف الإرسال لكل مسحة
    VERIFY_DIAG.clear()   # V52.71
    MDL_NOOFFER_DIAG.clear()   # V52.74
    fake_caught_this_run = 0
    google_caught_this_run = 0
    live_verified_wins = 0
    cat_sent_counter: Counter = Counter()

    try:
        if not SAT:   # V50: السحابة وحدها تسمع ضغطات 👍/👎 (تيليجرام يرفض مستمعَين)
            process_telegram_feedback(rules, state, now)
        custom_blocked = {normalize_text(w) for w in rules.get("blocked_keywords", []) if w}
        custom_bigrams = {normalize_text(bg) for bg in rules.get("blocked_bigrams", []) if bg}
        blocked_deals = set(rules.get("blocked_deals", []))
        liked_brands = rules.get("liked_brands", {})
        cat_affinity = rules.get("category_affinity", {})
        store_modifiers = rules.get("store_discount_modifiers", {})
        kw_scores = rules.setdefault("keyword_scores", {})

        state = {k: v for k, v in state.items() if isinstance(v, dict) and (now - v.get("ts", 0)) < REALERT_DAYS * DAY}
        _legacy_n = len([1 for v in state.values() if safe_int(v.get("ts")) < LEGACY_CUTOFF_TS])
        state = {k: v for k, v in state.items()
                 if safe_int(v.get("ts")) >= LEGACY_CUTOFF_TS or (now - safe_int(v.get("ts"))) < LEGACY_TTL_DAYS * DAY}
        legacy_expired = _legacy_n - len([1 for v in state.values() if safe_int(v.get("ts")) < LEGACY_CUTOFF_TS])
        log(f"🧹 ذاكرة الإرسال: انتهت صلاحية {legacy_expired} إدخال قديم (ما قبل V42، TTL={LEGACY_TTL_DAYS} أيام)")

        sent_by_variant: Dict[str, int] = {}
        for rec in state.values():
            vk = rec.get("variant_key", "")
            p_sent = safe_int(rec.get("price"))
            if vk and p_sent > 0:
                if vk not in sent_by_variant or p_sent < sent_by_variant[vk]:
                    sent_by_variant[vk] = p_sent

        stores = build_dynamic_stores(rules)
        # V52.52: صفحات أقسام (PLP) مسموحة في robots، بتدور كل مسحة — بدل البحث الممنوع
        _carr_rot = safe_int(rules.get("run_counter")) * CARR_PLP_PER_SCAN
        _carr_cats = [CARR_PLP_CATS[(_carr_rot + _i) % len(CARR_PLP_CATS)] for _i in range(min(CARR_PLP_PER_SCAN, len(CARR_PLP_CATS)))]
        stores.append({"id": "carrefour", "name": "كارفور مصر (Carrefour)", "domain": "https://www.carrefouregypt.com", "type": "carrefour",
                       "max_deals": MAX_DEALS_OTHER,
                       "urls": [("https://www.carrefouregypt.com/mafegy/ar/c/" + _c, "GROC", "carr_plp") for _c in _carr_cats]})
        stores.append({"id": "arkdisc", "name": "أرخص فين (اكتشاف)", "domain": "https://arkhasfeen.com", "type": "general",
                       "max_deals": 12, "urls": []})
        if FRIENDSITE_ENABLED:
            stores.append({"id": "friendsite", "name": "أمازون مصر (Amazon)", "domain": "https://m-alaa.co",
                           "type": "general", "max_deals": 4, "urls": []})
        # V52.61: الفلتر بيتطبق بعد ما كل المتاجر (بما فيها كارفور ومصادر الاكتشاف) اتضافت
        stores = filter_active_stores(stores, blocked_stores, now)
        if SAT:
            stores = [s_ for s_ in stores if s_["id"] in SAT_ONLY_STORES]
            BOT_BACKOFF.clear()
        all_raw_items: List[dict] = []
        KW_RAW: Counter = Counter()   # V52.18: عدّاد قياس فقط لعدد السلع لكل مصدر
        store_diag = {
            st["id"]: {
                "opened": False, "raw": 0, "unique": 0, "exact_models": 0,
                "cross_matched": 0, "accepted": 0, "sent": 0, "reject_reasons": RejectCounter(),
                "evaluated": 0, "outcome": Counter()   # V52.69: مقام صادق لأسباب الرفض
            }
            for st in stores
        }

        tasks: List[Tuple[dict, str, str, str]] = []
        for st in stores:
            for u_entry in st["urls"]:
                tasks.append((st, u_entry[0], u_entry[1], u_entry[2]))

        log(f"⚡ جاري مسح {len(tasks)} صفحة عبر {MAX_WORKERS} مسارات...")

        # V52.59: التقطير اتشال مع وقف التجربة — كل الطلبات بتتسلم زي خط الأساس بالظبط.
        rules["amz_paced"] = False
        rules["exp_paced_req"] = False
        rules["exp_paced_applied"] = False
        with concurrent.futures.ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
            futures = [executor.submit(_fetch_and_extract_task, t, custom_blocked, custom_bigrams) for t in tasks]
            for fut in concurrent.futures.as_completed(futures):
                try:
                    sid, ok, ext_items = fut.result()
                    if ok:
                        store_diag[sid]["opened"] = True
                        store_diag[sid]["raw"] += len(ext_items)
                        all_raw_items.extend(ext_items)
                except Exception as e:
                    log(f"⚠ خطأ فرعي: {e}")

        # V52.62: مصادر الاكتشاف من مكان واحد — بتحترم الإيقاف المؤقت ومابتعدّش الرد الفاضي فشل
        run_discovery_sources(stores, store_diag, all_raw_items, rules, now, custom_blocked, custom_bigrams)

        log(f"📦 إجمالي السلع المستخرجة: {len(all_raw_items):,} سلعة.")
        # V52.18: قياس فقط — كم سلعة تُستخرج من كل مصدر/كلمة بحث، لنعرف هل مصدر التابلت الجديد يصل أصلاً
        KW_RAW.update(str(_it.get("kw") or "") for _it in all_raw_items)

        in_run_by_key = defaultdict(list)
        for it in all_raw_items:
            c_st = it.get("canonical_seller", "")
            for lk in it.get("lookup_keys", []):
                in_run_by_key[lk].append((it["price"], c_st, it.get("specs", {}), it["link"]))
            if it["exact_model"] and it.get("variant_key") and c_st and not it.get("via_proxy"):
                vk = it["variant_key"]
                st_bucket = market_index.setdefault(vk, {})
                prev_m = st_bucket.get(c_st)
                if not prev_m or (now - safe_int(prev_m[1]) > DAY) or it["price"] < safe_int(prev_m[0]):
                    st_bucket[c_st] = [it["price"], now, it["link"], str(it.get("title") or "")[:90]]

        items_by_store = defaultdict(list)
        for it in all_raw_items:
            items_by_store[it["sid"]].append(it)
        carry_inject(rules, items_by_store, now, active_sids={str(s0.get("id")) for s0 in stores if isinstance(s0, dict)})   # V52.66: الموقوف يفضل في الطابور

        _groc_idx: List[Tuple[str, int, str]] = []
        for _g in all_raw_items:
            if _g.get("category") == "GROC" and _g.get("canonical_seller") not in ("carrefour", "", None) and _g.get("price", 0) >= 50:
                _groc_idx.append((_g.get("title", ""), safe_int(_g["price"]), _g["canonical_seller"]))

        market_index_loose = build_loose_market_index(market_index, now, PROOF_MAX_AGE)
        pre_candidates: List[dict] = []
        ark_budget = [ARK_MARKET_BUDGET]
        ark_store_used: Dict[str, int] = defaultdict(int)
        comp_budget = [COMP_LOOKUP_PER_SCAN]   # V52.41: ميزانية استعلامات المنافس المستهدفة

        for st in stores:
            sid, sname = st["id"], st["name"]
            raw_list = items_by_store.get(sid, [])
            diag = store_diag[sid]
            canonical_sid = get_canonical_store_id(sname)
            store_disc_mod = max(-3, min(10, store_modifiers.get(canonical_sid, 0)))

            unique_store_items: Dict[str, dict] = {}
            for it in raw_list:
                clean_link = it["link"].split("?")[0].rstrip("/").lower()
                if clean_link not in unique_store_items or it["price"] < unique_store_items[clean_link]["price"]:
                    unique_store_items[clean_link] = it

            diag["unique"] = len(unique_store_items)

            def _claimed(kv):
                _o, _p = kv[1].get("old", 0), kv[1].get("price", 0)
                return -((_o / _p) if (_p > 0 and _o > _p) else 0)
            for clean_link, it in sorted(unique_store_items.items(), key=_claimed):
                diag["evaluated"] += 1   # V52.69
                if it["exact_model"]:
                    diag["exact_models"] += 1

                deal_hash = hashlib.md5(clean_link.encode()).hexdigest()[:16]
                if deal_hash in blocked_deals:
                    _out(diag, "user_blocked", it)
                    continue

                prev_sent = state.get(deal_hash) or state.get("w" + deal_hash[:15])
                if prev_sent and it["price"] >= prev_sent.get("price", it["price"]) * REALERT_MIN_EXTRA_DROP_RATIO:
                    _out(diag, "recently_sent_14d", it)
                    continue

                v_key = it.get("variant_key", "")
                if it["exact_model"] and v_key in sent_by_variant and it["price"] >= sent_by_variant[v_key] * REALERT_MIN_EXTRA_DROP_RATIO:
                    _out(diag, "recently_sent_variant_14d", it)
                    continue

                h_stats = record_and_analyze_history(history, state, rules, deal_hash, clean_link, it["price"], now,
                                                     allow_write=not it.get("via_proxy"),
                                                     variant_key=(v_key if it.get("exact_model") else ""),
                                                     store_canon=str(it.get("canonical_seller") or ""))
                model_baseline_med = update_and_get_model_baseline(rules, v_key, it["price"], it["exact_model"], now)

                if it.get("ark_disc"):
                    _apply_ark_disc(it, it["ark_disc"], clean_link, deal_hash, h_stats)
                    pre_candidates.append(it)
                    _out(diag, "to_possible_cross_match", it)
                    continue

                lowest_other = 0
                comp_store_id = ""
                my_canon = it.get("canonical_seller", "")
                my_specs = it.get("specs", {})
                item_cat = it.get("category", "GEN")

                comp_prices: List[Tuple[int, str]] = []
                for lk in it.get("lookup_keys", []):
                    for p, c_st, c_specs, _ in in_run_by_key.get(lk, []):
                        if c_st and c_st != my_canon and specs_are_compatible(my_specs, c_specs, item_cat):
                            if it["price"] * 0.45 <= p <= it["price"] * 2.25:
                                comp_prices.append((p, c_st))

                if it["exact_model"] and v_key in market_index:
                    for c_st, rec_m in market_index[v_key].items():
                        if c_st != my_canon and now - safe_int(rec_m[1]) <= PROOF_MAX_AGE:
                            p_m = safe_int(rec_m[0])
                            if it["price"] * 0.45 <= p_m <= it["price"] * 2.25:
                                comp_prices.append((p_m, c_st))

                # مطابقة ثانوية مرنة للموديلات الإنجليزية الدقيقة (مع الحفاظ على المقاس/السعة/الرام/المعالج ونطاق سعر أضيق 0.72..1.38)
                if it["exact_model"] and v_key:
                    _lk_sec = loose_model_key(v_key)
                    if _lk_sec and _lk_sec in market_index_loose:
                        for c_st, rec_l in market_index_loose[_lk_sec].items():
                            if c_st != my_canon:
                                p_l = safe_int(rec_l[0])
                                if it["price"] * LOOSE_PRICE_BAND[0] <= p_l <= it["price"] * LOOSE_PRICE_BAND[1]:
                                    comp_prices.append((p_l, c_st))

                if item_cat == "GROC" and my_canon == "carrefour":
                    _matched = False
                    for _t2, _p2, _c2 in _groc_idx:
                        if _grocery_same_product(it["title"], _t2) and it["price"] * 0.45 <= _p2 <= it["price"] * 2.25:
                            comp_prices.append((_p2, _c2))
                            _matched = True
                    if _matched:
                        diag["reject_reasons"]["carrefour_vs_other_store_match"] += 1
                    else:
                        diag["reject_reasons"]["carrefour_no_other_store_match"] += 1

                if item_cat == "GROC" and it["price"] >= 50 and my_canon != "carrefour":
                    _cp = carrefour_reference_price(it)
                    if _cp > 0:
                        diag["reject_reasons"]["carrefour_ref_found"] += 1
                        if it["price"] * 0.45 <= _cp <= it["price"] * 2.25:
                            comp_prices.append((_cp, "carrefour"))

                # V52.41: لو مفيش دليل منافس من فهرسنا، نسأل كارفور عن نفس الموديل (بميزانية صغيرة لكل مسحة)
                _from_lookup = False
                if not comp_prices and it["exact_model"] and safe_int(it["price"]) >= 500 \
                        and item_cat != "GROC" and safe_int(h_stats.get("obs_days_30d")) >= 3:
                    _cp2 = competitor_price_lookup(it, comp_budget)
                    if _cp2 > 0:
                        comp_prices.append((_cp2, "carrefour"))
                        _from_lookup = True

                if comp_prices:
                    comp_prices.sort(key=lambda x: x[0])
                    lowest_other, comp_store_id = comp_prices[0]
                    diag["cross_matched"] += 1

                # V52.48: مفيش إثبات مباشر؟ جرّب وسيط سوق الموديل من فهرسنا (متجرين+ غير متجرنا)
                _mm_med, _mm_stores, _mm_age = 0, 0, 0
                if not comp_prices and it["exact_model"] and v_key:
                    _mm_med, _mm_stores, _mm_age, _mm_band = model_median_from_index(MODEL_PRICE_IDX, v_key, it["price"], my_canon, now)
                    if _mm_band:
                        MODEL_MEDIAN_DIAG["band_rejected"] += _mm_band
                    if _mm_med:
                        MODEL_MEDIAN_DIAG["source_history"] += 1
                    else:
                        _mm_med, _mm_stores, _mm_age = model_market_median(market_index, v_key, it["price"], my_canon, now)
                        if _mm_med:
                            MODEL_MEDIAN_DIAG["source_index"] += 1
                    if _mm_med and round((_mm_med - it["price"]) / _mm_med * 100) > 50:
                        MODEL_MEDIAN_DIAG["drop_too_big"] += 1
                    MODEL_MEDIAN_DIAG["eligible" if _mm_med else "no_median"] += 1

                is_deal, deal_type, ref_price, saving_pct, conf_score, reason, needs_live = evaluate_deal_strict(
                    cur=it["price"],
                    old=it["old"],
                    cat=item_cat,
                    brand=it.get("brand", ""),
                    title=it["title"],
                    h_stats=h_stats,
                    market_lowest_other=lowest_other,
                    market_comp_store=comp_store_id,
                    model_baseline_med=model_baseline_med,
                    model_market_med=_mm_med,
                    model_market_stores=_mm_stores,
                    exact_model=it["exact_model"],
                    has_coupon=bool(it.get("coupon")),
                    has_event_badge=bool(it.get("has_event_badge")),
                    brand_liked=bool(liked_brands.get(it["brand"], 0) > 0),
                    cat_bonus=cat_affinity.get(item_cat, 0),
                    store_disc_mod=store_disc_mod,
                    rating=safe_float(it.get("rating")),
                    reviews=safe_int(it.get("reviews"))
                )
                if is_deal and deal_type == "أقل من وسيط سوق الموديل":
                    MODEL_MEDIAN_DIAG["won"] += 1
                if _from_lookup and is_deal:
                    COMP_LOOKUP_DIAG["won"] += 1   # V52.41: كم تنبيه ناجح جه تحديدًا من استعلام المنافس المستهدف

                CAT_DIAG[f"{item_cat}|seen"] += 1
                if str(h_stats.get("history_strength") or "none") in ("strong", "medium") and safe_int(h_stats.get("obs_days_30d")) >= 3:
                    CAT_DIAG[f"{item_cat}|hist_ok"] += 1
                if it.get("exact_model"):
                    CAT_DIAG[f"{item_cat}|exact"] += 1
                CAT_DIAG[f"{item_cat}|{'PASS' if is_deal else reason}"] += 1
                _out(diag, "passed_to_verification" if is_deal else str(reason or "unknown"), it, count_reject=False)   # V52.69

                if not is_deal:
                    if reason == "no_real_proof" and ark_budget[0] > 0 and ark_store_used[sid] < ARK_MARKET_STORE_CAP.get(sid, ARK_MARKET_STORE_CAP_DEFAULT) and it["exact_model"] and _is_ark_compare_cat(it.get("category", ""), it.get("title", "")):   # V52.26: موبايلات + تابلت + سماعات فقط
                        ark_budget[0] -= 1
                        ark_store_used[sid] += 1
                        _mp, _why = _ark_market_proof_why(it)
                        diag["reject_reasons"]["mp_" + _why] += 1
                        if _mp:
                            _apply_ark_disc(it, _mp, clean_link, deal_hash, h_stats)
                            pre_candidates.append(it)
                            diag["cross_matched"] += 1
                            continue
                    diag["reject_reasons"][reason] += 1
                    try:   # V51.8: مرفوض «بلا إثبات مستقل» لكن سعره أقل من وسيطه التاريخي هو: يُعرض في تبويب المحتملة فقط (لا تيليجرام) مع مرجعه الذاتي
                        if reason == "no_real_proof" and h_stats and safe_int(h_stats.get("obs_days_30d")) >= 3:
                            _om = safe_int(h_stats.get("median_30d"))
                            if _om > 0 and 0 < it["price"] <= _om * 0.95 and len(SITE_POSSIBLE) < 1500:
                                _own = {"med": _om, "p25": safe_int(h_stats.get("p25_30d")), "min": safe_int(h_stats.get("min_30d")),
                                        "days": safe_int(h_stats.get("obs_days_30d")), "drop": round((_om - it["price"]) / _om * 100)}
                                _e = SITE_POSSIBLE.get(clean_link)
                                if _e is not None:
                                    _e["own"] = _own
                                    _e["price"] = it["price"]
                                    _e["ts"] = now
                                else:
                                    SITE_POSSIBLE[clean_link] = {
                                        "id": hashlib.md5(clean_link.encode()).hexdigest()[:8],
                                        "title": it["title"], "store": st["name"], "cat": item_cat, "price": it["price"], "old": 0,
                                        "drop_pct": 0, "link": it.get("link") or clean_link, "ts": now, "rating": safe_float(it.get("rating")),
                                        "reviews": safe_int(it.get("reviews")), "why": "ما لقيناش متجر تاني بيبيعه (بلا إثبات مستقل)",
                                        "img": SITE_IMG.get(_img_key(it.get("link") or clean_link), ""), "own": _own,
                                    }
                    except Exception:
                        pass
                    try:   # V49.1: «عروض محتملة» — كل ما يبدو خصمًا ولم يمر، مع سبب الرفض ظاهرًا، للمراجعة اليدوية (لا يُرسل لتيليجرام أبدًا)
                        _why_ar = {"no_real_proof": "من غير مرجع من عندنا", "fake_inflated_old_price": "السعر القديم مشكوك — يمكن مبالغ فيه",
                                   "low_product_rating": "تقييم المشترين واطي", "competitor_is_cheaper_or_equal": "لقيناه في متجر تاني بنفس السعر أو أرخص"}.get(reason)
                        if _why_ar and it.get("old", 0) > it["price"] > 0 and len(SITE_POSSIBLE) < 1500:
                            _dp = round((it["old"] - it["price"]) / it["old"] * 100)
                            if 10 <= _dp <= 90:
                                SITE_POSSIBLE[clean_link] = {
                                    "id": hashlib.md5(clean_link.encode()).hexdigest()[:8],
                                    "title": it["title"], "store": st["name"], "cat": item_cat, "price": it["price"], "old": it["old"],
                                    "drop_pct": _dp, "link": it.get("link") or clean_link, "ts": now, "rating": safe_float(it.get("rating")),
                                    "reviews": safe_int(it.get("reviews")), "why": _why_ar,
                                    "img": SITE_IMG.get(_img_key(it.get("link") or clean_link), ""),
                                }
                    except Exception:
                        pass
                    continue

                it["clean_link"] = clean_link
                it["deal_hash"] = deal_hash
                it["deal_type"] = deal_type
                it["ref_price"] = ref_price
                it["saving_pct"] = saving_pct
                it["conf_score"] = conf_score
                it["min_30d"] = h_stats["min_30d"]
                it["median_30d_hist"] = h_stats.get("median_30d", 0)
                it["p25_30d_hist"] = h_stats.get("p25_30d", 0)
                it["obs_days_30d"] = h_stats["obs_days_30d"]
                it["history_strength"] = h_stats["history_strength"]
                it["lowest_other"] = lowest_other
                it["comp_store_id"] = comp_store_id
                it["mm_stores"] = _mm_stores
                it["mm_age"] = _mm_age
                it["needs_live_verify"] = needs_live
                it["live_verified"] = False
                pre_candidates.append(it)

        # V52.78: كم مرشح جابت الطبقة الموسمية بعد الفحص المبدئي (والمرسل بيتحسب في مسار الإرسال)
        SEASONAL_DIAG["cand"] += sum(1 for _c in pre_candidates if str(_c.get("kw") or "").startswith("seas_"))
        variant_groups: Dict[str, List[dict]] = defaultdict(list)
        for cand in pre_candidates:
            # V52.48 (فكرة من ملف V42.2، بموافقة main): التجميع على البائع + المفتاح الدقيق مش على مصدر الجلب،
            # فلو نفس المنتج جه من مصدرين (مسحنا + متتبع صديقه) بيتقيّم مرة واحدة بالأقوى.
            _seller = str(cand.get("canonical_seller") or cand["sid"] or "")
            if cand.get("exact_model") and cand.get("variant_key"):
                vk = f"var|{_seller}|{cand['variant_key']}"
            else:
                vk = f"link|{cand['sid']}|{cand.get('clean_link')}"
            variant_groups[vk].append(cand)

        deduped_pool: List[dict] = []
        for grp in variant_groups.values():
            grp.sort(key=lambda x: (x["conf_score"], x["saving_pct"]), reverse=True)
            best = grp[0]
            best["variant_count"] = len(grp)
            deduped_pool.append(best)

        deduped_pool.sort(
            key=lambda x: (
                "يشترط إثبات مباشر" not in x["deal_type"],
                x["conf_score"],
                x["saving_pct"]
            ),
            reverse=True
        )

        to_verify = deduped_pool[:MAX_LIVE_VERIFICATIONS]
        log(f"🔎 إعادة فحص صفحة المنتج + التحقق من المنافسين لـ {len(to_verify)} مرشح...")

        def _full_verify(c: dict) -> Tuple[int, int, int, str, str, int, bool, int, str]:
            own_p, own_old_p = recheck_own_prices(c)
            live_p, live_st, live_link, google_p, key_matched, ark_p, ark_st = live_verify_candidate(c)
            return own_p, own_old_p, live_p, live_st, live_link, google_p, key_matched, ark_p, ark_st

        _emitted: Set[str] = set()
        _run_sent: List[dict] = []   # V52.67: اللي اتبعت في المسحة دي، لحارس التكرار القريب
        store_sent_counts: Counter = Counter()
        cat_sent_limits: Counter = Counter()
        sent_variant_in_run: Set[str] = set()

        def _emit_deal(it: dict) -> None:
            nonlocal total_sent
            if it.get("deal_hash") in _emitted:
                return
            _emitted.add(it.get("deal_hash"))
            if total_sent >= MAX_TOTAL_SENT_PER_RUN:
                return

            sid = it["sid"]
            st_obj = next((s for s in stores if s["id"] == sid), None)
            max_st = st_obj["max_deals"] if st_obj else MAX_DEALS_OTHER
            if store_sent_counts[sid] >= max_st:
                return

            item_cat = it.get("category", "GEN")
            if cat_sent_limits[item_cat] >= 6:
                return

            vk = it.get("variant_key", "")
            if it["exact_model"] and vk in sent_variant_in_run:
                return

            saving = it["ref_price"] - it["price"]
            dtype = it["deal_type"]
            conf = it["conf_score"]
            obs_d = it.get("obs_days_30d", 0)
            cat_badge = CATEGORY_LABELS_AR.get(item_cat, "🛍 عروض متنوعة")
            comp_ar = CANONICAL_AR_NAMES.get(it.get("comp_store_id", ""), "المنافسين")

            if dtype == "أرخص من المنافسين (تحقق مباشر)":
                tag = f"🏆 <b>صفقة مؤكدة (تحقق مباشر) — {htmllib.escape(it['store'])}</b>"
                ref_txt = f"🏪 سعر نفس المنتج الآن في <b>{comp_ar}</b>: {it['ref_price']:,} ج.م (أرخص بـ {saving:,} ج.م — {it['saving_pct']}%)"
            elif dtype == "أرخص من المنافسين":
                tag = f"🏆 <b>أقل سعر في السوق — {htmllib.escape(it['store'])}</b>"
                ref_txt = f"🏪 أقل سعر مسجل لدى <b>{comp_ar}</b>: {it['ref_price']:,} ج.م (توفير {saving:,} ج.م — {it['saving_pct']}%)"
            elif dtype == "خصم موثق من صفحة المتجر (تحقق مباشر)":
                tag = f"🔥 <b>خصم موثق الآن (تحقق مباشر) — {htmllib.escape(it['store'])}</b>"
                ref_txt = f"🏷 السعر قبل الخصم على صفحة المتجر الآن: {it['ref_price']:,} ج.م (خصم {it['saving_pct']}% — وفر {saving:,} ج.م)"
            elif dtype == "هبوط تاريخي صامت موثق":
                tag = f"📉 <b>هبوط سعر تاريخي موثق — {htmllib.escape(it['store'])}</b>"
                ref_txt = f"🏷 وسيط السعر ({obs_d} أيام رصد): {it['ref_price']:,} ج.م (نزل {it['saving_pct']}% — وفر {saving:,} ج.م)"
            elif dtype == "أقل من وسيط سوق الموديل":
                tag = f"✅ <b>أقل من وسيط السوق للموديل — {htmllib.escape(it['store'])}</b>"
                ref_txt = (f"🏷 وسيط سعر نفس الموديل في {safe_int(it.get('mm_stores'))} متاجر خلال آخر {max(1, safe_int(it.get('mm_age')))} يوم: "
                           f"{it['ref_price']:,} ج.م (أقل بـ {it['saving_pct']}% — وفر {saving:,} ج.م)")
            else:
                tag = f"✅ <b>أقل من متوسط السوق — {htmllib.escape(it['store'])}</b>"
                ref_txt = f"🏷 متوسط سعر الموديل بالسوق: {it['ref_price']:,} ج.م (توفير {saving:,} ج.م — {it['saving_pct']}%)"

            hist_line = (
                f"📊 أقل سعر مسجل آخر 30 يوماً ({obs_d} يوم): {it['min_30d']:,} ج.م\n"
                if it.get("min_30d") and obs_d >= 2 else ""
            )
            try:   # V51.7: «الأقل في N يوم» ونطاق السعر المعتاد من تاريخ الرابط نفسه (قبل تسجيل سعر اليوم)
                _mn30, _md30 = safe_int(it.get("min_30d")), safe_int(it.get("median_30d_hist"))
                if _mn30 > 0 and obs_d >= 3 and it["price"] <= _mn30:
                    hist_line = f"🏅 <b>أقل سعر رأيناه لهذا المنتج في {obs_d} يوم رصد</b> (السابق {_mn30:,} ج.م)\n"
                elif _md30 > 0 and obs_d >= 3 and safe_int(it.get("p25_30d_hist")) > 0:
                    hist_line += f"📈 النطاق المعتاد: {safe_int(it.get('p25_30d_hist')):,} – {_md30:,} ج.م\n"
            except Exception:
                pass
            rev_cnt = safe_int(it.get("reviews"))
            rev_str = f" ({rev_cnt:,} تقييم)" if rev_cnt > 0 else ""
            rate_line = f"⭐ التقييم: <b>{it['rating']}/5</b>{rev_str}\n" if it.get("rating", 0) >= 3.7 else ""
            var_cnt = safe_int(it.get("variant_count"), 1)
            var_line = f"🎨 <i>متوفر بـ {var_cnt} ألوان/مقاسات</i>\n" if var_cnt > 1 else ""
            coupon_line = f"🎟 <b>السعر يشمل الكوبون: {htmllib.escape(it['coupon'])}</b>\n" if it.get("coupon") else ""
            no_comp = (
                it.get("exact_model") and item_cat in STRICT_MATCH_CATS
                and not it.get("lowest_other") and dtype != "أرخص من المنافسين (تحقق مباشر)"
            )
            mb_line = ""
            _mbv = it.get("multibuy")
            if _mbv and isinstance(_mbv, (list, tuple)) and len(_mbv) == 2 and it["price"] > 0:
                mb_line = (f"🛒 <i>عرض كمية على صفحة أمازون: وفر {_mbv[0]}% لو اشتريت {_mbv[1]} قطع (≈ {round(it['price'] * (1 - _mbv[0] / 100)):,} ج.م للقطعة). "
                           f"السعر المؤكد أعلاه للقطعة الواحدة؛ الخصم بشرط شراء {_mbv[1]}.</i>\n")
            nocomp_line = "⚠️ <i>لم نعثر على نفس الموديل في المتاجر المنافسة للمقارنة المباشرة</i>\n" if no_comp else ""
            _lqh = it.get("lq_fresh_h")
            _lq_age = (f"منذ {max(1, int(_lqh * 60))} دقيقة" if isinstance(_lqh, (int, float)) and 0 <= _lqh < 1
                       else (f"منذ {int(round(_lqh))} ساعة" if isinstance(_lqh, (int, float)) and _lqh >= 0 else "حديثًا"))
            # V52.70 (قرار main): مفيش «محجوبة» — صفر سعر من صفحة المنتج مش دليل حجب (ممكن صفحة وصلت بلا سعر مقروء أو خطأ).
            page_line = ("⚠️ <i>السعر مؤكد عبر أرخص فين ولم نقدر نأكده من صفحة المنتج</i>\n" if it.get("price_via_ark_only")
                         else (f"⚠️ <i>السعر مؤكد عبر متتبع «لقطة» (مراجعة {_lq_age}) ولم نقدر نأكده من صفحة المنتج</i>\n" if it.get("price_via_lowqta") else ""))
            if it.get("price_via_listing"):
                page_line = "⚠️ <i>السعر من صفحة قائمة المتجر، ولم نقدر نأكده من صفحة المنتج</i>\n"
            safe_link = add_partner_tag(sanitize_url(it["link"]), sid)

            msg = (
                f"{tag}\n"
                f"📂 القسم: <b>{cat_badge}</b>\n\n"
                f"📦 {htmllib.escape(it['title'])}\n"
                f"💰 السعر النقدي الصافي: <b>{it['price']:,} ج.م</b>\n"
                f"{ref_txt}\n"
                f"{nocomp_line}"
                f"{page_line}"
                f"{hist_line}"
                f"{rate_line}"
                f"{var_line}"
                f"{coupon_line}"
                f"{mb_line}"
                f"🛡 مؤشر الثقة: <b>{conf}/100</b>\n"
                f"🔗 {safe_link}"
            )

            # V52.64: سقف 6 لكل مسحة — الزيادة تترحّل للمسحة الجاية بدل ما تتشال
            if safe_int(SEND_BUDGET.get("left")) <= 0:
                if safe_int(it.get("carry_count")) >= 2:
                    diag["reject_reasons"]["carry_expired"] += 1
                    return
                it["carry_count"] = safe_int(it.get("carry_count")) + 1
                if carry_defer(rules, sid, it, now):
                    diag["reject_reasons"]["carried_to_next_scan"] += 1
                else:
                    diag["reject_reasons"]["carry_unserializable"] += 1
                return
            # V52.67: حارس التكرار القريب — نفس المتجر + البراند + السعر + وسيط المرجع، وإلا مفيش حجب
            _dup = near_duplicate(it, sid, _run_sent, state, now)
            if _dup is not None:
                diag["reject_reasons"]["near_duplicate_suppressed"] += 1
                log(f"🔁 حجب تكرار قريب: {str(it.get('title'))[:45]} ≈ {str(_dup.get('title'))[:45]} "
                    f"| متجر {sid} | سعر {it['price']} | وسيط {safe_int(it.get('ref_price'))} | {it.get('link')} ≈ {_dup.get('link')}")
                return
            msg_id = send_telegram_deal(msg, it["deal_hash"])
            if msg_id is not None:
                SEND_BUDGET["left"] = max(0, safe_int(SEND_BUDGET.get("left")) - 1)
                state[it["deal_hash"]] = {
                    "price": it["price"],
                    "ts": now,
                    "title": it["title"],
                    "brand": it["brand"],
                    "category": item_cat,
                    "variant_key": vk,
                    "store": it["store"],
                    "kw": it.get("kw", ""),
                    "link": it["clean_link"],
                    "url": it["link"].split("?")[0].rstrip("/"),   # V49.2: الرابط الأصلي بحالته الصحيحة للعرض (clean_link صغير الأحرف لأغراض المطابقة فقط)
                    "message_id": msg_id,
                    "sid": sid,                          # V52.67: للحارس والأرقام
                    "ref_price": safe_int(it.get("ref_price")),
                    "auto_rewarded": False,
                    "rated_by": [],
                    "site": {   # V49.0: بيانات موقع العروض
                        "img": SITE_IMG.get(_img_key(it.get("clean_link") or it.get("link")), ""),
                        "ref_price": safe_int(it.get("ref_price")), "saving_pct": safe_int(it.get("saving_pct")),
                        "deal_type": str(it.get("deal_type") or ""), "rating": safe_float(it.get("rating")), "reviews": safe_int(it.get("reviews")),
                    },
                    "alert": msg,   # V48.4: نص التنبيه كما أُرسل — قابل للمراجعة من المستودع
                    "via": ("lowqta" if it.get("price_via_lowqta") else ("ark" if it.get("price_via_ark_only") else ("listing" if it.get("price_via_listing") else "own_page"))),   # V48.4
                    **({"src_age_h": it["lq_fresh_h"]} if it.get("lq_fresh_h") is not None else {})   # V48.4
                }
                if vk:
                    sent_variant_in_run.add(vk)
                store_sent_counts[sid] += 1
                store_diag[sid]["sent"] += 1
                if sid == "amazon":
                    # V52.77: عائد كل صفحة أمازون بالتنبيهات، مش بالمنتجات بس — القرار الجاي عن توزيع
                    # الطلبات لازم يبقى على الرقم ده مش على استنتاج من تصنيف المنتج
                    AMZ_PAGE_DIAG["sent|" + (str(it.get("kw") or "?"))] += 1
                if str(it.get("kw") or "").startswith("seas_"):
                    SEASONAL_DIAG["sent"] += 1
                _run_sent.append({"sid": sid, "price": safe_int(it.get("price")), "ref_price": safe_int(it.get("ref_price")),
                                  "brand": it.get("brand"), "title": it.get("title"), "link": it.get("link")})
                if sid == "friendsite":
                    FRIENDSITE_DIAG["sent"] += 1   # V52.57: نسبة الإرسال للمصدر ده متسجلة صريحة مش مستنتجة
                cat_sent_limits[item_cat] += 1
                cat_sent_counter[cat_badge] += 1
                CAT_DIAG[f"{item_cat}|sent"] += 1
                total_sent += 1
                if INSTANT_ALERTS or total_sent % 5 == 0:
                    save_json(STATE_FILE, state)
                time.sleep(1.1)

        final_verified: List[dict] = []

        def _accept(c: dict) -> None:
            c["_v_verdict"] = "accepted"   # V52.71
            final_verified.append(c)
            if INSTANT_ALERTS:   # V50.3: تنبيه فوري عند اكتمال التحقق (نفس شروط القبول، تغيير توقيت فقط)
                try:
                    _emit_deal(c)
                except Exception as _ie:
                    log(f"⚠ إرسال فوري فشل ({type(_ie).__name__})، سيُعاد في نهاية الجولة")
                    _emitted.discard(c.get("deal_hash"))

        with concurrent.futures.ThreadPoolExecutor(max_workers=VERIFY_WORKERS) as v_exec:
            future_to_cand = {v_exec.submit(_full_verify, c): c for c in to_verify}
            for fut in concurrent.futures.as_completed(future_to_cand):
                RejectCounter._ctx = None
                cand = future_to_cand[fut]
                sid = cand["sid"]
                diag = store_diag[sid]
                RejectCounter._ctx = cand   # V52.72: أول سبب نهائي للمرشح ده
                try:
                    own_p, own_old_p, live_p, live_st, live_link, google_p, key_matched, ark_p, ark_st = fut.result()
                except Exception:
                    own_p, own_old_p, live_p, live_st, live_link, google_p, key_matched, ark_p, ark_st = 0, 0, 0, "", "", 0, False, 0, ""
                    cand["_v_verdict"] = "error"   # V52.71: فشل التحقق نفسه، مش رفض

                # 1) صفحة المنتج نفسها هي الحكم الأخير على السعر
                if own_p <= 0:
                    if not (cand.get("canonical_seller") in ("amazon", "noon") and cand.get("exact_model")):
                        diag["reject_reasons"]["fb_n/a_not_amazon_noon_exact"] += 1
                    else:
                        ARK_OWN_WHY["r"] = ""   # V52.75
                        _mine_ark = safe_int((cand.get("ark_disc") or {}).get("mine")) or _ark_own_offer_price(cand)
                        _mine = _mine_ark or _lowqta_own_price(cand)   # V48.1: بديل «لقطة» عند غياب أرخص فين
                        if _mine <= 0:
                            diag["reject_reasons"]["fb_n/a_no_store_offer_on_ark"] += 1
                            measure_no_offer(cand, MODEL_PRICE_IDX)   # V52.74: قياس فقط
                            MDL_NOOFFER_DIAG["branch_events"] += 1   # V52.76: أحداث الفرع، مش رفض نهائي
                            MDL_NOOFFER_DIAG["why_" + (ARK_OWN_WHY["r"] or "unknown")] += 1   # V52.75
                            MDL_NOOFFER_DIAG["why_lowqta_" + ("paused" if LQ_PAUSE["until"] > time.time() else "zero")] += 1
                        elif abs(_mine - cand["price"]) > cand["price"] * 0.02:
                            diag["reject_reasons"]["fb_n/a_price_gap_over_2pct"] += 1
                        else:
                            own_p = _mine
                            if _mine_ark:
                                cand["price_via_ark_only"] = True
                                diag["reject_reasons"]["ark_price_fallback_used"] += 1
                            else:
                                cand["price_via_lowqta"] = True
                                diag["reject_reasons"]["lowqta_price_fallback_used"] += 1
                if own_p <= 0 and cand.get("canonical_seller") in ("amazon", "noon") and not cand.get("ark_disc"):
                    # موافقة المستخدم (28 نوفمبر): أمازون/نون فقط، وفقط حين تُحجب صفحة المنتج، وبعد إثبات مستقل حقيقي:
                    # أرخص من نفس الموديل في متجر آخر بـ7%+ أو هبوط عن تاريخه الخاص (3+ أيام). السعر من صفحة القائمة (قبل دقائق).
                    _dt = cand.get("deal_type", "")
                    if len(str(cand.get("title", "")).split()) < 3:
                        diag["reject_reasons"]["listing_fb_title_too_short"] += 1
                    elif _dt.startswith("أرخص من المنافسين") or _dt.startswith("هبوط تاريخي صامت موثق"):
                        own_p = cand["price"]
                        cand["price_via_listing"] = True
                        diag["reject_reasons"]["listing_price_fallback_used"] += 1
                if carried_price_blocked(cand, own_p):
                    # V52.66: مُرحَّل وسعره جه من مصدر بديل — مايتبعتش خالص بدل ما يبان طازة وهو قديم
                    diag["reject_reasons"]["carried_price_unconfirmed"] += 1
                    continue
                if own_p <= 0:
                    # V52.24: تعذر التحقق من صفحة المنتج -> تبويب المحتملة بسعر صفحة القائمة وملاحظة واضحة (قرار المستخدم)
                    if _add_possible(clean_link, cand.get("title", ""), cand.get("store", ""), cand.get("category", "GEN"),
                                     cand.get("price", 0), cand.get("old", 0),
                                     "تعذر التحقق من صفحة المنتج — السعر من صفحة القائمة", cand.get("rating", 0),
                                     cand.get("reviews", 0), now):
                        diag["reject_reasons"]["page_unreachable_to_possible"] += 1
                    diag["reject_reasons"]["own_page_unreachable"] += 1
                    continue
                if own_p >= cand["price"] * 1.03:
                    diag["reject_reasons"]["price_increased_since_scan"] += 1
                    continue
                if own_p <= cand["price"] * 0.97:
                    cand["price"] = own_p
                    if cand.get("ref_price", 0) > own_p:
                        cand["saving_pct"] = round((cand["ref_price"] - own_p) / cand["ref_price"] * 100)

                # فحص سعر جوجل: لو وُجد سعر أرخص في جوجل -> رفض فوري
                # للإلكترونيات ذات الموديل الدقيق: أي سعر أرخص فعلياً (>0.3%) يُسقط الصفقة — معيار المستخدم: الأرخص موثقاً فقط
                g_thr = 0.997 if ((cand.get("exact_model") and cand.get("category", "") in STRICT_MATCH_CATS) or cand.get("price_via_listing") or cand.get("price_via_ark_only") or cand.get("price_via_lowqta")) else 0.96
                if google_p > 0 and google_p <= cand["price"] * g_thr:
                    google_caught_this_run += 1
                    diag["reject_reasons"]["cheaper_on_google"] += 1
                    rules["stats"]["google_cheaper_caught"] = safe_int(rules["stats"].get("google_cheaper_caught")) + 1
                    continue

                # فحص «أرخص فين»: سعر أرخص موثوق لنفس الموديل في أي محل يغطيه المجمّع -> رفض فوري
                if ark_p < 0:
                    # فشل استعلام أرخص فين = غير معروف: لا نرسل، ونعيد المحاولة في الجولة التالية
                    # V52.24 (طلبه 11 ديسمبر: أرخص فين خطوة لا شرط): لا يُسقط العرض بصمت — يظهر في تبويب المحتملة بملاحظته
                    _add_possible(clean_link, cand.get("title", ""), cand.get("store", ""), cand.get("category", "GEN"),
                                  cand.get("price", 0), cand.get("old", 0),
                                  "لم نتأكد من أرخص سعر في السوق (استعلام أرخص فين فشل)", cand.get("rating", 0),
                                  cand.get("reviews", 0), now)
                    diag["reject_reasons"]["arkhasfeen_unknown_deferred"] += 1
                    continue
                if cand.get("ark_disc"):
                    _ad = cand["ark_disc"]
                    if live_p > 0 and live_p <= cand["price"] * 1.05:
                        diag["reject_reasons"]["caught_cheaper_on_competitor_live"] += 1
                        continue
                    if not cand.get("page_has_model"):
                        diag["reject_reasons"]["ark_disc_page_model_mismatch"] += 1
                        continue
                    if own_p <= cand["price"] * 1.03 and _ad["next"] >= cand["price"] * 1.07 and _ad["typical"] >= cand["price"] * 1.08:
                        gap_pct = round((_ad["next"] - cand["price"]) / _ad["next"] * 100)
                        cand["ref_price"] = _ad["next"]
                        cand["saving_pct"] = gap_pct
                        cand["live_verified"] = True
                        cand["conf_score"] = min(95, 80 + min(15, gap_pct))
                        live_verified_wins += 1
                        diag["accepted"] += 1
                        _accept(cand)
                    else:
                        diag["reject_reasons"]["ark_disc_not_confirmed"] += 1
                    continue
                if ark_p > 0 and ark_p <= cand["price"] * g_thr:
                    diag["reject_reasons"][f"cheaper_on_arkhasfeen({ark_st})"] += 1
                    rules["stats"]["arkhas_cheaper_caught"] = safe_int(rules["stats"].get("arkhas_cheaper_caught")) + 1
                    continue

                if live_p > 0 and live_st:
                    if cand["exact_model"] and cand.get("variant_key"):
                        market_index.setdefault(cand["variant_key"], {})[live_st] = [live_p, now, live_link]

                    if live_p <= cand["price"] * 1.05:
                        fake_caught_this_run += 1
                        diag["reject_reasons"]["caught_cheaper_on_competitor_live"] += 1
                        rules["stats"]["fake_caught_live"] = safe_int(rules["stats"].get("fake_caught_live")) + 1
                        my_canon = cand.get("canonical_seller", "")
                        if my_canon and cand["old"] > cand["price"]:
                            store_modifiers[my_canon] = min(10, store_modifiers.get(my_canon, 0) + 1)
                        continue

                    if live_p >= cand["price"] * 1.07 and key_matched:
                        gap_pct = round((live_p - cand["price"]) / live_p * 100)
                        cand["deal_type"] = "أرخص من المنافسين (تحقق مباشر)"
                        cand["ref_price"] = live_p
                        cand["saving_pct"] = gap_pct
                        cand["lowest_other"] = live_p
                        cand["comp_store_id"] = live_st
                        cand["live_verified"] = True
                        cand["conf_score"] = min(99, max(cand["conf_score"], 80 + min(18, gap_pct)))
                        live_verified_wins += 1
                        if cand.get("kw"):
                            kw_scores[cand["kw"]] = min(100, kw_scores.get(cand["kw"], 0) + 2)
                        diag["accepted"] += 1
                        _accept(cand)
                        continue

                # القبول بدون منافس مباشر مسموح فقط للتاريخ القوي أو متوسط السوق القوي (وليس لخصم مشطوب غير مثبت)
                # V52.24: تيليجرام لا يخرج منه إلا عرض له مرجع مستقل: تاريخ سعر محفوظ لنا لهذا الإعلان، أو مقارنة مع متجر آخر.
                if cand["deal_type"] in ("أرخص من المنافسين", "أرخص من المنافسين (تحقق مباشر)", "هبوط تاريخي صامت موثق"):
                    diag["accepted"] += 1
                    _accept(cand)
                elif "يشترط إثبات مباشر" not in cand["deal_type"]:
                    # «أقل من متوسط سعر السوق للموديل»: مرجع سوقي لا يخص هذا الإعلان -> تبويب المحتملة (قرار المستخدم)
                    if _add_possible(clean_link, cand.get("title", ""), cand.get("store", ""), cand.get("category", "GEN"),
                                     cand.get("price", 0), cand.get("old", 0),
                                     "أقل من متوسط سعر الموديل بالسوق — بلا مرجع خاص بهذا الإعلان", cand.get("rating", 0),
                                     cand.get("reviews", 0), now):
                        diag["reject_reasons"]["model_avg_to_possible"] += 1
                else:
                    # خصم مشطوب: يُقبل فقط إذا أكدت صفحة المتجر الحية السعر الحالي والسعر المشطوب معاً
                    if own_old_p >= cand["price"] * 1.10 and own_old_p >= safe_int(cand.get("old")) * 0.85:
                        disc_live = round((own_old_p - cand["price"]) / own_old_p * 100)
                        if disc_live <= MAX_REALISTIC_DISC:
                            # V52.24: الخصم المشطوب وحده ليس مرجعاً مستقلاً -> تبويب المحتملة، لا تيليجرام (قرار المستخدم 11 ديسمبر)
                            if _add_possible(clean_link, cand.get("title", ""), cand.get("store", ""), cand.get("category", "GEN"),
                                             cand.get("price", 0), own_old_p,
                                             "خصم من صفحة المتجر بلا مرجع مستقل (لا تاريخ سعر لنا ولا مقارنة متجر)",
                                             cand.get("rating", 0), cand.get("reviews", 0), now):
                                diag["reject_reasons"]["strike_only_to_possible"] += 1
                            continue
                    diag["reject_reasons"]["unverified_discount_rejected"] += 1

        fail_counts = rules.setdefault("store_fail_counts", {})
        apply_store_cooldown(stores, store_diag, fail_counts, blocked_stores, now)   # V52.61

        # V52.71: تجميع أرقام المرحلة الثانية
        _deal_sent = sum(safe_int(dd.get("sent")) for dd in store_diag.values())
        _deferred = sum(safe_int(dd["reject_reasons"].get("carried_to_next_scan")) for dd in store_diag.values())
        _suppressed = sum(safe_int(dd["reject_reasons"].get("near_duplicate_suppressed")) for dd in store_diag.values())
        try:
            VERIFY_DIAG.update(verify_tally_from_scan(pre_candidates, deduped_pool, to_verify,
                                                      _deal_sent, _deferred, _suppressed))
        except Exception as _vt:
            VERIFY_DIAG["tally_error"] = 1   # V52.73: عطل التجميع يبان، ما يخليش البلوك فاضي في صمت
            log(f"⚠ تجميع المرحلة الثانية: {type(_vt).__name__}")
        RejectCounter._ctx = None   # V52.72: بعد التجميع، مفيش مرشح مرتبط بأي عدّاد

        for st in stores:
            d = store_diag[st["id"]]
            top_r = ", ".join(f"{k}:{v}" for k, v in d["reject_reasons"].most_common(4)) or "لا يوجد"
            log(f"📋 تشخيص [{st['name']}]: فريد={d['unique']} | موديل={d['exact_models']} | مقارن={d['cross_matched']} | مقبول={d['accepted']} | استبعاد=({top_r})")

        final_verified.sort(
            key=lambda x: (
                x["live_verified"],
                x["conf_score"],
                x["saving_pct"]
            ),
            reverse=True
        )

        for it in final_verified:   # V50.3: ما لم يُرسل فوراً يُرسل هنا بالترتيب القديم (الأفضل أولاً)
            _emit_deal(it)
        try:
            _wn = _watchlist_run(all_raw_items, history, state, rules, now)
            total_sent += _wn
        except Exception as _we:
            log(f"⚠ قائمة المتابعة: {type(_we).__name__}")

        # حفظ وسيط فور انتهاء الإرسال حتى لا تضيع حالة التكرار لو قُتلت الجولة لاحقاً
        # V52.6: قياس ضغط الحجب على أمازون (أحداث حجب لكل صفحة نجحت) وحفظه لتصغير ميزانية المسحة القادمة.
        # عدّادات FETCH_FAIL تراكمية داخل العملية الواحدة، فنطرح لقطة المسحة السابقة للحصول على فرق هذه المسحة.
        try:
            _ff_amz = FETCH_FAIL.get("amazon") or Counter()
            _blk_now = sum(v for k, v in _ff_amz.items() if k.endswith("_blocked") or k.endswith("_blocked_page"))
            _ok_now = safe_int(_ff_amz.get("pages_ok"))
            _snap = rules.get("amz_ff_snapshot") if isinstance(rules.get("amz_ff_snapshot"), dict) else {}
            _blk_d = _blk_now - safe_int(_snap.get("blocked"))
            _ok_d = _ok_now - safe_int(_snap.get("ok_pages"))
            if _blk_d < 0 or _ok_d < 0:   # عملية جديدة: العدّادات بدأت من الصفر
                _blk_d, _ok_d = _blk_now, _ok_now
            if _ok_d > 0:
                rules["amz_block_pressure"] = round(_blk_d / float(_ok_d), 2)
            elif _blk_d > 0:
                rules["amz_block_pressure"] = 9.99   # حجب كامل بلا صفحة ناجحة
            rules["amz_ff_snapshot"] = {"blocked": _blk_now, "ok_pages": _ok_now}
            rules["amz_budget_last"] = {"blocked": _blk_d, "ok_pages": _ok_d, "tier": rules.get("amz_budget_tier", "normal")}
        except Exception as _bpe:
            log(f"⚠ قياس ضغط الحجب: {type(_bpe).__name__}")

    finally:
        if len(history) > 45000:
            sorted_h = sorted(history.items(), key=lambda kv: safe_int(kv[1].get("ts") if isinstance(kv[1], dict) else 0))
            history = dict(sorted_h[-45000:])
        if len(market_index) > 15000:
            sorted_m = sorted(
                market_index.items(),
                key=lambda kv: max((safe_int(r[1]) for r in kv[1].values()), default=0)
            )
            market_index = dict(sorted_m[-15000:])
        if len(rules.get("model_baselines", {})) > 15000:
            sorted_mb = sorted(rules["model_baselines"].items(), key=lambda kv: safe_int(kv[1].get("ts") if isinstance(kv[1], dict) else 0))
            rules["model_baselines"] = dict(sorted_mb[-15000:])

        try:
            check_store_outage_alerts(rules, store_diag, now)
        except Exception as _oae:
            log(f"⚠ تنبيه تعطل المتاجر: {type(_oae).__name__}")

        save_json(STATE_FILE, state)
        save_json(HISTORY_FILE, history)
        rules["fetch_backoff"] = {k: round(v, 2) for k, v in BOT_BACKOFF.items() if v > 0.5}   # V48.1
        save_rules(rules)
        save_json(MARKET_FILE, market_index)
        if ARK_PAUSE["until"] > 0 and not BROWSER_FETCH:
            blocked_stores["arkhasfeen"] = int(ARK_PAUSE["until"])
        else:
            blocked_stores.pop("arkhasfeen", None)
        save_json(BLOCKED_FILE, blocked_stores)
        try:
            _stats = load_json(STATS_FILE)
            _runs = _stats.get("runs", []) if isinstance(_stats, dict) else []
            # V52.20: عيّنة قصيرة (حتى 6) من صفحة التابلت: العنوان والسعر وهل هي موديل مطابق — قياس فقط.
            # الغرض: القرار التالي بشأن مصدر التابلت يُبنى على ما يرجّعه فعلاً، بدل التخمين من عدّاد فارغ.
            try:
                _tab_sample = [{"t": str(_it.get("title") or "")[:70], "p": _it.get("price"), "m": bool(_it.get("exact_model")), "x": bool(_it.get("via_proxy"))}
                               for _it in (all_raw_items or []) if str(_it.get("kw") or "") == "amz_ipad"][:6]
            except Exception:
                _tab_sample = []
            try:   # V52.61: الأثر بيتقاس آخر المسحة (بعد التقييم والإرسال) وبعددين منفصلين
                _impact_note(rules, "friendsite", safe_int(FRIENDSITE_DIAG.get("candidates")),
                             safe_int(FRIENDSITE_DIAG.get("sent")))
            except Exception as _ie2:
                log(f"⚠ عدّاد الأثر: {type(_ie2).__name__}")
            _runs.append({
                "ts": now, "run": rules.get("run_counter", 0), "sent": total_sent,
                "stores": {sid_: {"opened": d_["opened"], "raw": d_["raw"], "unique": d_["unique"], "exact": d_["exact_models"],
                                  "cross": d_["cross_matched"], "accepted": d_["accepted"], "sent": d_["sent"],
                                  "rejects": dict(d_["reject_reasons"]),
                                  "evaluated": safe_int(d_.get("evaluated")),
                                  "outcome": outcome_snapshot(d_),
                                  "fetch_fail": dict(FETCH_FAIL.get(sid_, {})),
                                  "backoff_s": round(BOT_BACKOFF.get(sid_, 0), 1)} for sid_, d_ in store_diag.items()},
                "ark_discovery": dict(ARK_DISC_DIAG), "tg_leads": dict(TG_LEAD_DIAG), "ark_oracle": dict(ARK_ORACLE_DIAG), "watch": dict(WATCH_DIAG), "exp": {"mode": str(rules.get("exp_mode") or ""), "paced": bool(rules.get("exp_paced_applied")), "depth": bool(rules.get("exp_depth_applied")), "req_paced": bool(rules.get("exp_paced_req")), "req_depth": bool(rules.get("exp_depth_req")), "audit": dict(EXP_AUDIT)}, "comp_lookup": dict(COMP_LOOKUP_DIAG), "friendsite": dict(FRIENDSITE_DIAG), "model_median": dict(MODEL_MEDIAN_DIAG), "amz_pages": dict(AMZ_PAGE_DIAG), "seasonal": dict(SEASONAL_DIAG), "amz_hours": dict(AMZ_HOUR_DIAG), "verify": dict(VERIFY_DIAG), "mdl_nooffer": dict(MDL_NOOFFER_DIAG), "send_carry": {"cap": SEND_CAP_PER_SCAN, "depth": len(rules.get("send_carry") or []), "left": safe_int(SEND_BUDGET.get("left")), **dict(CARRY_DIAG)}, "impact": dict(rules.get("impact") or {}), "noon_rating": dict(NOON_RATING_DIAG), "browser": dict(BROWSER_DIAG), "browser_used": _BROWSER.get("which", ""),
                "lowqta": dict(LQ_DIAG),
                "by_cat": dict(CAT_DIAG),
                "kw_raw": dict(KW_RAW),
                "tablet_sample": _tab_sample,
            })
            if BROWSER_FETCH:
                log(f"🌐 المتصفح ({_BROWSER.get('which', '')}): {dict(BROWSER_DIAG)} | أرخص فين: { {k: v for k, v in ARK_DISC_DIAG.items() if k.startswith(('browser', 's_', 'deals_'))} }")
            save_json(STATS_FILE, {"runs": _runs[-200:]})
            try:
                _daily_report(rules, _runs, now)
            except Exception as _dre:
                log(f"⚠ التقرير اليومي: {type(_dre).__name__}")
        except Exception as e:
            log(f"⚠ تعذر حفظ stats.json: {e}")
        _ark_oracle_finish()
        git_ok = commit_state(state, history, rules, market_index)

    pos = safe_int(rules.get("stats", {}).get("total_positive"))
    neg = safe_int(rules.get("stats", {}).get("total_negative"))
    auto_wins = safe_int(rules.get("stats", {}).get("auto_verified_wins"))
    total_fakes_ever = safe_int(rules.get("stats", {}).get("fake_caught_live"))
    google_fakes_ever = safe_int(rules.get("stats", {}).get("google_cheaper_caught"))
    human_fb = pos + neg
    if human_fb > 0:
        accuracy_txt = f"الدقة من تقييمك: {round(pos / human_fb * 100, 1)}% ({pos}👍 / {neg}👎)"
    else:
        accuracy_txt = "لا يوجد تقييم يدوي مسجل بعد — الدقة غير محسوبة (استخدم أزرار 👍/👎 تحت كل صفقة)"

    elapsed = (time.time() - t0) / 60.0
    total_unique = sum(d["unique"] for d in store_diag.values())
    summary_lines = [
        f"📊 <b>ملخص جولة رادار التحقق الصارم (V41 — جولة #{rules.get('run_counter', 1)})</b>",
        f"🔎 سلع فريدة مفحوصة: <b>{total_unique:,}</b> | 🗂 قاعدة أسعار السوق: <b>{len(market_index):,} موديل</b>",
        f"🛡 درع العروض الوهمية: إحباط <b>{fake_caught_this_run}</b> منافس أرخص (إجمالي: {total_fakes_ever:,}) + <b>{google_caught_this_run}</b> أرخص في جوجل (إجمالي: {google_fakes_ever:,})",
        f"🏆 صفقات مؤكدة بالتحقق المباشر في هذه الجولة: <b>{live_verified_wins}</b>",
        ""
    ]
    for st in stores:
        sid, sname = st["id"], st["name"]
        d = store_diag[sid]
        if d["opened"]:
            summary_lines.append(
                f"✅ <b>{sname}</b>: فُحص {d['unique']} | موديل {d['exact_models']} "
                f"| مقارن {d['cross_matched']} | قُبل {d['accepted']} | أُرسل <b>{d['sent']}</b>"
            )
        else:
            summary_lines.append(f"❌ <b>{sname}</b>: تعذر الفتح")

    if cat_sent_counter:
        cat_summary = " | ".join(f"{k}: {v}" for k, v in cat_sent_counter.most_common())
        summary_lines.append(f"\n📂 <b>الأقسام المرسلة</b>:\n{cat_summary}")

    summary_lines.append(f"\n🧠 <b>التعلم الذاتي</b>: {accuracy_txt} | 🎯 {auto_wins} إشارة تلقائية (السعر ارتفع بعد النشر)")
    if blocked_stores:
        blocked_names = "، ".join(sorted(blocked_stores.keys()))
        summary_lines.append(f"⏸ متاجر موقوفة مؤقتاً بسبب الحجب: {blocked_names}")
    summary_lines.append(f"💾 حالة الذاكرة: {'تم الحفظ في GitHub ✅' if git_ok else 'محفوظ محلياً فقط ⚠️'}")
    summary_lines.append(f"⏱ الوقت: {elapsed:.1f} دقيقة | 📨 إجمالي الصفقات المرسلة: <b>{total_sent}</b>")
    # V52.64: عمق طابور الترحيل في سطر الصحة — عشان نشوف لو بيتكدس
    log(f"🚦 سقف الإرسال {SEND_CAP_PER_SCAN}/مسحة — مُرسل {total_sent} — عمق طابور الترحيل {len(rules.get('send_carry') or [])} "
        f"(رُحّل {CARRY_DIAG.get('deferred', 0)} | دخل {CARRY_DIAG.get('injected', 0)} | سقط بالعمر {CARRY_DIAG.get('dropped_age', 0)} "
        f"| سقط بالأقدمية {CARRY_DIAG.get('dropped_oldest', 0)})")
    summary_text = "\n".join(summary_lines)
    log("--- انتهت الجولة ---\n" + summary_text)
    send_telegram_summary(summary_text)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        tb = traceback.format_exc()
        log(tb)
        send_telegram_summary("❌ خطأ غير متوقع في الرادار:\n" + tb[-1500:])
        sys.exit(1)
