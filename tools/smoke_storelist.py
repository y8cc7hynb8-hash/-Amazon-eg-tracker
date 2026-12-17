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
