# رادار العروض المصرية (`-Amazon-eg-tracker`)

بوت Python لتتبع أسعار المتاجر المصرية (أمازون مصر، نون، 2B، رنين، كايرو سيلز، دريم 2000، كارفور، وغيرها) مع طبقة تحقق صارمة تفصل بين:

- **تيليجرام:** العروض المؤكدة فقط (بناءً على تاريخ سعر حقيقي أو مقارنة موثوقة بين متاجر).
- **الموقع (`docs/` على GitHub Pages):** العروض المؤكدة + سلال المراجعة (`أرخص من المحلات`، `لسه بنجمع تاريخه`، `خصم مبالغ`، `مراجعة`).

## الملفات الأساسية
- `tracker.py` — محرك الجلب والتحقق والمطابقة وإرسال تنبيهات تيليجرام.
- `site_export.py` — تصدير `docs/data.json` للموقع (بدون تكرار بين المصفوفات).
- `docs/index.html` — واجهة الموقع (RTL) مع شريط صحة آخر مسحة.
- `tools/smoke_storelist.py` — اختبارات انحدار ومحاسبة قبل أي مسح بدون شبكة.
- `.github/workflows/run.yml` — تشغيل المسح الدوري وتحديث البيانات.

## التشغيل والاختبار محليًا
```bash
pip install -r requirements.txt
python -m py_compile tracker.py site_export.py
python tools/smoke_storelist.py --self-test
python tools/smoke_storelist.py
```

## المتغيرات السرية (GitHub Secrets)
- `BOT_TOKEN`, `CHAT_ID` — لإرسال تنبيهات تيليجرام.
- `RULES_KEY` — لتشفير/فك تشفير التفضيلات الشخصية (`_sealed`) داخل `learned_rules.json`.
- `AMAZON_PARTNER_TAG`, `CREATORS_API_CLIENT_ID`, `CREATORS_API_CLIENT_SECRET`, `WATCHLIST` — اختيارية.