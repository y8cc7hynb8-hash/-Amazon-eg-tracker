# اختبار المتصفح الحقيقي: لا يرسل شيئاً لتيليجرام ولا يحتاج أي توكن. يطبع فقط: العنوان + عدد المنتجات + هل ظهر تحدٍّ.
import os, sys, time
try:
    from playwright.sync_api import sync_playwright
except Exception:
    print("playwright غير مثبّت: شغّل  pip install playwright"); sys.exit(1)

TESTS = [
    ("arkhasfeen", "https://arkhasfeen.com/deals", "arkhasfeen"),
    ("jumia", "https://www.jumia.com.eg/catalog/?q=samsung+galaxy", "jumia"),
]

def is_challenge(title: str) -> bool:
    t = (title or "").lower()
    return "لحظة" in t or "just a moment" in t or "attention required" in t or "access denied" in t or "challenge" in t

def count_products(page, kind: str) -> int:
    try:
        if kind == "jumia":
            return page.locator("article.prd").count()
        data = page.evaluate("() => fetch('/api/deals').then(r => r.ok ? r.json() : null).catch(() => null)")
        return len((data or {}).get("deals") or []) if data else -1
    except Exception:
        return -1

def main():
    with sync_playwright() as p:
        browser = None
        brave = [os.path.join(os.environ.get("LOCALAPPDATA", ""), r"BraveSoftware\Brave-Browser\Application\brave.exe"),
                 r"C:\Program Files\BraveSoftware\Brave-Browser\Application\brave.exe",
                 r"C:\Program Files (x86)\BraveSoftware\Brave-Browser\Application\brave.exe"]
        attempts = [{"channel": "chrome"}, {"channel": "msedge"}] + [{"executable_path": b} for b in brave if os.path.exists(b)]
        for kw in attempts:
            try:
                browser = p.chromium.launch(headless=bool(os.environ.get("TEST_HEADLESS")), **kw)
                print("browser:", kw.get("channel") or kw.get("executable_path")); break
            except Exception:
                continue
        if browser is None:
            print("لم أجد Chrome ولا Edge ولا Brave"); sys.exit(2)
        ctx = browser.new_context(locale="ar-EG")
        for name, url, kind in TESTS:
            page = ctx.new_page(); hit = False
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=45000)
                t0 = time.time()
                while time.time() - t0 < 30 and is_challenge(page.title()):
                    hit = True; time.sleep(2)   # ننتظر 30 ثانية فقط ليحلّه الموقع من نفسه؛ لا نحاول حلّه
                cleared = not is_challenge(page.title())
                print(f"{name}: title=[{page.title()[:60]}] products={count_products(page, kind) if cleared else 0} challenge_seen={hit} cleared={cleared}")
            except Exception as e:
                print(f"{name}: error={type(e).__name__}")
            page.close()
        browser.close()

main()
