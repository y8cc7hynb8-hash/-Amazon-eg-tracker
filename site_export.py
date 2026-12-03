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
MAX_DEALS = 400
MAX_POSSIBLE = 120
MAX_COMPARE = 150
COMPARE_MAX_AGE = 72 * 3600

CAT_LABELS = {
    "MOB": "موبايلات", "LAP": "لابتوبات", "TV": "شاشات وتلفزيونات", "APPL": "أجهزة منزلية",
    "GROC": "بقالة وسوبرماركت", "PERF": "عطور وعناية", "FASH": "أزياء وأحذية", "WATCH": "ساعات",
    "TOOLS": "عدد وأدوات", "GEN": "أخرى",
}


def _hist_stats(history: Dict[str, Any], link: str, now: int) -> Dict[str, Any]:
    """متوسط/أدنى/أعلى سعر من تاريخنا الخاص (آخر 30 يوم) لنفس الرابط. فارغ إن لم يوجد تاريخ كافٍ."""
    key = (link or "").lower().split("?")[0].rstrip("/")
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
        return {"obs_days": len(by_day)}
    vals = sorted(by_day.values())
    return {"obs_days": len(vals), "avg": int(round(sum(vals) / len(vals))), "min": vals[0], "max": vals[-1]}


def _label_from_key(k: str) -> str:
    parts = [p for p in k.split("|") if p]
    if not parts:
        return k
    return " ".join(parts[1:]).replace("-", " ") if len(parts) > 1 else parts[0]


def build_site_data(state: dict, history: dict, market_index: dict, possible: Dict[str, dict], now: int | None = None) -> dict:
    now = int(now or time.time())
    cutoff = now - DEALS_WINDOW_DAYS * DAY

    deals: List[dict] = []
    for h, v in state.items():
        if not isinstance(v, dict):
            continue
        ts = int(v.get("ts") or 0)
        if ts < cutoff or not v.get("link") or not v.get("price"):
            continue
        site = v.get("site") if isinstance(v.get("site"), dict) else {}
        hs = _hist_stats(history, v.get("link", ""), now)
        cat = v.get("category") or "GEN"
        deals.append({
            "id": str(h)[:10],
            "title": v.get("title", ""),
            "store": v.get("store", ""),
            "cat": cat,
            "price": int(v.get("price")),
            "ts": ts,
            "link": v.get("link"),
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

    poss = sorted((p for p in possible.values() if isinstance(p, dict)), key=lambda p: p.get("drop_pct", 0), reverse=True)[:MAX_POSSIBLE]
    for p in poss:
        p["hist"] = _hist_stats(history, p.get("link", ""), now)

    compare: List[dict] = []
    for k, stores in market_index.items():
        if not isinstance(stores, dict) or len(stores) < 2:
            continue
        rows = []
        for sid, rec in stores.items():
            try:
                pr, ts, link = int(rec[0]), int(rec[1]), str(rec[2])
            except Exception:
                continue
            if pr > 0 and now - ts <= COMPARE_MAX_AGE:
                rows.append({"store": sid, "price": pr, "ts": ts, "link": link})
        if len(rows) < 2:
            continue
        rows.sort(key=lambda r: r["price"])
        lo, hi = rows[0]["price"], rows[-1]["price"]
        gap = (hi - lo) / hi
        if gap < 0.08 or gap > 0.45:
            continue
        compare.append({"key": k, "label": _label_from_key(k), "cat": k.split("|")[0], "gap_pct": round(gap * 100), "gap": hi - lo, "rows": rows})
    compare.sort(key=lambda c: c["gap_pct"], reverse=True)
    compare = compare[:MAX_COMPARE]

    return {"generated": now, "cat_labels": CAT_LABELS, "deals": deals, "possible": poss, "compare": compare}


def export_site(state: dict, history: dict, market_index: dict, possible: Dict[str, dict]) -> bool:
    now = int(time.time())
    merged: Dict[str, dict] = {}
    try:   # عروض «محتملة» من الجولات السابقة تبقى 24 ساعة (الجولة الواحدة قد تكون محجوبة)
        with open(SITE_DATA, encoding="utf-8") as f:
            for q in (json.load(f).get("possible") or []):
                if isinstance(q, dict) and q.get("link") and now - int(q.get("ts") or 0) < DAY:
                    q.pop("hist", None)
                    merged[q["link"]] = q
    except Exception:
        pass
    merged.update(possible)
    # لا تعرض «محتمل» لعرض أُرسل ومتحقق منه بالفعل
    sent_links = {str(v.get("link", "")).lower() for v in state.values() if isinstance(v, dict)}
    merged = {k: q for k, q in merged.items() if str(q.get("link", "")).lower() not in sent_links}
    data = build_site_data(state, history, market_index, merged, now)
    os.makedirs(SITE_DIR, exist_ok=True)
    tmp = SITE_DATA + ".tmp"
    s = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    json.loads(s)
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(s)
    os.replace(tmp, SITE_DATA)
    return True
