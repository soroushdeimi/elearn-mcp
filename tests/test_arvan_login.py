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
from elearn_mcp.arvan import expiry_from_file
from elearn_mcp.arvan_login import (
    COOKIE_TIMEOUT_S,
    LOGIN_URL,
    PROFILE_DIR,
    read_saved_expiry,
    serialise,
    split_cookies,
    wait_for_cookie,
)


def fresh_cookie_file(tmp_path, monkeypatch):
    f = tmp_path / "arvan_cookies"
    f.write_text("# expires=9999999999\n__arcsrcc=b2; __arcsrc=a1\n")
    monkeypatch.setattr(login, "COOKIE_FILE", f)
    monkeypatch.setattr(arvan, "COOKIE_FILE", f)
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


def test_expiry_from_file_reads_unix_int_and_ignores_junk(tmp_path):
    def write(text):
        f = tmp_path / "c"
        f.write_text(text)
        return f

    assert expiry_from_file(write("# expires=1795469160\n__arcsrcc=b2\n")) == 1795469160
    assert expiry_from_file(write("expires=12345\n__arcsrcc=b2\n")) == 12345
    assert expiry_from_file(write("# expires=abc\n__arcsrcc=b2\n")) is None
    assert expiry_from_file(write("__arcsrcc=b2\n")) is None
    assert expiry_from_file(write("")) is None
    assert expiry_from_file(tmp_path / "missing") is None


def test_expiry_from_file_prefers_the_newest_of_several_lines(tmp_path):
    f = tmp_path / "c"
    f.write_text("# expires=100\n__arcsrcc=b2\n# expires=200\n__arcsrcc=b3\n")
    assert expiry_from_file(f) == 200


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
    with pytest.raises(login.CaptchaTimeout, match="180"):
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
    """Speaks the real 2captcha v2 JSON: createTask, then getTaskResult.

    `responses["result"]` is a list, so a test can serve "processing" first and
    "ready" next; every later result answer repeats the last one.
    """

    responses = {
        "create": {"errorId": 0, "taskId": "r1"},
        "result": [{"errorId": 0, "status": "ready", "solution": {"token": "TOK"}}],
    }

    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.requests.append((self.path, body))
        if self.path.endswith("createTask"):
            payload = json.dumps(self.server.responses["create"]).encode()
        else:
            answers = self.server.responses["result"]
            index = min(self.server.result_calls, len(answers) - 1)
            self.server.result_calls += 1
            payload = json.dumps(answers[index]).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(payload)


class _TwoCaptchaServer(http.server.ThreadingHTTPServer):
    def __init__(self):
        super().__init__(("127.0.0.1", 0), _TwoCaptchaHandler)
        self.requests = []
        self.responses = {
            k: list(v) if isinstance(v, list) else v
            for k, v in _TwoCaptchaHandler.responses.items()
        }
        self.result_calls = 0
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


@pytest.fixture(autouse=True)
def no_cli_args(monkeypatch):
    """main() reads sys.argv unless a test passes argv, so the runner's flags stay out."""
    monkeypatch.setattr(sys, "argv", ["elearn-arvan-login"])


def test_solve_captcha_posts_and_polls_two_captcha(server, monkeypatch):
    monkeypatch.setattr(login.time, "sleep", lambda s: None)
    token = login._solve_captcha("SITEKEY", "KEY", base=server.url)
    assert token == "TOK"
    assert server.requests[0] == (
        "/createTask",
        {
            "clientKey": "KEY",
            "task": {
                "type": "HCaptchaTaskProxyless",
                "websiteURL": LOGIN_URL,
                "websiteKey": "SITEKEY",
            },
        },
    )
    assert server.requests[1] == ("/getTaskResult", {"clientKey": "KEY", "taskId": "r1"})


def test_solve_captcha_waits_while_processing(server, monkeypatch):
    server.responses["result"] = [
        {"errorId": 0, "status": "processing"},
        {"errorId": 0, "status": "ready", "solution": {"token": "TOK"}},
    ]
    monkeypatch.setattr(login.time, "sleep", lambda s: None)
    assert login._solve_captcha("SITEKEY", "KEY", base=server.url) == "TOK"
    assert len(server.requests) == 3
    assert [path for path, _ in server.requests] == [
        "/createTask",
        "/getTaskResult",
        "/getTaskResult",
    ]


def test_solve_captcha_times_out_with_message(server, monkeypatch):
    server.responses["result"] = [{"errorId": 0, "status": "processing"}]
    now = [0.0]
    slept = []

    def fake_sleep(seconds):
        slept.append(seconds)
        now[0] += seconds

    monkeypatch.setattr(login.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(login.time, "sleep", fake_sleep)
    with pytest.raises(login.CaptchaTimeout, match="2captcha"):
        login._solve_captcha("SITEKEY", "KEY", base=server.url, timeout=2, interval=0.5)
    assert len(slept) == 4


def test_solve_captcha_raises_on_create_error(server, monkeypatch):
    server.responses["create"] = {"errorId": 1, "errorCode": 112, "errorDescription": "ERROR_KEY"}
    monkeypatch.setattr(login.time, "sleep", lambda s: None)
    with pytest.raises(login.LoginSetupError, match="ERROR_KEY"):
        login._solve_captcha("SITEKEY", "KEY", base=server.url)


def test_solve_captcha_raises_on_result_error(server, monkeypatch):
    server.responses["result"] = [
        {"errorId": 0, "status": "processing"},
        {"errorId": 1, "errorCode": 8, "errorDescription": "ERROR_CAPTCHA_UNSOLVABLE"},
    ]
    monkeypatch.setattr(login.time, "sleep", lambda s: None)
    with pytest.raises(login.LoginSetupError, match="ERROR_CAPTCHA_UNSOLVABLE"):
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


"""Fake Playwright: records the launches, the page calls and the handed-in token."""


class FakePage:
    def __init__(self, calls):
        self._calls = calls

    def goto(self, url, **kw):
        self._calls["url"] = url
        self._calls["timeout"] = kw.get("timeout")

    def evaluate(self, expr, arg=None):
        if expr == "window.AR_SiteKey":
            return "SITEKEY"
        if expr == "window.AR_Key":
            return self._calls.get("ar_key", "arcaptchac")
        self._calls["page_evaluate"].append((expr, arg))
        return None

    def wait_for_selector(self, sel, **kw):
        self._calls["selector"] = (sel, kw)
        return self


class FakeContext:
    def __init__(self, calls):
        self._calls = calls

    def new_page(self):
        return FakePage(self._calls)

    def close(self):
        self._calls["context_closed"] = True

    def cookies(self):
        return self._calls["cookies"]


def fake_playwright(**launch):
    """A sync_playwright stand-in that records launch kwargs and context cookies."""
    calls = {"launches": [], "cookies": [], "page_evaluate": [], "solve": []}
    calls.update(launch)

    class FakePlaywright:
        def __call__(self):
            return self

        def __enter__(self):
            def launch_persistent_context(user_data_dir, **kw):
                calls["launches"].append((user_data_dir, kw))
                return FakeContext(calls)

            # sync_playwright().__enter__() is what exposes .chromium
            self.chromium = types.SimpleNamespace(
                launch_persistent_context=launch_persistent_context
            )
            return self

        def __exit__(self, *args):
            calls["stopped"] = True

    return FakePlaywright(), calls


def test_open_and_collect_solves_captcha_and_collects_arcs_only(monkeypatch):
    pw, calls = fake_playwright(
        cookies=[
            {"name": "__arcsrcc", "value": "b2", "expires": 99},
            {"name": "MoodleSession", "value": "s"},
        ]
    )
    monkeypatch.setattr(login, "_load_playwright", lambda: pw)
    monkeypatch.setattr(login.time, "sleep", lambda s: None)
    monkeypatch.setattr(
        login, "_solve_captcha", lambda *a, **k: calls["solve"].append((a, k)) or "TOKEN"
    )

    cookies = login.open_and_collect(LOGIN_URL, api_key="KEY")
    assert cookies == calls["cookies"]
    assert calls["launches"] == [(str(PROFILE_DIR), {"headless": True})]
    assert calls["url"].endswith("/login/index.php")
    assert calls["solve"] == [(("SITEKEY", "KEY"), {})]
    assert calls["selector"] == ("#arc-checkbox", {"timeout": login.HCAPTCHA_WAIT_MS})
    assert len(calls["page_evaluate"]) == 1
    expr, token = calls["page_evaluate"][0]
    # the page's own cookie write produces __arcsrcc, and the token arrives as an argument
    assert "AR_Key" in expr and "document.cookie" in expr
    assert token == "TOKEN"
    assert calls["stopped"] is True and calls["context_closed"] is True


def test_open_and_collect_passes_the_token_as_an_evaluate_argument(monkeypatch):
    pw, calls = fake_playwright(cookies=[{"name": "__arcsrcc", "value": "b2"}])
    monkeypatch.setattr(login, "_load_playwright", lambda: pw)
    monkeypatch.setattr(login.time, "sleep", lambda s: None)
    tricky = "to\"k'en\\x"
    monkeypatch.setattr(login, "_solve_captcha", lambda *a, **k: tricky)

    login.open_and_collect(LOGIN_URL, api_key="KEY")
    expr, token = calls["page_evaluate"][0]
    assert token == tricky  # the token is an argument, never interpolated into the script
    assert tricky not in expr


def test_manual_mode_is_headed_and_needs_no_api_key(monkeypatch, capsys):
    pw, calls = fake_playwright(cookies=[{"name": "__arcsrcc", "value": "b2"}])
    monkeypatch.setattr(login, "_load_playwright", lambda: pw)
    monkeypatch.setattr(login.time, "sleep", lambda s: None)
    monkeypatch.setattr(login.time, "monotonic", lambda: 0.0)
    monkeypatch.delenv(login.API_KEY_ENV, raising=False)

    def boom(*a, **k):
        raise AssertionError("2captcha must not be called in manual mode")

    monkeypatch.setattr(login, "_solve_captcha", boom)

    cookies = login.open_and_collect_manual(LOGIN_URL)
    assert cookies == calls["cookies"]
    assert calls["launches"] == [(str(PROFILE_DIR), {"headless": False})]
    assert calls["url"].endswith("/login/index.php")
    assert "solve the captcha" in capsys.readouterr().out.lower()
    assert calls["page_evaluate"] == []
    assert calls["solve"] == []


def test_manual_hint_is_printed_before_the_wait_starts(monkeypatch):
    """A person reads the hint while the window is open, not after the timeout."""
    pw, calls = fake_playwright(cookies=[])
    monkeypatch.setattr(login, "_load_playwright", lambda: pw)
    monkeypatch.setattr(login.time, "sleep", lambda s: None)
    # the first wait burns the whole budget, so anything printed after it is late
    clock = [0.0]
    monkeypatch.setattr(login.time, "monotonic", lambda: clock[0])

    def fake_sleep(seconds):
        clock[0] += 1000.0

    monkeypatch.setattr(login.time, "sleep", fake_sleep)
    printed = []
    real_print = print

    def spy(*args, **kw):
        printed.append((str(args[0]) if args else "", clock[0]))
        real_print(*args, **kw)

    monkeypatch.setattr("builtins.print", spy)
    with pytest.raises(login.CaptchaTimeout):
        login.open_and_collect_manual(LOGIN_URL)
    assert printed and "solve the captcha" in printed[0][0].lower()
    assert printed[0][1] == 0.0  # printed before any waiting had started


def test_main_reports_timeout_error(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(login, "COOKIE_FILE", tmp_path / "arvan_cookies")
    monkeypatch.delenv("ELEARN_ARVAN_COOKIES", raising=False)
    monkeypatch.setenv("ELEARN_2CAPTCHA_KEY", "KEY")

    def boom(_url, **_kw):
        raise login.CaptchaTimeout("captcha did not finish in time")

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


def test_float_expiry_is_written_as_an_int(tmp_path, monkeypatch):
    # Playwright reports expires as a float; the file must hold an int so the
    # freshness gate (which parses ints) can read it back.
    f = tmp_path / "arvan_cookies"
    monkeypatch.setattr(login, "COOKIE_FILE", f)
    monkeypatch.setattr(login, "COOKIE_DIR", tmp_path)
    monkeypatch.delenv("ELEARN_ARVAN_COOKIES", raising=False)
    monkeypatch.setenv("ELEARN_2CAPTCHA_KEY", "KEY")
    code = login.main(
        open_browser=lambda _url, **_kw: [
            {"name": "arcaptchac", "value": "tok", "expires": 1797882913.702561},
        ]
    )
    assert code == 0
    assert f.read_text().splitlines()[0] == "# expires=1797882913"
    assert arvan.expiry_from_file(f) == 1797882913


def test_manual_cli_saves_cookies_without_an_api_key(tmp_path, monkeypatch, capsys):
    f = tmp_path / "arvan_cookies"
    monkeypatch.setattr(login, "COOKIE_FILE", f)
    monkeypatch.setattr(login, "COOKIE_DIR", tmp_path)
    monkeypatch.delenv("ELEARN_ARVAN_COOKIES", raising=False)
    monkeypatch.delenv("ELEARN_2CAPTCHA_KEY", raising=False)
    pw, calls = fake_playwright(cookies=[{"name": "__arcsrcc", "value": "b2", "expires": 4321}])
    monkeypatch.setattr(login, "_load_playwright", lambda: pw)
    monkeypatch.setattr(login.time, "sleep", lambda s: None)
    monkeypatch.setattr(login.time, "monotonic", lambda: 0.0)

    code = login.main(argv=["--manual"])
    assert code == 0
    assert calls["launches"] == [(str(PROFILE_DIR), {"headless": False})]
    assert f.read_text() == "# expires=4321\n__arcsrcc=b2\n"
    assert f.stat().st_mode & 0o777 == 0o600
    out = capsys.readouterr().out
    assert "solve the captcha" in out.lower()
    assert "b2" not in out


def test_manual_cli_saves_the_arcaptchac_cookie_the_page_writes(tmp_path, monkeypatch):
    f = tmp_path / "arvan_cookies"
    monkeypatch.setattr(login, "COOKIE_FILE", f)
    monkeypatch.setattr(login, "COOKIE_DIR", tmp_path)
    monkeypatch.delenv("ELEARN_ARVAN_COOKIES", raising=False)
    monkeypatch.delenv("ELEARN_2CAPTCHA_KEY", raising=False)
    pw, calls = fake_playwright(
        ar_key="arcaptchac",
        cookies=[{"name": "arcaptchac", "value": "b2", "expires": 4321}],
    )
    monkeypatch.setattr(login, "_load_playwright", lambda: pw)
    monkeypatch.setattr(login.time, "sleep", lambda s: None)
    monkeypatch.setattr(login.time, "monotonic", lambda: 0.0)

    code = login.main(argv=["--manual"])
    assert code == 0
    assert f.read_text() == "# expires=4321\narcaptchac=b2\n"
    assert f.stat().st_mode & 0o777 == 0o600


def test_manual_wait_accepts_the_pages_own_ar_key_cookie_name(monkeypatch):
    pw, calls = fake_playwright(ar_key="mykey", cookies=[{"name": "mykey", "value": "v"}])
    monkeypatch.setattr(login, "_load_playwright", lambda: pw)
    monkeypatch.setattr(login.time, "sleep", lambda s: None)
    monkeypatch.setattr(login.time, "monotonic", lambda: 0.0)

    cookies = login.open_and_collect_manual(LOGIN_URL)
    assert cookies == calls["cookies"]  # no timeout: the page's AR_Key cookie was accepted


def test_manual_wait_falls_back_to_known_names_without_an_ar_key(monkeypatch):
    pw, calls = fake_playwright(
        ar_key="",  # page not up / variable missing
        cookies=[{"name": "arcaptchac", "value": "v"}],
    )
    monkeypatch.setattr(login, "_load_playwright", lambda: pw)
    monkeypatch.setattr(login.time, "sleep", lambda s: None)
    monkeypatch.setattr(login.time, "monotonic", lambda: 0.0)

    cookies = login.open_and_collect_manual(LOGIN_URL)
    assert cookies == calls["cookies"]


def test_manual_wait_ignores_a_cookie_outside_the_known_names(monkeypatch):
    pw, calls = fake_playwright(
        ar_key="arcaptchac", cookies=[{"name": "MoodleSession", "value": "s"}]
    )
    monkeypatch.setattr(login, "_load_playwright", lambda: pw)
    monkeypatch.setattr(login.time, "sleep", lambda s: None)
    ticks = iter([float(i) for i in range(100000)])
    monkeypatch.setattr(login.time, "monotonic", lambda: next(ticks))

    with pytest.raises(login.CaptchaTimeout):
        login.open_and_collect_manual(LOGIN_URL)


def test_manual_cli_times_out_with_exit_1(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(login, "COOKIE_FILE", tmp_path / "arvan_cookies")
    monkeypatch.setattr(login, "COOKIE_DIR", tmp_path)
    monkeypatch.delenv("ELEARN_ARVAN_COOKIES", raising=False)
    monkeypatch.delenv("ELEARN_2CAPTCHA_KEY", raising=False)
    pw, calls = fake_playwright(cookies=[{"name": "__arcsrc", "value": "a1"}])
    monkeypatch.setattr(login, "_load_playwright", lambda: pw)
    monkeypatch.setattr(login.time, "sleep", lambda s: None)
    # a frozen clock makes wait_for_cookie poll forever; advance it so the timeout fires
    ticks = iter([float(i) for i in range(100000)])
    monkeypatch.setattr(login.time, "monotonic", lambda: next(ticks))

    code = login.main(argv=["--manual"])
    assert code == 1
    assert "__arcsrcc" in capsys.readouterr().err


def test_missing_key_exits_2_and_mentions_manual(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(login, "COOKIE_FILE", tmp_path / "arvan_cookies")
    monkeypatch.setattr(login, "COOKIE_DIR", tmp_path)
    monkeypatch.delenv("ELEARN_ARVAN_COOKIES", raising=False)
    monkeypatch.delenv("ELEARN_2CAPTCHA_KEY", raising=False)

    code = login.main()
    assert code == 2
    err = capsys.readouterr().err
    assert "--manual" in err and "ELEARN_2CAPTCHA_KEY" in err


def test_cli_without_manual_stays_headless(tmp_path, monkeypatch):
    monkeypatch.setattr(login, "COOKIE_FILE", tmp_path / "arvan_cookies")
    monkeypatch.setattr(login, "COOKIE_DIR", tmp_path)
    monkeypatch.delenv("ELEARN_ARVAN_COOKIES", raising=False)
    monkeypatch.setenv("ELEARN_2CAPTCHA_KEY", "KEY")
    pw, calls = fake_playwright(
        cookies=[
            {"name": "__arcsrcc", "value": "b2", "expires": 4321},
            {"name": "MoodleSession", "value": "s"},
        ]
    )
    monkeypatch.setattr(login, "_load_playwright", lambda: pw)
    monkeypatch.setattr(login.time, "sleep", lambda s: None)
    monkeypatch.setattr(
        login, "_solve_captcha", lambda *a, **k: calls["solve"].append((a, k)) or "TOKEN"
    )

    code = login.main()
    assert code == 0
    assert calls["launches"] == [(str(PROFILE_DIR), {"headless": True})]


def test_no_secret_value_is_ever_printed(tmp_path, monkeypatch, capsys):
    f = tmp_path / "arvan_cookies"
    monkeypatch.setattr(login, "COOKIE_FILE", f)
    monkeypatch.setattr(login, "COOKIE_DIR", tmp_path)
    monkeypatch.delenv("ELEARN_ARVAN_COOKIES", raising=False)
    monkeypatch.setenv("ELEARN_2CAPTCHA_KEY", "SECRETKEY")
    pw, calls = fake_playwright(cookies=[{"name": "__arcsrcc", "value": "b2", "expires": 4321}])
    monkeypatch.setattr(login, "_load_playwright", lambda: pw)
    monkeypatch.setattr(login.time, "sleep", lambda s: None)
    monkeypatch.setattr(login, "_solve_captcha", lambda *a, **k: "TOKENTOK")

    assert login.main() == 0
    out, err = capsys.readouterr()
    for secret in ("b2", "TOKENTOK", "SECRETKEY"):
        assert secret not in out + err


def test_force_opens_the_browser_even_when_the_saved_expiry_is_fresh(tmp_path, monkeypatch):
    fresh_cookie_file(tmp_path, monkeypatch)
    opened = []

    def fake_open(_url, **_kw):
        opened.append(1)
        return [{"name": "__arcsrcc", "value": "b2"}]

    code = login.main(open_browser=fake_open, argv=["--force", "--manual"])
    assert code == 0
    assert opened == [1]


def test_force_writes_the_new_cookie_over_the_fresh_one(tmp_path, monkeypatch):
    fresh_cookie_file(tmp_path, monkeypatch)
    code = login.main(
        open_browser=lambda _u, **_k: [{"name": "__arcsrcc", "value": "new"}], argv=["--force"]
    )
    assert code == 0
    assert "__arcsrcc=new" in (tmp_path / "arvan_cookies").read_text()
