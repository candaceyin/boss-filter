"""Risk-control unblock helper: when the search API answers code 37 it hands
out a seed/name for the official security page. We open that page in the
real browser (Edge) so you can solve the slider; then we poll the API until
it returns code 0 again.

Run:  python -m src.unblock
"""

import json
import os
import sys
import time
import urllib.parse

from playwright.sync_api import sync_playwright

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
USER_DATA = os.path.join(ROOT, "data", "user_data")
SEARCH_API = "https://www.zhipin.com/wapi/zpgeek/search/joblist.json"


def probe(context):
    q = urllib.parse.quote("后端开发 实习")
    url = f"{SEARCH_API}?scene=1&query={q}&city=101010100&page=1&pageSize=30"
    r = context.request.get(
        url,
        headers={"x-requested-with": "XMLHttpRequest", "referer": "https://www.zhipin.com/"},
        timeout=25000,
    )
    try:
        return r.json()
    except Exception:
        return {"code": -1, "message": f"HTTP {r.status}"}


def main():
    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(
            user_data_dir=USER_DATA, headless=False, channel="msedge", viewport=None,
            args=["--start-maximized", "--disable-blink-features=AutomationControlled"],
            ignore_default_args=["--enable-automation"],
        )
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto("https://www.zhipin.com/", wait_until="commit", timeout=30000)
        time.sleep(2)

        j = probe(ctx)
        print("initial probe:", j.get("code"), j.get("message"))
        if j.get("code") == 0:
            print("[✓] API 正常，无需解除风控。")
            ctx.close()
            return 0

        zp = j.get("zpData") or {}
        seed = zp.get("seed") or ""
        name = zp.get("name") or ""
        print("seed/name present:", bool(seed), name)
        if not seed:
            print("[!] 没有 seed，可能不是滑块验证（可能是限流）。稍后重试或降低频率。")
            ctx.close()
            return 1

        url = (
            "https://www.zhipin.com/web/passport/zp/security.html?seed="
            + urllib.parse.quote(seed, safe="")
            + "&name="
            + urllib.parse.quote(name, safe="")
            + "&callbackUrl=https%3A%2F%2Fwww.zhipin.com%2F"
        )
        print("opening security page in browser window; please solve the slider…")
        try:
            page.goto(url, wait_until="commit", timeout=30000)
        except Exception as e:
            print("goto err:", e)

        deadline = time.time() + 240
        while time.time() < deadline:
            time.sleep(5)
            j = probe(ctx)
            code = j.get("code")
            print("  probe ->", code, j.get("message"))
            if code == 0:
                print("[✓] 风控解除，API 恢复 code=0。")
                ctx.close()
                return 0
            # refresh seed if it changed
            zp = j.get("zpData") or {}
            if zp.get("seed") and zp.get("seed") != seed:
                print("  seed changed; not reopening automatically")
        print("[!] 超时：风控仍未解除。")
        ctx.close()
        return 1


if __name__ == "__main__":
    sys.exit(main())
