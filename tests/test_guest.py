"""Guests: solo play without a Google account; everything involving other players needs sign-in."""

from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from wordladder import accounts
from wordladder.db import Game, Player, SessionLocal, utcnow
from wordladder.main import app

from .conftest import sign_in


@pytest.fixture(autouse=True)
def fresh_rate_limit():
    from wordladder import main

    main._guest_starts.clear()
    yield
    main._guest_starts.clear()


@pytest.fixture
def guest():
    with TestClient(app) as c:
        r = c.post("/api/guest")
        assert r.status_code == 200, r.text
        yield c


def _solo(c: TestClient) -> dict:
    r = c.post("/api/games", json={"mode": "solo", "length": 4, "start": "cold", "end": "warm"})
    assert r.status_code == 200, r.text
    return r.json()


def test_guest_session(guest):
    me = guest.get("/api/me").json()
    assert me["is_guest"] is True and me["needs_username"] is False
    assert me["name"] == "Guest" and me["email"] is None and me["allow_profanity"] is False
    # Asking again keeps the same guest instead of making a new one.
    assert guest.post("/api/guest").json()["id"] == me["id"]


def test_signed_in_players_are_not_guests(client_factory):
    c = client_factory("Aayushi")
    assert c.get("/api/me").json()["is_guest"] is False
    assert c.post("/api/guest").json()["is_guest"] is False  # already signed in: nothing changes


def test_guest_plays_solo(guest):
    g = _solo(guest)
    code = g["code"]
    assert guest.post(f"/api/games/{code}/moves", json={"word": "cord"}).status_code == 200
    assert guest.post(f"/api/games/{code}/undo").status_code == 200
    assert guest.post(f"/api/games/{code}/hint").status_code == 200
    assert guest.get(f"/api/games/{code}").status_code == 200
    assert [x["code"] for x in guest.get("/api/games").json()["active"]] == [code]
    assert guest.post(f"/api/games/{code}/give-up").status_code == 200
    again = guest.post(f"/api/games/{code}/again", json={})
    assert again.status_code == 200 and again.json()["mode"] == "solo"


@pytest.mark.parametrize("method,path,body", [
    ("post", "/api/games", {"mode": "team", "length": 4, "difficulty": "easy"}),
    ("post", "/api/games", {"mode": "race", "length": 4, "difficulty": "easy"}),
    ("get", "/api/daily", None),
    ("post", "/api/daily", None),
    ("get", "/api/leaderboard/friends", None),
    ("post", "/api/account/profanity", {"allow": True}),
    ("post", "/api/username", {"username": "sneaky"}),
    ("post", "/api/push/subscribe", {"endpoint": "https://push.example/abc", "keys": {"p256dh": "x", "auth": "y"}}),
    ("post", "/api/push/test", None),
])
def test_guest_locked_out_of_shared_features(guest, method, path, body):
    r = getattr(guest, method)(path, json=body) if body is not None else getattr(guest, method)(path)
    assert r.status_code == 403, (path, r.text)
    assert "Sign in with Google" in r.json()["detail"]


def test_guest_cannot_join_or_view_friends_games(guest, client_factory):
    host = client_factory("Aayushi")
    team = host.post("/api/games", json={"mode": "team", "length": 4, "difficulty": "easy"}).json()
    assert guest.get(f"/api/games/{team['code']}").status_code == 403
    assert guest.post(f"/api/games/{team['code']}/join").status_code == 403
    host_solo = _solo(host)
    assert guest.get(f"/api/games/{host_solo['code']}").status_code == 403
    # The invite preview is public, so the sign-in screen can still say who invited you.
    assert guest.get(f"/api/invites/{team['code']}").status_code == 200


def test_guest_always_gets_the_family_friendly_dictionary(guest):
    r = guest.post("/api/puzzles/check", json={"length": 4, "start": "funk", "end": "fuck", "profanity": True})
    assert r.status_code == 400 and "dictionary" in r.json()["detail"]
    for _ in range(5):
        s = guest.get("/api/suggest", params={"length": 4, "profanity": True}).json()
        assert s["start"] and s["end"]
    assert _solo(guest)["allow_profanity"] is False


def test_guest_has_no_place_on_the_leaderboard(guest):
    assert guest.get("/api/leaderboard/today").json()["me"] is None
    assert guest.get("/api/leaderboard/week").json()["me"] is None


def test_signing_in_keeps_guest_games(guest):
    code = _solo(guest)["code"]
    guest_id = guest.get("/api/me").json()["id"]
    sign_in(guest, "newbie", "Newbie")
    me = guest.get("/api/me").json()
    assert me["is_guest"] is False and me["name"] == "Newbie"
    assert [x["code"] for x in guest.get("/api/games").json()["active"]] == [code]
    with SessionLocal() as db:
        assert db.get(Player, guest_id) is None


def test_leaving_guest_mode_deletes_the_guest(guest):
    _solo(guest)
    guest_id = guest.get("/api/me").json()["id"]
    assert guest.post("/api/logout").status_code == 200
    assert guest.get("/api/me").status_code == 401
    with SessionLocal() as db:
        assert db.get(Player, guest_id) is None
        assert db.scalar(select(func.count()).select_from(Game)) == 0


def test_idle_guests_are_purged(guest):
    code = _solo(guest)["code"]
    with TestClient(app) as fresh:
        fresh.post("/api/guest")
        fresh_id = fresh.get("/api/me").json()["id"]
    old_id = guest.get("/api/me").json()["id"]
    long_ago = utcnow() - timedelta(days=accounts.GUEST_DAYS + 1)
    with SessionLocal() as db:
        db.get(Player, old_id).created_at = long_ago
        db.scalar(select(Game).where(Game.code == code)).updated_at = long_ago
        db.get(Player, fresh_id).created_at = long_ago  # old account, but no games: also idle
        db.commit()
        assert accounts.purge_stale_guests(db) == 2
    with TestClient(app) as recent:
        recent.post("/api/guest")
        with SessionLocal() as db:
            assert accounts.purge_stale_guests(db) == 0


def test_recently_active_guest_survives_purge(guest):
    code = _solo(guest)["code"]
    guest_id = guest.get("/api/me").json()["id"]
    with SessionLocal() as db:
        db.get(Player, guest_id).created_at = utcnow() - timedelta(days=90)  # old guest, played today
        db.commit()
        assert accounts.purge_stale_guests(db) == 0
        assert db.scalar(select(Game).where(Game.code == code)) is not None


def test_guest_creation_is_rate_limited():
    from wordladder import main

    for _ in range(main.GUEST_LIMIT):
        with TestClient(app) as c:
            assert c.post("/api/guest").status_code == 200
    with TestClient(app) as c:
        assert c.post("/api/guest").status_code == 429
