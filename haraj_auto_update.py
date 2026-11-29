import asyncio
import os
import time
import logging
import sys
import re
from playwright.async_api import async_playwright

# --- CONFIGURATION (tuned for speed) ---
STORE_URL = "https://haraj.com.sa/users/ahmadysa"
# Paths next to the script, so it works no matter where it's launched from
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
AUTH_FILE = os.path.join(BASE_DIR, "haraj_auth.json")
LOG_FILE = os.path.join(BASE_DIR, "haraj_debug.log")
PAGE_LOAD_TIMEOUT = 12000  # was 20s
BUTTON_WAIT_TIMEOUT = 8000  # button is always present; 2s was too short on slow loads
ACTION_DELAY = 0.2  # was 0.5
PARALLEL_TABS = 8  # was 4
# ---------------------

# Block images/fonts/media/analytics — biggest load-time win, page still works
BLOCKED_PATTERNS = ("googletag", "google-analytics", "facebook", "doubleclick", "hotjar")

# --background (used by the Startup shortcut via pythonw): hidden browser, no console
BACKGROUND = "--background" in sys.argv
HAS_CONSOLE = sys.stdout is not None  # pythonw has no console: stdout/stdin are None

if sys.platform == 'win32' and HAS_CONSOLE:
    import io
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8')
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding='utf-8')

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s',
    handlers=[logging.FileHandler(LOG_FILE, encoding='utf-8')]
    + ([logging.StreamHandler(sys.stdout)] if HAS_CONSOLE else [])
)

async def manual_login(page):
    logging.info("Navigating to Haraj login page...")
    await page.goto("https://haraj.com.sa/login", wait_until="domcontentloaded")
    print("\n" + "="*50)
    print("ACTION REQUIRED: MANUAL LOGIN")
    print("1. A browser window is now open.")
    print("2. Please log in with your phone and OTP.")
    print("3. Once logged in, come back here and press [ENTER].")
    print("="*50 + "\n")
    if HAS_CONSOLE:
        await asyncio.to_thread(input, "Press Enter after logging in...")
    else:
        # No console to press Enter in: wait until the browser leaves the login page
        logging.info("Waiting up to 10 min for login in the browser window...")
        await page.wait_for_url(lambda u: "/login" not in u, timeout=600000)
        await asyncio.sleep(3)
    await page.context.storage_state(path=AUTH_FILE)
    logging.info(f"Session saved to {AUTH_FILE}")

def extract_product_id(url):
    # Only Haraj ad links — avoids matching phone numbers in wa.me links
    match = re.match(r'https://haraj\.com\.sa/(\d{11,})', url)
    return match.group(1) if match else None

async def setup_page(page):
    try:
        await page.route("**/*.{png,jpg,jpeg,gif,webp,svg,woff,woff2,ttf,mp4,webm}", lambda r: r.abort())
        await page.route(lambda url: any(p in url for p in BLOCKED_PATTERNS), lambda r: r.abort())
    except Exception:
        pass

async def scroll_to_load_all(page):
    prev_height = 0
    for i in range(5):
        await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
        await asyncio.sleep(0.5)
        current_height = await page.evaluate("document.body.scrollHeight")
        if current_height == prev_height:
            break
        prev_height = current_height

async def process_product(context, url, semaphore):
    async with semaphore:
        page = await context.new_page()
        await setup_page(page)
        start_time = time.time()
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=PAGE_LOAD_TIMEOUT)

            clicked = False
            for locator in [
                page.locator("[data-testid='update-button']").first,
                page.get_by_text("تحديث", exact=True).first,
            ]:
                try:
                    await locator.wait_for(state="visible", timeout=BUTTON_WAIT_TIMEOUT)
                    await locator.click()
                    clicked = True
                    break
                except Exception:
                    continue

            if not clicked:
                logging.warning(f"BUTTON NOT FOUND: {url}")
                return

            # The button is always shown; Haraj's toast says whether it actually refreshed.
            # "لم يتم التحديث: تستطيع التحديث بعد N ساعات" = not refreshed (24h limit).
            try:
                toast = page.get_by_text(re.compile(r"تم التحديث|تستطيع التحديث")).first
                await toast.wait_for(state="visible", timeout=5000)
                msg = (await toast.inner_text()).strip()
            except Exception:
                msg = ""
            took = time.time() - start_time
            if "لم يتم" in msg or "تستطيع التحديث" in msg:
                logging.info(f"SKIP ({msg}): {url}")
            elif "تم التحديث" in msg:
                logging.info(f"SUCCESS ({took:.1f}s): {url}")
            else:
                logging.warning(f"CLICKED, no confirmation seen ({took:.1f}s): {url}")
            await asyncio.sleep(ACTION_DELAY)

        except Exception as e:
            logging.error(f"ERROR on {url}: {str(e)[:80]}")
        finally:
            await page.close()

async def refresh_products(context, page=None):
    loaded = page is not None
    if not loaded:
        page = await context.new_page()
        await setup_page(page)
    urls = []
    try:
        if not loaded:
            logging.info(f"Loading store page: {STORE_URL}")
            await page.goto(STORE_URL, wait_until="domcontentloaded", timeout=PAGE_LOAD_TIMEOUT)
        try:
            await page.wait_for_selector("a[href*='/11']", timeout=4000)
        except Exception:
            pass

        await scroll_to_load_all(page)

        all_hrefs = await page.evaluate("() => Array.from(document.querySelectorAll('a[href]'), a => a.getAttribute('href'))") or []
        logging.info(f"Total links found on page: {len(all_hrefs)}")
        if not any(extract_product_id("https://haraj.com.sa" + h if h and h.startswith("/") else h or "") for h in all_hrefs):
            logging.info(f"Sample of all hrefs: {all_hrefs[:40]}")

        seen_ids = set()
        for href in list(all_hrefs):
            if href:
                full_url = "https://haraj.com.sa" + href if href.startswith("/") else href
                pid = extract_product_id(full_url)
                if pid and pid not in seen_ids:
                    seen_ids.add(pid)
                    urls.append(full_url)

        logging.info(f"Product URLs extracted (11+ digit IDs): {len(urls)}")

    except Exception as e:
        logging.error(f"Failed to load store page: {e}")
    finally:
        await page.close()

    if not urls:
        logging.warning(
            "No products found.\n"
            "Check haraj_debug.log for the 'Sample of all hrefs' line to see what links exist on the page.\n"
            "The page structure may have changed — share the log and we can fix the selector."
        )
        return

    logging.info(f"Found {len(urls)} products. Running {PARALLEL_TABS} tabs in parallel...")
    total_start = time.time()

    semaphore = asyncio.Semaphore(PARALLEL_TABS)
    tasks = [process_product(context, url, semaphore) for url in urls]
    await asyncio.gather(*tasks)

    logging.info(f"All done in {time.time() - total_start:.1f}s total.")

async def main():
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=BACKGROUND, args=["--disable-dev-shm-usage"])

        if os.path.exists(AUTH_FILE):
            logging.info("Loading existing session...")
            context = await browser.new_context(storage_state=AUTH_FILE)
        else:
            logging.info("No saved session. Starting fresh...")
            context = await browser.new_context()

        # Check login status. Retries because at Windows startup the network may
        # not be ready yet (past runs died with goto timeouts / "page closed").
        is_logged_out = None
        for attempt in range(1, 4):
            page = await context.new_page()
            await setup_page(page)
            try:
                await page.goto(STORE_URL, wait_until="domcontentloaded", timeout=30000)
                # Stop waiting as soon as either the login link (logged out) or the
                # notifications menu (logged in) shows, instead of a fixed 3s wait
                login_link = page.locator("a[href='/login'], button[href='/login']")
                try:
                    await login_link.or_(page.get_by_text("الإشعارات")).first.wait_for(state="visible", timeout=8000)
                except Exception:
                    pass
                is_logged_out = await login_link.count() > 0
                if not is_logged_out:
                    content = await page.content()
                    if "دخــــول" in content or "تسجيل الدخول" in content:
                        is_logged_out = True
                break
            except Exception as e:
                is_logged_out = None
                await page.close()
                logging.warning(f"Store page check failed (attempt {attempt}/3): {str(e)[:80]}")
                await asyncio.sleep(15)

        if is_logged_out is None:
            raise RuntimeError("Could not reach Haraj after 3 attempts (no internet?)")

        if is_logged_out and os.environ.get("CI"):
            # GitHub Actions can't receive your OTP: log in on the PC and re-upload haraj_auth.json
            raise RuntimeError("Haraj session expired. Log in on the PC, then run: gh secret set HARAJ_AUTH < haraj_auth.json")

        if is_logged_out:
            logging.warning("Not logged in. Starting manual login...")
            await page.close()
            page = None
            if BACKGROUND:
                # Login needs a visible window — reopen the browser on screen just for this
                await browser.close()
                browser = await p.chromium.launch(headless=False, args=["--disable-dev-shm-usage"])
                context = await browser.new_context()
            login_page = await context.new_page()
            await manual_login(login_page)
            await login_page.close()
        else:
            logging.info("Already logged in!")

        await refresh_products(context, page)  # reuses the already-loaded store page
        # Re-save cookies so the saved login stays fresh
        await context.storage_state(path=AUTH_FILE)
        await browser.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logging.info("Stopped by user.")
    except Exception as e:
        logging.exception(f"Fatal error: {e}")
        if os.environ.get("CI"):
            sys.exit(1)  # mark the GitHub Actions run as failed so you get an email
    finally:
        if HAS_CONSOLE and not BACKGROUND:
            input("\nPress Enter to close...")
