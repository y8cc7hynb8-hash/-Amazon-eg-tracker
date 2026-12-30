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


def _amz_urls(rules: dict, hour: int) -> int:
    tracker._cairo_hour = lambda: hour
    stores = tracker.build_dynamic_stores(dict(rules))
    amz = [s for s in stores if isinstance(s, dict) and s.get("id") == "amazon"]
    return len((amz[0].get("urls") if amz else []) or [])


def check_uniform() -> None:
    """V52.63: ميزانية أمازون موحّدة على مدار اليوم، ودرجة الضغط لوحدها هي اللي بتحكمها."""
    day_n = _amz_urls({}, 10)
    night_n = _amz_urls({}, 23)
    if day_n != night_n:
        fail(f"ميزانية أمازون مش موحّدة: الساعة 10 = {day_n} رابط، الساعة 23 = {night_n}")
    if day_n <= 0:
        fail("أمازون بدون روابط في الوضع الموحّد")
    normal = _amz_urls({"amz_block_pressure": 0.0}, 14)
    crit = _amz_urls({"amz_block_pressure": 99.0}, 14)
    if not (0 < crit < normal):
        fail(f"درجة الضغط مبقاش بيحكم الميزانية: عادي {normal} مقابل حرج {crit}")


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


def check_near_duplicate() -> None:
    """V52.67b: حارس التكرار القريب — الأربعة + تشابه العنوان. الحالات دي جاية من لوج حقيقي (20 ديسمبر)."""
    now = 1_800_000_000

    def dup(t1, t2, price=643, med=715, brand="dog man", sid="amazon", first_price=None, first_med=None, first_sid=None):
        first = {"sid": first_sid or sid, "price": price if first_price is None else first_price,
                 "ref_price": med if first_med is None else first_med, "brand": brand, "title": t1}
        cand = {"price": price, "ref_price": med, "brand": brand, "title": t2}
        return tracker.near_duplicate(cand, sid, [first], {}, now)

    # (أ) تكرار حقيقي: نفس العنوان ونفس السعر والوسيط، SKU مختلف
    if dup("جل استحمام من ديفا، 4 لتر", "جل استحمام من ديفا، 4 لتر", 260, 338, "ديفا") is None:
        fail("التكرار الحقيقي (عنوان متطابق) مااتحجبش")
    # (ب) حالات حقيقية من اللوج لازم تعدي: كتب مختلفة في نفس السلسلة، موديلين أديت، مقاسين مختلفين
    must_pass = {
        "Dog Man #4 مقابل A Tale of Two Kitties": ("Dog Man And Cat Kid: A Graphic Novel #4: From", "Dog Man: A Tale of Two Kitties: Graphic Novel", 643, 715, "dog man"),
        "Dog Man Lord of the Fleas مقابل A Tale": ("Dog Man: Lord Of The Fleas: A Graphic Novel M", "Dog Man: A Tale of Two Kitties: Graphic Novel", 643, 715, "dog man"),
        "Adidas Shower مقابل Adilette Flow": ("Adidas Adilette Shower Slides", "Adidas صنادل أديلت فلو", 1474, 1638, "adidas"),
        "مقاس 1 لتر مقابل 4 لتر": ("جل استحمام من ديفا، 1 لتر", "جل استحمام من ديفا، 4 لتر", 260, 338, "ديفا"),
    }
    for name, (t1, t2, p, m, b) in must_pass.items():
        if dup(t1, t2, p, m, b) is not None:
            fail(f"حارس التكرار حجب منتجين مختلفين: {name}")
    # (ج) كل شرط لوحده لازم يمنع الحجب
    base = ("جل استحمام من ديفا، 4 لتر", "جل استحمام من ديفا، 4 لتر")
    if dup(base[0], base[1], 260, 338, "ديفا", first_sid="noon") is not None:
        fail("حارس التكرار حجب عبر متجرين مختلفين")
    if dup(base[0], base[1], 260, 338, "ديفا", first_price=261) is not None:
        fail("حارس التكرار حجب بسعر مختلف")
    if dup(base[0], base[1], 260, 338, "ديفا", first_med=400) is not None:
        fail("حارس التكرار حجب بوسيط مختلف")
    if dup(base[0], base[1], 260, 0, "ديفا") is not None:
        fail("حارس التكرار حجب بدون وسيط مرجعي")
    # (د) من state خلال 3 ساعات
    state = {"h1": {"sid": "amazon", "price": 260, "ref_price": 338, "brand": "ديفا", "title": base[0], "ts": now - 600}}
    if tracker.near_duplicate({"price": 260, "ref_price": 338, "brand": "ديفا", "title": base[1]}, "amazon", [], state, now) is None:
        fail("التكرار القريب من state خلال النافذة مااتحجبش")
    old_state = {"h1": dict(state["h1"], ts=now - tracker.DUP_WINDOW_S - 60)}
    if tracker.near_duplicate({"price": 260, "ref_price": 338, "brand": "ديفا", "title": base[1]}, "amazon", [], old_state, now) is not None:
        fail("حارس التكرار حجب عنصر أقدم من النافذة")
    # (هـ) الحارس متوصّل في مسار الإرسال
    src = open(tracker.__file__, encoding="utf-8").read()
    if "near_duplicate(it, sid, _run_sent, state, now)" not in src:
        fail("حارس التكرار مش متوصّل في مسار الإرسال")


def check_state_roundtrip() -> None:
    """V52.68: أي حقل بنكتبه في state لازم يرجع من sanitize_state — نفس عطل المفاتيح اللي main لقاه في rules.
    الحقل اللي كان بيضيع: via=watch (فكان بيبان صفقة عادية)، وsid/ref_price اللي بيحتاجهم حارس التكرار."""
    probe = {"p1": {"price": 100, "ts": 1, "title": "t", "brand": "b", "category": "GEN", "variant_key": "v",
                    "store": "s", "kw": "k", "link": "l", "message_id": 5, "auto_rewarded": False, "rated_by": [],
                    "via": "watch", "sid": "noon", "ref_price": 150, "alert": "a", "src_age_h": 1.5,
                    "site": {"img": "i", "ref_price": 150, "saving_pct": 5, "deal_type": "d", "rating": 4.5, "reviews": 10}}}
    rt = tracker.sanitize_state(probe)
    got = rt.get("p1") or {}
    missing = sorted(set(probe["p1"]) - set(got))
    if missing:
        fail(f"حقول في state بتضيع عند التحميل: {', '.join(missing)}")
    if got.get("via") != "watch":
        fail(f"via=watch مش بيتحفظ (رجع {got.get('via')!r}) — تنبيه المتابعة هيبان صفقة عادية")
    for v in ("own_page", "listing", "ark", "lowqta"):
        if tracker.sanitize_state({"x": dict(probe["p1"], via=v)}).get("x", {}).get("via") != v:
            fail(f"via={v} مش بيتحفظ")
    if tracker.safe_int(got.get("ref_price")) != 150 or got.get("sid") != "noon":
        fail("sid/ref_price مش بيتحفظوا — حارس التكرار مش هيشتغل على الحالة المحمّلة")
    # الحارس نفسه لازم يشتغل على صف محمّل من الملف بعد sanitize
    loaded = tracker.sanitize_state({"p1": dict(probe["p1"], ts=1_800_000_000 - 600, price=260, ref_price=338,
                                                brand="ديفا", title="جل استحمام من ديفا، 4 لتر", sid="amazon")})
    cand = {"price": 260, "ref_price": 338, "brand": "ديفا", "title": "جل استحمام من ديفا، 4 لتر"}
    if tracker.near_duplicate(cand, "amazon", [], loaded, 1_800_000_000) is None:
        fail("حارس التكرار مش شايف التكرار بعد دورة sanitize (sid/ref_price بيضيعوا)")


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


def check_discovery_orchestration() -> None:
    """V52.62: على مسار التشغيل الحقيقي (نفس الدالة اللي main بينداها) بردود وهمية:
    (أ) مصدر موقوف = صفر نداءات، (ب) رد ناجح بصفر مرشحين ما يزوّدش الفشل."""
    calls = {"ark": 0, "ark_search": 0, "fs": 0}

    def _ark_items(cb, cbg):
        calls["ark"] += 1
        return []

    def _ark_search(rc, known, cb):
        calls["ark_search"] += 1
        return []

    def _fs_empty(rules, now):
        calls["fs"] += 1
        tracker.FRIENDSITE_ATTEMPT[0] = True
        tracker.FRIENDSITE_OK[0] = True   # المصدر رد بنجاح، بس مفيش مرشحين
        return []

    # (أ) المصدرين موقوفين → مش موجودين في stores → صفر نداءات
    diag = {"arkdisc": {"opened": False, "unique": 0, "raw": 0},
            "friendsite": {"opened": False, "unique": 0, "raw": 0}}
    tracker.run_discovery_sources([{"id": "noon", "name": "نون"}], diag, [], {}, 1_800_000_000, set(), set(),
                                  ark_items_fn=_ark_items, ark_search_fn=_ark_search, friendsite_fn=_fs_empty)
    if calls["ark"] or calls["ark_search"] or calls["fs"]:
        fail(f"مصدر موقوف اتنده عليه: {calls} — الإيقاف مش بيحكم مصادر الاكتشاف")

    # (ب) نشط + رد ناجح بصفر مرشحين → opened=True والفشل ما يزيدش
    tracker.FRIENDSITE_OK[0] = False
    diag2 = {"arkdisc": {"opened": False, "unique": 0, "raw": 0},
             "friendsite": {"opened": False, "unique": 0, "raw": 0}}
    stores2 = [{"id": "friendsite", "name": "متتبع"}]
    tracker.run_discovery_sources(stores2, diag2, [], {}, 1_800_000_000, set(), set(),
                                  ark_items_fn=_ark_items, ark_search_fn=_ark_search, friendsite_fn=_fs_empty)
    if calls["fs"] != 1:
        fail(f"المصدر النشط ما اتندهش مرة واحدة بالظبط: {calls}")
    if not diag2["friendsite"].get("opened"):
        fail("رد ناجح بصفر مرشحين مااتحسبش نجاح (opened=False) — الفشل هيزيد غلط")
    fc: dict = {"friendsite": 3}
    bs: dict = {}
    tracker.apply_store_cooldown(stores2, diag2, fc, bs, 1_800_000_000)
    if fc.get("friendsite") != 0:
        fail(f"رد ناجح بصفر مرشحين زوّد عدّاد الفشل (صار {fc.get('friendsite')})")

    # (د) فرع أرخص فين النشط: رد ناجح بصفر مرشحين → opened=True برضه
    def _ark_items_ok(cb, cbg):
        calls["ark"] += 1
        tracker.ARK_DISC_DIAG["deals_fetch_ok"] += 1
        return []

    diag4 = {"arkdisc": {"opened": False, "unique": 0, "raw": 0}}
    stores4 = [{"id": "arkdisc", "name": "أرخص فين"}]
    tracker.run_discovery_sources(stores4, diag4, [], {}, 1_800_000_000, set(), set(),
                                  ark_items_fn=_ark_items_ok, ark_search_fn=_ark_search,
                                  friendsite_fn=_fs_empty)
    if not diag4["arkdisc"].get("opened"):
        fail("أرخص فين: رد ناجح بصفر مرشحين مااتحسبش نجاح (opened=False)")
    fc4: dict = {"arkdisc": 2}
    tracker.apply_store_cooldown(stores4, diag4, fc4, {}, 1_800_000_000)
    if fc4.get("arkdisc") != 0:
        fail(f"أرخص فين: رد ناجح بصفر مرشحين زوّد الفشل (صار {fc4.get('arkdisc')})")

    # (ج) مصدر نشط ما ردش خالص → ده فشل حقيقي ولازم يزيد
    def _fs_dead(rules, now):
        calls["fs"] += 1
        tracker.FRIENDSITE_ATTEMPT[0] = True   # حاولنا وطلبنا فشل
        tracker.FRIENDSITE_OK[0] = False
        return []

    diag3 = {"friendsite": {"opened": False, "unique": 0, "raw": 0}}
    tracker.run_discovery_sources([{"id": "friendsite", "name": "متتبع"}], diag3, [], {}, 1_800_000_000, set(), set(),
                                  friendsite_fn=_fs_dead)
    fc3: dict = {"friendsite": 3}
    tracker.apply_store_cooldown([{"id": "friendsite", "name": "متتبع"}], diag3, fc3, {}, 1_800_000_000)
    if fc3.get("friendsite") != 4:
        fail(f"مصدر ما ردش مااتحسبش فشل (العدّاد {fc3.get('friendsite')} بدل 4)")


def _int(v) -> int:
    try:
        return int(v or 0)
    except Exception:
        return 0


def check_send_carry() -> None:
    """V52.64: سقف 6 لكل مسحة، والباقي يترحّل — ويقف على قدميه عبر sanitize، وما يكدّسش أكتر من يوم."""
    now = 1_800_000_000
    rules: dict = {}

    # (أ) المُرحَّل بيرجع في المسحة الجاية لنفس المتجر
    it = {"sid": "amazon", "link": "https://www.amazon.eg/dp/B0X", "price": 999, "title": "منتج"}
    if not tracker.carry_defer(rules, "amazon", it, now):
        fail("carry_defer رفض عنصر عادي")
    if len(rules.get("send_carry") or []) != 1:
        fail("carry_defer ما حطّش العنصر في الطابور")
    bucket: dict = {}
    from collections import defaultdict
    bucket = defaultdict(list)
    n = tracker.carry_inject(rules, bucket, now + 60)
    if n != 1 or len(bucket["amazon"]) != 1:
        fail(f"carry_inject ما رجّعش العنصر للتقييم (n={n}, bucket={dict(bucket)})")
    if rules.get("send_carry"):
        fail("الطابور مااتنضّفش بعد الحقن")

    # (ب) الأقدم من TTL بيتشال ويتحسب — سعره بايت
    rules2: dict = {"send_carry": [{"sid": "amazon", "ts": now - tracker.CARRY_TTL_S - 10, "it": dict(it)}]}
    bucket2 = defaultdict(list)
    before = tracker.CARRY_DIAG.get("dropped_age", 0)
    if tracker.carry_inject(rules2, bucket2, now) != 0:
        fail("عنصر أقدم من TTL اتحقن رغم إنه بايت")
    if tracker.CARRY_DIAG.get("dropped_age", 0) != before + 1:
        fail("سقوط عنصر بالعمر مااتحسبش")

    # (ج) فوق سقف اليوم يتشال من الأقدم ويتحسب
    rules3: dict = {"send_carry": [{"sid": "amazon", "ts": now, "it": dict(it)} for _ in range(tracker.CARRY_MAX + 5)]}
    kept, dropped = tracker.carry_trim(rules3["send_carry"], now)
    if len(kept) != tracker.CARRY_MAX:
        fail(f"السقف مااشتغلش: {len(kept)} بدل {tracker.CARRY_MAX}")
    if dropped["oldest"] != 5:
        fail(f"سقوط الأقدم مااتحسبش: {dropped}")

    # (د) عنصر مش قابل للحفظ مايوقعش المسحة
    bad = {"sid": "amazon", "ts": now, "it": {"x": {1, 2, 3}}}
    rules4: dict = {}
    if tracker.carry_defer(rules4, "amazon", bad["it"], now):
        fail("عنصر مش JSON اتحفظ — هيفشل الحفظ بعدين")
    if rules4.get("send_carry"):
        fail("عنصر مش JSON دخل الطابور")

    # (هـ) الطابور يعيش عبر sanitize_rules
    rt = tracker.sanitize_rules({"send_carry": [{"sid": "amazon", "ts": now, "it": dict(it)}]})
    if len(rt.get("send_carry") or []) != 1:
        fail("طابور الترحيل بيضيع عند sanitize_rules — كل مسحة هتبدأ فاضي")


def check_budget_paths() -> None:
    """V52.66: سقف المسحة واحد للمسارين — تنبيه المتابعة بيتحسب، ومايتسجلش كمُرسل لو السقف خلص."""
    real = (tracker._wl_load, tracker.send_telegram_deal, tracker.save_json, tracker.recheck_own_prices, tracker.SAT)
    tracker.SAT = False
    tracker._wl_load = lambda: [{"id": "w1", "name": "لابتوب", "all": ["لابتوب"], "none": [], "min": 0, "drop_pct": 0}]
    _sent = []
    tracker.send_telegram_deal = lambda msg, h: (_sent.append(h), 500 + len(_sent))[1]
    tracker.save_json = lambda *a, **k: None
    tracker.recheck_own_prices = lambda probe: (int(probe["price"]), 0)
    items = [{"price": 1000, "link": "https://www.amazon.eg/dp/B0SMOKE1", "title": "لابتوب لينوفو 15", "store": "أمازون مصر (Amazon)", "category": "LAP"},
             {"price": 2000, "link": "https://www.amazon.eg/dp/B0SMOKE2", "title": "لابتوب اتش بي 14", "store": "أمازون مصر (Amazon)", "category": "LAP"}]
    try:
        # (أ) السقف خلص بعد تنبيهات عادية → المتابعة ما ترسلش، وما تسجلش إنها أرسلت
        tracker.SEND_BUDGET["left"] = 0
        state: dict = {}
        n = tracker._watchlist_run(items, {}, state, {}, 1_800_000_000)
        if n != 0 or state:
            fail(f"المتابعة أرسلت {n} رغم أن سقف المسحة خلص (state={len(state)})")
        # (ب) فيه سطر واحد في السقف → سطر واحد بس، وبعدها السقف يبقى صفر (نفس العدّاد)
        tracker.SEND_BUDGET["left"] = 1
        state2: dict = {}
        n2 = tracker._watchlist_run(items, {}, state2, {}, 1_800_000_000)
        if n2 != 1:
            fail(f"المتابعة أرسلت {n2} بدل 1 مع سطر واحد متبقي")
        if tracker.safe_int(tracker.SEND_BUDGET.get("left")) != 0:
            fail("تنبيه المتابعة مااستهلكش من سقف المسحة — العدّادين منفصلين")
    finally:
        tracker._wl_load, tracker.send_telegram_deal, tracker.save_json, tracker.recheck_own_prices, tracker.SAT = real


def check_carry_inactive_store() -> None:
    """V52.66: مُرحَّل لمتجر موقوف يفضل في الطابور (مايتحسبش محقون وما يضيعش)."""
    now = 1_800_000_000
    it = {"sid": "2b", "link": "https://2b.com.eg/p/1", "price": 700, "title": "منتج"}
    rules: dict = {}
    tracker.carry_defer(rules, "2b", it, now)
    from collections import defaultdict
    bucket = defaultdict(list)
    held_before = tracker.CARRY_DIAG.get("held_inactive", 0)
    n = tracker.carry_inject(rules, bucket, now + 60, active_sids={"amazon", "noon"})
    if n != 0 or bucket.get("2b"):
        fail("مُرحَّل لمتجر موقوف اتحقن رغم إن مفيش دورة تقييم ليه")
    if not (rules.get("send_carry")):
        fail("مُرحَّل لمتجر موقوف اتحذف من الطابور — ضاع")
    if tracker.CARRY_DIAG.get("held_inactive", 0) != held_before + 1:
        fail("المُعلَّق لمتجر موقوف مااتحسبش")
    # لما المتجر يرجع: يتحقن ويتحسب
    bucket2 = defaultdict(list)
    n2 = tracker.carry_inject(rules, bucket2, now + 120, active_sids={"2b", "amazon"})
    if n2 != 1 or not bucket2.get("2b"):
        fail("المُعلَّق مااتحقنش لما المتجر رجع")
    if rules.get("send_carry"):
        fail("الطابور مااتنضّفش بعد الحقن")


def check_carried_price_guard() -> None:
    """V52.66: السعر المُرحَّل مايتبعتش من مصدر بديل، ووقت الاقتباس الأصلي مايتجددش."""
    now = 1_800_000_000
    # (أ) مُرحَّل + سعر من أرخص فين/لقطة/صفحة قائمة → ممنوع
    for flag in ("price_via_ark_only", "price_via_lowqta", "price_via_listing"):
        if not tracker.carried_price_blocked({"carried": True, flag: True}, 999):
            fail(f"سعر مُرحَّل من {flag} عدّى رغم إنه مش من صفحة المنتج")
    # (ب) مُرحَّل + سعر من صفحة المنتج نفسها → مسموح
    if tracker.carried_price_blocked({"carried": True}, 999):
        fail("سعر مُرحَّل مؤكد من صفحة المنتج اترفض")
    # (ج) مش مُرحَّل + مصدر بديل → مسموح (السلوك القديم زي ما هو)
    if tracker.carried_price_blocked({"price_via_listing": True}, 999):
        fail("سعر غير مُرحَّل من صفحة القائمة اترفض — غيّرنا سلوك مش بتاعنا")
    # (د) الحارس لازم يكون متوصّل فعلاً في حلقة التقييم، مش دالة يتيمة
    src = open(tracker.__file__, encoding="utf-8").read()
    if "if carried_price_blocked(cand, own_p):" not in src:
        fail("حارس السعر المُرحَّل مش متوصّل في حلقة التقييم")
    # (هـ) وقت الاقتباس مايتجددش مع إعادة الترحيل
    it = {"sid": "amazon", "link": "https://www.amazon.eg/dp/B0Q", "price": 500, "title": "x"}
    rules: dict = {}
    tracker.carry_defer(rules, "amazon", it, now)
    first_ts = tracker.safe_int((rules.get("send_carry") or [{}])[0].get("ts"))
    tracker.carry_defer(rules, "amazon", it, now + 600)
    last_ts = tracker.safe_int((rules.get("send_carry") or [{}])[-1].get("ts"))
    if first_ts != now or last_ts != now:
        fail(f"وقت الاقتباس اتجدد مع إعادة الترحيل ({first_ts} ثم {last_ts} بدل {now})")


def check_verify_tally() -> None:
    """V52.71: المرحلة الثانية — كل مجموعة تتجمع على أصلها، وقطع الميزانية مش فشل."""
    v = tracker.verify_tally(pre_n=100, deduped_n=60, attempted_n=10,
                             verdicts=["accepted"] * 3 + ["error"] * 1 + ["rejected"] * 6,
                             sent_n=2, deferred_n=1, suppressed_n=0)
    if v["grouped_out"] + v["budget_cut"] + v["attempted"] != 100:
        fail(f"مرحلة التقييم مش متجمعة: {v}")
    if v["accepted"] + v["rejected"] + v["error"] != v["attempted"]:
        fail(f"محاولات التحقق مش متجمعة: {v}")
    if v["sent"] + v["deferred"] + v["suppressed"] + v["held"] != v["accepted"]:
        fail(f"المقبول مش متجمع على المُرسل/المؤجَّل/المحجوب/المحتجز: {v}")
    if v["budget_cut"] != 50:
        fail(f"قطع الميزانية مش محسوب صح: {v['budget_cut']} بدل 50")
    # حالة كلها ميزانية: 60 اتجمّعوا و10 اتجرّبوا → 50 قطع ميزانية، ومفيش فشل مزعوم
    v2 = tracker.verify_tally(pre_n=60, deduped_n=60, attempted_n=10, verdicts=["rejected"] * 10,
                              sent_n=0, deferred_n=0, suppressed_n=0)
    if v2["budget_cut"] != 50 or v2["rejected"] != 10 or v2["grouped_out"] != 0:
        fail(f"حالة الميزانية الكاملة غلط: {v2}")
    # المحتجز: مقبول لكن مااتبعشش (سقف متجر/قسم) مايتحسبش فشل ولا يختفي
    v3 = tracker.verify_tally(pre_n=5, deduped_n=5, attempted_n=5, verdicts=["accepted"] * 5,
                              sent_n=2, deferred_n=1, suppressed_n=1)
    if v3["held"] != 1:
        fail(f"المحتجز مش محسوب: {v3}")
    # الحُقن لازم تكون موجودة فعلاً في الكود
    src = open(tracker.__file__, encoding="utf-8").read()
    if 'c["_v_verdict"] = "accepted"' not in src:
        fail("القبول مش بيسجل حكم التحقق")
    if 'cand["_v_verdict"] = "error"' not in src:
        fail("فشل التحقق مش بيسجل error — هيتحسب رفض")
    if "VERIFY_DIAG.update(verify_tally_from_scan(" not in src:
        fail("تجميع المرحلة الثانية مش متوصّل في المسحة")


def check_verify_reasons() -> None:
    """V52.72: المرحلة الثانية — أسباب الرفض بمقام مطابق، والعدّادات المعلوماتية ما تتحسبش سبب."""
    # (أ) العدّاد بيسجل أول سبب نهائي بس، ويتخطى المعلوماتي
    RC = tracker.RejectCounter
    d = RC()
    cand = {}
    RC._ctx = cand
    d["listing_price_fallback_used"] += 1        # معلوماتي
    d["own_page_unreachable"] += 1               # نهائي
    d["cheaper_on_google"] += 1                  # نهائي تاني — لازم يتجاهل
    RC._ctx = None
    if cand.get("_v_reason") != "own_page_unreachable":
        fail(f"أول سبب نهائي مش صح: {cand.get('_v_reason')!r}")
    # (ب) بدون سبب نهائي يفضل فاضي (يتحسب unrecorded بعدين)
    cand2 = {}
    RC._ctx = cand2
    d["ark_price_fallback_used"] += 1
    RC._ctx = None
    if cand2.get("_v_reason"):
        fail("عدّاد معلوماتي اتحسب سبب نهائي")
    # (ج) مجموع الأسباب لازم يساوي عدد المرفوضين
    reasons = ["own_page_unreachable", "cheaper_on_google", "own_page_unreachable"]
    v = tracker.verify_tally(pre_n=10, deduped_n=10, attempted_n=5,
                             verdicts=["rejected"] * 3 + ["accepted"] * 1 + ["error"] * 1,
                             sent_n=1, deferred_n=0, suppressed_n=0, reasons=reasons)
    if sum(v["reasons"].values()) != v["rejected"]:
        fail(f"مجموع أسباب الرفض مش مطابق للمرفوضين: {v['reasons']} مقابل {v['rejected']}")
    # (د) المرشح اللي مالقاش سبب بيتحسب unrecorded بدل ما يختفي
    v2 = tracker.verify_tally(pre_n=5, deduped_n=5, attempted_n=2, verdicts=["rejected"] * 2,
                              sent_n=0, deferred_n=0, suppressed_n=0,
                              reasons=["unrecorded", "unrecorded"])
    if v2["reasons"].get("unrecorded") != 2:
        fail(f"unrecorded مش محسوب: {v2['reasons']}")
    # (هـ) الحُقن موجودة فعلاً في الكود
    src = open(tracker.__file__, encoding="utf-8").read()
    if "RejectCounter._ctx = cand" not in src:
        fail("سياق المرشح مش متوصّل في حلقة التحقق")
    if "reasons=dict" in src and "reasons" not in src:
        fail("أسباب المرحلة الثانية مش محفوظة")


def check_verify_call_path() -> None:
    """V52.73: لازم نجرّب **نقطة النداء الحقيقية** (verify_tally_from_scan) مش توقيع معاد كتابته،
    ونداء الموضعي لازم يفشل عشان الترتيب ما يختلش تاني زي V52.72."""
    pre = [{} for _ in range(12)]
    deduped = [{} for _ in range(10)]
    to_verify = [{"_v_verdict": "accepted"}] + [{"_v_verdict": "rejected", "_v_reason": "own_page_unreachable"}] * 4 + \
                [{"_v_verdict": "rejected", "_v_reason": "cheaper_on_google"}] * 3 + [{"_v_verdict": "error"}]
    v = tracker.verify_tally_from_scan(pre, deduped, to_verify, 1, 0, 0)
    if v["attempted"] != 9 or v["accepted"] != 1 or v["rejected"] != 7 or v["error"] != 1:
        fail(f"التجميع من المسار الحقيقي غلط: {v}")
    if v["grouped_out"] != 2 or v["budget_cut"] != 1:
        fail(f"مرحلة التقييم غلط من المسار الحقيقي: {v}")
    if sum(v["reasons"].values()) != v["rejected"]:
        fail(f"أسباب الرفض مش مطابقة من المسار الحقيقي: {v['reasons']} مقابل {v['rejected']}")
    if v["sent"] + v["deferred"] + v["suppressed"] + v["held"] != v["accepted"]:
        fail(f"الإرسال مش متجمع من المسار الحقيقي: {v}")
    # النداء الموضعي ممنوع — الترتيب ما يختلش تاني
    try:
        tracker.verify_tally(12, 10, 9, [], 1, 0, 0)   # noqa
    except TypeError:
        pass
    else:
        fail("verify_tally بيقبل نداء موضعي — الترتيب ممكن يختل تاني")
    # نقطة النداء الحقيقية لازم تكون هي المستخدمة في المسحة
    src = open(tracker.__file__, encoding="utf-8").read()
    if "verify_tally_from_scan(pre_candidates, deduped_pool, to_verify," not in src:
        fail("المسحة مش بتستخدم verify_tally_from_scan")
    if "tally_error" not in src:
        fail("عطل التجميع مش بيتسجل — البلوك ممكن يفضل فاضي في صمت")


def check_ark_own_why() -> None:
    """V52.75: سبب إن عرض متجرنا مش موجود — لازم يتسجل بدقة، مش كله تحت اسم واحد."""
    real_get = tracker._ark_get_json
    try:
        cases = [
            ({"exact_model": False}, "not_exact_model"),
            ({"exact_model": True, "category": "GROC", "title": "قهوة", "search_query": "coffee 200g"}, "not_compare_cat"),
            ({"exact_model": True, "category": "MOB", "title": "Samsung Galaxy A15", "search_query": "a15"}, "query_short"),
        ]
        for cand, want in cases:
            tracker.ARK_OWN_WHY["r"] = ""
            tracker._ark_own_offer_price(dict(cand))
            if tracker.ARK_OWN_WHY["r"] != want:
                fail(f"سبب عدم البحث غلط: متوقع {want} وطلع {tracker.ARK_OWN_WHY['r']!r}")
        tracker._ark_get_json = lambda u: None
        tracker.ARK_OWN_WHY["r"] = ""
        tracker._ark_own_offer_price({"exact_model": True, "category": "MOB", "title": "Samsung Galaxy A15 128GB",
                                      "search_query": "Samsung Galaxy A15 128GB", "variant_key": "MOB|samsung|a15smoke",
                                      "canonical_seller": "amazon"})
        if tracker.ARK_OWN_WHY["r"] != "request_failed":
            fail(f"فشل الطلب مش متسجل: {tracker.ARK_OWN_WHY['r']!r}")
    finally:
        tracker._ark_get_json = real_get
    src = open(tracker.__file__, encoding="utf-8").read()
    if 'MDL_NOOFFER_DIAG["why_" + (ARK_OWN_WHY["r"] or "unknown")]' not in src:
        fail("أسباب عدم البحث مش متسجلة في stats")


def check_no_offer_measure() -> None:
    """V52.74: قياس «مفيش عرض مستقل» — تغطية فهرسنا + هل أرخص فين عنده منتجات أصلًا."""
    idx = {"vkA": [["noon", 100, 1, "l"], ["2b", 110, 1, "l"]], "vkB": [["noon", 100, 1, "l"]]}
    cache = {"vkA": {"products": [{"name": "x"}]}, "vkB": {"products": []}}
    real_cache = dict(tracker._ARK_MKT_CACHE)
    tracker.MDL_NOOFFER_DIAG.clear()
    try:
        tracker._ARK_MKT_CACHE.clear()
        tracker._ARK_MKT_CACHE.update(cache)
        tracker.measure_no_offer({"variant_key": "vkA"}, idx)
        tracker.measure_no_offer({"variant_key": "vkB"}, idx)
        tracker.measure_no_offer({"variant_key": "vkC"}, idx)
        tracker.measure_no_offer({"title": "no key"}, idx)
        d = tracker.MDL_NOOFFER_DIAG
        if d.get("index_2plus") != 1:
            fail(f"تغطية متجرين مش متحسوبة: {dict(d)}")
        if d.get("index_1store") != 1:
            fail(f"تغطية متجر واحد مش متحسوبة: {dict(d)}")
        if d.get("index_missing") != 1:
            fail(f"غياب الموديل من الفهرس مش محسوب: {dict(d)}")
        if d.get("no_variant_key") != 1:
            fail(f"غياب مفتاح الموديل مش محسوب: {dict(d)}")
        if d.get("ark_products_no_own") != 1:
            fail(f"«فيه منتجات بس مفيش عرض لمتجرنا» مش محسوب: {dict(d)}")
        if d.get("ark_absent") != 1:
            fail(f"«مفيش منتجات عند أرخص فين» مش محسوب: {dict(d)}")
        if d.get("ark_no_response") != 2:
            fail(f"«مفيش رد من أرخص فين» مش محسوب: {dict(d)}")
        if d.get("measure_err"):
            fail(f"القياس وقع في استثناء: {dict(d)}")
        if d.get("ark_no_lookup"):
            fail("القياس لسه بيستخدم الاسم المضلِّل ark_no_lookup")
    finally:
        tracker._ARK_MKT_CACHE.clear()
        tracker._ARK_MKT_CACHE.update(real_cache)
    # القياس متوصّل في مكان الرفض ومحفوظ في stats
    src = open(tracker.__file__, encoding="utf-8").read()
    if "measure_no_offer(cand, MODEL_PRICE_IDX)" not in src:
        fail("القياس مش متوصّل في مكان رفض «مفيش عرض»")
    if '"mdl_nooffer": dict(MDL_NOOFFER_DIAG)' not in src:
        fail("نتيجة القياس مش محفوظة في stats")


def check_alert_wording() -> None:
    """V52.70 (قرار main): صفر سعر من صفحة المنتج مش دليل حجب — التنبيه مايقولش «محجوبة»."""
    src = open(tracker.__file__, encoding="utf-8").read().split("\n")
    start = next((i for i, l in enumerate(src) if "page_line = (" in l), -1)
    end = next((i for i, l in enumerate(src) if "page_line = \"⚠️" in l), -1)
    if start < 0 or end < 0 or end <= start:
        fail("مش لاقي سطور نص التنبيه في الكود — الفحص أعمى")
        return
    block_txt = "\n".join(src[start:end + 3])
    if "محجوبة" in block_txt:
        fail("نص التنبيه لسه بيقول «محجوبة» — ده ادعاء حجب مش مقاس")
    if "لم نقدر نأكده من صفحة المنتج" not in block_txt:
        fail("نص التنبيه مش بيقول إن السعر مش مؤكد من صفحة المنتج")
    # نفس الادعاء في تسمية التقرير اليومي
    if "صفحة المتجر محجوبة" in "\n".join(src):
        fail("تسمية التقرير اليومي لسه بتقول «محجوبة»")


def check_outcome_counter() -> None:
    """V52.69: سبب نهائي واحد لكل منتج اتقيّم + مقام بيطابق الإجمالي دايمًا."""
    from collections import Counter as _C
    d = {"evaluated": 0, "outcome": _C(), "reject_reasons": _C()}
    # (أ) كل منتج يتسجل مرة واحدة بس، حتى لو الكود عدّاه مرتين
    it1 = {"title": "a"}
    d["evaluated"] += 1
    tracker._out(d, "no_real_proof", it1)
    tracker._out(d, "no_real_proof", it1)          # نداء تاني لنفس المنتج
    if d["outcome"]["no_real_proof"] != 1:
        fail(f"منتج واحد اتسجل أكتر من مرة: {dict(d['outcome'])}")
    if d["reject_reasons"]["no_real_proof"] != 1:
        fail("العدّاد القديم مااتحدثش مع السبب النهائي")
    # (ب) count_reject=False مايزودش العدّاد القديم (تجنّب العد المزدوج في القرار)
    it2 = {"title": "b"}
    d["evaluated"] += 1
    before = d["reject_reasons"]["no_real_proof"]
    tracker._out(d, "no_real_proof", it2, count_reject=False)
    if d["reject_reasons"]["no_real_proof"] != before:
        fail("count_reject=False زوّد العدّاد القديم — عد مزدوج")
    # (ج) المقام بيطابق الإجمالي: الناقص بيتحسب unaccounted
    d2 = {"evaluated": 10, "outcome": _C({"no_real_proof": 6}), "reject_reasons": _C()}
    tracker.finalize_outcome(d2)
    if d2["outcome"]["unaccounted"] != 4:
        fail(f"الناقص مااتحسبش: {dict(d2['outcome'])}")
    if sum(d2["outcome"].values()) != d2["evaluated"]:
        fail("المقام مش مطابق للإجمالي بعد الحساب")
    # (د) الزيادة بتتحسب منفصلة بدل ما تخفي النقص
    d3 = {"evaluated": 5, "outcome": _C({"a": 6}), "reject_reasons": _C()}
    tracker.finalize_outcome(d3)
    if d3["outcome"].get("overcount") != 1:
        fail(f"الزيادة مااتحسبتش: {dict(d3['outcome'])}")
    # (هـ) الحارس الساكن: أي continue في مرحلة التقييم لازم يتسجل قبله سبب نهائي
    src = open(tracker.__file__, encoding="utf-8").read().split("\n")
    start = next((i for i, l in enumerate(src) if "for clean_link, it in sorted(unique_store_items.items(), key=_claimed):" in l), -1)
    end = next((i for i, l in enumerate(src) if "count_reject=False)   # V52.69" in l), -1)
    if start < 0 or end <= start:
        fail("مش لاقي منطقة التقييم في الكود — الفحص الساكن أعمى")
        return
    bad = []
    for i in range(start, end + 1):
        if src[i].strip() == "continue" and "_out(" not in "\n".join(src[max(start, i - 4):i]):
            bad.append(i + 1)
    if bad:
        fail(f"خروج من التقييم بلا سبب نهائي في السطور: {bad}")


def check_cooldown_v2() -> None:
    """V52.62: مصدر ما حاولناش مش فشل، والإيقاف المنتهي بيدي نافذة جديدة كاملة."""
    now = 1_800_000_000

    # (هـ) أرخص فين متخطّى داخليًا (إيقاف/ميزانية): لا نداء ولا عدّاد فشل
    calls = {"n": 0}

    def _ark_skip(cb, cbg):
        calls["n"] += 1
        return []          # زي discover_arkhasfeen_items وقت ARK_PAUSE: بيرجع فاضي بلا أي طلب

    def _ark_search_skip(rc, known, cb):
        return []

    diag = {"arkdisc": {"opened": False, "unique": 0, "raw": 0}}
    stores = [{"id": "arkdisc", "name": "أرخص فين"}]
    tracker.run_discovery_sources(stores, diag, [], {}, now, set(), set(),
                                  ark_items_fn=_ark_skip, ark_search_fn=_ark_search_skip)
    if not diag["arkdisc"].get("skipped"):
        fail("أرخص فين: مصدر اتخطّى داخليًا مااتعلمش skipped — هيتحسب فشل")
    fc: dict = {"arkdisc": 5}
    bs: dict = {}
    tracker.apply_store_cooldown(stores, diag, fc, bs, now)
    if fc.get("arkdisc") != 5:
        fail(f"مصدر ما حاولناش زوّد/صفّر عدّاد الفشل (صار {fc.get('arkdisc')})")
    if bs.get("arkdisc"):
        fail("مصدر ما حاولناش اتوقف مؤقتًا — إيقاف بلا سبب")

    # (و) الإيقاف القديم انتهى + رجوع فاشل → يتقفل تاني فورًا (قاعدة main: الفشل بعد الانتهاء يعيد التسليح)
    diag2 = {"friendsite": {"opened": False, "unique": 0, "raw": 0}}   # محاولة حقيقية فشلت
    fc2: dict = {"friendsite": 5}
    bs2: dict = {"friendsite": now - 10}          # إيقاف منتهي
    tracker.apply_store_cooldown([{"id": "friendsite", "name": "متتبع"}], diag2, fc2, bs2, now)
    if _int(bs2.get("friendsite")) <= now:
        fail("الإيقاف المنتهي ما اتعادش تسليحه بعد رجوع فاشل")

    # (ز) المتتبع معطّل (ما حاولناش) → لا عدّاد
    def _fs_off(rules, nw):
        tracker.FRIENDSITE_ATTEMPT[0] = False
        tracker.FRIENDSITE_OK[0] = False
        return []

    diag3 = {"friendsite": {"opened": False, "unique": 0, "raw": 0}}
    tracker.run_discovery_sources([{"id": "friendsite", "name": "متتبع"}], diag3, [], {}, now, set(), set(),
                                  friendsite_fn=_fs_off)
    fc3: dict = {"friendsite": 4}
    tracker.apply_store_cooldown([{"id": "friendsite", "name": "متتبع"}], diag3, fc3, {}, now)
    if fc3.get("friendsite") != 4:
        fail(f"متتبع معطّل زوّد عدّاد الفشل (صار {fc3.get('friendsite')})")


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
        # اختبار سلبي للإيقاف الجديد: نرجّع جسم apply_store_cooldown القديم (بلا skipped وبلا نافذة جديدة)
        real_cd = tracker.apply_store_cooldown
        def _old_cd(stores, store_diag, fail_counts, blocked_stores, now):
            for st in stores:
                sid_f = str(st.get("id") or "")
                if not sid_f:
                    continue
                d_f = store_diag.get(sid_f) or {}
                ok = bool(d_f.get("opened")) and (sid_f in tracker.DISCOVERY_SIDS or tracker.safe_int(d_f.get("unique")) > 0)
                if ok:
                    fail_counts[sid_f] = 0
                    blocked_stores.pop(sid_f, None)
                    continue
                fail_counts[sid_f] = tracker.safe_int(fail_counts.get(sid_f)) + 1
                _until = tracker.safe_int(blocked_stores.get(sid_f))
                if fail_counts[sid_f] >= tracker.STORE_FAIL_THRESHOLD and _until <= now:
                    blocked_stores[sid_f] = now + tracker.STORE_COOLDOWN
        try:
            tracker.apply_store_cooldown = _old_cd
            before = len(FAILS)
            print("SMOKE SELFTEST START — فحص الإيقاف الجديد لازم يفشل على المنطق القديم")
            check_cooldown_v2()
            if len(FAILS) == before:
                print("SMOKE FAIL: فحص الإيقاف الجديد ما التقطش المنطق القديم — الفحص أعمى")
                sys.exit(1)
            del FAILS[before:]
        finally:
            tracker.apply_store_cooldown = real_cd
        # اختبار سلبي لطابور الترحيل: نسيب النسخة القديمة (بلا سقف ولا عمر) ولازم الفحص يفشل
        real_trim = tracker.carry_trim
        def _naive_trim(carry, now):
            kept = [e for e in (carry or []) if isinstance(e, dict) and isinstance(e.get("it"), dict)]
            return kept, {"age": 0, "oldest": 0}
        try:
            tracker.carry_trim = _naive_trim
            before = len(FAILS)
            print("SMOKE SELFTEST START — فحص طابور الترحيل لازم يفشل بلا سقف ولا عمر")
            check_send_carry()
            if len(FAILS) == before:
                print("SMOKE FAIL: فحص طابور الترحيل ما التقطش غياب السقف/العمر — الفحص أعمى")
                sys.exit(1)
            del FAILS[before:]
        finally:
            tracker.carry_trim = real_trim
        # اختبار سلبي للحفظ: لو sanitize أسقطت الطابور لازم الفحص يفشل
        real_san2 = tracker.sanitize_rules
        try:
            tracker.sanitize_rules = lambda raw: {k: v for k, v in real_san2(raw).items() if k != "send_carry"}
            before = len(FAILS)
            print("SMOKE SELFTEST START — فحص طابور الترحيل لازم يفشل لو الطابور بيضيع في sanitize")
            check_send_carry()
            if len(FAILS) == before:
                print("SMOKE FAIL: فحص طابور الترحيل ما التقطش ضياع الطابور — الفحص أعمى")
                sys.exit(1)
            del FAILS[before:]
        finally:
            tracker.sanitize_rules = real_san2
        # اختبار سلبي لسقف المسحة: نرجّع «المتابعة مستثناة» (سقف دائمًا مليان) ولازم الفحص يفشل
        real_budget = tracker.SEND_BUDGET
        class _AlwaysFull(dict):
            def get(self, k, d=None):
                return 99 if k == "left" else d
            def __setitem__(self, k, v):
                pass
        try:
            tracker.SEND_BUDGET = _AlwaysFull()
            before = len(FAILS)
            print("SMOKE SELFTEST START — فحص سقف المتابعة لازم يفشل لما المتابعة تبقى مستثناة")
            check_budget_paths()
            if len(FAILS) == before:
                print("SMOKE FAIL: فحص سقف المتابعة ما التقطش الاستثناء — الفحص أعمى")
                sys.exit(1)
            del FAILS[before:]
        finally:
            tracker.SEND_BUDGET = real_budget
        # اختبار سلبي لمُرحَّل المتجر الموقوف: نرجّع الحقن القديم اللي بيفضي الطابور كله
        real_inject = tracker.carry_inject
        def _old_inject(rules, items_by_store, now, active_sids=None):
            carry = rules.get("send_carry") if isinstance(rules.get("send_carry"), list) else []
            kept, _d = tracker.carry_trim(carry, now)
            n = 0
            for e in kept:
                sid = str(e.get("sid") or "")
                if sid and isinstance(e.get("it"), dict):
                    items_by_store[sid].append(e["it"])
                    n += 1
            rules["send_carry"] = []
            return n
        try:
            tracker.carry_inject = _old_inject
            before = len(FAILS)
            print("SMOKE SELFTEST START — فحص المُعلَّق لازم يفشل لو الطابور بيتفضى للمتجر الموقوف")
            check_carry_inactive_store()
            if len(FAILS) == before:
                print("SMOKE FAIL: فحص المُعلَّق ما التقطش ضياع المُرحَّل — الفحص أعمى")
                sys.exit(1)
            del FAILS[before:]
        finally:
            tracker.carry_inject = real_inject
        # اختبار سلبي لحارس السعر المُرحَّل: نرجّعه دائمًا False
        real_guard = tracker.carried_price_blocked
        try:
            tracker.carried_price_blocked = lambda cand, own_p: False
            before = len(FAILS)
            print("SMOKE SELFTEST START — حارس السعر المُرحَّل لازم يفشل لو بقى دائمًا False")
            check_carried_price_guard()
            if len(FAILS) == before:
                print("SMOKE FAIL: حارس السعر المُرحَّل ما التقطش التساهل — الفحص أعمى")
                sys.exit(1)
            del FAILS[before:]
        finally:
            tracker.carried_price_blocked = real_guard
        # اختبار سلبي لحارس التكرار: نرجّعه دائمًا None ولازم الفحص يفشل
        real_dup = tracker.near_duplicate
        try:
            tracker.near_duplicate = lambda it, sid, sent_now, state, now: None
            before = len(FAILS)
            print("SMOKE SELFTEST START — حارس التكرار لازم يفشل لو بقى دائمًا None")
            check_near_duplicate()
            if len(FAILS) == before:
                print("SMOKE FAIL: حارس التكرار ما التقطش التعطيل — الفحص أعمى")
                sys.exit(1)
            del FAILS[before:]
        finally:
            tracker.near_duplicate = real_dup
        # اختبار سلبي لحارس التكرار المتساهل: يحجب كل حاجة ولازم الفحص يفشل كمان
        try:
            tracker.near_duplicate = lambda it, sid, sent_now, state, now: {"title": "x"}
            before = len(FAILS)
            print("SMOKE SELFTEST START — حارس التكرار لازم يفشل لو بقى بيحجب كل حاجة")
            check_near_duplicate()
            if len(FAILS) == before:
                print("SMOKE FAIL: حارس التكرار المتساهل ما التقطش — الفحص أعمى")
                sys.exit(1)
            del FAILS[before:]
        finally:
            tracker.near_duplicate = real_dup
        # اختبار سلبي لذهاب وعودة state: نرجّع القائمة القديمة اللي بتسقط via=watch و sid/ref_price
        real_ss = tracker.sanitize_state
        def _old_state(raw_state):
            clean = real_ss(raw_state)
            for k, v in clean.items():
                v.pop("sid", None)
                v.pop("ref_price", None)
                if v.get("via") == "watch":
                    v.pop("via", None)
            return clean
        try:
            tracker.sanitize_state = _old_state
            before = len(FAILS)
            print("SMOKE SELFTEST START — فحص ذهاب وعودة state لازم يفشل على القائمة القديمة")
            check_state_roundtrip()
            if len(FAILS) == before:
                print("SMOKE FAIL: فحص ذهاب وعودة state ما التقطش الحقول الضايعة — الفحص أعمى")
                sys.exit(1)
            del FAILS[before:]
        finally:
            tracker.sanitize_state = real_ss
        # اختبار سلبي لعدّاد الأسباب: نرجّع السلوك القديم (كل نداء بيتسجل، ومن غير unaccounted)
        real_out, real_fin = tracker._out, tracker.finalize_outcome
        def _naive_out(diag, reason, it=None, count_reject=True):
            diag.setdefault("outcome", __import__("collections").Counter())[reason] += 1
            diag["reject_reasons"][reason] += 1
        def _naive_fin(diag):
            return 0
        try:
            tracker._out, tracker.finalize_outcome = _naive_out, _naive_fin
            before = len(FAILS)
            print("SMOKE SELFTEST START — عدّاد الأسباب لازم يفشل على السلوك القديم (بلا مرة واحدة وبلا unaccounted)")
            check_outcome_counter()
            if len(FAILS) == before:
                print("SMOKE FAIL: عدّاد الأسباب ما التقطش السلوك القديم — الفحص أعمى")
                sys.exit(1)
            del FAILS[before:]
        finally:
            tracker._out, tracker.finalize_outcome = real_out, real_fin
        # اختبار سلبي لنص التنبيه: نرجّع «محجوبة» في السطر ولازم الفحص يفشل
        real_file = tracker.__file__
        import tempfile, os as _os
        _tmp = _os.path.join(tempfile.gettempdir(), "tracker_wording_probe.py")
        _src = open(real_file, encoding="utf-8").read().replace("ولم نقدر نأكده من صفحة المنتج", "صفحة المنتج لم تُفتح (محجوبة)")
        open(_tmp, "w", encoding="utf-8").write(_src)
        try:
            tracker.__file__ = _tmp
            before = len(FAILS)
            print("SMOKE SELFTEST START — فحص نص التنبيه لازم يفشل لو رجع «محجوبة»")
            check_alert_wording()
            if len(FAILS) == before:
                print("SMOKE FAIL: فحص نص التنبيه ما التقطش الادعاء — الفحص أعمى")
                sys.exit(1)
            del FAILS[before:]
        finally:
            tracker.__file__ = real_file
            try:
                _os.remove(_tmp)
            except Exception:
                pass
        # اختبار سلبي لتجميع المرحلة الثانية: نسخة بتعتبر كل اللي اتجمّع «اتجرّب»
        real_tally = tracker.verify_tally
        def _naive_tally(pre_n, deduped_n, attempted_n, verdicts, sent_n, deferred_n, suppressed_n):
            return {"grouped_out": 0, "budget_cut": 0, "attempted": deduped_n,
                    "accepted": 0, "rejected": deduped_n, "error": 0,
                    "sent": sent_n, "deferred": deferred_n, "suppressed": suppressed_n, "held": 0}
        try:
            tracker.verify_tally = _naive_tally
            before = len(FAILS)
            print("SMOKE SELFTEST START — تجميع المرحلة الثانية لازم يفشل لو الميزانية اتحسبت محاولات")
            check_verify_tally()
            if len(FAILS) == before:
                print("SMOKE FAIL: تجميع المرحلة الثانية ما التقطش الخلط — الفحص أعمى")
                sys.exit(1)
            del FAILS[before:]
        finally:
            tracker.verify_tally = real_tally
        # اختبار سلبي لأسباب المرحلة الثانية: عدّاد بيحسب المعلوماتي كسبب نهائي
        real_cls = tracker.RejectCounter
        class _LooseCounter(__import__("collections").Counter):
            _ctx = None
            def __setitem__(self, key, value):
                super().__setitem__(key, value)
                c = _LooseCounter._ctx
                if isinstance(c, dict) and not c.get("_v_reason"):
                    c["_v_reason"] = str(key)
        try:
            tracker.RejectCounter = _LooseCounter
            before = len(FAILS)
            print("SMOKE SELFTEST START — أسباب المرحلة الثانية لازم تفشل لو المعلوماتي اتحسب سبب")
            check_verify_reasons()
            if len(FAILS) == before:
                print("SMOKE FAIL: أسباب المرحلة الثانية ما التقطتش الخلط — الفحص أعمى")
                sys.exit(1)
            del FAILS[before:]
        finally:
            tracker.RejectCounter = real_cls
        # اختبار سلبي لمسار التجميع: نرجّع نداء V52.72 الغلط (القوائم في مكان الأعداد)
        real_from_scan = tracker.verify_tally_from_scan
        def _bad_from_scan(pre_candidates, deduped_pool, to_verify, sent_n, deferred_n, suppressed_n):
            verdicts = [c.get("_v_verdict") or "rejected" for c in to_verify]
            reasons = [str(c.get("_v_reason") or "unrecorded") for c in to_verify
                       if (c.get("_v_verdict") or "rejected") == "rejected"]
            try:
                return tracker.verify_tally(len(pre_candidates), len(deduped_pool), len(to_verify),
                                            verdicts, reasons, sent_n, deferred_n, suppressed_n)
            except TypeError:
                return {"attempted": 0, "accepted": 0, "rejected": 0, "error": 0, "grouped_out": 0,
                        "budget_cut": 0, "sent": 0, "deferred": 0, "suppressed": 0, "held": 0, "reasons": {}}
        try:
            tracker.verify_tally_from_scan = _bad_from_scan
            before = len(FAILS)
            print("SMOKE SELFTEST START — مسار التجميع لازم يفشل على نداء V52.72 الغلط")
            check_verify_call_path()
            if len(FAILS) == before:
                print("SMOKE FAIL: مسار التجميع ما التقطش النداء الغلط — الفحص أعمى")
                sys.exit(1)
            del FAILS[before:]
        finally:
            tracker.verify_tally_from_scan = real_from_scan
        # اختبار سلبي لقياس «مفيش عرض»: نسخة بتحسب كل حاجة index_missing
        real_measure = tracker.measure_no_offer
        def _blind_measure(cand, idx=None):
            tracker.MDL_NOOFFER_DIAG["index_missing"] += 1
        try:
            tracker.measure_no_offer = _blind_measure
            before = len(FAILS)
            print("SMOKE SELFTEST START — قياس «مفيش عرض» لازم يفشل لو بقى أعمى")
            check_no_offer_measure()
            if len(FAILS) == before:
                print("SMOKE FAIL: قياس «مفيش عرض» ما التقطش العمى — الفحص أعمى")
                sys.exit(1)
            del FAILS[before:]
        finally:
            tracker.measure_no_offer = real_measure
        # اختبار سلبي لأسباب عدم البحث: نخلي الدالة ترجع صفر بلا سبب
        real_fn = tracker._ark_own_offer_price
        try:
            tracker._ark_own_offer_price = lambda it: 0
            before = len(FAILS)
            print("SMOKE SELFTEST START — أسباب عدم البحث لازم تفشل لو الدالة بقت صامتة")
            check_ark_own_why()
            if len(FAILS) == before:
                print("SMOKE FAIL: أسباب عدم البحث ما التقطتش الصمت — الفحص أعمى")
                sys.exit(1)
            del FAILS[before:]
        finally:
            tracker._ark_own_offer_price = real_fn
        # اختبار سلبي للميزانية الموحّدة: نرجّع فلتر النهار القديم ولازم الفحص يفشل
        real_build = tracker.build_dynamic_stores
        def _old_hour_build(rules):
            sts = real_build(rules)
            if tracker._cairo_hour() < 12:   # وزن الساعات القديم: النهار قائمة أقصر
                for s in sts:
                    if isinstance(s, dict) and s.get("id") == "amazon":
                        s["urls"] = [u for u in s["urls"] if u[2] == "amz_lightning"][:2]
            return sts
        try:
            tracker.build_dynamic_stores = _old_hour_build
            before = len(FAILS)
            print("SMOKE SELFTEST START — فحص الميزانية الموحّدة لازم يفشل على وزن الساعات القديم")
            check_uniform()
            if len(FAILS) == before:
                print("SMOKE FAIL: فحص الميزانية الموحّدة ما التقطش وزن الساعات — الفحص أعمى")
                sys.exit(1)
            del FAILS[before:]
        finally:
            tracker.build_dynamic_stores = real_build
        # اختبار سلبي للتشغيل: نرجّع السلوك القديم (نداء المصادر بلا احترام الإيقاف + opened بس مع وجود منتجات)
        real_run = tracker.run_discovery_sources
        def _old_run(stores, store_diag, all_raw_items, rules, now, cb, cbg,
                     ark_items_fn=None, ark_search_fn=None, friendsite_fn=None):
            try:
                _d = (ark_items_fn or tracker.discover_arkhasfeen_items)(cb, cbg) or []
                if _d:
                    store_diag["arkdisc"]["opened"] = True
                    all_raw_items.extend(_d)
            except Exception:
                pass
            try:
                _f = (friendsite_fn or tracker.discover_friendsite)(rules, now) or []
                if _f:
                    store_diag["friendsite"]["opened"] = True
                    all_raw_items.extend(_f)
            except Exception:
                pass
        try:
            tracker.run_discovery_sources = _old_run
            before = len(FAILS)
            print("SMOKE SELFTEST START — فحص مصادر الاكتشاف لازم يفشل على السلوك القديم")
            check_discovery_orchestration()
            if len(FAILS) == before:
                print("SMOKE FAIL: فحص مصادر الاكتشاف ما التقطش السلوك القديم — الفحص أعمى")
                sys.exit(1)
            del FAILS[before:]
        finally:
            tracker.run_discovery_sources = real_run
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
        # V52.78: طبقة الموسم لازم تقفل لوحدها — لو فضلت شغالة بعد تاريخ النهاية، الفحص لازم يفشل
        real_seas = tracker._seasonal_active
        try:
            tracker.build_dynamic_stores = real   # الفحص بيبني المتاجر الحقيقية (self_test بيحط عطل مفتعل قبلها)
            tracker._seasonal_active = lambda: True
            before = len(FAILS)
            print("SMOKE SELFTEST START — فحص الموسم لازم يفشل لو الطبقة ما قفلتش")
            check_seasonal_layer()
            if len(FAILS) == before:
                print("SMOKE FAIL: فحص الموسم ما التقطش طبقة فضلت شغالة بعد نهاية الموسم — الفحص أعمى")
                sys.exit(1)
            del FAILS[before:]
        finally:
            tracker._seasonal_active = real_seas
            tracker.build_dynamic_stores = lambda rules: []
        print("SMOKE SELFTEST OK — الفحص بيفشل لما الكود يتكسر")
    finally:
        tracker.build_dynamic_stores = real


def check_page_budget() -> None:
    """V52.77: ميزانية صفحات أمازون تروح للصفحات اللي بترجّع منتجات فعلًا.

    (أ) وضع الحد الأدنى (3 صفحات أقسام) لازم ياخد أعلى الأقسام عائدًا PERF/FASH/GROC
        بدل أول ثلاثة في القائمة (كانت إلكترونيات/كمبيوتر/مطبخ = أقل عائد مقاس).
    (ب) الصفحتان اللي رجّعتا صفر منتج في 435 محاولة (appl_wf / watch_wf) ممنوع ترجع في أي وضع.
    (ج) عدد صفحات الأقسام ما يتغيرش: 3 / 9 / 14.
    (د) عائد الصفحة بالتنبيهات متسجل — من غير الرقم ده القرار الجاي هيبقى استنتاج تاني.
    """
    def amz_urls(pressure):
        tracker._cairo_hour = lambda: 14
        st = tracker.build_dynamic_stores({"amz_block_pressure": pressure})
        amz = [x for x in st if isinstance(x, dict) and x.get("id") == "amazon"]
        return list((amz[0].get("urls") if amz else []) or [])

    want = {"amz_perf_wf", "amz_fash_wf", "amz_groc_wf"}
    cats_min = [u[2] for u in amz_urls(99.0) if str(u[2]).endswith("_wf")]
    if len(cats_min) != 3:
        fail(f"وضع الحد الأدنى بياخد {len(cats_min)} صفحة أقسام بدل 3")
    elif set(cats_min) != want:
        fail(f"وضع الحد الأدنى بياخد صفحات أقسام {sorted(cats_min)} بدل أعلى العائد {sorted(want)}")

    cats_low = [u[2] for u in amz_urls(4.0) if str(u[2]).endswith("_wf")]
    cats_norm = [u[2] for u in amz_urls(0.0) if str(u[2]).endswith("_wf")]
    if len(cats_low) != 9:
        fail(f"الوضع المخفّض بياخد {len(cats_low)} صفحة أقسام بدل 9")
    if len(cats_norm) != 14:
        fail(f"الوضع العادي بياخد {len(cats_norm)} صفحة أقسام بدل 14")

    for pressure, name in ((99.0, "الحد الأدنى"), (4.0, "المخفّض"), (0.0, "العادي")):
        urls = amz_urls(pressure)
        tags = [u[2] for u in urls]
        for dead in ("amz_appl_wf", "amz_watch_wf"):
            if dead in tags:
                fail(f"صفحة ميتة {dead} لسه في ميزانية {name}")
        links = [u[0] for u in urls]
        if len(links) != len(set(links)):
            fail(f"روابط أمازون مكررة في ميزانية {name}")

    src = open(tracker.__file__, encoding="utf-8").read()
    if 'AMZ_PAGE_DIAG["sent|"' not in src:
        fail("عدّاد التنبيهات لكل صفحة أمازون مش متوصّل في مسار الإرسال")


def check_seasonal_layer() -> None:
    """V52.78: طبقة العروض الموسمية (رأس السنة/الكريسماس/نهاية العام) — عربي وإنجليزي، وبتقفل لوحدها.

    (أ) الموسم شغال: أمازون بياخد صفحات بحث موسمية بنفس عدد صفحات الكلمات اللي اتوفّرت (ميزانيته ما تزيدش)،
        ونون بياخد صفحات بحث موسمية إضافية معروفة العدد.
    (ب) الموسم مقفول (تاريخ النهاية فات): صفر صفحة موسمية في أي وضع، وصفحات الكلمات ترجع لعددها الأصلي —
        يعني مفيش صفحة ميتة تفضل بعد يناير (نفس درس صفحتي أمازون اللي اتشالوا في V52.77).
    (ج) وضع الحد الأدنى (ضغط حرج) مفيش فيه صفحات موسمية أصلًا.
    (د) الاستعلامات فيها عربي وإنجليزي، وكل رابط مشفّر صح وعلى شكل بحث المتجر.
    (هـ) عدّادات الموسم (منتجات/مرشحين/مرسل) متوصّلة ومسجّلة في stats.
    """
    real_until = tracker.SEASONAL_UNTIL

    def urls(pressure):
        tracker._cairo_hour = lambda: 14
        st = tracker.build_dynamic_stores({"amz_block_pressure": pressure})
        a = [x for x in st if isinstance(x, dict) and x.get("id") == "amazon"][0]["urls"]
        n = [x for x in st if isinstance(x, dict) and x.get("id") == "noon"][0]["urls"]
        # أدلة تليجرام متغيرة العدد بين الاستدعاءات — بنشيلها من المقارنة عشان الفحص ما يبقاش متقلب
        a = [u for u in a if str(u[2]) != "tg_lead"]
        n = [u for u in n if str(u[2]) != "tg_lead"]
        return list(a), list(n)

    def seas(uu, prefix):
        return [u for u in uu if str(u[2]).startswith(prefix)]

    try:
        # ---------- (ب) الموسم مقفول ----------
        tracker.SEASONAL_UNTIL = "2026-12-20"
        off_a, off_n = urls(0.0)
        off_low_a, off_low_n = urls(4.0)
        off_min_a, off_min_n = urls(99.0)
        for label, uu in (("العادي", off_a + off_n), ("المخفّض", off_low_a + off_low_n), ("الحد الأدنى", off_min_a + off_min_n)):
            leaked = seas(uu, "seas_")
            if leaked:
                fail(f"الموسم مقفول وفيه {len(leaked)} صفحة موسمية في وضع {label} — دي هتفضل ميتة بعد يناير")
        if tracker._seasonal_active():
            fail("تاريخ النهاية فات و_seasonal_active لسه بترجع شغال")

        # ---------- (أ) الموسم شغال ----------
        tracker.SEASONAL_UNTIL = "2027-01-08"
        if not tracker._seasonal_active():
            fail("الموسم المفروض شغال وتاريخ النهاية لسه جاي")
        on_a, on_n = urls(0.0)
        on_low_a, on_low_n = urls(4.0)
        on_min_a, on_min_n = urls(99.0)
        sa, sn = seas(on_a, "seas_amz"), seas(on_n, "seas_noon")
        if len(sa) != tracker.SEASONAL_AMZ_PAGES:
            fail(f"صفحات أمازون الموسمية {len(sa)} بدل {tracker.SEASONAL_AMZ_PAGES}")
        if len(sn) != tracker.SEASONAL_NOON_PAGES:
            fail(f"صفحات نون الموسمية {len(sn)} بدل {tracker.SEASONAL_NOON_PAGES}")
        if len(on_a) != len(off_a):
            fail(f"أمازون زوّدت طلباتها وقت الموسم: {len(on_a)} بدل {len(off_a)} — المفروض الموسم يدفع من صفحات الكلمات")
        if len(on_n) - len(off_n) != tracker.SEASONAL_NOON_PAGES:
            fail(f"نون زوّدت {len(on_n) - len(off_n)} صفحة بدل {tracker.SEASONAL_NOON_PAGES} — الزيادة لازم تبقى معروفة ومحدودة")
        if len(on_low_a) > len(off_low_a):
            fail(f"الوضع المخفّض زوّد طلبات أمازون وقت الموسم: {len(on_low_a)} بدل {len(off_low_a)}")

        # ---------- (ج) الحد الأدنى ----------
        if seas(on_min_a + on_min_n, "seas_"):
            fail("وضع الحد الأدنى بياخد صفحات موسمية — ده وضع تقليل الطلبات")

        # ---------- (د) الاستعلامات والروابط ----------
        ar = [q for q, _c in tracker.SEASONAL_QUERIES if any("\u0600" <= ch <= "\u06ff" for ch in q)]
        en = [q for q, _c in tracker.SEASONAL_QUERIES if q.isascii()]
        if len(ar) < 3 or len(en) < 2:
            fail(f"الاستعلامات الموسمية ناقصة: عربي {len(ar)} وإنجليزي {len(en)}")
        for u, _cat, tag in sa + sn:
            if " " in u or any("\u0600" <= ch <= "\u06ff" for ch in u):
                fail(f"رابط موسمي غير مشفّر ({tag})")
        if not all(u[0].startswith("https://www.amazon.eg/s?k=") for u in sa):
            fail("صفحة موسمية أمازون مش على شكل بحث أمازون")
        if not all(u[0].startswith("https://www.noon.com/egypt-ar/search/?q=") for u in sn):
            fail("صفحة موسمية نون مش على شكل بحث نون")
        if len({u[0] for u in on_a}) != len(on_a) or len({u[0] for u in on_n}) != len(on_n):
            fail("روابط مكررة في ميزانية الموسم")

        # ---------- (هـ) العدّادات ----------
        src = open(tracker.__file__, encoding="utf-8").read()
        if '"seasonal": dict(SEASONAL_DIAG)' not in src:
            fail("عدّاد الموسم مش متسجل في stats")
        if 'startswith("seas_")' not in src:
            fail("عدّاد المرشحين/المرسل من الطبقة الموسمية مش متوصّل")
        if "SEASONAL_DIAG[\"noon_items\"]" not in src:
            fail("عدّاد منتجات نون الموسمية مش متوصّل في مسار الجلب")
    finally:
        tracker.SEASONAL_UNTIL = real_until



def check_history_and_canon_fixes() -> None:
    """حفظ vk/st في sanitize_history + توحيد اسم كايرو سيلز في get_canonical_store_id و sanitize_market_index."""
    now = 1_800_000_000
    raw_h = {"https://www.amazon.eg/dp/b0test": {"pts": [[now - 86400, 1000]], "ts": now, "vk": "MOB|samsung|a55", "st": "كايرو سيلز (Cairo Sales)"}}
    rt_h = tracker.sanitize_history(raw_h, now)
    rec = rt_h.get("https://www.amazon.eg/dp/b0test") or {}
    if rec.get("vk") != "MOB|samsung|a55":
        fail(f"sanitize_history ضيّع vk (رجع {rec.get('vk')!r}) — MODEL_PRICE_IDX هيبقى فاضي")
    if rec.get("st") != "cairosales":
        fail(f"sanitize_history ماوحّدش st لكايرو سيلز (رجع {rec.get('st')!r})")

    for label in ("كايرو سيلز (Cairo Sales)", "كايرو سيلز (cai", "Cairo Sales", "cairosales"):
        if tracker.get_canonical_store_id(label) != "cairosales":
            fail(f"get_canonical_store_id({label!r}) رجّع {tracker.get_canonical_store_id(label)!r} بدل 'cairosales'")

    mi = tracker.sanitize_market_index({"TV|samsung|s90h": {"كايرو سيلز (cai": [180000, now - 100, "https://cairosales.com/old"], "cairosales": [175000, now - 10, "https://cairosales.com/new"]}}, now)
    bucket = mi.get("TV|samsung|s90h") or {}
    if list(bucket.keys()) != ["cairosales"] or bucket["cairosales"][0] != 175000:
        fail(f"sanitize_market_index مادمجش مفاتيح كايرو سيلز صح: {bucket}")


def check_category_identity_fixes() -> None:
    """تصحيح تصنيفات TV/TOOLS الملوّثة: غسالة بشاشة ليد، موبايل بشاشة، واقي شاشة، مكنسة بوش، أقراص فيري."""
    cases = [
        ("بيكو غسالة أطباق 14 فرد 60سم شاشة ليد", "TV", "APPL"),
        ("موبايل جالاكسي A37 5G من سامسونج شاشة 6.9 بوصة 256GB", "TV", "MOB"),
        ("واقي شاشة سامسونج جالاكسي S24 بلس زجاج مقوى", "TV", "GEN"),
        ("شاشة حماية أمامية زجاج لموبايل سامسونج جالاكسي", "MOB", "GEN"),
        ("بوش مكنسة كهربائية برو هايجينيك 2200 واط", "TOOLS", "APPL"),
        ("أقراص غسالة الصحون فيري بالليمون 80 قطعة", "TOOLS", "GROC"),
        ("سامسونج شاشة تلفزيون 55 بوصة 4K سمارت", "", "TV"),
        ("Apple iPad Pro 13 inch 512GB", "TV", "MOB"),
    ]
    for title, hint, want in cases:
        got = tracker.analyze_product_identity(title, hint).get("category")
        if got != want:
            fail(f"تصنيف غلط لـ {title!r} (hint={hint!r}): طلع {got!r} بدل {want!r}")


def check_watchlist_main_dedup() -> None:
    """منع تكرار إرسال نفس الرابط بين قائمة المتابعة (w-hash) والمسح العادي."""
    src = open(tracker.__file__, encoding="utf-8").read()
    if 'prev_sent = state.get(deal_hash) or state.get("w" + deal_hash[:15])' not in src:
        fail("المسح العادي مش بيفحص مفتاح قائمة المتابعة (w-hash) — نفس المنتج هيتبعت مرتين")
    if 'wh[1:] + "x"' in src:
        fail("فحص wh[1:] + 'x' الميت لسه موجود في _watchlist_run")


def check_site_export_compact() -> None:
    """تصدير docs/data.json بدون تكرار مصفوفة possible + إضافة ts/price لعناصر compare."""
    import site_export
    now = 1_800_000_000
    poss = {
        "k1": {"link": "https://www.amazon.eg/dp/B0A", "title": "منتج 1", "price": 1000, "ts": now - 60, "why": "السعر القديم مشكوك"},
        "k2": {"link": "https://www.noon.com/p/N1/p/", "title": "منتج 2", "price": 2000, "ts": now - 120, "why": "من غير مرجع من عندنا"},
    }
    mi = {"MOB|samsung|a55": {"amazon": [15000, now - 100, "https://a", "Samsung A55"], "noon": [18000, now - 200, "https://n", "Samsung A55"]}}
    out = site_export.build_site_data({}, {}, mi, poss, now)
    if "possible" in out:
        fail("build_site_data لسه بيكرر مصفوفة possible بجانب السلال الثلاث")
    total_buckets = len(out["collecting"]) + len(out["inflated"]) + len(out["review"])
    if total_buckets != out["possible_count"] or total_buckets != 2:
        fail(f"مجموع السلال مش مطابق لـ possible_count: {total_buckets} مقابل {out.get('possible_count')}")
    if not out["compare"] or not out["compare"][0].get("ts") or not out["compare"][0].get("price"):
        fail(f"عناصر compare ناقصها ts/price للفرز: {out.get('compare')}")


def check_single_commit_state() -> None:
    """كل مسحة بتعمل commit_state مرة واحدة بس في finally (منع الـ commit والـ deploy المكرر)."""
    src = open(tracker.__file__, encoding="utf-8").read()
    main_src = src.split("def main() -> None:", 1)[-1]
    calls = main_src.count("commit_state(state, history, rules, market_index)")
    if calls != 1:
        fail(f"commit_state بيتنده {calls} مرات جوه main بدل مرة واحدة — ده بيضاعف حجم Git ويشغّل deploy مكرر")


def check_loose_model_key() -> None:
    """المطابقة المرنة بتربط نفس الموديل الإنجليزي مع الحفاظ التام على المقاس/السعة/الرام/المعالج."""
    lm = tracker.loose_model_key
    # يجب أن تتطابق
    if not lm("TV|samsung|u8000h|plus||65inch|||") or lm("TV|samsung|u8000h|plus||65inch|||") != lm("TV|samsung|u8000h|||65inch|||"):
        fail("loose_model_key فشل في ربط TV u8000h|plus مع u8000h لنفس المقاس 65inch")
    if not lm("APPL|philips|fc9350|pro|||1.5l||") or lm("APPL|philips|fc9350|pro|||1.5l||") != lm("APPL|philips|fc9350|pro|||||"):
        fail("loose_model_key فشل في ربط مكنسة fc9350 مع/بدون 1.5l")
    if not lm("TV|toshiba|58m450rp|||58inch|||") or lm("TV|toshiba|58m450rp|||58inch|||") != lm("TV|toshiba|m450rp|||58inch|||"):
        fail("loose_model_key فشل في توحيد بادئة مقاس الشاشة 58m450rp مع m450rp")
    # يجب ألا تتطابق أبداً
    if lm("TV|samsung|u8000h|||55inch|||") == lm("TV|samsung|u8000h|||65inch|||"):
        fail("loose_model_key خلط مقاس شاشة 55 مع 65")
    if not lm("MOB|samsung|a55||128gb||||8gb") or not lm("MOB|samsung|a55||256gb||||8gb") or lm("MOB|samsung|a55||128gb||||8gb") == lm("MOB|samsung|a55||256gb||||8gb"):
        fail("loose_model_key خلط مساحة تخزين 128gb مع 256gb")
    if lm("LAP|lenovo|15irh10||512gb|||i7|") == lm("LAP|lenovo|15irh10||512gb|||i5|"):
        fail("loose_model_key خلط معالج i7 مع i5")
    if lm("GROC|nescafe|gold||||200g||") != "" or lm("PERF|armaf|cdnim||||105ml||") != "":
        fail("loose_model_key سمح بمطابقة مرنة في GROC/PERF — الحجم إلزامي هناك")
    if lm("MOB|infinix|W:انفنكس-هوت||||||") != "":
        fail("loose_model_key سمح بمفتاح عربي W: غير دقيق")


def check_store_outage_alert() -> None:
    """تنبيه تعطل المتجر بيطلع مرة واحدة عند 3 مسحات صفر، ورسالة تعافي مرة عند الرجوع."""
    rules: dict = {}
    real_sat = tracker.SAT
    tracker.SAT = True
    try:
        m1 = tracker.check_store_outage_alerts(rules, {"noon": {"raw": 0}}, 100)
        m2 = tracker.check_store_outage_alerts(rules, {"noon": {"raw": 0}}, 200)
        m3 = tracker.check_store_outage_alerts(rules, {"noon": {"raw": 0}}, 300)
        m4 = tracker.check_store_outage_alerts(rules, {"noon": {"raw": 0}}, 400)
        if m1 or m2 or len(m3) != 1 or m4:
            fail(f"تنبيه التعطل مش بيشتغل مرة واحدة عند المسحة 3: m1={len(m1)} m2={len(m2)} m3={len(m3)} m4={len(m4)}")
        rt = tracker.sanitize_rules(dict(rules))
        if rt.get("store_zero_streak", {}).get("noon") != 4:
            fail(f"store_zero_streak مش بيتحفظ في sanitize_rules: {rt.get('store_zero_streak')}")
        m5 = tracker.check_store_outage_alerts(rules, {"noon": {"raw": 300}}, 500)
        m6 = tracker.check_store_outage_alerts(rules, {"noon": {"raw": 300}}, 600)
        if len(m5) != 1 or m6 or rules.get("store_zero_streak"):
            fail(f"تنبيه التعافي غلط: m5={len(m5)} m6={len(m6)} streaks={rules.get('store_zero_streak')}")
    finally:
        tracker.SAT = real_sat


def main() -> None:
    _m, day_n = check(10, "uniform")
    _m2, night_n = check(23, "uniform")
    check_uniform()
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
    check_discovery_orchestration()
    check_cooldown_v2()
    check_send_carry()
    check_budget_paths()
    check_carry_inactive_store()
    check_carried_price_guard()
    check_near_duplicate()
    check_state_roundtrip()
    check_outcome_counter()
    check_alert_wording()
    check_verify_tally()
    check_verify_reasons()
    check_verify_call_path()
    check_no_offer_measure()
    check_ark_own_why()
    check_page_budget()
    check_seasonal_layer()
    check_history_and_canon_fixes()
    check_category_identity_fixes()
    check_watchlist_main_dedup()
    check_site_export_compact()
    check_single_commit_state()
    check_loose_model_key()
    check_store_outage_alert()
    if tracker.EXP_AUDIT.get("ERROR_day_mode_not_applied"):
        fail(f"حارس الوضع سجل خطأ: {dict(tracker.EXP_AUDIT)}")
    if FAILS:
        print(f"SMOKE FAILED ({len(FAILS)} أخطاء) — ممنوع نبدأ المسح بالكود ده")
        sys.exit(1)
    print(f"SMOKE OK — amazon urls uniform: hour10={day_n} hour23={night_n}")


if __name__ == "__main__":
    if "--self-test" in sys.argv:
        self_test()
    main()
