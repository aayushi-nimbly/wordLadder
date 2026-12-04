"""Accounts: Google sign-in, guests, unique usernames, signed-in devices, and deleting an account.

Each signed-in device holds a random token in a cookie; only its hash is stored, so a player can be
signed in on several devices at once.
"""

from __future__ import annotations

import hashlib
import re
import secrets
from datetime import timedelta

from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import Session

from .db import Game, GamePlayer, LoginSession, Move, Player, PushSubscription, utcnow

USERNAME_RE = re.compile(r"^[A-Za-z0-9_.-]{3,20}$")
GUEST_NAME = "Guest"  # never stored in name_key, so it doesn't take anyone's username
GUEST_DAYS = 30  # guests idle this long are deleted, with their games


class AccountError(Exception):
    pass


# ---------- usernames ----------


def clean_username(raw: str) -> str:
    name = (raw or "").strip()
    if not USERNAME_RE.match(name):
        raise AccountError("Usernames are 3–20 letters or numbers (you can use _ . -), no spaces.")
    return name


def is_taken(db: Session, name: str, player: Player | None = None) -> bool:
    other = db.scalar(select(Player).where(Player.name_key == name.lower()))
    return other is not None and (player is None or other.id != player.id)


def set_username(db: Session, player: Player, raw: str) -> None:
    name = clean_username(raw)
    if is_taken(db, name, player):
        raise AccountError("That username is taken. Try another.")
    player.name, player.name_key = name, name.lower()
    db.commit()


def suggest_username(db: Session, hint: str | None) -> str:
    """A free username based on the player's Google first name, e.g. "Aayushi" or "Aayushi2"."""
    base = re.sub(r"[^A-Za-z0-9_.-]", "", (hint or "").split(" ")[0])[:16] or "player"
    if len(base) < 3:
        base = (base + "player")[:16]
    if not is_taken(db, base):
        return base
    for n in range(2, 1000):
        if not is_taken(db, f"{base}{n}"):
            return f"{base}{n}"
    return f"{base}{secrets.randbelow(10**4)}"


# ---------- Google ----------


def player_for_google(db: Session, sub: str, email: str | None) -> Player:
    """The account linked to this Google account, created on first sign-in."""
    player = db.scalar(select(Player).where(Player.google_sub == sub))
    if player is None:
        player = Player(google_sub=sub, email=email)
        db.add(player)
    else:
        player.email = email
    db.commit()
    return player


def delete_account(db: Session, player: Player) -> None:
    """Remove personal data. Finished games stay so friends' records still make sense, shown as a
    deleted player."""
    player.google_sub = None
    player.email = None
    player.name = "deleted"
    player.name_key = f"deleted-{player.id}"
    db.execute(delete(LoginSession).where(LoginSession.player_id == player.id))
    db.execute(delete(PushSubscription).where(PushSubscription.player_id == player.id))
    db.commit()


# ---------- guests ----------
# A guest has no Google account and plays solo games only, always with the family-friendly
# dictionary. Signing in with Google later moves their games to the account.


def create_guest(db: Session) -> Player:
    player = Player(is_guest=True, name=GUEST_NAME, allow_profanity=False)
    db.add(player)
    db.commit()
    return player


def merge_guest_into(db: Session, guest: Player, account: Player) -> None:
    """Hand a guest's games to the account they just signed in with, then remove the guest."""
    if not guest.is_guest or guest.id == account.id:
        return
    db.execute(update(GamePlayer).where(GamePlayer.player_id == guest.id).values(player_id=account.id))
    _delete_players(db, [guest.id], with_games=False)
    db.commit()
    db.expire_all()


def delete_guest(db: Session, guest: Player) -> None:
    """Leaving guest mode: nothing can sign back in to a guest, so remove it and its games."""
    _delete_players(db, [guest.id], with_games=True)
    db.commit()


def purge_stale_guests(db: Session, days: int = GUEST_DAYS) -> int:
    """Delete guests with no game activity for `days` days. Returns how many were removed."""
    cutoff = utcnow() - timedelta(days=days)
    last_played = (
        select(GamePlayer.player_id, func.max(Game.updated_at).label("last"))
        .join(Game, Game.id == GamePlayer.game_id)
        .group_by(GamePlayer.player_id)
        .subquery()
    )
    ids = list(db.scalars(
        select(Player.id)
        .outerjoin(last_played, last_played.c.player_id == Player.id)
        .where(Player.is_guest.is_(True), func.coalesce(last_played.c.last, Player.created_at) < cutoff)
    ))
    if ids:
        _delete_players(db, ids, with_games=True)
        db.commit()
    return len(ids)


def _delete_players(db: Session, ids: list[int], with_games: bool) -> None:
    if with_games:  # guests only ever sit in their own solo games
        games = select(GamePlayer.game_id).where(GamePlayer.player_id.in_(ids))
        db.execute(delete(Move).where(Move.game_id.in_(games)))
        game_ids = list(db.scalars(games))
        db.execute(delete(GamePlayer).where(GamePlayer.game_id.in_(game_ids)))
        db.execute(delete(Game).where(Game.id.in_(game_ids)))
    db.execute(delete(LoginSession).where(LoginSession.player_id.in_(ids)))
    db.execute(delete(PushSubscription).where(PushSubscription.player_id.in_(ids)))
    db.execute(delete(Player).where(Player.id.in_(ids)))


# ---------- signed-in devices ----------


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def start_session(db: Session, player: Player) -> str:
    token = secrets.token_urlsafe(32)
    db.add(LoginSession(player_id=player.id, token_hash=_hash(token)))
    db.commit()
    return token


def player_for(db: Session, token: str | None) -> Player | None:
    if not token:
        return None
    s = db.scalar(select(LoginSession).where(LoginSession.token_hash == _hash(token)))
    return s.player if s else None


def end_session(db: Session, token: str | None) -> None:
    if not token:
        return
    s = db.scalar(select(LoginSession).where(LoginSession.token_hash == _hash(token)))
    if s:
        db.delete(s)
        db.commit()
