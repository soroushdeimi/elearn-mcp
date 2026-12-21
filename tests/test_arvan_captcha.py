import types

import httpx
import pytest

from elearn_mcp import arvan, moodle, sso

CAPTCHA_HTML = (
    "<script>window.AR_SiteKey = 'k';</script>"
    "<script src='/cdn-cgi/assets/js/hcaptcha.js'></script>"
)
ARCAPTCHA_HTML = (
    "<div id='redirect__captcha'></div>"
    "<script>window.AR_SiteKey = 'f3cc2p1he2';</script>"
    "<script>window.AR_Key = 'arcaptchac';</script>"
    "<script src='/cdn-cgi/assets/js/arcaptcha.js'></script>"
)


def test_is_captcha_detects_hcaptcha_page():
    assert arvan.is_captcha(CAPTCHA_HTML) is True
    assert arvan.is_captcha("<html>M.cfg = {}</html>") is False


def test_is_captcha_detects_live_arcaptcha_page():
    assert arvan.is_captcha(ARCAPTCHA_HTML) is True
    assert "hcaptcha" not in ARCAPTCHA_HTML.lower()


def test_moodle_raises_the_hint_on_the_arcaptcha_page():
    transport = httpx.MockTransport(lambda r: httpx.Response(200, text=ARCAPTCHA_HTML))
    client = httpx.Client(transport=transport)
    session = types.SimpleNamespace(client=client, sesskey="S")
    with pytest.raises(moodle.MoodleError, match="elearn-arvan-login"):
        moodle._request(session, "POST", "https://elearn.ut.ac.ir/x")


def test_browser_cookies_from_env_keeps_only_arcs(monkeypatch):
    monkeypatch.setenv("ELEARN_ARVAN_COOKIES", "__arcsrc=a1; __arcsrcc=b2; MoodleSession=secret")
    assert arvan.browser_cookies() == {"__arcsrc": "a1", "__arcsrcc": "b2"}


def test_browser_cookies_from_file(monkeypatch, tmp_path):
    f = tmp_path / "c"
    f.write_text("__arcsrc=a1\n__arcsrcc=b2\n")
    monkeypatch.delenv("ELEARN_ARVAN_COOKIES", raising=False)
    monkeypatch.setattr(arvan, "COOKIE_FILE", f)
    assert arvan.browser_cookies() == {"__arcsrc": "a1", "__arcsrcc": "b2"}


def test_browser_cookies_keeps_the_captcha_token_cookie(monkeypatch):
    # the live page's widget writes AR_Key (arcaptchac); it must survive the read
    monkeypatch.setenv("ELEARN_ARVAN_COOKIES", "arcaptchac=tok; MoodleSession=secret")
    assert arvan.browser_cookies() == {"arcaptchac": "tok"}


def test_new_client_carries_browser_cookies(monkeypatch):
    monkeypatch.setenv("ELEARN_ARVAN_COOKIES", "__arcsrcc=b2")
    assert sso.new_client().cookies.get("__arcsrcc") == "b2"


def test_new_client_carries_the_captcha_token_cookie(monkeypatch):
    monkeypatch.setenv("ELEARN_ARVAN_COOKIES", "arcaptchac=tok")
    assert sso.new_client().cookies.get("arcaptchac") == "tok"


def _captcha_client():
    transport = httpx.MockTransport(lambda r: httpx.Response(200, text=CAPTCHA_HTML))
    return httpx.Client(transport=transport)


def test_fetch_raises_clear_error_on_captcha():
    with pytest.raises(sso.LoginError, match="ArvanCloud captcha"):
        sso.fetch(_captcha_client(), "GET", "https://elearn.ut.ac.ir/login/index.php")


def test_captcha_message_names_the_login_script():
    with pytest.raises(sso.LoginError, match="elearn-arvan-login"):
        sso.fetch(_captcha_client(), "GET", "https://elearn.ut.ac.ir/login/index.php")


def test_browser_cookies_ignores_comment_lines(monkeypatch, tmp_path):
    f = tmp_path / "c"
    f.write_text("# expires=9999999999\n__arcsrcc=b2\n# junk\n")
    monkeypatch.delenv("ELEARN_ARVAN_COOKIES", raising=False)
    monkeypatch.setattr(arvan, "COOKIE_FILE", f)
    assert arvan.browser_cookies() == {"__arcsrcc": "b2"}
