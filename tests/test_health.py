import os
import tempfile

os.environ.setdefault(
    "DB_PATH", os.path.join(tempfile.mkdtemp(), "test.db")
)

from fastapi.testclient import TestClient

from app.main import app


def test_health():
    with TestClient(app) as client:
        response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
