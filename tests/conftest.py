import os
import tempfile

import pytest

# Resolve the DB path per call, so point it at a scratch file before the
# application module is imported.
_TMP = tempfile.mkdtemp(prefix="scan-test-")
os.environ["SCAN_DB_PATH"] = os.path.join(_TMP, "test.db")


def _reset_db() -> None:
    path = os.environ["SCAN_DB_PATH"]
    for suffix in ("", "-wal", "-shm"):
        if os.path.exists(path + suffix):
            os.remove(path + suffix)


@pytest.fixture(autouse=True)
def fresh_db():
    _reset_db()
    yield
    _reset_db()


@pytest.fixture()
def client():
    from fastapi.testclient import TestClient

    from app.main import app

    with TestClient(app) as c:
        yield c
