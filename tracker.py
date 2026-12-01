#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
رادار الصفقات المصري الاحترافي — V42.1 (High-Precision Multi-Source & Resilient Engine)
==========================================================================================
التحسينات الجذرية في V42.1:
1. معالجة حجب واستعلامات أرخص فين (arkhasfeen.com) ببصمة متصفح حقيقية وإعادة محاولة ذكية وتقليل حالات mp_lookup_failed.
2. تحسين فتح جوميا والمتاجر المتقطعة عبر تنويع آليات الجلب وتقليل أسباب الفشل المتكرر.
3. موازنة ذكية بين الدقة والعدد المرسل: رفض العروض الوهمية والأسعار الأعلى من السوق، وقبول الصفقات ذات الإثبات الحقيقي (منافس أرخص / خصم صفحة متجر حقيقي / هبوط تاريخي أو متوسط موديل).
4. منع التكرار لمدة 14 يوماً بالرابط وهوية المنتج مع حفظ ومزامنة نظيفة لملفات الذاكرة على GitHub.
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
from collections import Counter, defaultdict
from typing import Any, Dict, List, Optional, Set, Tuple

print("⚡ بدء تشغيل محرك الصفقات V42.1 (معايير صارمة + تحقق مباشر + فحص جوجل وأرخص فين + تحسين جوميا)...", flush=True)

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

MIN_CONF_VERIFIED = int(os.environ.get("MIN_CONF_VERIFIED", 68))

MAX_DEALS_AMAZON = 15
MAX_DEALS_NOON = 12
MAX_DEALS_JUMIA = 10
MAX_DEALS_OTHER = int(os.environ.get("MAX_DEALS_PER_STORE", 7))
MAX_TOTAL_SENT_PER_RUN = 30

REALERT_DAYS = 14
REALERT_MIN_EXTRA_DROP_RATIO = 0.90

MAX_WORKERS = 12
VERIFY_WORKERS = 6
MAX_LIVE_VERIFICATIONS = 65

DATA_DIR = "data" if os.path.isdir("data") else "."
STATE_FILE = os.path.join(DATA_DIR, "sent_deals.json")
HISTORY_FILE = os.path.join(DATA_DIR, "history.json")
RULES_FILE = os.path.join(DATA_DIR, "learned_rules.json")
MARKET_FILE = os.path.join(DATA_DIR, "market_index.json")
BLOCKED_FILE = os.path.join(DATA_DIR, "blocked_stores.json")
STATS_FILE = os.path.join(DATA_DIR, "stats.json")

LEGACY_CUTOFF_TS = 1795543920  # 2026-11-24 18:12 UTC
LEGACY_TTL_DAYS = 3
PROOF_MAX_AGE = 3 * DAY
STRICT_MATCH_CATS = {"MOB", "LAP", "TV", "APPL"}
STORE_COOLDOWN = 4 * 3600

UA_LIST = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Safari/605.1.15",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:127.0) Gecko/20100101 Firefox/127.0",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
]
AR_LANG = "ar-EG,ar;q=0.9,en-US;q=0.8,en;q=0.7"

_DOMAIN_SEMAPHORES: Dict[str, threading.Semaphore] = {
    "jumia": threading.Semaphore(2),
    "amazon": threading.Semaphore(1),
    "noon": threading.Semaphore(3),
}
_DEFAULT_SEM = threading.Semaphore(4)
AMZ_MIN_GAP = 3.0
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
            clean[k] = {"pts": valid_pts, "ts": ts_latest}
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
                    valid_stores[str(st_id)] = [p_v, ts_v, str(rec[2]) if len(rec) > 2 else ""]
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
    page_cursors = {str(k): safe_int(v, 1) for k, v in (raw_rules.get("page_cursors") or {}).items() if 1 <= safe_int(v, 1) <= 8}

    schema_ver = safe_int(raw_rules.get("schema_version"), 0)
    if schema_ver < 41:
        kw_scores: Dict[str, int] = {}
        log("🧹 ترقية الذاكرة إلى V42.1: إعادة معايرة نقاط الكلمات وتطهير الكلمات العامة.")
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

    stats_raw = raw_rules.get("stats") or {}
    return {
        "schema_version": 42,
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
        "keyword_scores": kw_scores,
        "model_baselines": model_baselines,
        "stats": {
            "total_positive": safe_int(stats_raw.get("total_positive")),
            "total_negative": safe_int(stats_raw.get("total_negative")),
            "auto_verified_wins": safe_int(stats_raw.get("auto_verified_wins")),
            "fake_caught_live": safe_int(stats_raw.get("fake_caught_live")),
            "google_cheaper_caught": safe_int(stats_raw.get("google_cheaper_caught")),
            "arkhas_cheaper_caught": safe_int(stats_raw.get("arkhas_cheaper_caught")),
            "last_decay_ts": safe_int(stats_raw.get("last_decay_ts"))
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


def _is_git_rebase_in_progress() -> bool:
    res = subprocess.run(["git", "rev-parse", "--git-dir"], capture_output=True, text=True, check=False)
    if res.returncode != 0:
        return False
    git_dir = res.stdout.strip()
    return os.path.exists(os.path.join(git_dir, "rebase-merge")) or os.path.exists(os.path.join(git_dir, "rebase-apply"))


def commit_state(state: dict, history: dict, rules: dict, market_index: dict) -> bool:
    target_files = [f for f in (STATE_FILE, HISTORY_FILE, RULES_FILE, MARKET_FILE, BLOCKED_FILE, STATS_FILE) if os.path.exists(f)]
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
            ["git", "commit", "-m", "chore: update radar verified memory V42.1", "--only", "--"] + target_files,
            capture_output=True, text=True, check=False
        )
        if c_res.returncode != 0:
            return False

        pull_res = subprocess.run(["git", "pull", "--rebase", "origin", "main"], capture_output=True, text=True, check=False)
        if pull_res.returncode != 0:
            if _is_git_rebase_in_progress():
                subprocess.run(["git", "rebase", "--abort"], capture_output=True, check=False)
            save_json(STATE_FILE, state)
            save_json(HISTORY_FILE, history)
            save_json(RULES_FILE, rules)
            save_json(MARKET_FILE, market_index)
            return False

        push_res = subprocess.run(["git", "push", "origin", "main"], capture_output=True, text=True, check=False)
        if push_res.returncode == 0:
            log("💾 تم حفظ ومزامنة الذاكرة والسجل السوقي في GitHub بنجاح.")
            return True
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
        return msg_id if msg_id > 0 else None
    return None


def send_telegram_summary(message: str) -> bool:
    if not BOT_TOKEN or not CHAT_ID:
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
        blocked_keywords: List[str] = list(rules.get("blocked_keywords", {}))
        blocked_bigrams: List[str] = list(rules.get("blocked_bigrams", {}))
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
    storage_
