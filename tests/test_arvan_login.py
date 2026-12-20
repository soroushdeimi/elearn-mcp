"""Tests for the arvan_login cookie refresh (pure logic; the browser is not launched)."""

import builtins
import http.server
import json
import os
import sys
import threading
import types

import httpx
import pytest

import elearn_mcp.arvan_login as login
from elearn_mcp import arvan, moodle, sso
from elearn_mcp.arvan_login import (
    COOKIE_TIMEOUT_S,
    LOGIN_URL,
    PROFILE_DIR,
    parse_expiry,
    read_saved_expiry,
    serialise,
    split_cookies,
    wait_for_cookie,
)


def fresh_cookie_file(tmp_path, monkeypatch):
    f = tmp_path / "arvan_cookies"
    f.write_text("# expires=9999999999\n__arcsrcc=b2; __arcsrc=a1\n")
    monkeypatch.setattr(login, "COOKIE_FILE", f)
    monkeypatch.delenv("ELEARN_ARVAN_COOKIES", raising=False)
    return f


def test_split_cookies_keeps_only_arcs():
    cookies = [{"name": "__arcsrcc", "value": "b2"}, {"name": "MoodleSession", "value": "s"}]
    assert split_cookies(cookies) == {"__arcsrcc": "b2"}


def test_split_cookies_keeps_all_arcs_variants_and_skips_empty_values():
    cookies = [
        {"name": "__arcsrc", "value": "a1"},
        {"name": "__arcsjs", "value": "a2"},
        {"name": "__arcs", "value": "a3"},
        {"name": "__arcsx", "value": ""},
        {"name": "arcsrcc", "value": "b4"},
    ]
    assert split_cookies(cookies) == {"__arcsrc": "a1", "__arcsjs": "a2", "__arcs": "a3"}


def test_serialise_single_line_with_expiry_comment():
    assert serialise({"__arcsrcc": "b2"}, 123) == "# expires=123\n__arcsrcc=b2\n"


def test_serialise_keeps_empty_and_punctuation_values():
    text = serialise({"__arcsrcc": "a=b;c.d", "__arcsrc": ""}, 5)
    assert "__arcsrcc=a=b;c.d" in text
    assert "__arcsrc=" in text


def test_parse_expiry_reads_unix_int_and_ignores_junk():
    assert parse_expiry("# expires=1795469160\n__arcsrcc=b2\n") == 1795469160
    assert parse_expiry("expires=12345\n__arcsrcc=b2\n") == 12345
    assert parse_expiry("# expires=abc\n__arcsrcc=b2\n") is None
    assert parse_expiry("__arcsrcc=b2\n") is None
    assert parse_expiry("") is None


def test_parse_expiry_prefers_the_newest_of_several_lines():
    text = "# expires=100\n__arcsrcc=b2\n# expires=200\n__arcsrcc=b3\n"
    assert parse_expiry(text) == 200


def test_saved_expiry_fresh_does_not_trigger_login(tmp_path, monkeypatch, capsys):
    fresh_cookie_file(tmp_path, monkeypatch)
    opened = []

    def fake_open(_url, **_kw):
        opened.append(1)

    code = login.main(open_browser=fake_open)
    assert code == 0
    assert opened == []
    out = capsys.readouterr().out
    assert "__arcsrcc" in out
    assert "b2" not in out  # values are never printed


def test_saved_expiry_expired_triggers_login(tmp_path, monkeypatch):
    f = tmp_path / "arvan_cookies"
    f.write_text("# expires=1\n__arcsrcc=b2\n")
    monkeypatch.setattr(login, "COOKIE_FILE", f)
    monkeypatch.delenv("ELEARN_ARVAN_COOKIES", raising=False)
    opened = []

    def fake_open(_url, **_kw):
        opened.append(1)
        return [{"name": "__arcsrcc", "value": "new"}]

    code = login.main(open_browser=fake_open)
    assert code == 0
    assert opened == [1]
    assert f.read_text().endswith("__arcsrcc=new\n")
    assert "expires" in f.read_text().splitlines()[0]


def test_saved_expiry_missing_rcc_triggers_login(tmp_path, monkeypatch):
    f = tmp_path / "arvan_cookies"
    f.write_text("# expires=9999999999\n__arcsrc=a1\n")
    monkeypatch.setattr(login, "COOKIE_FILE", f)
    monkeypatch.delenv("ELEARN_ARVAN_COOKIES", raising=False)
    code = login.main(open_browser=lambda _url, **_kw: [{"name": "__arcsrcc", "value": "b2"}])
    assert code == 0
    assert "__arcsrcc=b2" in f.read_text()


def test_cookie_file_mode_600_and_dir_mode_700(tmp_path, monkeypatch):
    f = fresh_cookie_file(tmp_path, monkeypatch)
    monkeypatch.setattr(login, "COOKIE_DIR", tmp_path)
    os.chmod(tmp_path, 0o755)
    login.write_cookie_file({"__arcsrcc": "b2"}, 999)
    assert f.stat().st_mode & 0o777 == 0o600
    assert tmp_path.stat().st_mode & 0o777 == 0o700
    assert f.read_text() == "# expires=999\n__arcsrcc=b2\n"


def test_write_creates_missing_dir(tmp_path, monkeypatch):
    d = tmp_path / "sub" / "dir"
    f = d / "arvan_cookies"
    monkeypatch.setattr(login, "COOKIE_DIR", d)
    monkeypatch.setattr(login, "COOKIE_FILE", f)
    login.write_cookie_file({"__arcsrcc": "b2"}, 7)
    assert f.is_file() and f.stat().st_mode & 0o777 == 0o600
    assert d.stat().st_mode & 0o777 == 0o700


def test_read_saved_expiry(tmp_path):
    f = tmp_path / "c"
    f.write_text("# expires=42\n__arcsrcc=b2\n")
    assert read_saved_expiry(f) == 42


def test_read_saved_expiry_missing_file_or_no_comment(tmp_path):
    assert read_saved_expiry(tmp_path / "missing") is None
    f = tmp_path / "c"
    f.write_text("__arcsrcc=b2\n")
    assert read_saved_expiry(f) is None


def test_wait_for_cookie_returns_as_soon_as_present():
    state = {"n": 0}

    def provider():
        state["n"] += 1
        return [{"name": "__arcsrcc", "value": "b2"}] if state["n"] >= 2 else []

    expected = [{"name": "__arcsrcc", "value": "b2"}]
    assert wait_for_cookie(provider, timeout=10, interval=0) == expected


def test_wait_for_cookie_times_out_with_message(monkeypatch):
    now = [0.0]
    slept = []

    def fake_sleep(seconds):
        slept.append(seconds)
        now[0] += seconds

    monkeypatch.setattr(login.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(login.time, "sleep", fake_sleep)
    with pytest.raises(login.TimeoutError, match="180"):
        wait_for_cookie(lambda: [], timeout=COOKIE_TIMEOUT_S, interval=0.5)
    assert len(slept) == 360
    assert now[0] >= COOKIE_TIMEOUT_S


def test_wait_for_cookie_needs_arcsrcc_exactly():
    ticks = iter(
        [
            [{"name": "__arcsrc", "value": "a"}],
            [{"name": "__arcsrcc", "value": "b"}],
        ]
    )
    seen = []

    def provider():
        cookies = next(ticks)
        seen.append([c["name"] for c in cookies])
        return cookies

    expected = [{"name": "__arcsrcc", "value": "b"}]
    assert wait_for_cookie(provider, timeout=10, interval=0) == expected
    assert seen == [["__arcsrc"], ["__arcsrcc"]]


def test_wait_for_cookie_can_wait_for_solver(monkeypatch):
    state = {"done": False}
    slept = []
    monkeypatch.setattr(login.time, "sleep", lambda s: slept.append(s))

    def provider():
        if state["done"]:
            return [{"name": "__arcsrcc", "value": "b"}]
        state["done"] = True
        return []

    expected = [{"name": "__arcsrcc", "value": "b"}]
    assert wait_for_cookie(provider, timeout=5, interval=0.5) == expected
    assert slept == [0.5]


class _TwoCaptchaHandler(http.server.BaseHTTPRequestHandler):
    """First POST creates the task; every later POST returns a finished result."""

    responses = {
        "create": {"status": 1, "request": {"id": "r1"}},
        "result": {"status": 1, "solution": {"gRecaptchaResponse": "TOK"}},
    }

    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.requests.append(body)
        kind = "result" if body.get("action") == "getTaskResult" else "create"
        payload = json.dumps(self.server.responses[kind]).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(payload)


class _TwoCaptchaServer(http.server.ThreadingHTTPServer):
    def __init__(self):
        super().__init__(("127.0.0.1", 0), _TwoCaptchaHandler)
        self.requests = []
        self.responses = _TwoCaptchaHandler.responses
        self.thread = threading.Thread(target=self.serve_forever, daemon=True)
        self.thread.start()

    @property
    def url(self) -> str:
        host, port = self.server_address
        return f"http://{host}:{port}"


@pytest.fixture
def server():
    s = _TwoCaptchaServer()
    yield s
    s.shutdown()


def test_solve_captcha_posts_and_polls_two_captcha(server, monkeypatch):
    monkeypatch.setattr(login.time, "sleep", lambda s: None)
    token = login._solve_captcha("SITEKEY", "KEY", base=server.url)
    assert token == "TOK"
    assert server.requests[0]["clientKey"] == "KEY"
    assert server.requests[0]["task"]["type"] == "HCaptchaTaskProxyless"
    assert server.requests[0]["task"]["websiteURL"] == LOGIN_URL
    assert server.requests[0]["task"]["websiteKey"] == "SITEKEY"
    assert server.requests[1]["action"] == "getTaskResult"
    assert server.requests[1]["taskId"] == "r1"


def test_solve_captcha_times_out_with_message(server, monkeypatch):
    server.responses["result"] = {"status": 0}
    now = [0.0]
    slept = []

    def fake_sleep(seconds):
        slept.append(seconds)
        now[0] += seconds

    monkeypatch.setattr(login.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(login.time, "sleep", fake_sleep)
    with pytest.raises(login.TimeoutError, match="2captcha"):
        login._solve_captcha("SITEKEY", "KEY", base=server.url, timeout=2, interval=0.5)
    assert len(slept) == 4


def test_solve_captcha_raises_on_error_status(server, monkeypatch):
    server.responses["create"] = {"status": 0, "request": {"id": "r1", "errorName": "ERROR_KEY"}}
    monkeypatch.setattr(login.time, "sleep", lambda s: None)
    with pytest.raises(login.LoginSetupError, match="ERROR_KEY"):
        login._solve_captcha("SITEKEY", "KEY", base=server.url)


CAPTCHA_HTML = (
    "<script>window.AR_SiteKey = 'k';</script>"
    "<script src='/cdn-cgi/assets/js/hcaptcha.js'></script>"
)


def test_moodle_captcha_message_names_the_login_script():
    transport = httpx.MockTransport(lambda r: httpx.Response(200, text=CAPTCHA_HTML))
    client = httpx.Client(transport=transport)
    session = types.SimpleNamespace(client=client, sesskey="S")
    with pytest.raises(moodle.MoodleError, match="elearn-arvan-login"):
        moodle._request(session, "POST", "https://elearn.ut.ac.ir/x")


def test_sso_captcha_message_names_the_login_script():
    transport = httpx.MockTransport(lambda r: httpx.Response(200, text=CAPTCHA_HTML))
    client = httpx.Client(transport=transport)
    with pytest.raises(sso.LoginError, match="elearn-arvan-login"):
        sso.fetch(client, "GET", "https://elearn.ut.ac.ir/login/index.php")


def test_arvan_comment_lines_ignored_by_browser_cookies(monkeypatch, tmp_path):
    f = tmp_path / "c"
    f.write_text("# expires=9999999999\n__arcsrcc=b2\n# junk\n")
    monkeypatch.delenv("ELEARN_ARVAN_COOKIES", raising=False)
    monkeypatch.setattr(arvan, "COOKIE_FILE", f)
    assert arvan.browser_cookies() == {"__arcsrcc": "b2"}


def test_main_reports_fresh_expiry(tmp_path, monkeypatch, capsys):
    fresh_cookie_file(tmp_path, monkeypatch)
    code = login.main(open_browser=lambda _url, **_kw: pytest.fail("browser opened"))
    assert code == 0
    out = capsys.readouterr().out
    assert "fresh" in out
    assert "__arcsrcc" in out
    assert "9999999999" not in out  # values and raw expiry are not printed
    assert "b2" not in out and "a1" not in out


def test_missing_playwright_raises_clear_message(monkeypatch):
    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "playwright":
            raise ImportError("no module named 'playwright'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    with pytest.raises(login.LoginSetupError, match="elearn-mcp\\[browser\\]"):
        login.open_and_collect(LOGIN_URL, api_key="k")


def test_missing_playwright_message_when_script_runs(monkeypatch):
    monkeypatch.setitem(sys.modules, "playwright", object())
    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "playwright.sync_api":
            raise ImportError("no module named 'playwright.sync_api'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    with pytest.raises(login.LoginSetupError, match="uv sync --extra browser"):
        login.open_and_collect(LOGIN_URL, api_key="k")


def test_missing_api_key_raises_clear_message(monkeypatch):
    monkeypatch.delenv("ELEARN_2CAPTCHA_KEY", raising=False)
    with pytest.raises(login.LoginSetupError, match="ELEARN_2CAPTCHA_KEY"):
        login.open_and_collect(LOGIN_URL)


def test_open_and_collect_solves_captcha_and_collects_arcs_only(monkeypatch):
    calls = {}
    site_key = None
    solved = []

    class FakePage:
        def goto(self, url, **kw):
            calls["url"] = url
            calls["timeout"] = kw.get("timeout")

        def evaluate(self, expr):
            nonlocal site_key
            if expr == "window.AR_SiteKey":
                site_key = "SITEKEY"
                return "SITEKEY"
            calls["page_evaluate"] = expr
            return None

        def wait_for_selector(self, sel, **kw):
            calls["selector"] = (sel, kw)
            return self

    class FakeContext:
        def new_page(self):
            return FakePage()

        def close(self):
            calls["context_closed"] = True

        def cookies(self):
            return [
                {"name": "__arcsrcc", "value": "b2", "expires": 99},
                {"name": "MoodleSession", "value": "s"},
            ]

    class FakePlaywright:
        def __call__(self):
            return self

        def __enter__(self):
            return types.SimpleNamespace(
                chromium=types.SimpleNamespace(
                    launch_persistent_context=lambda user_data_dir, **kw: (
                        calls.update(user_data_dir=user_data_dir, headless=kw.get("headless")),
                        FakeContext(),
                    )[1]
                )
            )

        def __exit__(self, *args):
            calls["stopped"] = True

    monkeypatch.setattr(login, "_load_playwright", lambda: FakePlaywright())
    monkeypatch.setattr(login.time, "sleep", lambda s: None)
    monkeypatch.setattr(login, "_solve_captcha", lambda *a, **k: solved.append((a, k)) or "TOKEN")

    cookies = login.open_and_collect(LOGIN_URL, api_key="KEY")
    assert cookies == [
        {"name": "__arcsrcc", "value": "b2", "expires": 99},
        {"name": "MoodleSession", "value": "s"},
    ]
    assert calls["user_data_dir"] == str(PROFILE_DIR)
    assert calls["headless"] is True
    assert calls["url"].endswith("/login/index.php")
    assert site_key == "SITEKEY"
    assert solved and solved[0][0] == ("SITEKEY", "KEY")
    assert calls["selector"] == ("iframe[src*='hcaptcha']", {"timeout": login.HCAPTCHA_WAIT_MS})
    assert "hcaptcha.execute" in calls["page_evaluate"]
    assert calls["stopped"] is True
    assert calls["context_closed"] is True


def test_main_reports_timeout_error(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(login, "COOKIE_FILE", tmp_path / "arvan_cookies")
    monkeypatch.delenv("ELEARN_ARVAN_COOKIES", raising=False)
    monkeypatch.setenv("ELEARN_2CAPTCHA_KEY", "KEY")

    def boom(_url, **_kw):
        raise login.TimeoutError("captcha did not finish in time")

    code = login.main(open_browser=boom)
    assert code == 1
    assert "captcha did not finish" in capsys.readouterr().err


def test_main_without_playwright_exits_with_setup_error(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(login, "COOKIE_FILE", tmp_path / "arvan_cookies")
    monkeypatch.delenv("ELEARN_ARVAN_COOKIES", raising=False)
    monkeypatch.setenv("ELEARN_2CAPTCHA_KEY", "KEY")
    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "playwright":
            raise ImportError("no module named 'playwright'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    code = login.main()
    assert code == 2
    assert "elearn-mcp[browser]" in capsys.readouterr().err


def test_main_writes_file_and_prints_names_and_expiry(tmp_path, monkeypatch, capsys):
    f = tmp_path / "arvan_cookies"
    monkeypatch.setattr(login, "COOKIE_FILE", f)
    monkeypatch.setattr(login, "COOKIE_DIR", tmp_path)
    monkeypatch.delenv("ELEARN_ARVAN_COOKIES", raising=False)
    monkeypatch.setenv("ELEARN_2CAPTCHA_KEY", "KEY")
    code = login.main(
        open_browser=lambda _url, **_kw: [
            {"name": "__arcsrcc", "value": "b2", "expires": 4321},
            {"name": "__arcsrc", "value": "a1", "expires": 4321},
            {"name": "MoodleSession", "value": "s"},
        ]
    )
    assert code == 0
    assert f.read_text() == "# expires=4321\n__arcsrc=a1; __arcsrcc=b2\n"
    out = capsys.readouterr().out
    assert "__arcsrcc expires=4321" in out
    assert "b2" not in out and "a1" not in out
