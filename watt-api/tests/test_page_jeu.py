"""Page cachée du jeu (/jeu) : qui peut entrer, et cadre autorisé par la CSP."""
import pytest
from sqlalchemy import text

from app.config import settings
from app.core import securite
from app.database import SessionLocal

pytestmark = pytest.mark.asyncio(loop_scope="session")


async def _maj(user, **champs) -> None:
    async with SessionLocal() as db:
        for nom, valeur in champs.items():
            assert nom in ("is_admin", "email_verified")
            await db.execute(text(f"UPDATE users SET {nom} = :v WHERE id = :u"),  # noqa: S608
                             {"v": valeur, "u": user["id"]})
        await db.commit()


async def test_acces_reserve_aux_admins_et_aux_invites(client, test_user, auth_headers, monkeypatch):
    monkeypatch.setattr(settings, "JEU_URL", "https://jeu.example/index.html")
    assert (await client.get("/watt/jeu/acces")).status_code == 401
    assert (await client.get("/watt/jeu/acces", headers=auth_headers)).status_code == 404

    # Invité : seulement avec un email confirmé.
    monkeypatch.setattr(settings, "JEU_INVITES", f" autre@x.example, {test_user['email'].upper()} ")
    await _maj(test_user, email_verified=False)
    assert (await client.get("/watt/jeu/acces", headers=auth_headers)).status_code == 404
    await _maj(test_user, email_verified=True)
    r = await client.get("/watt/jeu/acces", headers=auth_headers)
    assert r.status_code == 200 and r.json() == {"url": "https://jeu.example/index.html"}

    monkeypatch.setattr(settings, "JEU_INVITES", "")
    await _maj(test_user, is_admin=True)
    assert (await client.get("/watt/jeu/acces", headers=auth_headers)).status_code == 200


async def test_page_cachee(client):
    r = await client.get("/jeu")
    assert r.status_code == 200
    assert 'content="noindex,nofollow"' in r.text
    # La barre de lecture ne doit pas jouer par-dessus la radio du jeu.
    assert 'src="/ui/player/mini-bar.js' not in r.text
    assert "/jeu" not in (await client.get("/sitemap.xml")).text


async def test_origine_du_cadre():
    assert securite._origine_jeu("https://jeu.example/a/b.html?x=1") == " https://jeu.example"
    assert securite._origine_jeu("") == "" and securite._origine_jeu("javascript:alert(1)") == ""
