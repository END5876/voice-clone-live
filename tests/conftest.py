import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


@pytest.fixture(autouse=True)
def _testclient_is_local(monkeypatch):
    """TestClient 送的 Host 是 testserver；測試裡把它當成本機，正式程式只接受 127.0.0.1／localhost。"""
    from app import web
    monkeypatch.setattr(web, "LOCAL_HOSTS", web.LOCAL_HOSTS | {"testserver"})
