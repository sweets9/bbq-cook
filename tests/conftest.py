import time
import warnings

import pytest

warnings.filterwarnings("ignore", message=".*httpx.*", category=DeprecationWarning)


@pytest.fixture
def app_factory(tmp_path):
    from bbq.app import create_app

    def make(data_dir=None):
        return create_app(str(data_dir or tmp_path / "data"), tick_s=0.2)
    return make


@pytest.fixture
def client(app_factory):
    from fastapi.testclient import TestClient
    with TestClient(app_factory()) as c:
        yield c
        try:
            c.post("/api/action", json={"kind": "abort"})
        except Exception:
            pass


@pytest.fixture
def wait_for():
    def _wait(pred, timeout=30.0, interval=0.1, msg="condition"):
        end = time.time() + timeout
        last = None
        while time.time() < end:
            try:
                last = pred()
                if last:
                    return last
            except AssertionError:
                pass
            time.sleep(interval)
        raise AssertionError(f"timed out waiting for {msg} (last={last!r})")
    return _wait
