"""A blank PDX1_API_KEY is allowed only on a loopback bind, and never silently."""

from __future__ import annotations

import logging
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from pdx1.api import app as app_module
from pdx1.api.app import create_app
from pdx1.api.auth import check_bind_auth, is_loopback
from pdx1.config import ConfigError

ENV_EXAMPLE = Path(__file__).resolve().parents[1] / ".env.example"


@pytest.mark.parametrize("host", ["127.0.0.1", "127.0.0.2", "localhost", "LOCALHOST", "::1", "[::1]"])
def test_loopback_hosts(host):
    assert is_loopback(host)


@pytest.mark.parametrize("host", ["0.0.0.0", "::", "10.0.0.5", "192.168.1.20", "example.org", ""])
def test_non_loopback_hosts(host):
    assert not is_loopback(host)


def test_blank_key_on_public_bind_refuses(monkeypatch):
    monkeypatch.delenv("PDX1_API_KEY", raising=False)
    with pytest.raises(ConfigError, match="PDX1_API_KEY is blank"):
        check_bind_auth("0.0.0.0")


def test_whitespace_key_counts_as_blank(monkeypatch):
    monkeypatch.setenv("PDX1_API_KEY", "   ")
    with pytest.raises(ConfigError):
        check_bind_auth("0.0.0.0")


def test_blank_key_on_loopback_warns(monkeypatch, caplog):
    monkeypatch.delenv("PDX1_API_KEY", raising=False)
    with caplog.at_level(logging.WARNING, logger="pdx1.api.auth"):
        check_bind_auth("127.0.0.1")
    assert any("API auth is off" in r.getMessage() for r in caplog.records)


def test_key_set_allows_public_bind_without_warning(monkeypatch, caplog):
    monkeypatch.setenv("PDX1_API_KEY", "a-real-key")
    with caplog.at_level(logging.WARNING, logger="pdx1.api.auth"):
        check_bind_auth("0.0.0.0")
    assert not caplog.records


def _isolate(monkeypatch, tmp_path):
    monkeypatch.setenv("PDX1_STORE_PATH", str(tmp_path / "s.jsonl"))
    monkeypatch.setenv("PDX1_DB_PATH", str(tmp_path / "d.db"))


def test_app_startup_refuses_blank_key_on_public_host(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    monkeypatch.delenv("PDX1_API_KEY", raising=False)
    monkeypatch.setenv("PDX1_API_HOST", "0.0.0.0")
    with pytest.raises(ConfigError):
        with TestClient(create_app()):
            pass


def test_app_starts_with_key_on_public_host(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    monkeypatch.setenv("PDX1_API_KEY", "a-real-key")
    monkeypatch.setenv("PDX1_API_HOST", "0.0.0.0")
    with TestClient(create_app()) as c:
        assert c.get("/health", headers={"X-API-Key": "a-real-key"}).status_code == 200


def test_main_refuses_before_binding(monkeypatch):
    monkeypatch.delenv("PDX1_API_KEY", raising=False)
    monkeypatch.setenv("PDX1_API_HOST", "0.0.0.0")
    called = []
    import uvicorn

    monkeypatch.setattr(uvicorn, "run", lambda *a, **k: called.append(a))
    with pytest.raises(ConfigError):
        app_module.main()
    assert not called


def test_env_example_has_no_duplicate_keys():
    """python-dotenv keeps the last value, so a repeated key silently overrides."""
    keys = re.findall(r"^([A-Z0-9_]+)=", ENV_EXAMPLE.read_text(encoding="utf-8"), flags=re.MULTILINE)
    dupes = sorted({k for k in keys if keys.count(k) > 1})
    assert not dupes, f".env.example repeats {dupes}"


def test_env_example_binds_loopback():
    text = ENV_EXAMPLE.read_text(encoding="utf-8")
    assert re.search(r"^PDX1_API_HOST=127\.0\.0\.1$", text, flags=re.MULTILINE)
