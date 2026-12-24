from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.jwt import get_current_user
from app.database import get_db
from app.models.user import User
from app.schemas.track import (
    DNARead,
    TrackCreate,
    TrackRead,
    TrackUpdate,
    TrackWithDNA,
)
from app.services.tracks import (
    MediaOwnershipError,
    PromptLinkInvalid,
    UniverseForbidden,
    create_track_with_dna,
    delete_track,
    get_user_tracks,
    patch_track,
)

router = APIRouter(prefix="/tracks", tags=["tracks"])


@router.post(
    "/",
    response_model=TrackWithDNA,
    status_code=status.HTTP_201_CREATED,
)
async def create(
    data: TrackCreate,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    # ── Gate "profil publié" (Étape 1) ────────────────────────────────────────
    # Cohérent avec le gate Flask /api/watt/tracks : un son ne se publie
    # qu'après la publication du profil sur /u/<slug>. Le flag est porté
    # par users.profile_public. 409 = intention-utilisateur non remplie
    # (pas un 400 validation, pas un 403 permissions).
    # Lot G (décision de Tom) : le profil devient public AUTOMATIQUEMENT au
    # premier son publié (l'étape « publier mon profil » était cachée et
    # bloquait). Seul prérequis restant : un nom d'artiste (sinon la page
    # publique n'a pas d'adresse) → 409, comme avant.
    # Lot M (décision de Tom) — un profil mis HORS LIGNE volontairement le
    # reste : publier un nouveau son ne le remet plus en vitrine. Seul le tout
    # premier son d'un compte publie le profil automatiquement.
    from sqlalchemy import exists, select as _select

    from app.models.track import Track as _Track

    deja_publie = bool((await db.execute(_select(exists().where(
        _Track.artist_id == current_user.id)))).scalar())
    profil_a_publier = not bool(getattr(current_user, "profile_public", False)) and not deja_publie
    if not bool(getattr(current_user, "profile_public", False)) and not (current_user.artist_name or "").strip():
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "error":    "profile_not_published",
                "message":  "Choisis d'abord ton nom d'artiste pour publier un son.",
                "redirect": "/u/me",
            },
        )
    try:
        track, dna = await create_track_with_dna(
            db, current_user, data, publier_profil=profil_a_publier
        )
    except UniverseForbidden as e:
        await db.rollback()
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e))
    except (MediaOwnershipError, PromptLinkInvalid) as e:
        # Lot A — fichier qui ne vient pas d'un envoi de ce compte, ou recette
        # d'un autre artiste : 422, rien n'est créé.
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(e),
        )
    except Exception:
        # 2026-06-09 — on ne fuite plus le détail d'exception au client
        # (sécurité + propreté). Le diagnostic passe désormais par le log
        # serveur structuré + la capture Sentry (DSN en env). Le client
        # reçoit un message générique.
        import logging
        logging.exception("create_track_with_dna failed")
        try:
            import sentry_sdk  # no-op si Sentry non initialisé (pas de DSN)
            sentry_sdk.capture_exception()
        except Exception:
            pass
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Échec de la création du son. Réessaie dans un instant.",
        )
    # Parrainage (mécanique 1) : 1er son posté = action qualifiante qui
    # débloque la récompense si l'utilisateur a été parrainé. Idempotent et
    # best-effort — un échec ici ne doit jamais casser la création de son.
    try:
        from app.services.referrals import maybe_reward_referral
        if await maybe_reward_referral(db, current_user.id):
            await db.commit()
    except Exception:
        await db.rollback()
    # Lot H — version d'écoute légère + original sous clé secrète, préparées
    # juste après la réponse (file durable : rejouée chaque jour si besoin).
    try:
        from app.services.fichiers_a_traiter import programmer, traiter_en_attente

        ids = await programmer(db, [track.r2_key or ""], "proteger_audio")
        if ids:
            await db.commit()
            background_tasks.add_task(traiter_en_attente, ids)
    except Exception:
        await db.rollback()
        import logging
        logging.getLogger(__name__).warning("protection audio non programmée", exc_info=True)
    return TrackWithDNA(
        track=TrackRead.model_validate(track),
        dna=DNARead.model_validate(dna),
    )


# Lot A (2026-10-07) — `GET /tracks/` (table entière, brouillons compris)
# supprimée : aucun écran ne l'appelait. Les listes publiques passent par
# /watt/tracks-recent, /watt/artists/{slug}, /watt/search… (filtrées).


@router.get("/me", response_model=list[TrackRead])
async def list_my_tracks(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    return await get_user_tracks(db, current_user)


@router.patch("/{track_id}", response_model=TrackRead)
async def update_track(
    track_id: UUID,
    payload: TrackUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Sprint 1 (2026-05-04) — PATCH partiel d'un track.

    Cas d'usage principal : workflow dashboard où on crée le track puis
    le prompt, puis on lie les 2 via PATCH { prompt_id }. Permet aussi
    de mettre à jour cover_url ou title sans recréer le track.

    Authz : track doit appartenir à l'utilisateur courant. 404
    indistingable si track inexistant ou pas owner (anti-énumération).
    """
    from app.services.tracks import BeatLinkInvalid

    # Étape 3 — fixer le prix d'un pack recette + beat = le mettre en vente →
    # seuil d'abonnés (seulement à la première mise en vente).
    if payload.pack_price_credits is not None:
        from app.models.track import Track
        from app.services.droit_de_vendre import exiger_droit_de_vendre
        courant = await db.get(Track, track_id)
        if courant is not None and courant.artist_id == current_user.id \
                and courant.pack_price_credits is None:
            await exiger_droit_de_vendre(db, current_user)

    try:
        track = await patch_track(
            db, track_id=track_id, user=current_user, payload=payload
        )
    except UniverseForbidden as e:
        await db.rollback()
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e))
    except (BeatLinkInvalid, PromptLinkInvalid, MediaOwnershipError) as e:
        await db.rollback()
        # C1 — beat_id fourni mais invalide (inexistant / pas un beat /
        # pas à l'artiste courant). 422 = payload sémantiquement invalide.
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(e),
        )
    if track is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Track not found",
        )
    return TrackRead.model_validate(track)


@router.delete("/{track_id}", status_code=status.HTTP_204_NO_CONTENT)
async def remove_track(
    track_id: UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Soft-delete d'un track appartenant à l'artiste connecté.

    - Le track disparaît des listings publics et du dashboard.
    - 404 si track inexistant, déjà supprimé, ou n'appartient pas à l'artiste.
    - Retourne 204 No Content (succès sans body).
    """
    track = await delete_track(
        db, track_id=track_id, user=current_user
    )
    if track is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Track not found",
        )
