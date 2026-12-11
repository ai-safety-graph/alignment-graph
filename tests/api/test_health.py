from __future__ import annotations

from contextlib import contextmanager

import psycopg2
import pytest

from aisafety_pipeline import config
from aisafety_pipeline.api import deps
from aisafety_pipeline.api.deps import PoolTimeout


def test_health_ok_checks_database(client):
    # `client` runs the lifespan, so this goes through the real pool to the
    # test database.
    res = client.get("/health")
    assert res.status_code == 200
    body = res.json()
    assert body["status"] == "ok"
    assert body["db"] == "ok"
    assert body["semantic_search"] is False
    assert body["release"] is None


def test_health_reports_release(client, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(config, "RELEASE", "abc123")
    assert client.get("/health").json()["release"] == "abc123"


@pytest.mark.parametrize(
    "exc",
    [
        psycopg2.OperationalError("could not connect to server: secret-host:5432"),
        PoolTimeout("no database connection free within 2.0s"),
    ],
)
def test_health_503_when_database_down(client, monkeypatch: pytest.MonkeyPatch, exc):
    @contextmanager
    def _down(timeout=None):
        raise exc
        yield  # pragma: no cover

    monkeypatch.setattr(deps, "borrow_conn", _down)
    res = client.get("/health")
    assert res.status_code == 503
    body = res.json()
    assert body["status"] == "error"
    assert body["db"] == "error"
    # The failure is logged, never echoed back to the caller.
    assert "secret-host" not in res.text
    assert "free within" not in res.text


def test_health_uses_short_pool_timeout(client, monkeypatch: pytest.MonkeyPatch):
    seen = {}
    real = deps.borrow_conn

    @contextmanager
    def _spy(timeout=None):
        seen["timeout"] = timeout
        with real(timeout) as conn:
            yield conn

    monkeypatch.setattr(deps, "borrow_conn", _spy)
    assert client.get("/health").status_code == 200
    assert seen["timeout"] == config.HEALTH_DB_TIMEOUT
