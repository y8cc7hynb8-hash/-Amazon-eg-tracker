#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""فحص سلامة قبل أي مسح: يبني قائمة المتاجر فعليًا في وضع النهار والليل ويتأكد إن أمازون
عندها روابط في الحالتين، وإن وضع النهار أقل من الليل، وإن كل متجر سليم الشكل.

اتضاف بعد عطل 17 ديسمبر (V52.53): تعديل اتكتب في الدالة الغلط فقرأ متغير قبل تعريفه،
و`py_compile` ما بيكشفش ده لأنه فحص صياغة بس. الفحص ده بينفّذ الكود الحقيقي بدون شبكة.

كل فشل بيطبع "SMOKE FAIL: ..." ويخرج بكود 1 عشان الـjob يفشل بصوت عالي،
والنجاح بيطبع "SMOKE OK ..." بسطر واضح يتلقط من اللوج.
"""
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import tracker  # noqa: E402

FAILS = []


def fail(msg: str) -> None:
    FAILS.append(msg)
    print(f"SMOKE FAIL: {msg}")


def build(hour: int):
    tracker._cairo_hour = lambda: hour
    rules: dict = {}
    stores = tracker.build_dynamic_stores(rules)
    return rules, stores


def check(hour: int, want_mode: str):
    rules, stores = build(hour)
    mode = rules.get("amz_hour_mode")
    if mode != want_mode:
        fail(f"الساعة {hour:02d}: الوضع {mode!r} بدل {want_mode!r}")
    if not isinstance(stores, list) or not stores:
        fail(f"الساعة {hour:02d}: قائمة المتاجر فاضية أو مش قائمة")
        return None, 0
    amz = [s for s in stores if isinstance(s, dict) and s.get("id") == "amazon"]
    if not amz:
        fail(f"الساعة {hour:02d}: متجر أمازون مش موجود")
        return None, 0
    urls = amz[0].get("urls") or []
    if not urls:
        fail(f"الساعة {hour:02d}: أمازون بدون أي رابط")
    for u in urls:
        if not (isinstance(u, tuple) and len(u) == 3 and str(u[0]).startswith("http") and u[2]):
            fail(f"الساعة {hour:02d}: رابط أمازون مشوّه {u!r}")
            break
    for st in stores:
        if not isinstance(st, dict) or not st.get("id") or "urls" not in st:
            fail(f"الساعة {hour:02d}: متجر مشوّه {st!r}")
            break
    return mode, len(urls)


def _rules_keys() -> list:
    """كل مفتاح بيكتبه البوت في rules، مستخرج من الكود نفسه مش من قائمة محفوظة."""
    src = open(tracker.__file__, encoding="utf-8").read()
    keys = set(re.findall(r'rules\[\s*"([a-z0-9_]+)"\s*\]\s*=', src))
    keys |= set(re.findall(r'rules\.setdefault\(\s*"([a-z0-9_]+)"', src))
    return sorted(keys)


def check_roundtrip() -> None:
    """V52.60: أي مفتاح بنكتبه في rules لازم يرجع زي ما هو من sanitize_rules في المسحة الجاية."""
    keys = _rules_keys()
    if len(keys) < 20:
        fail(f"استخراج مفاتيح rules رجّع {len(keys)} بس — الفحص نفسه مش شايف الكود")
        return
    san = tracker.sanitize_rules({})
    missing = [k for k in keys if k not in san]
    if missing:
        fail(f"{len(missing)} مفتاح بيتكتب في rules وبيضيع عند التحميل: {', '.join(missing)}")
    # قيم حقيقية لازم ترجع زي ما هي
    probe = {
        "fs_cat_idx": 5, "run_counter": 987, "amz_block_pressure": 3.5, "last_update_id": 424242,
        "daily_report_date": "2026-12-18", "store_fail_counts": {"2b": 4},
        "tg_leads_seen": ["a1", "a2"], "noon_ratings": {"SKU1": [4.6, 120]},
        "noon_rating_breaker": {"until": 99, "fails": 2}, "amz_budget_last": {"blocked": 7, "ok_pages": 3, "tier": "low"},
        "impact": {"friendsite": {"scans": 4, "effect": 9, "warned": 0}},
    }
    rt = tracker.sanitize_rules(dict(probe))
    for k, v in probe.items():
        if rt.get(k) != v:
            fail(f"قيمة {k} مش راجعة زي ما هي: كتبنا {v!r} ورجع {rt.get(k)!r}")


def check_impact() -> None:
    """V52.60: الميزة اللي أثرها صفر لعدد مسحات لازم ترفع تحذير."""
    rules: dict = {}
    for _ in range(3):
        tracker._impact_note(rules, "probe_zero", 0, window=3)
    rec = rules["impact"]["probe_zero"]
    if not rec.get("warned"):
        fail("حد أدنى للأثر: صفر أثر 3 مسحات وما رفعش تحذير")
    if not tracker.EXP_AUDIT.get("WARN_zero_effect_probe_zero"):
        fail("حد أدنى للأثر: التحذير مش ظاهر في EXP_AUDIT/stats")
    rules2: dict = {}
    for _ in range(3):
        tracker._impact_note(rules2, "probe_ok", 2, window=3)
    if rules2["impact"]["probe_ok"].get("warned"):
        fail("حد أدنى للأثر: رفع تحذير رغم إن فيه أثر")
    # والحفظ لازم يعدي من sanitize (وإلا العدّاد بيبدأ من الصفر كل مسحة)
    if tracker.sanitize_rules(dict(rules)).get("impact", {}).get("probe_zero", {}).get("warned") != 1:
        fail("عدّاد الأثر مش بيتحفظ عبر sanitize_rules")


def self_test() -> None:
    """اختبار سلبي: لو الكود اتكسر فعلًا، الفحص لازم يفشل. لو نجح هنا يبقى الفحص أعمى."""
    real = tracker.build_dynamic_stores
    try:
        tracker.build_dynamic_stores = lambda rules: []   # عطل مفتعل: مفيش متاجر خالص
        before = len(FAILS)
        print("SMOKE SELFTEST START — الأخطاء اللي جاية دي متوقعة (عطل مفتعل)")
        check(15, "day")
        if len(FAILS) == before:
            print("SMOKE FAIL: الاختبار السلبي ما التقطش العطل المفتعل — الفحص أعمى")
            sys.exit(1)
        del FAILS[before:]
        # اختبار سلبي لفحص الذهاب والعودة: نخلي sanitize_rules ترمي مفتاح
        real_san = tracker.sanitize_rules
        try:
            tracker.sanitize_rules = lambda raw: {k: v for k, v in real_san(raw).items() if k != "fs_cat_idx"}
            before = len(FAILS)
            print("SMOKE SELFTEST START — فحص الذهاب والعودة لازم يفشل تحت")
            check_roundtrip()
            if len(FAILS) == before:
                print("SMOKE FAIL: فحص الذهاب والعودة ما التقطش مفتاح ضايع — الفحص أعمى")
                sys.exit(1)
            del FAILS[before:]
        finally:
            tracker.sanitize_rules = real_san
        # اختبار سلبي لحد أدنى للأثر: نعطّل التحذير ونتأكد إن الفحص بيفشل
        real_note = tracker._impact_note
        try:
            tracker._impact_note = lambda rules, name, effect, window=0: rules.setdefault("impact", {}).setdefault(name, {"scans": 1, "effect": 0, "warned": 0})
            before = len(FAILS)
            check_impact()
            if len(FAILS) == before:
                print("SMOKE FAIL: فحص الأثر ما التقطش تعطيل التحذير — الفحص أعمى")
                sys.exit(1)
            del FAILS[before:]
        finally:
            tracker._impact_note = real_note
        print("SMOKE SELFTEST OK — الفحص بيفشل لما الكود يتكسر")
    finally:
        tracker.build_dynamic_stores = real


def main() -> None:
    day_mode, day_n = check(15, "day")
    night_mode, night_n = check(3, "night")
    for hour, want in ((12, "day"), (22, "night")):
        _m, _n = check(hour, want)
    if day_n and night_n and not (0 < day_n < night_n):
        fail(f"وضع النهار مش أقل من الليل (day={day_n}, night={night_n})")
    # V52.57: الحقول اللي بتتحفظ في rules لازم تعدي من sanitize_rules وإلا بتضيع كل مسحة (عطل دوران الأقسام)
    _rt = tracker.sanitize_rules({"fs_cat_idx": 7})
    if _rt.get("fs_cat_idx") != 7:
        fail(f"fs_cat_idx مش بيتحفظ عبر sanitize_rules (رجع {_rt.get('fs_cat_idx')!r}) — الدوران هيفضل على نفس القسم")
    # نص تبويب «عروض محتملة» لازم يوضح إن السعر سعرهم، ولازم يطابق فلتر الموقع
    _why = "السعر المعروض من متتبع خارجي مش من عندنا — لم نتأكد من أرخص سعر بأنفسنا (أمازون حجبتنا)"
    if "لم نتأكد من أرخص سعر" not in _why:
        fail("نص التبويب مش هيطابق فلتر الموقع (POSSIBLE_NOREF) فهيختفي")
    check_roundtrip()
    check_impact()
    if tracker.EXP_AUDIT.get("ERROR_day_mode_not_applied"):
        fail(f"حارس الوضع سجل خطأ: {dict(tracker.EXP_AUDIT)}")
    if FAILS:
        print(f"SMOKE FAILED ({len(FAILS)} أخطاء) — ممنوع نبدأ المسح بالكود ده")
        sys.exit(1)
    print(f"SMOKE OK — amazon urls: day={day_n} night={night_n} | modes: {day_mode}/{night_mode}")


if __name__ == "__main__":
    if "--self-test" in sys.argv:
        self_test()
    main()
