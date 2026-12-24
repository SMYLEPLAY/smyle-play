"""Catalogue du jeu WATT City et rangement d'un son dans un monde officiel."""
import uuid

import pytest
from sqlalchemy import text

from app.database import SessionLocal

pytestmark = pytest.mark.asyncio(loop_scope="session")

ORIGINE_JEU = "http://localhost:5199"


async def _login(client, user) -> dict:
    r = await client.post(
        "/auth/login", json={"email": user["email"], "password": user["password"]})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


async def _artiste(user, *, admin: bool) -> None:
    async with SessionLocal() as db:
        await db.execute(
            text("UPDATE users SET profile_public = TRUE, artist_name = :n, is_admin = :a "
                 "WHERE id = :u"),
            {"n": f"Jeu {uuid.uuid4().hex[:10]}", "a": admin, "u": user["id"]})
        await db.commit()


def _son(user, **extra) -> dict:
    cle = f"tracks/{user['id']}/son-{uuid.uuid4().hex[:8]}.wav"
    return {
        "title": "Carte test", "full_prompt": "nu jazz 90bpm", "platform": "suno",
        "r2_key": cle, "audio_url": f"/watt/stream/{cle}",
        "cover_url": f"/watt/images/images/track-cover/{user['id']}/c.png", **extra}


async def _cartes(client) -> dict:
    r = await client.get("/watt/jeu/catalogue", headers={"Origin": ORIGINE_JEU})
    assert r.status_code == 200, r.text
    # « * », ou l'origine renvoyée telle quelle quand la CI autorise tout.
    assert r.headers["access-control-allow-origin"] in ("*", ORIGINE_JEU)
    return {c["id"]: c for c in r.json()["cards"]}


async def test_son_range_dans_un_monde_devient_une_carte(client, test_user, monkeypatch):
    from app.services import r2

    monkeypatch.setattr(r2, "is_configured", lambda: False)
    await _artiste(test_user, admin=True)
    h = await _login(client, test_user)

    r = await client.post("/tracks/", json=_son(test_user, universe="night-city"), headers=h)
    assert r.status_code == 201, r.text
    tid = r.json()["track"]["id"]

    carte = (await _cartes(client))[tid]
    assert set(carte) == {
        "id", "title", "world", "duration", "coverUrl", "listenUrl", "rarity"}
    assert carte["world"] == "night-city"
    assert carte["listenUrl"].startswith("http") and "/watt/stream/" in carte["listenUrl"]
    assert carte["coverUrl"].startswith("http")

    # L'identifiant de la carte survit au changement d'adresse d'écoute.
    async with SessionLocal() as db:
        await db.execute(text("UPDATE tracks SET apercu_key = :k WHERE id = :i"),
                         {"k": f"tracks/{test_user['id']}/apercu-abc.mp3", "i": tid})
        await db.commit()
    assert (await _cartes(client))[tid]["listenUrl"].endswith("/apercu-abc.mp3")

    r = await client.patch(f"/tracks/{tid}", json={"universe": None}, headers=h)
    assert r.status_code == 200, r.text
    assert tid not in await _cartes(client)


async def test_compte_ordinaire_ne_choisit_pas_de_monde(client, test_user, monkeypatch):
    from app.services import r2

    monkeypatch.setattr(r2, "is_configured", lambda: False)
    await _artiste(test_user, admin=False)
    h = await _login(client, test_user)

    r = await client.post("/tracks/", json=_son(test_user, universe="night-city"), headers=h)
    assert r.status_code == 403, r.text

    r = await client.post("/tracks/", json=_son(test_user), headers=h)
    assert r.status_code == 201, r.text
    tid = r.json()["track"]["id"]
    r = await client.patch(f"/tracks/{tid}", json={"universe": "sunset-lover"}, headers=h)
    assert r.status_code == 403, r.text
    # Les autres réglages restent libres.
    r = await client.patch(f"/tracks/{tid}", json={"title": "Autre titre"}, headers=h)
    assert r.status_code == 200, r.text
    assert tid not in await _cartes(client)


async def test_monde_inconnu_refuse(client, test_user):
    await _artiste(test_user, admin=True)
    h = await _login(client, test_user)
    r = await client.post("/tracks/", json=_son(test_user, universe="hit-mix"), headers=h)
    assert r.status_code == 422, r.text
