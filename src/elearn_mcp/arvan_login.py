"""Refresh the ArvanCloud __arcs* cookies by passing its captcha in front of the site.

The site shows a captcha to plain HTTP clients. The script opens the login page in a
Playwright browser, either lets a person solve the captcha in a headed window (--manual) or
asks 2captcha for the token, hands it to the page's own widget, and stores only the
resulting __arcs* cookies.
"""

import argparse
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
HCAPTCHA_URL = "https://api.2captcha.com"
API_KEY_ENV = "ELEARN_2CAPTCHA_KEY"
COOKIE_TIMEOUT_S = 180
HCAPTCHA_WAIT_MS = 120000
SOLVE_TIMEOUT_S = 120
MANUAL_TIMEOUT_S = 300
# the cookie names the challenge page's widget may write (window.AR_Key on the page)
WATCH_COOKIE_NAMES = ("arcaptchac", "__arcsrcc")
_POLL_S = 0.5


class CaptchaTimeout(Exception):
    pass


class LoginSetupError(Exception):
    pass


def split_cookies(cookies: list[dict]) -> dict[str, str]:
    """Keep only the captcha cookies (__arcs* or the AR_Key name) from a Playwright list."""
    return {
        c["name"]: c["value"]
        for c in cookies
        if c["value"] and (c["name"].startswith("__arcs") or c["name"] in WATCH_COOKIE_NAMES)
    }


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
    names: tuple[str, ...] = WATCH_COOKIE_NAMES,
) -> list[dict]:
    """Poll `provider` until one of `names` exists; return that cookie list."""
    deadline = time.monotonic() + timeout
    while True:
        cookies = provider()
        if any(c["name"] in names for c in cookies):
            return cookies
        if time.monotonic() >= deadline:
            raise CaptchaTimeout(
                f"{'/'.join(names)} did not appear within {timeout:g} s; pass the captcha"
            )
        time.sleep(interval)


MISSING_PLAYWRIGHT = (
    "playwright is missing; run `uv sync --extra browser` "
    "and `uv run playwright install chromium` (elearn-mcp[browser])"
)
MISSING_API_KEY = (
    f"{API_KEY_ENV} is not set; create a 2captcha.com account and export the key, "
    "or pass --manual and solve the captcha in the browser window"
)
MANUAL_HINT = "Solve the captcha in the browser window"


def _load_playwright():
    try:
        import playwright  # noqa: F401
        from playwright.sync_api import sync_playwright
    except ImportError as e:
        raise LoginSetupError(MISSING_PLAYWRIGHT) from e
    return sync_playwright


def _post(url: str, payload: dict) -> dict:
    request = urllib.request.Request(
        url, data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(request, timeout=30) as resp:
        return json.loads(resp.read())


def _check(data: dict, what: str) -> None:
    if data.get("errorId") != 0:
        detail = data.get("errorDescription") or data.get("errorCode") or data
        raise LoginSetupError(f"2captcha {what} failed: {detail}")


def _solve_captcha(
    site_key: str,
    api_key: str,
    base: str = HCAPTCHA_URL,
    timeout: float = SOLVE_TIMEOUT_S,
    interval: float = 5.0,
) -> str:
    """Create an hCaptchaTaskProxyless task and poll it until solved (API v2)."""
    data = _post(
        f"{base}/createTask",
        {
            "clientKey": api_key,
            "task": {
                "type": "HCaptchaTaskProxyless",
                "websiteURL": LOGIN_URL,
                "websiteKey": site_key,
            },
        },
    )
    _check(data, "createTask")
    task_id = data["taskId"]
    deadline = time.monotonic() + timeout
    while True:
        data = _post(f"{base}/getTaskResult", {"clientKey": api_key, "taskId": task_id})
        _check(data, "getTaskResult")
        if data.get("status") == "ready":
            return data["solution"]["token"]
        if time.monotonic() >= deadline:
            raise CaptchaTimeout(f"2captcha did not solve the task within {timeout:g} s")
        time.sleep(interval)


def _api_key() -> str:
    api_key = os.environ.get(API_KEY_ENV)
    if not api_key:
        raise LoginSetupError(MISSING_API_KEY)
    return api_key


def _open_page(url: str, headless: bool):
    """Open the login page in the shared profile; returns (page, context, pw).

    sync_playwright() is a context manager: only its __enter__ exposes .chromium.
    """
    sync_playwright = _load_playwright()
    pw = sync_playwright()
    browser = pw.__enter__()
    context = browser.chromium.launch_persistent_context(str(PROFILE_DIR), headless=headless)
    page = context.new_page()
    page.goto(url, timeout=60000)
    return page, context, pw


def _hand_token_to_page(page, token: str) -> None:
    """Give the page the token the way its own widget does, so ArvanCloud sets AR_Key.

    The page's arcaptcha callback encodes the token and writes window.AR_Key (arcaptchac on
    the live page), then reloads.
    """
    page.evaluate(
        """(token) => {
             const target = document.getElementsByClassName("redirect__captcha")[0];
             const encoded = encodeURIComponent(token);
             if (encoded.length >= 4096) {
               const params = new URLSearchParams(window.location.search);
               params.set(encodeURIComponent(window.AR_Key), encoded);
               document.cookie = `${window.AR_Key}=fromSearch; Max-Age=${window.AR_Age};` +
                 ` path=/; Domain=${window.AR_Domain}${window.AR_SameSite}`;
               window.location.search = params;
             } else {
               document.cookie = `${window.AR_Key}=${encoded}; Max-Age=${window.AR_Age};` +
                 ` path=/; Domain=${window.AR_Domain}${window.AR_SameSite}`;
               window.location.reload();
             }
           }""",
        token,
    )


def open_and_collect(url: str = LOGIN_URL, api_key: str | None = None) -> list[dict]:
    """Open a headless browser, solve the captcha via 2captcha, return all cookies."""
    api_key = api_key if api_key is not None else _api_key()
    page, context, pw = _open_page(url, headless=True)
    try:
        site_key = page.evaluate("window.AR_SiteKey")
        page.wait_for_selector("#arc-checkbox", timeout=HCAPTCHA_WAIT_MS)
        token = _solve_captcha(site_key, api_key)
        _hand_token_to_page(page, token)
        cookies = wait_for_cookie(lambda: context.cookies())
    finally:
        context.close()
        pw.__exit__(None, None, None)
    return cookies


def open_and_collect_manual(url: str = LOGIN_URL) -> list[dict]:
    """Open a headed browser and wait for a person to solve the captcha."""
    page, context, pw = _open_page(url, headless=False)
    try:
        # the widget's cookie name is dynamic (window.AR_Key); when the page reports one,
        # watch it too, but keep the known names so either cookie still ends the wait
        names = WATCH_COOKIE_NAMES
        try:
            ar_key = page.evaluate("window.AR_Key")
        except Exception:
            ar_key = None
        if isinstance(ar_key, str) and ar_key and ar_key not in names:
            names = (ar_key,) + names
        page.wait_for_selector("#arc-checkbox", timeout=HCAPTCHA_WAIT_MS)
        # stdout is block-buffered when piped, so flush or the hint arrives after the timeout
        print(MANUAL_HINT, flush=True)
        cookies = wait_for_cookie(lambda: context.cookies(), timeout=MANUAL_TIMEOUT_S, names=names)
    finally:
        context.close()
        pw.__exit__(None, None, None)
    return cookies


def _cookie_expiry(cookies: list[dict]) -> int:
    """Newest expiry among the captcha cookies; -1 means a session cookie (no expiry)."""
    expiries = [c.get("expires", -1) for c in cookies if c["name"] in split_cookies(cookies)]
    return max(expiries, default=-1)


def cookies_still_fresh() -> bool:
    """True when a saved captcha cookie has not expired, so no browser is needed."""
    expiry = read_saved_expiry(COOKIE_FILE)
    if expiry is None or expiry <= time.time():
        return False
    return any(name in saved_names(COOKIE_FILE) for name in WATCH_COOKIE_NAMES)


def run(open_browser: Callable[[str], list[dict]]) -> int:
    """One browser run: wait for the captcha, save the captcha cookies, print their names."""
    try:
        cookies = open_browser(LOGIN_URL)
    except LoginSetupError as e:
        print(str(e), file=sys.stderr)
        return 2
    except CaptchaTimeout as e:
        print(str(e), file=sys.stderr)
        return 1
    kept = split_cookies(cookies)
    if not any(name in kept for name in WATCH_COOKIE_NAMES):
        print(f"no {WATCH_COOKIE_NAMES[0]} cookie after the browser run", file=sys.stderr)
        return 1
    write_cookie_file(kept, _cookie_expiry(cookies))
    by_name = {c["name"]: c for c in cookies}
    for name in sorted(kept):
        print(f"{name} expires={by_name[name].get('expires', -1):g}")
    print(f"wrote {len(kept)} cookies to {COOKIE_FILE}")
    return 0


def main(
    open_browser: Callable[[str], list[dict]] | None = None,
    argv: list[str] | None = None,
) -> int:
    """Script entry: reuse fresh cookies, otherwise open the browser once."""
    parser = argparse.ArgumentParser(
        prog="elearn-arvan-login",
        description="Refresh the ArvanCloud __arcs* cookies by passing its captcha.",
    )
    parser.add_argument(
        "--manual",
        action="store_true",
        help="open a browser window and let a person solve the captcha (no API key needed)",
    )
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)
    if cookies_still_fresh():
        print(f"saved cookies are fresh; names: {', '.join(sorted(saved_names(COOKIE_FILE)))}")
        return 0
    if open_browser is not None:
        return run(open_browser)
    open_browser = open_and_collect_manual if args.manual else open_and_collect
    if not args.manual and not os.environ.get(API_KEY_ENV):
        print(MISSING_API_KEY, file=sys.stderr)
        return 2
    return run(open_browser)


if __name__ == "__main__":
    raise SystemExit(main())
