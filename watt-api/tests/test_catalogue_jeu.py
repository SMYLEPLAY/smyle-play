"""Catalogue du jeu WATT City et rangement d'un son dans un monde officiel."""
import uuid

import pytest
import pytest_asyncio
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
        "id", "title", "world", "duration", "coverUrl", "listenUrl", "rarity",
        "artist", "pageUrl", "sale"}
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


@pytest_asyncio.fixture(loop_scope="session")
async def joueur():
    """Nouveau compte, avec seulement les 50 Smyles offerts à l'inscription."""
    from app.schemas.user import UserCreate
    from app.services.users import create_user

    email, password = f"pytest-jeu-{uuid.uuid4().hex[:10]}@smyleplay.example", "12345678"
    async with SessionLocal() as db:
        uid = (await create_user(db, UserCreate(email=email, password=password))).id
    yield {"id": uid, "email": email, "password": password}
    async with SessionLocal() as db:
        await db.execute(text("DELETE FROM users WHERE id = :u"), {"u": uid})
        await db.commit()


async def _carte_oeuvre(vendeur) -> tuple[str, str, str]:
    """Une carte dont le son (15) et l'image (25) sont en vente."""
    from app.models.prompt import Prompt
    from app.models.track import Track
    from app.services.links import link_image_to_track

    async with SessionLocal() as db:
        recette = Prompt(
            artist_id=vendeur, title="Son", description="d", prompt_text="RECETTE-SECRETE " * 8,
            price_credits=15, is_published=True)
        image = Prompt(
            artist_id=vendeur, title="Image", description="d", prompt_text="IMAGE-SECRETE",
            price_credits=25, is_published=True, product_type="image",
            image_platform="chatgpt", image_model_version="gpt-4o",
            preview_r2_key="images/preview/x.jpg")
        db.add_all([recette, image])
        await db.flush()
        son = Track(artist_id=vendeur, title="Son", universe="night-city", prompt_id=recette.id)
        db.add(son)
        await db.flush()
        await link_image_to_track(db, owner_id=vendeur, track_id=son.id, image_id=image.id)
        await db.commit()
        return str(son.id), str(recette.id), str(image.id)


async def test_achat_depuis_la_carte_arrive_dans_la_bibliotheque(client, test_user, joueur):
    """Parcours du jeu : lire la carte, acheter par `buyUrl`, retrouver l'achat."""
    await _artiste(test_user, admin=True)
    son, recette, image = await _carte_oeuvre(test_user["id"])

    r = await client.get("/watt/jeu/catalogue")
    assert "SECRETE" not in r.text
    carte = (await _cartes(client))[son]
    assert carte["artist"]["name"].startswith("Jeu ")
    assert carte["pageUrl"].endswith(f"/o/{image}")
    vente = carte["sale"]
    assert vente["recipe"] == {
        "id": recette, "price": 15, "buyUrl": f"/unlocks/prompts/{recette}"}
    assert vente["image"] == {
        "id": image, "price": 25, "buyUrl": f"/unlocks/prompts/{image}",
        "previewUrl": "/watt/images/images/preview/x.jpg"}
    assert vente["oeuvre"] == {
        "id": image, "price": 36, "fullPrice": 40, "buyUrl": f"/watt/oeuvres/{image}/acheter"}

    # Sans compte : rien ne s'achète.
    achat = {"prix_attendu": vente["oeuvre"]["price"]}
    assert (await client.post(vente["oeuvre"]["buyUrl"], json=achat)).status_code == 401

    h = await _login(client, joueur)
    r = await client.post(vente["oeuvre"]["buyUrl"], json=achat, headers=h)
    assert r.status_code == 201, r.text
    r = await client.get("/me/library/prompts", headers=h)
    assert r.status_code == 200, r.text
    assert recette in r.text and image in r.text


async def test_edition_epuisee_ou_profil_prive_n_est_plus_en_vente(client, test_user, joueur):
    await _artiste(test_user, admin=True)
    son, recette, image = await _carte_oeuvre(test_user["id"])
    async with SessionLocal() as db:
        await db.execute(text("UPDATE prompts SET max_supply = 1 WHERE id = :i"), {"i": recette})
        await db.commit()
    h = await _login(client, joueur)
    vente = (await _cartes(client))[son]["sale"]
    r = await client.post(vente["recipe"]["buyUrl"], json={"prix_attendu": 15}, headers=h)
    assert r.status_code == 201, r.text

    vente = (await _cartes(client))[son]["sale"]
    assert vente["recipe"] is None and vente["oeuvre"] is None
    assert vente["image"]["id"] == image

    async with SessionLocal() as db:
        await db.execute(text("UPDATE users SET profile_public = FALSE WHERE id = :u"),
                         {"u": test_user["id"]})
        await db.commit()
    carte = (await _cartes(client))[son]
    assert carte["sale"] is None and carte["artist"] is None and carte["pageUrl"] is None
