"""Infos de vente des cartes du jeu WATT City (son, image, Œuvre).

Lecture seule. Le jeu n'a pas de circuit d'achat à lui : chaque offre donne
l'adresse d'achat EXISTANTE du site, qui revérifie prix, stock, propriétaire
et solde. Une offre absente (None) = rien à acheter, la carte s'écoute quand
même. Jamais de champ réservé à l'acheteur (texte de la recette, paroles,
original de l'image).
"""
from __future__ import annotations

from collections.abc import Sequence
from uuid import UUID

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.slug import derive_artist_slug
from app.models.prompt import Prompt
from app.models.track import Track
from app.models.unlocked_prompt import UnlockedPrompt
from app.models.user import User
from app.services.oeuvre_c4_purchase import oeuvre_bundle_price, remise_de


async def ventes_par_son(db: AsyncSession, track_ids: Sequence[UUID]) -> dict[str, dict]:
    """{id du son: {artist, pageUrl, sale}} pour les créateurs publics."""
    if not track_ids:
        return {}
    sons = (await db.execute(
        select(Track.id, Track.prompt_id, User)
        .join(User, User.id == Track.artist_id)
        .where(Track.id.in_(track_ids),
               User.profile_public.is_(True), User.is_banned.is_(False))
    )).all()
    recette_ids = [s.prompt_id for s in sons if s.prompt_id is not None]

    en_vente = (
        Prompt.is_published.is_(True),
        Prompt.is_deleted.is_(False),
        Prompt.taken_down_at.is_(None),
    )
    recettes = {p.id: p for p in (await db.execute(
        select(Prompt).where(
            Prompt.id.in_(recette_ids), Prompt.product_type == "recipe", *en_vente)
    )).scalars()}
    images = (await db.execute(
        select(Prompt).where(
            Prompt.product_type == "image", *en_vente,
            or_(Prompt.linked_track_id.in_(track_ids),
                Prompt.linked_prompt_id.in_(recette_ids)))
        .order_by(Prompt.created_at, Prompt.id)
    )).scalars().all()

    epuises = await _epuises(db, [*recettes.values(), *images])

    out: dict[str, dict] = {}
    for track_id, prompt_id, artiste in sons:
        recette = recettes.get(prompt_id)
        if recette is not None and recette.artist_id != artiste.id:
            recette = None
        # Même règle que l'achat groupé : la recette liée à l'image prime sur
        # celle du morceau, et les deux moitiés ont le même créateur.
        image = next((
            i for i in images if i.artist_id == artiste.id and (
                i.linked_prompt_id == prompt_id if i.linked_prompt_id is not None
                else i.linked_track_id == track_id)
        ), None)
        slug = derive_artist_slug(artiste)
        out[str(track_id)] = {
            "artist": {"name": artiste.artist_name or "", "slug": slug},
            "pageUrl": f"/o/{image.id}" if image is not None else f"/sons?son={track_id}",
            "sale": _offres(recette, image, epuises),
        }
    return out


async def _epuises(db: AsyncSession, prompts: Sequence[Prompt]) -> set[UUID]:
    limites = {p.id: p.max_supply for p in prompts if p.max_supply is not None}
    if not limites:
        return set()
    vendus = (await db.execute(
        select(UnlockedPrompt.prompt_id, func.count(UnlockedPrompt.id))
        .where(UnlockedPrompt.prompt_id.in_(limites))
        .group_by(UnlockedPrompt.prompt_id)
    )).all()
    return {pid for pid, n in vendus if n >= limites[pid]}


def _offres(recette: Prompt | None, image: Prompt | None, epuises: set[UUID]) -> dict | None:
    if recette is not None and recette.id in epuises:
        recette = None
    if image is not None and image.id in epuises:
        image = None
    if recette is None and image is None:
        return None

    def unite(p: Prompt | None) -> dict | None:
        if p is None:
            return None
        return {"id": str(p.id), "price": p.price_credits,
                "buyUrl": f"/unlocks/prompts/{p.id}"}

    offre_image = unite(image)
    if image is not None:
        offre_image["previewUrl"] = (
            f"/watt/images/{image.preview_r2_key}" if image.preview_r2_key else "")

    oeuvre = None
    if recette is not None and image is not None:
        prix, _, _ = oeuvre_bundle_price(
            recette.price_credits, image.price_credits, remise_de(image))
        oeuvre = {"id": str(image.id), "price": prix,
                  "fullPrice": recette.price_credits + image.price_credits,
                  "buyUrl": f"/watt/oeuvres/{image.id}/acheter"}
    return {"recipe": unite(recette), "image": offre_image, "oeuvre": oeuvre}
