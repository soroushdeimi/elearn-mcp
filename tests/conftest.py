"""Shared test fixtures.

The arvan cookie file lives in the real HOME, so a test that reads it would see the
owner's live token and change behaviour whenever that token is fresh.
"""

import pytest

import elearn_mcp.arvan as arvan
import elearn_mcp.arvan_login as arvan_login


@pytest.fixture(autouse=True)
def arvan_cookie_file(tmp_path, monkeypatch):
    """Point every cookie-file reader at a temp path; the real file stays untouched."""
    path = tmp_path / "arvan_cookies"
    monkeypatch.setattr(arvan, "COOKIE_FILE", path)
    monkeypatch.setattr(arvan_login, "COOKIE_FILE", path)
    monkeypatch.setattr(arvan_login, "COOKIE_DIR", tmp_path)
    monkeypatch.delenv("ELEARN_ARVAN_COOKIES", raising=False)
    return path
