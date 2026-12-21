"""Solve the ArvanCloud __arcsjs challenge page with a node subprocess."""

import hashlib
import importlib.resources
import json
import os
import subprocess
import time
from pathlib import Path

COOKIE_FILE = Path("~/.config/elearn-mcp/arvan_cookies").expanduser()

# cookie names the captcha page's widget may write (window.AR_Key on the page)
WATCH_COOKIE_NAMES = ("arcaptchac", "__arcsrcc")

# one hint, used by every caller that can hit the captcha page
CAPTCHA_HINT = (
    f"ArvanCloud captcha: run `elearn-arvan-login --manual` (or with ELEARN_2CAPTCHA_KEY) "
    f"to refresh the __arcs* cookies in {COOKIE_FILE}"
)


class ChallengeError(Exception):
    pass


class CaptchaError(Exception):
    """Base of the errors a client raises when Arvan serves the captcha page.

    sso.LoginError and moodle.MoodleError both inherit it, so a caller can catch one
    type without importing both modules.
    """


class CaptchaNeeded(CaptchaError):
    """Arvan served the captcha page: only a person can pass it."""


def is_challenge(html: str) -> bool:
    return "__arcsjs" in html and "hash_v1" in html


def is_captcha(html: str) -> bool:
    """The newer ArvanCloud challenge: a captcha a person must pass in a browser."""
    lowered = html.lower()
    return "AR_SiteKey" in html and ("hcaptcha" in lowered or "arcaptcha" in lowered)


def cookie_lines(raw: str) -> dict[str, str]:
    """Parse `name=value; name2=value2` or one pair per line; comment lines ignored."""
    cookies: dict[str, str] = {}
    for line in (raw or "").splitlines():
        line = line.lstrip("#").strip()
        if not line:
            continue
        for part in line.split(";"):
            name, sep, value = part.strip().partition("=")
            # keep the challenge cookies and the captcha token the page's widget writes
            if sep and value and (name.startswith("__arcs") or name in WATCH_COOKIE_NAMES):
                cookies[name] = value
    return cookies


def expiry_from_file(path: Path) -> int | None:
    """The newest `# expires=<unix>` value in a cookie file, or None."""
    if not path.is_file():
        return None
    newest: int | None = None
    for line in path.read_text().splitlines():
        line = line.lstrip("#").strip()
        if line.startswith("expires="):
            try:
                value = int(line.partition("=")[2])
            except ValueError:
                continue
            if newest is None or value > newest:
                newest = value
    return newest


def cookie_names(path: Path) -> list[str]:
    """Cookie names stored in a cookie file (comment lines ignored)."""
    if not path.is_file():
        return []
    names = []
    for line in path.read_text().splitlines():
        line = line.lstrip("#").strip()
        if line and "=" in line and not line.startswith("expires="):
            names.append(line.split("=", 1)[0].strip())
    return names


def cookies_still_fresh() -> bool:
    """True when a saved captcha cookie has not expired, so no browser is needed."""
    expiry = expiry_from_file(COOKIE_FILE)
    if expiry is None or expiry <= time.time():
        return False
    return any(name in cookie_names(COOKIE_FILE) for name in WATCH_COOKIE_NAMES)


def browser_cookies() -> dict[str, str]:
    """__arcs* cookies the user copied from a browser that already passed the captcha.

    Read from $ELEARN_ARVAN_COOKIES or ~/.config/elearn-mcp/arvan_cookies, as a
    `name=value; name2=value2` cookie header (or one pair per line).
    """
    raw = os.environ.get("ELEARN_ARVAN_COOKIES")
    if raw is None and COOKIE_FILE.is_file():
        raw = COOKIE_FILE.read_text()
    return cookie_lines(raw)


def token_generation() -> str:
    """Identity of the stored captcha cookies: a hash, so the token stays out of logs.

    Two solves give two different values, so this changes exactly when a person solves
    the captcha again. Empty when no cookie is stored.
    """
    pairs = "; ".join(f"{name}={value}" for name, value in sorted(browser_cookies().items()))
    return hashlib.sha256(pairs.encode()).hexdigest()[:16]


def solve(html: str, node: str = "node", timeout: float = 10.0) -> dict[str, str]:
    script = importlib.resources.files("elearn_mcp") / "arvan.js"
    # node's vm is not a security boundary; the permission model blocks fs/process access
    try:
        proc = subprocess.run(
            [node, "--permission", f"--allow-fs-read={script}", str(script)],
            input=html,
            text=True,
            capture_output=True,
            timeout=timeout,
        )
    except FileNotFoundError as e:
        raise ChallengeError(f"node not found: {node}") from e
    except subprocess.TimeoutExpired as e:
        raise ChallengeError(f"node timed out after {timeout}s") from e
    if proc.returncode != 0:
        raise ChallengeError(f"arvan.js failed: {proc.stderr.strip()}")
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError as e:
        raise ChallengeError(f"arvan.js output is not valid JSON: {proc.stdout!r}") from e
    if not isinstance(data, dict) or any(
        not isinstance(data.get(key), str) or not data[key] for key in ("arcsjs", "arcsjsc")
    ):
        raise ChallengeError(f"arvan.js output is missing arcsjs/arcsjsc: {proc.stdout!r}")
    return {"__arcsjs": data["arcsjs"], "__arcsjsc": data["arcsjsc"]}
