"""The API with a fake phone behind it."""
import io

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from glasswave import daemon
from glasswave.motion import Motion
from glasswave.paths import API, TOKEN_HEADER, token
from glasswave.screen import Line


class FakePhone:
    def __init__(self):
        self.did = []
        self.colour, self.after_tap = "white", "black"
        self.clipboard_is_a_picture, self._rsd, self.motion = False, None, Motion()

    def warm_up(self):
        pass

    async def screenshot(self):
        buf = io.BytesIO()
        Image.new("RGB", (120, 260), self.colour).save(buf, "PNG")
        return buf.getvalue()

    async def tap(self, x, y, hold=0):
        self.colour = self.after_tap
        self.did.append(("tap", x, y))

    async def drag(self, *a, **k):
        self.did.append(("drag", *a))

    async def paste(self, text, only_if_restorable):
        if only_if_restorable and self.clipboard_is_a_picture:
            return False
        self.did.append(("paste", text))
        return True

    async def type_text(self, text):
        self.did.append(("type", text))

    async def keys(self, *a, **k):
        self.did.append(("keys", *a))

    async def detach_keyboard(self):
        pass

    async def launch(self, bundle):
        self.did.append(("launch", bundle))

    async def list_apps(self):
        return [{"name": n, "bundleIdentifier": b} for n, b in
                (("Notes", "com.apple.mobilenotes"), ("Voice Notes", "x.voice"), ("Maps", "com.apple.Maps"), ("Google Maps", "com.google.Maps"))]


@pytest.fixture
def phone(monkeypatch):
    p = FakePhone()
    monkeypatch.setattr(daemon.S, "device", p)
    monkeypatch.setattr(daemon.S, "apps", [])
    monkeypatch.setattr(daemon.S, "read_thumb", None)
    monkeypatch.setattr(daemon.S, "seen", None)
    monkeypatch.setattr(daemon.screen, "available", lambda: True)
    monkeypatch.setattr(daemon.screen, "read", lambda png: [Line("Share", .5, .2), Line("Delete", .2, .5), Line("Delete", .2, .8)])
    return p


@pytest.fixture
def api():
    return TestClient(daemon.app, base_url=API, headers={TOKEN_HEADER: token()})  # no lifespan: nothing real is started


def test_needs_the_token(api):
    assert api.get("/health").status_code == 200
    assert api.get("/health", headers={TOKEN_HEADER: "wrong"}).status_code == 401


def test_refuses_web_pages(api):
    assert api.get("/health", headers={"Host": "evil.example"}).status_code == 403
    assert api.get("/health", headers={"Origin": "https://evil.example"}).status_code == 403
    assert api.post("/touch", content="{}", headers={"Content-Type": "text/plain"}).status_code == 415


def test_tap_words(api, phone):
    assert api.post("/touch", json={"text": "share"}).json()["tapped"]["text"] == "Share"
    assert phone.did == [("tap", round(.5 * 65535), round(.2 * 65535))]


def test_says_when_a_tap_did_nothing(api, phone):
    assert "warning" not in api.post("/touch", json={"text": "share"}).json()
    phone.after_tap = phone.colour
    assert "looks the same" in api.post("/touch", json={"text": "share"}).json()["warning"]
    assert len(phone.did) == 2  # warned, not repeated


def test_ambiguous_words_tap_nothing(api, phone):
    r = api.post("/touch", json={"text": "Delete"})
    assert r.status_code == 409 and "2 places" in r.json()["error"] and not phone.did
    assert api.post("/touch", json={"text": "Delete", "nth": 2}).status_code == 200
    assert phone.did[0][2] == round(.8 * 65535)
    assert api.post("/touch", json={"text": "Delete", "nth": 3}).status_code == 409


def test_missing_words_say_what_is_there(api, phone):
    r = api.post("/touch", json={"text": "Send", "timeout": 0})
    assert r.status_code == 409 and "Share" in r.json()["error"] and not phone.did


def test_points_must_be_fractions(api, phone):
    assert api.post("/touch", json={"x": 200, "y": 400}).status_code == 409 and not phone.did


def test_typing_or_pasting(api, phone):
    assert api.post("/write", json={"text": "cafe"}).json() == {"typed": 4}
    assert api.post("/write", json={"text": "café ☕"}).json() == {"pasted": 6}
    assert [d[0] for d in phone.did] == ["type", "paste"]


def test_a_clipboard_that_cannot_be_put_back_is_left_alone(api, phone):
    phone.clipboard_is_a_picture = True
    assert api.post("/write", json={"text": "a long line of plain text"}).json() == {"typed": 25}


def test_the_same_screen_is_read_once(api, phone, monkeypatch):
    reads = []
    monkeypatch.setattr(daemon.screen, "read", lambda png: reads.append(1) or [Line("Share", .5, .2)])
    for _ in range(3):
        assert api.post("/screen", json={}).json()["lines"][0]["text"] == "Share"
    phone.colour = "gray"
    api.post("/screen", json={})
    assert len(reads) == 2


def test_open_app(api, phone):
    assert api.post("/launch", json={"app": "notes"}).json()["opened"]["id"] == "com.apple.mobilenotes"
    assert api.post("/launch", json={"app": "google"}).json()["opened"]["id"] == "com.google.Maps"
    r = api.post("/launch", json={"app": "map"})
    assert r.status_code == 409 and "2 apps match" in r.json()["error"]
    assert api.post("/launch", json={"app": "nothing"}).status_code == 409


def test_lock_button_is_refused(api, phone):
    assert api.post("/button", json={"name": "lock", "force": True}).status_code == 409


def test_every_swipe_direction(api, phone):
    for d in ("down", "up", "left", "right"):
        assert api.post("/swipe", json={"direction": d}).status_code == 200
    assert len(phone.did) == 4


def test_safari_open_wants_an_address(api, phone):
    r = api.post("/open", json={"url": "Snapchat"})
    assert r.status_code >= 400 and "glasswave app" in r.text
