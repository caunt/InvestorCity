from types import SimpleNamespace

from fastapi.testclient import TestClient
from PIL import Image

from investorcity.api import create_app
from investorcity.store import Store


def client(tmp_path):
    store = Store(tmp_path)
    requested = {}

    def request(*args):
        requested["args"] = args
        return {"min_stars": args[0], "forever": args[6]}

    dog = SimpleNamespace(
        store=store,
        snapshot=lambda: {"state": "InGame"},
        workers=SimpleNamespace(request=request, stop=lambda: True),
        vm=SimpleNamespace(monitor=SimpleNamespace(screendump=lambda: Image.new("RGB", (64, 48)))),
        game=SimpleNamespace(window=None),
        relaunch_requested=None,
    )
    return TestClient(create_app(dog, "secret")), requested


def test_token_required(tmp_path):
    c, _ = client(tmp_path)
    assert c.get("/healthz").status_code == 200
    assert c.get("/status").status_code == 401
    assert c.get("/status", headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert c.get("/status", headers={"Authorization": "Bearer secret"}).json() == {"state": "InGame"}


def test_hunt_and_pause(tmp_path):
    c, requested = client(tmp_path)
    auth = {"Authorization": "Bearer secret"}
    assert c.post("/workers", json={"min_stars": 6, "forever": True}, headers=auth).json() == {"min_stars": 6, "forever": True}
    assert c.post("/workers", json={"min_stars": 12}, headers=auth).status_code == 422
    assert c.post("/pause", json={"minutes": 20}, headers=auth).json()["paused_until"]
    shot = c.get("/screenshot", headers=auth)
    assert shot.headers["content-type"] == "image/png"
