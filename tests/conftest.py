"""Shared fixtures for execution tests: isolated DB + clean price
provider per test, so idempotency/price state never leaks."""

import os
import tempfile

os.environ.setdefault(
    "DB_PATH", os.path.join(tempfile.mkdtemp(), "test-exec.db"))

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.price import provider


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "test.db"))
    monkeypatch.delenv("PRICE_SOURCE_DOWN", raising=False)
    monkeypatch.delenv("GOLD_PRICE_PER_GRAM", raising=False)
    provider._cache = None
    provider._cached_at_monotonic = None
    with TestClient(app) as c:
        yield c
    provider._cache = None
    provider._cached_at_monotonic = None
