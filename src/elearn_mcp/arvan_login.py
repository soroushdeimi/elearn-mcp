"""Refresh the ArvanCloud __arcs* cookies through a headless browser + 2captcha.

The site shows an hCaptcha to plain HTTP clients. The script opens the login page in
a Playwright browser, reads the hCaptcha site key, asks 2captcha for the token, fills
the widget with it, and stores only the resulting __arcs* cookies.
"""

import json
import os
import sys
import time
import urllib.request
from collections.abc import Callable
from pathlib import Path

from elearn_mcp.arvan import COOKIE_FILE

PROFILE_DIR = Path("~/.config/elearn-mcp/browser-profile").expanduser()
COOKIE_DIR = COOKIE_FILE.parent
LOGIN_URL = "https://elearn.ut.ac.ir/login/index.php"
HCAPTCHA_URL = "https://2captcha.com"
API_KEY_ENV = "ELEARN_2CAPTCHA_KEY"
COOKIE_TIMEOUT_S = 180
HCAPTCHA_WAIT_MS = 120000
SOLVE_TIMEOUT_S = 120
WATCH_COOKIE = "__arcsrcc"
_POLL_S = 0.5


class TimeoutError(Exception):
    pass


class LoginSetupError(Exception):
    pass


def split_cookies(cookies: list[dict]) -> dict[str, str]:
    """Keep only __arcs* cookies from a Playwright cookie list."""
    return {c["name"]: c["value"] for c in cookies if c["name"].startswith("__arcs") and c["value"]}


def serialise(cookies: dict[str, str], expires: int) -> str:
    """Cookie-header line plus a `# expires=` comment so the freshness is readable."""
    pairs = "; ".join(f"{name}={value}" for name, value in sorted(cookies.items()))
    return f"# expires={expires}\n{pairs}\n"


def parse_expiry(text: str) -> int | None:
    """The newest `# expires=<unix>` value in the file, or None."""
    newest: int | None = None
    for line in text.splitlines():
        line = line.lstrip("#").strip()
        if line.startswith("expires="):
            try:
                value = int(line.partition("=")[2])
            except ValueError:
                continue
            if newest is None or value > newest:
                newest = value
    return newest


def read_saved_expiry(path: Path) -> int | None:
    if not path.is_file():
        return None
    return parse_expiry(path.read_text())


def saved_names(path: Path) -> list[str]:
    """Cookie names stored in the file (comment lines ignored)."""
    if not path.is_file():
        return []
    names = []
    for line in path.read_text().splitlines():
        line = line.lstrip("#").strip()
        if line and "=" in line and not line.startswith("expires="):
            names.append(line.split("=", 1)[0].strip())
    return names


def write_cookie_file(cookies: dict[str, str], expires: int) -> None:
    COOKIE_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(COOKIE_DIR, 0o700)
    COOKIE_FILE.write_text(serialise(cookies, expires))
    os.chmod(COOKIE_FILE, 0o600)


def wait_for_cookie(
    provider: Callable[[], list[dict]],
    timeout: float = COOKIE_TIMEOUT_S,
    interval: float = _POLL_S,
) -> list[dict]:
    """Poll `provider` until WATCH_COOKIE exists; return that cookie list."""
    deadline = time.monotonic() + timeout
    while True:
        cookies = provider()
        if any(c["name"] == WATCH_COOKIE for c in cookies):
            return cookies
        if time.monotonic() >= deadline:
            raise TimeoutError(
                f"{WATCH_COOKIE} did not appear within {timeout:g} s; pass the captcha"
            )
        time.sleep(interval)


MISSING_PLAYWRIGHT = (
    "playwright is missing; run `uv sync --extra browser` "
    "and `uv run playwright install chromium` (elearn-mcp[browser])"
)
MISSING_API_KEY = f"{API_KEY_ENV} is not set; create a 2captcha.com account and export the key"


def _load_playwright():
    try:
        import playwright  # noqa: F401
        from playwright.sync_api import sync_playwright
    except ImportError as e:
        raise LoginSetupError(MISSING_PLAYWRIGHT) from e
    return sync_playwright


def _solve_captcha(
    site_key: str,
    api_key: str,
    base: str = HCAPTCHA_URL,
    timeout: float = SOLVE_TIMEOUT_S,
    interval: float = 5.0,
) -> str:
    """Create an hCaptchaTaskProxyless task and poll it until solved."""
    create_url = f"{base}/in.php"
    result_url = f"{base}/res.php"

    def post(url: str, payload: dict) -> dict:
        request = urllib.request.Request(
            url, data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"}
        )
        with urllib.request.urlopen(request, timeout=30) as resp:
            return json.loads(resp.read())

    data = post(
        create_url,
        {
            "clientKey": api_key,
            "task": {
                "type": "HCaptchaTaskProxyless",
                "websiteURL": LOGIN_URL,
                "websiteKey": site_key,
            },
        },
    )
    if data.get("status") != 1:
        raise LoginSetupError(f"2captcha createTask failed: {data.get('request', data)}")
    task_id = data["request"]["id"]
    deadline = time.monotonic() + timeout
    while True:
        data = post(
            result_url, {"clientKey": api_key, "action": "getTaskResult", "taskId": task_id}
        )
        if data.get("status") == 0:
            if time.monotonic() >= deadline:
                raise TimeoutError(f"2captcha did not solve the task within {timeout:g} s")
            time.sleep(interval)
            continue
        if data.get("status") != 1:
            raise LoginSetupError(f"2captcha getTaskResult failed: {data.get('request', data)}")
        solution = data["solution"]
        if isinstance(solution, dict) and "gRecaptchaResponse" in solution:
            return solution["gRecaptchaResponse"]
        return solution


def _api_key() -> str:
    api_key = os.environ.get(API_KEY_ENV)
    if not api_key:
        raise LoginSetupError(MISSING_API_KEY)
    return api_key


def open_and_collect(url: str = LOGIN_URL, api_key: str | None = None) -> list[dict]:
    """Open a headless browser, solve the captcha via 2captcha, return all cookies."""
    api_key = api_key if api_key is not None else _api_key()
    sync_playwright = _load_playwright()
    with sync_playwright() as p:
        context = p.chromium.launch_persistent_context(str(PROFILE_DIR), headless=True)
        try:
            page = context.new_page()
            page.goto(url, timeout=60000)
            site_key = page.evaluate("window.AR_SiteKey")
            page.wait_for_selector("iframe[src*='hcaptcha']", timeout=HCAPTCHA_WAIT_MS)
            token = _solve_captcha(site_key, api_key)
            # hand the token to the page's own widget so ArvanCloud sets __arcsrcc
            page.evaluate(f"window.hcaptcha.execute('{token}', false)")
            cookies = wait_for_cookie(lambda: context.cookies())
        finally:
            context.close()
    return cookies


def _cookie_expiry(cookies: list[dict]) -> int:
    """Newest expiry among the __arcs* cookies; -1 means a session cookie (no expiry)."""
    expiries = [c.get("expires", -1) for c in cookies if c["name"].startswith("__arcs")]
    return max(expiries, default=-1)


def cookies_still_fresh() -> bool:
    """True when the saved __arcsrcc has not expired, so no browser is needed."""
    expiry = read_saved_expiry(COOKIE_FILE)
    return expiry is not None and expiry > time.time() and WATCH_COOKIE in saved_names(COOKIE_FILE)


def main(open_browser: Callable[[str], list[dict]] | None = None) -> int:
    """Script entry: reuse fresh cookies, otherwise open the browser once."""
    if cookies_still_fresh():
        print(f"saved cookies are fresh; names: {', '.join(sorted(saved_names(COOKIE_FILE)))}")
        return 0
    try:
        cookies = (open_browser or open_and_collect)(LOGIN_URL)
    except LoginSetupError as e:
        print(str(e), file=sys.stderr)
        return 2
    except TimeoutError as e:
        print(str(e), file=sys.stderr)
        return 1
    kept = split_cookies(cookies)
    if WATCH_COOKIE not in kept:
        print(f"no {WATCH_COOKIE} cookie after the browser run", file=sys.stderr)
        return 1
    write_cookie_file(kept, _cookie_expiry(cookies))
    by_name = {c["name"]: c for c in cookies}
    for name in sorted(kept):
        print(f"{name} expires={by_name[name].get('expires', -1):g}")
    print(f"wrote {len(kept)} cookies to {COOKIE_FILE}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
