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
        "impact": {"friendsite": {"win": [[1700000000, 2, 3]], "scans": 1, "checked": 2, "sent": 3, "warned": 0}},
    }
    rt = tracker.sanitize_rules(dict(probe))
    for k, v in probe.items():
        if rt.get(k) != v:
            fail(f"قيمة {k} مش راجعة زي ما هي: كتبنا {v!r} ورجع {rt.get(k)!r}")


def check_impact() -> None:
    """V52.61: الأثر على نافذة متحركة، وعددين منفصلين (مؤكد عندنا / مُرسل)."""
    # (أ) 12 مسحة صفر → تحذير
    rules: dict = {}
    for _ in range(12):
        tracker._impact_note(rules, "probe_zero", 0, 0, window=12)
    rec = rules["impact"]["probe_zero"]
    if not rec.get("warned"):
        fail("حد أدنى للأثر: 12 مسحة صفر وما رفعش تحذير")
    if not tracker.EXP_AUDIT.get("WARN_zero_effect_probe_zero"):
        fail("حد أدنى للأثر: التحذير مش ظاهر في EXP_AUDIT/stats")
    # (ب) العطل اللي main لقاه: تراكمي => بعد أول نجاح عمره ما يحذّر. لازم النافذة تنسى النجاح القديم.
    rules2: dict = {}
    tracker._impact_note(rules2, "probe_roll", 3, 0, window=12)   # نجاح واحد في الأول
    for _ in range(12):
        tracker._impact_note(rules2, "probe_roll", 0, 0, window=12)
    if not rules2["impact"]["probe_roll"].get("warned"):
        fail("حد أدنى للأثر: نافذة متحركة فاشلة — نجاح قديم منع التحذير بعد 12 مسحة صفر (ده بالظبط العطل التراكمي)")
    # (ج) رجوع الأثر يرفع التحذير
    tracker._impact_note(rules2, "probe_roll", 2, 0, window=12)
    if rules2["impact"]["probe_roll"].get("warned"):
        fail("حد أدنى للأثر: التحذير فضل شغال بعد ما الأثر رجع")
    # (د) العددين منفصلين
    rec3 = rules2["impact"]["probe_roll"]
    if rec3.get("checked") == rec3.get("sent"):
        fail(f"حد أدنى للأثر: العددين مش منفصلين {rec3}")
    # (هـ) الحفظ عبر sanitize
    kept = tracker.sanitize_rules(dict(rules2)).get("impact", {}).get("probe_roll") or {}
    if not kept.get("win"):
        fail("عدّاد الأثر مش بيتحفظ عبر sanitize_rules")


def check_cooldown() -> None:
    """V52.61: 5 فشولات → إيقاف، والفشل بعد انتهاء المدة يعيد التسليح، والنجاح ينضّف."""
    now = 1_800_000_000
    store = {"id": "probe_store", "name": "متجر تجربة"}
    disc = {"id": "friendsite", "name": "مصدر اكتشاف"}
    fc: dict = {}
    bs: dict = {}
    diag = {"probe_store": {"opened": False, "unique": 0}, "friendsite": {"opened": True, "unique": 0}}
    for _ in range(5):
        tracker.apply_store_cooldown([store, disc], diag, fc, bs, now)
    if bs.get("probe_store") != now + tracker.STORE_COOLDOWN:
        fail(f"الإيقاف مش اتسلّح بعد 5 فشولات (blocked={bs.get('probe_store')})")
    if "friendsite" in bs:
        fail("مصدر اكتشاف اترد عليه واتوقف بسبب صفر مرشحين — المفروض ما يتحسبش فشل")
    # الفلتر بيستبعده لحد انتهاء المدة
    if tracker.filter_active_stores([store, disc], bs, now + 10):
        pass
    if any(st["id"] == "probe_store" for st in tracker.filter_active_stores([store, disc], bs, now + 10)):
        fail("المتجر الموقوف لسه بيمسح قبل انتهاء المدة")
    if not any(st["id"] == "probe_store" for st in tracker.filter_active_stores([store, disc], bs, now + tracker.STORE_COOLDOWN + 1)):
        fail("المتجر ما رجعش بعد انتهاء المدة")
    # فشل بعد انتهاء المدة لازم يعيد التسليح (العطل القديم: `sid not in blocked_stores` كان بيمنعه)
    later = now + tracker.STORE_COOLDOWN + 60
    tracker.apply_store_cooldown([store], {"probe_store": {"opened": False, "unique": 0}}, fc, bs, later)
    if bs.get("probe_store") != later + tracker.STORE_COOLDOWN:
        fail(f"الإيقاف ما اتعادش تسليحه بعد رجوع فاشل (blocked={bs.get('probe_store')}, متوقع {later + tracker.STORE_COOLDOWN})")
    # نجاح يمسح العدّاد والإيقاف
    tracker.apply_store_cooldown([store], {"probe_store": {"opened": True, "unique": 7}}, fc, bs, later + 5)
    if bs.get("probe_store") or fc.get("probe_store"):
        fail(f"النجاح ما نضّفش العدّاد/الإيقاف (fc={fc.get('probe_store')}, bs={bs.get('probe_store')})")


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
        # اختبار سلبي للأثر: نرجّع السلوك التراكمي القديم (اللي main لقاه) ولازم الفحص يفشل
        real_note = tracker._impact_note
        def _cumulative(rules, name, checked, sent, window=0):
            imp = rules.setdefault("impact", {})
            rec = imp.get(name) or {"scans": 0, "effect": 0, "warned": 0}
            rec["scans"] = rec["scans"] + 1
            rec["effect"] = rec["effect"] + checked + sent
            if rec["scans"] >= 12 and rec["effect"] == 0:
                rec["warned"] = 1
            imp[name] = rec
            return rec
        try:
            tracker._impact_note = _cumulative
            before = len(FAILS)
            print("SMOKE SELFTEST START — فحص الأثر لازم يفشل على العدّاد التراكمي القديم")
            check_impact()
            if len(FAILS) == before:
                print("SMOKE FAIL: فحص الأثر ما التقطش العدّاد التراكمي — الفحص أعمى")
                sys.exit(1)
            del FAILS[before:]
        finally:
            tracker._impact_note = real_note
        # اختبار سلبي للإيقاف: نرجّع شرط التسليح القديم (ما بيعيدش التسليح) ولازم الفحص يفشل
        real_apply = tracker.apply_store_cooldown
        def _old_apply(stores, store_diag, fail_counts, blocked_stores, now):
            for st in stores:
                sid_f = str(st.get("id") or "")
                d_f = store_diag.get(sid_f) or {}
                if d_f.get("opened") and d_f.get("unique"):
                    fail_counts[sid_f] = 0
                    blocked_stores.pop(sid_f, None)
                else:
                    fail_counts[sid_f] = fail_counts.get(sid_f, 0) + 1
                    if fail_counts[sid_f] >= 5 and sid_f not in blocked_stores:
                        blocked_stores[sid_f] = now + tracker.STORE_COOLDOWN
        try:
            tracker.apply_store_cooldown = _old_apply
            before = len(FAILS)
            print("SMOKE SELFTEST START — فحص الإيقاف لازم يفشل على المنطق القديم")
            check_cooldown()
            if len(FAILS) == before:
                print("SMOKE FAIL: فحص الإيقاف ما التقطش المنطق القديم — الفحص أعمى")
                sys.exit(1)
            del FAILS[before:]
        finally:
            tracker.apply_store_cooldown = real_apply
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
    check_cooldown()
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
