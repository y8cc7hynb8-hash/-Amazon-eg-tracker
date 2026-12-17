#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""فحص سلامة سريع قبل أي مسح: يبني قائمة المتاجر فعليًا في وضع النهار والليل
ويتأكد إن أمازون عندها روابط في الحالتين وإن وضع النهار أقل من الليل.

اتضاف بعد عطل 17 ديسمبر: تعديل اتكتب في الدالة الغلط فقرأ متغير قبل ما يتعرّف عليه،
و`py_compile` ما بيكشفش ده لأنه فحص صياغة بس. الفحص ده بينفّذ الكود الحقيقي بدون شبكة.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import tracker  # noqa: E402


def _check(hour: int, label: str):
    tracker._cairo_hour = lambda: hour
    rules: dict = {}
    stores = tracker.build_dynamic_stores(rules)
    amz = [s for s in stores if s.get("id") == "amazon"]
    if not amz:
        raise SystemExit(f"FAIL {label}: متجر أمازون مش موجود في القائمة")
    urls = amz[0].get("urls") or []
    if not urls:
        raise SystemExit(f"FAIL {label}: أمازون بدون أي رابط")
    for st in stores:
        if not isinstance(st, dict) or "id" not in st or "urls" not in st:
            raise SystemExit(f"FAIL {label}: متجر مشوّه {st!r}")
    return rules.get("amz_hour_mode"), urls


day_mode, day_urls = _check(15, "day")
night_mode, night_urls = _check(3, "night")
if day_mode != "day" or night_mode != "night":
    raise SystemExit(f"FAIL: الوضع مش متطبق (day={day_mode}, night={night_mode})")
if not (0 < len(day_urls) < len(night_urls)):
    raise SystemExit(f"FAIL: وضع النهار مش أقل من الليل (day={len(day_urls)}, night={len(night_urls)})")
print(f"SMOKE OK — amazon urls: day={len(day_urls)} night={len(night_urls)}")
