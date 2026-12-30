"""تصدير بيانات موقع العروض (docs/data.json) من حالة البوت — قراءة فقط، لا طلبات شبكة جديدة.
أي خطأ هنا لا يجب أن يوقف البوت: الاستدعاء داخل try/except في tracker.py."""
from __future__ import annotations

import json
import os
import re
import time
from typing import Any, Dict, List

DAY = 86400
SITE_DIR = "docs"
SITE_DATA = os.path.join(SITE_DIR, "data.json")
DEALS_WINDOW_DAYS = 14
# V51.5: نافذة الحداثة على الموقع (بالساعات). تُغيَّر بمتغير بيئة واحد دون المساس بالمنطق.
SITE_DEALS_MAX_AGE_H = float(os.environ.get("SITE_DEALS_MAX_AGE_H", "6") or 6)       # قائمة العروض الرئيسية
SITE_POSSIBLE_MAX_AGE_H = float(os.environ.get("SITE_POSSIBLE_MAX_AGE_H", "24") or 24)   # تبويب «عروض محتملة»
MAX_DEALS = 400
MAX_POSSIBLE = 1500
POSSIBLE_OWN_CAP = 300     # V51.8: مجموعة «سعرها أقل من وسيطها التاريخي» تأتي أولاً
POSSIBLE_NOREF_CAP = 250   # V52.24b: مكان محجوز للعروض اللي بلا مرجع (تظهر للمراجعة بدل ما تختفي آخر القائمة)
POSSIBLE_TOTAL_CAP = 800   # V52.24: رفعه المستخدم (11 ديسمبر) ليرى عروض «بلا مرجع» قبل أن تدور خارج النافذة. يُقاس ثم يُستقر على رقم
MAX_COMPARE = 150
COMPARE_MAX_AGE = 72 * 3600

CAT_LABELS = {
    "MOB": "موبايلات", "LAP": "لابتوبات", "TV": "شاشات وتلفزيونات", "APPL": "أجهزة منزلية",
    "GROC": "بقالة وسوبرماركت", "PERF": "عطور وعناية", "FASH": "أزياء وأحذية", "WATCH": "ساعات",
    "TOOLS": "عدد يدوية وكهربائية", "GEN": "أخرى", "ACC": "اكسسوارات موبايل", "ELEC": "إلكترونيات",
}

_NORM = str.maketrans({"أ": "ا", "إ": "ا", "آ": "ا", "ة": "ه", "ى": "ي", "ـ": ""})


def _n(s: str) -> str:
    return re.sub(r"[\u064B-\u065F]", "", str(s or "").lower().translate(_NORM))


_ACC_RE = re.compile(
    r"جراب|كفر|غطاء موبايل|غطاء هاتف|واقي|حماي[ةه] الشاش|سكرين|شاش[ةه] حماي|لاصق حماي|شاحن|كابل|كيبل|وصل[ةه]|محول|"
    r"حامل موبايل|حامل هاتف|حامل تليفون|ستاند موبايل|بوب سوكت|"
    r"\b(case|cover|protector|screen guard|tempered|charger|charging|cable|usb[- ]?c|lightning|adapter|phone holder|phone stand|magsafe|pop ?socket)\b")
_TOOLS_RE = re.compile(
    r"مفك|شنيور|دريل|مثقاب|منشار|مطرق[ةه]|زراديه|كماش[ةه]|مفتاح ربط|طقم عد[ةه]|عد[ةه] شغل|عد[ةه] يد|صندوق عد[ةه]|ماكينه لحام|لحام|"
    r"صاروخ|سنفر[ةه]|مسدس سيليكون|ميزان ليزر|ميزان مياه|متر ليزر|كمبروسر|"
    r"\b(drill|screwdriver|wrench|pliers|hammer|saw|grinder|sander|tool ?kit|tool ?set|socket set|impact driver|jigsaw|router bit)\b")
_PHONE_EXCL_RE = re.compile(r"تابلت|ايباد|ipad|\btab\b|ساع[ةه]|watch|band|سماع|airpods|earbuds|buds|headphone|باور بانك|power ?bank")
_ELEC_RE = re.compile(
    r"سماع|ساع[ةه] ذكي|اير ?بودز|ماوس|كيبورد|راوتر|ماسح|كاميرا|سبيكر|مكبر صوت|باور بانك|تابلت|ايباد|بروجيكتور|طابع[ةه]|هارد|فلاش|ذاكر[ةه]|جيم ?باد|"
    r"\b(airpods|earbuds|buds|headphone|headset|mouse|keyboard|router|speaker|power ?bank|tablet|ipad|smart ?watch|projector|printer|ssd|webcam|gamepad|monitor)\b")


def site_cat(title: str, cat: str) -> str:
    """تصنيف الموقع (أدق من تصنيف البوت): موبايلات | اكسسوارات موبايل | إلكترونيات | عدد يدوية وكهربائية."""
    t = _n(title)
    if _ACC_RE.search(t) and cat not in ("TV", "APPL", "PERF", "FASH", "GROC"):
        return "ACC"
    if cat == "TOOLS" or (cat in ("GEN", "APPL", "ELEC", "LAP") and _TOOLS_RE.search(t)):
        return "TOOLS"
    if cat == "MOB":
        return "ELEC" if _PHONE_EXCL_RE.search(t) else "MOB"
    if cat in ("LAP", "TV", "WATCH"):
        return "ELEC"
    if cat in ("GEN", "APPL") and _ELEC_RE.search(t):
        return "ELEC"
    return cat or "GEN"



def _link_key(link: str) -> str:
    """مفتاح موحّد للرابط: أحرف صغيرة، بلا بارامترات ولا سلاش أخير. يُستخدم في كل التجميع حتى لا يتكرر المنتج."""
    return (link or "").lower().split("?")[0].rstrip("/")


def _hist_stats(history: Dict[str, Any], link: str, now: int) -> Dict[str, Any]:
    """متوسط/أدنى/أعلى سعر من تاريخنا الخاص (آخر 30 يوم) لنفس الرابط. فارغ إن لم يوجد تاريخ كافٍ."""
    key = _link_key(link)
    rec = history.get(key) or history.get(link) or {}
    pts = rec.get("pts") if isinstance(rec, dict) else None
    if not pts:
        return {}
    cutoff = now - 30 * DAY
    by_day: Dict[int, int] = {}
    for p in pts:
        try:
            ts, pr = int(p[0]), int(p[1])
        except Exception:
            continue
        if ts >= cutoff and pr > 0:
            by_day[ts // DAY] = pr
    if len(by_day) < 2:
        # V52.25: حتى مع يوم واحد نرجّع عدد القراءات، والواجهة تقول «مش كفاية» بدل ما تعرض رقمًا مبنيًا على بيانات رقيقة
        _n1 = 0
        for p in pts:
            try:
                ts, pr = int(p[0]), int(p[1])
            except Exception:
                continue
            if ts >= cutoff and pr > 0:
                _n1 += 1
        return {"obs_days": len(by_day), "days": len(by_day), "n": _n1}
    vals = sorted(by_day.values())
    # V52.25: نضيف الوسيط وعدد القراءات وآخر القراءات كما شفناها بالترتيب (من غير ملء أي يوم ناقص)
    _n = 0
    _raw: List[int] = []
    for p in pts:
        try:
            ts, pr = int(p[0]), int(p[1])
        except Exception:
            continue
        if ts >= cutoff and pr > 0:
            _n += 1
            _raw.append(pr)
    _med = vals[len(vals) // 2] if len(vals) % 2 else int(round((vals[len(vals) // 2 - 1] + vals[len(vals) // 2]) / 2))
    return {"obs_days": len(vals), "days": len(vals), "n": _n, "med": _med, "spark": _raw[-16:],
            "avg": int(round(sum(vals) / len(vals))), "min": vals[0], "max": vals[-1]}


def _label_from_key(k: str) -> str:
    parts = [p for p in k.split("|") if p]
    if not parts:
        return k
    return " ".join(parts[1:]).replace("-", " ") if len(parts) > 1 else parts[0]


def _health() -> dict:
    """سطر صحة: آخر مسح وعدد ما قُرئ من أمازون/نون وهل المتجر متباطئ (يبين للمستخدم لماذا قد تقل العروض)."""
    try:
        with open("stats.json", encoding="utf-8") as f:
            r = (json.load(f).get("runs") or [])[-1]
        stt = r.get("stores", {})
        return {"run": r.get("run"), "ts": r.get("ts"), "sent": r.get("sent"),
                "amazon_raw": stt.get("amazon", {}).get("raw"), "noon_raw": stt.get("noon", {}).get("raw"),
                "amazon_backoff": stt.get("amazon", {}).get("backoff_s"), "noon_backoff": stt.get("noon", {}).get("backoff_s")}
    except Exception:
        return {}


_ALERT_URL_RE = re.compile(r"\U0001f517\s*(https?://\S+)")


def _display_link(v: dict) -> str:
    """رابط العرض الأصلي: state['link'] مُصغَّر الأحرف (مفتاح مطابقة)، فنفضّل url المحفوظ أو المستخرج من نص التنبيه."""
    u = str(v.get("url") or "")
    if u.startswith("http"):
        return u
    m = _ALERT_URL_RE.search(str(v.get("alert") or ""))
    if m:
        import html as _h
        return _h.unescape(m.group(1)).rstrip(".,،")
    u = str(v.get("link") or "")
    # إصلاح حالة الأحرف: ASIN أمازون ورمز نون كلاهما بأحرف كبيرة معياريًا، والمسار حساس للحالة
    if "amazon.eg" in u:
        u = re.sub(r"(/(?:dp|gp/product)/)([a-z0-9]{10})", lambda m2: m2.group(1) + m2.group(2).upper(), u)
    elif "noon.com" in u:
        u = re.sub(r"(/n)([0-9]+[a-z]?)(/)", lambda m2: m2.group(1) + m2.group(2).upper() + m2.group(3), u)
    return u


def safe_ts(x) -> int:
    try:
        return int(x or 0)
    except Exception:
        return 0


def build_site_data(state: dict, history: dict, market_index: dict, possible: Dict[str, dict], now: int | None = None) -> dict:
    now = int(now or time.time())
    cutoff = now - min(DEALS_WINDOW_DAYS * DAY, int(SITE_DEALS_MAX_AGE_H * 3600))

    deals: List[dict] = []
    for h, v in state.items():
        if not isinstance(v, dict):
            continue
        ts = int(v.get("ts") or 0)
        if ts < cutoff or not v.get("link") or not v.get("price"):
            continue
        if v.get("via") == "watch":
            continue   # V50.5: قائمة المتابعة شخصية، لا تظهر في الموقع العلني
        disp_link = _display_link(v)
        if not disp_link.startswith("http"):
            continue
        site = v.get("site") if isinstance(v.get("site"), dict) else {}
        hs = _hist_stats(history, v.get("link", ""), now)
        cat = site_cat(v.get("title", ""), v.get("category") or "GEN")
        deals.append({
            "id": str(h)[:10],
            "title": v.get("title", ""),
            "store": v.get("store", ""),
            "cat": cat,
            "price": int(v.get("price")),
            "ts": ts,
            "link": disp_link,
            "img": site.get("img", ""),
            "ref": site.get("ref_price", 0),
            "save_pct": site.get("saving_pct", 0),
            "dtype": site.get("deal_type", ""),
            "rating": site.get("rating", 0),
            "reviews": site.get("reviews", 0),
            "via": v.get("via", ""),
            "src_age_h": v.get("src_age_h"),
            "hist": hs,
        })
    deals.sort(key=lambda d: d["ts"], reverse=True)
    deals = deals[:MAX_DEALS]

    _pp: Dict[str, dict] = {}
    for p in sorted((p for p in possible.values() if isinstance(p, dict)), key=lambda p: p.get("drop_pct", 0), reverse=True):
        k = _link_key(p.get("link"))
        if not k:
            continue
        old = _pp.get(k)
        if old is None or (not old.get("img") and p.get("img")):
            _pp[k] = p
    _pcut = now - int(SITE_POSSIBLE_MAX_AGE_H * 3600)
    _fresh = [p for p in _pp.values() if safe_ts(p.get("ts")) >= _pcut]
    _own = sorted((p for p in _fresh if isinstance(p.get("own"), dict)), key=lambda p: (-int(p["own"].get("drop") or 0), -int(p["own"].get("days") or 0)))[:POSSIBLE_OWN_CAP]
    _own_ids = {id(p) for p in _own}
    _rest = [p for p in _fresh if id(p) not in _own_ids]   # (مرتبة أصلاً بنسبة الخصم المكتوب)
    # V52.24b: العروض اللي جاية من مسارات «بلا مرجع» (صفحة تعذّر التحقق منها، خصم مشطوب، متوسط موديل، أرخص فين فشل)
    # نسبة خصمها المكتوبة صفر، فكانت بتنزل آخر القائمة وتختفي عند سقف العرض — وده كان بيخالف طلب المستخدم
    # إنها تظهر للمراجعة. بنحجز لها مكان قبل الباقي، الأحدث أولاً.
    _noref = sorted(
        (p for p in _rest if str(p.get("why") or "") and
         ("بلا مرجع" in str(p.get("why")) or "تعذر التحقق من صفحة المنتج" in str(p.get("why")) or "لم نتأكد من أرخص سعر" in str(p.get("why")))),
        key=lambda p: -safe_ts(p.get("ts")), reverse=False)[:POSSIBLE_NOREF_CAP]
    _noref_ids = {id(p) for p in _noref}
    _rest2 = [p for p in _rest if id(p) not in _noref_ids]
    poss = (_own + _noref + _rest2)[:POSSIBLE_TOTAL_CAP]
    for p in poss:
        p["cat"] = site_cat(p.get("title", ""), p.get("cat") or "GEN")
        p["hist"] = _hist_stats(history, p.get("link", ""), now)

    _LM_CODE_RE = re.compile(r"^(?=.*[a-z])(?=.*\d)[a-z0-9]{3,}$")
    _LM_TV_PFX_RE = re.compile(r"^(?:32|40|42|43|48|50|55|58|60|65|70|75|77|83|85|86|98|100)([a-z][a-z0-9]{3,})$")
    _LM_SKIP_TIERS = {"", "plus", "mini", "se", "air"}

    def _canon_st(sid: str) -> str:
        s = _n(sid)
        if "cairo" in s or "كايرو" in s:
            return "cairosales"
        return sid

    def _loose_key(vk: str) -> str:
        parts = vk.split("|")
        if len(parts) < 9:
            return ""
        cat, brand, model, tiers, storage, inch, _vw, cpu, gpu = parts[:9]
        ram = parts[9] if len(parts) > 9 else ""
        if cat not in ("TV", "APPL", "TOOLS", "MOB", "LAP", "WATCH") or not brand or not model or model.startswith("W:") or "-" in model:
            return ""
        if cat == "TV" and inch:
            mtv = _LM_TV_PFX_RE.match(model)
            if mtv:
                model = mtv.group(1)
        if not _LM_CODE_RE.match(model):
            return ""
        if cat == "TV":
            return f"{cat}|{brand}|{model}|{inch}|{'' if tiers in _LM_SKIP_TIERS else tiers}" if inch else ""
        if cat == "MOB":
            return f"{cat}|{brand}|{model}|{storage}|{ram}|{tiers}" if storage else ""
        if cat == "LAP":
            return f"{cat}|{brand}|{model}|{cpu}|{storage}|{gpu}"
        if cat in ("APPL", "TOOLS"):
            return f"{cat}|{brand}|{model}|{'' if tiers in _LM_SKIP_TIERS else tiers}"
        return f"{cat}|{brand}|{model}|{tiers}"

    # دمج نفس الموديل في مقارنة الموقع سواء بالمفتاح الصارم أو المفتاح المرن الآمن
    _cmp_groups: Dict[str, Dict[str, dict]] = {}
    _cmp_keys_seen: set = set()
    for k, stores in market_index.items():
        if not isinstance(stores, dict):
            continue
        gk = k if len(stores) >= 2 else (_loose_key(k) or k)
        bucket = _cmp_groups.setdefault(gk, {})
        for sid, rec in stores.items():
            try:
                pr, ts, link = int(rec[0]), int(rec[1]), str(rec[2])
            except Exception:
                continue
            ttl = str(rec[3]) if len(rec) > 3 and rec[3] else ""
            if pr > 0 and now - ts <= COMPARE_MAX_AGE:
                cs = _canon_st(str(sid))
                prev = bucket.get(cs)
                if not prev or ts > prev["ts"] or (ts == prev["ts"] and pr < prev["price"]):
                    bucket[cs] = {"store": cs, "price": pr, "ts": ts, "link": link, "title": ttl}
        if len(stores) >= 2:
            _cmp_keys_seen.add(gk)

    compare: List[dict] = []
    for k, store_rows in _cmp_groups.items():
        if len(store_rows) < 2:
            continue
        rows = sorted(store_rows.values(), key=lambda r: r["price"])
        lo, hi = rows[0]["price"], rows[-1]["price"]
        if k not in _cmp_keys_seen and hi > lo * 1.38:
            continue   # نطاق أضيق للمطابقة المرنة لمنع خلط موديلين مختلفين
        gap = (hi - lo) / hi
        if gap < 0.08 or gap > 0.45:
            continue
        _t0 = next((r["title"] for r in rows if r.get("title")), "")
        compare.append({
            "key": k,
            "label": _t0 or _label_from_key(k),
            "cat": site_cat(_t0 or _label_from_key(k), k.split("|")[0]),
            "gap_pct": round(gap * 100),
            "gap": hi - lo,
            "price": lo,
            "ts": max(r["ts"] for r in rows),
            "rows": rows,
        })
    compare.sort(key=lambda c: c["gap_pct"], reverse=True)
    compare = compare[:MAX_COMPARE]

    # V52.25: سلال منفصلة كما طلب المستخدم (11 ديسمبر) — عرض على الموقع فقط، ولا تغيّر أي شيء يُرسل لتيليجرام:
    # «الخصم المكتوب أكبر من الحقيقي»، «لسه بنجمع تاريخه» (أقل من 3 أيام رصد)، والباقي «محتاج مراجعة».
    inflated: List[dict] = []
    collecting: List[dict] = []
    review: List[dict] = []
    for p in poss:
        why = str(p.get("why") or "")
        h = p.get("hist") if isinstance(p.get("hist"), dict) else {}
        _d = int(h.get("days") or h.get("obs_days") or 0)
        if "السعر القديم مشكوك" in why:
            inflated.append(p)
        elif 0 < _d < 3:
            collecting.append(p)
        else:
            review.append(p)
    for d in deals:
        h = d.get("hist") if isinstance(d.get("hist"), dict) else {}
        _d = int(h.get("days") or h.get("obs_days") or 0)
        if 0 < _d < 3:
            collecting.append(d)

    # لا نكرر مصفوفة possible بجانب السلال الثلاث (collecting/inflated/review) — ده كان بيضاعف حجم الملف (~495 KB مكررة).
    return {"generated": now, "cat_labels": CAT_LABELS, "deals": deals, "possible_count": len(poss), "compare": compare,
            # V52.27: من غير سقوف لكل سلة — كل اللي في تبويب «محتملة» لازم يكون قابل للوصول من قسم من الأقسام.
            "collecting": collecting, "inflated": inflated, "review": review, "health": _health()}


def export_site(state: dict, history: dict, market_index: dict, possible: Dict[str, dict]) -> bool:
    now = int(time.time())
    merged: Dict[str, dict] = {}
    try:   # عروض «محتملة» من الجولات السابقة تبقى حسب SITE_POSSIBLE_MAX_AGE_H (الافتراضي 24 ساعة)
        with open(SITE_DATA, encoding="utf-8") as f:
            prev_data = json.load(f)
        prev_items = prev_data.get("possible")
        if not isinstance(prev_items, list):
            prev_items = (prev_data.get("collecting") or []) + (prev_data.get("inflated") or []) + (prev_data.get("review") or [])
        sent_links_quick = {_link_key(v.get("link")) for v in state.values() if isinstance(v, dict)}
        for q in prev_items:
            if isinstance(q, dict) and q.get("link") and now - int(q.get("ts") or 0) < int(SITE_POSSIBLE_MAX_AGE_H * 3600):
                lk = _link_key(q["link"])
                if lk in sent_links_quick:
                    continue
                q.pop("hist", None)
                merged[lk] = q   # مفتاح موحّد (بلا ?query ولا سلاش أخير) حتى لا يتكرر نفس المنتج بين الجولات
    except Exception:
        pass
    for k, v in possible.items():
        if isinstance(v, dict):
            merged[_link_key(v.get("link") or str(k))] = v
    # لا تعرض «محتمل» لعرض أُرسل ومتحقق منه بالفعل
    sent_links = {_link_key(v.get("link")) for v in state.values() if isinstance(v, dict)}
    merged = {k: q for k, q in merged.items() if _link_key(q.get("link")) not in sent_links}
    data = build_site_data(state, history, market_index, merged, now)
    os.makedirs(SITE_DIR, exist_ok=True)
    tmp = SITE_DATA + ".tmp"
    s = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    json.loads(s)
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(s)
    os.replace(tmp, SITE_DATA)
    return True
