"""
Router de compatibilité WATT.

Expose des endpoints qui répondent dans la forme EXACTE attendue par le JS
front existant (watt.js, dashboard.js, artiste.js, ui/hub, ui/panels).
Objectif : pouvoir basculer les `fetch()` du site Flask vers FastAPI sans
changer une ligne de logique UI côté navigateur.

Les endpoints ici sont tous préfixés `/watt/` et vivent en parallèle des
routes "modernes" du reste de l'API (/tracks, /users, /marketplace, etc.).
À terme, quand le front aura été refait en profondeur (pages ADN,
marketplace, library), ce router pourra être supprimé.
"""
from __future__ import annotations

import re
import unicodedata
from typing import Optional

import asyncio
import re as _re_slug
import uuid as _uuid_module

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, Response, UploadFile, status
from fastapi.responses import RedirectResponse, StreamingResponse
from fastapi.security import OAuth2PasswordBearer
from sqlalchemy import desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.dependencies import is_admin_user
from app.auth.jwt import decode_access_token, get_current_user
from app.config import settings
from app.core.launch import require_launch_item
from app.core.fichiers import (
    lire_fichier_borne,
    max_octets,
    mime_pour,
    verifier_audio,
    verifier_image,
    verifier_video,
)
from app.core.ratelimit import LIMIT_UPLOAD, limiter
from app.database import get_db
from app.models.adn import Adn
from app.models.playlist import Playlist, PlaylistTrack
from app.models.prompt import Prompt
from app.models.track import Track
from app.models.user import User
from app.models.user_follow import UserFollow
from app.models.visual_adn import VisualAdn
from app.models.voice import Voice


router = APIRouter(prefix="/watt", tags=["watt-compat"])


# ──────────────────────────────────────────────────────────────────────────
# Stream proxy R2 — bypass CORS pour permettre le play des audio R2 depuis
# le frontend Railway. Same-origin = aucun problème CORS / CSP / mixed
# content. 2026-05-05 — fix audio injouable bout-en-bout.
# ──────────────────────────────────────────────────────────────────────────

_AUDIO_MIME_BY_EXT = {
    "mp3":  "audio/mpeg",
    "wav":  "audio/wav",
    "m4a":  "audio/mp4",
    "ogg":  "audio/ogg",
    "flac": "audio/flac",
    "aac":  "audio/aac",
    # S-05 (2026-09-02) — accepté à l'upload (app.core.fichiers.detecter_audio) : doit rester
    # streamable maintenant que ce dict sert de liste blanche.
    "webm": "audio/webm",
}


@router.get("/stream/{key:path}")
async def stream_r2_audio(
    key: str, db: AsyncSession = Depends(get_db), acces: Optional[str] = None,
):
    """
    Sert un fichier audio R2 par sa clé.

    Lot E (2026-10-09) : après les contrôles d'accès, répond par une
    redirection 302 vers l'objet R2 public (lecture partielle « Range »
    gérée par R2 — indispensable sur iPhone). Le proxy en streaming ne reste
    qu'en repli quand aucun domaine public n'est configuré (dev local).

    Historique : ce proxy same-origin avait été posé le 2026-05-05 quand le
    <audio> refusait l'URL R2 directe ; les objets sont depuis envoyés avec
    leur vrai Content-Type (app.core.fichiers.mime_pour) et la CSP autorise
    les médias https (media-src), ce qui rend la redirection sûre.
    """
    # SÉCURITÉ (Phase 0 lancement, 2026-07-25) : ce proxy audio streamait
    # N'IMPORTE quelle clé du bucket → il servait aussi les IMAGES ORIGINALES
    # payantes (`images/originals/…`) sans achat (contournement du paywall).
    # Un proxy AUDIO n'a jamais de raison légitime de servir des objets image :
    # on refuse toute clé du domaine image. Les images publiques passent par
    # /watt/images (serve_image, gaté + redirigé vers l'objet public) ; les
    # originales payantes par /images/{id}/download (gaté sur la possession).
    # Lot G — clé ambiguë (« .. », « // », « . »…) refusée avant tout
    # contrôle (services/media_ownership.py::cle_sure).
    from app.services.media_ownership import cle_sure

    if not cle_sure(key):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Ressource introuvable.",
        )
    _k = key.lower()
    if _k.startswith("images/"):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Ressource introuvable.",
        )

    # S-05 sécurité (2026-09-02) — liste blanche d'extensions : le proxy
    # audio ne sert QUE des clés dont l'extension est un format audio connu
    # (_AUDIO_MIME_BY_EXT). Bloque .png/.jpg/.webp/.json/… quel que soit le
    # préfixe (plus robuste que le seul refus `images/`) et les clés sans
    # extension. Évalué AVANT la config R2 → 404 déterministe.
    ext = _k.rsplit(".", 1)[-1] if "." in _k else ""
    if ext not in _AUDIO_MIME_BY_EXT:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Ressource introuvable.",
        )

    # Lot A (E3) — un son supprimé par son créateur ou retiré par la
    # modération ne s'écoute plus, même par sa clé. Refus si la clé n'est
    # portée QUE par des sons retirés (une clé qu'aucun son ne référence —
    # univers officiels, voix, vidéos de playlist — reste servie).
    # Parcours V1 — exception pour les ACHETEURS : un son supprimé par son
    # créateur reste écoutable avec l'adresse signée de leur bibliothèque
    # (app.services.acces_audio). Un son retiré par la modération, jamais.
    # Lot H — l'ORIGINAL d'un son protégé ne s'écoute jamais : seule sa
    # version d'écoute est publique (le téléchargement des acheteurs lit
    # l'original côté serveur).
    if await _cle_originale_protegee(db, key):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Ressource introuvable.",
        )

    if await _key_only_on_removed_tracks(db, key):
        from app.services.acces_audio import verifier

        if not (verifier(key.lstrip("/"), acces)
                and not await _key_on_moderated_track(db, key)):
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Ressource introuvable.",
            )

    # Lot E (2026-10-09) — REDIRECTION 302 vers l'objet R2 public, au lieu de
    # streamer le fichier à travers le serveur. Raisons :
    #   • lecture partielle (« Range ») : Safari sur iPhone exige des réponses
    #     206 pour lire un son et avancer dedans ; R2 les gère nativement, ce
    #     proxy ne les gérait pas ;
    #   • tenue en charge : un worker ne reste plus occupé pendant toute la
    #     durée d'un téléchargement audio, et la bande passante sort de R2.
    # Les contrôles ci-dessus (liste blanche d'extensions, refus des clés
    # image, son supprimé ou retiré) restent faits AVANT la redirection : un
    # son retiré ne redirige jamais. La réponse 302 n'est pas mise en cache
    # (no-store) pour qu'un retrait prenne effet immédiatement.
    # Rien de nouveau n'est exposé : le bucket est déjà public (même domaine
    # que les audio_url stockés et que /watt/images).
    public_base = settings.effective_r2_public_base_url
    if public_base:
        from urllib.parse import quote

        return RedirectResponse(
            url=f"{public_base}/{quote(key.lstrip('/'), safe='/')}",
            status_code=status.HTTP_302_FOUND,
            headers={"Cache-Control": "no-store"},
        )

    # Repli (dev local sans domaine public) : ancien proxy, sans Range.
    from app.services.r2 import flux_objet, ouvrir_objet

    obj = await ouvrir_objet(key)

    # MIME via extension (déjà validée par la liste blanche ci-dessus). Le
    # content-type R2 lui-même est parfois application/octet-stream — on
    # l'ignore et on force le bon type, sinon Chrome refuse le play.
    mime = _AUDIO_MIME_BY_EXT[ext]

    headers = {}
    content_length = obj.get("ContentLength")
    if content_length:
        headers["Content-Length"] = str(content_length)
    # S-05 : `private` pour qu'aucun cache partagé ne conserve l'objet ;
    # `inline` pour que le navigateur lise plutôt qu'il ne télécharge.
    headers["Cache-Control"] = "private, max-age=3600"
    headers["Content-Disposition"] = "inline"

    return StreamingResponse(
        flux_objet(obj),
        media_type=mime,
        headers=headers,
    )


async def _cle_originale_protegee(db: AsyncSession, key: str) -> bool:
    """True si la clé est l'ORIGINAL d'un son qui a une version d'écoute."""
    k = key.lstrip("/")
    return (await db.execute(
        select(Track.id).where(Track.r2_key == k, Track.apercu_key.is_not(None)).limit(1)
    )).scalar_one_or_none() is not None


async def _key_only_on_removed_tracks(db: AsyncSession, key: str) -> bool:
    """True si des sons portent cette clé audio et qu'AUCUN n'est visible."""
    from sqlalchemy import or_ as _or

    from app.services.tracks import visible_track_clause

    k = key.lstrip("/")
    porte = _or(Track.r2_key == k, Track.apercu_key == k, Track.audio_url == f"/watt/stream/{k}")
    total, visibles = (await db.execute(
        select(
            func.count(Track.id),
            func.count(Track.id).filter(visible_track_clause()),
        ).where(porte)
    )).one()
    return int(total or 0) > 0 and int(visibles or 0) == 0


async def _key_on_moderated_track(db: AsyncSession, key: str) -> bool:
    """True si un son portant cette clé a été retiré par la modération."""
    from sqlalchemy import or_ as _or

    k = key.lstrip("/")
    porte = _or(Track.r2_key == k, Track.apercu_key == k, Track.audio_url == f"/watt/stream/{k}")
    return (await db.execute(
        select(Track.id).where(porte, Track.taken_down_at.is_not(None)).limit(1)
    )).scalar_one_or_none() is not None


def _visible():
    """Lot A (E3) — raccourci : son ni supprimé ni retiré (listes publiques).
    Parcours V1 : ni masqué par son créateur (« Mes Œuvres »)."""
    from app.services.tracks import public_track_clause

    return public_track_clause()


# ──────────────────────────────────────────────────────────────────────────
# Helpers
# ──────────────────────────────────────────────────────────────────────────

UNIVERSES_META = {
    "sunset-lover": {
        "label": "SUNSET LOVER",
        "folder": "SUNSET LOVER",
        "r2_folder": "SUNSET LOVER",
        "theme": "sunset-lover",
    },
    "jungle-osmose": {
        "label": "JUNGLE OSMOSE",
        "folder": "JUNGLE OSMOSE",
        "r2_folder": "JUNGLE OSMOSE",
        "theme": "jungle-osmose",
    },
    "night-city": {
        "label": "NIGHT CITY",
        "folder": "NIGHT CITY",
        "r2_folder": "NIGHT CITY",
        "theme": "night-city",
    },
    # 2026-07-01 — HIT MIX retiré de l'affichage : pas d'identité (fourre-tout).
    # Les données restent en base (tracks universe='hit-mix') → réactivable en
    # ré-ajoutant cette entrée. Reviendra plus tard en playlist « voix de Smyle ».
    # "hit-mix": {
    #     "label": "HIT MIX", "folder": "HIT MIX",
    #     "r2_folder": "HIT MIX", "theme": "hit-mix",
    # },
}


def _slugify(name: str) -> str:
    """Port du _slugify Flask (models.py) pour dériver un slug stable."""
    s = unicodedata.normalize("NFD", name or "")
    s = s.encode("ascii", "ignore").decode()
    s = s.lower()
    s = re.sub(r"[^a-z0-9\s-]", "", s)
    s = s.strip()
    s = re.sub(r"[\s-]+", "-", s)
    return s[:80]


def _derive_artist_slug(user: User) -> str:
    """
    Slug public d'un artiste.

    - User-univers (email '<slug>@smyleplay.local')  → slug = <slug>
    - Autre user                                      → slug = slugify(artist_name)
    - Sans nom d'artiste (Lot I, RGPD)                → `membre-<8 car. de l'id>`.
      Avant, c'était le début de son email (« jean.dupont ») : fuite de
      données personnelles sur les pages publiques.
    """
    from app.core.slug import derive_artist_slug

    return derive_artist_slug(user)


def _adn_public_teaser(adn) -> dict:
    """
    S-04 sécurité (2026-09-02) — gate du génome ADN, source unique.

    Le contenu vendu d'un ADN (description = génome, usage_guide,
    example_outputs) n'est JAMAIS exposé sur une surface publique : seuls
    la longueur et des booléens de présence le sont (même règle que la page
    artiste depuis le 2026-05-13). Le contenu complet ne sort que par
    /me/library/adns (possession vérifiée). Utilisé par la page artiste
    et /watt/adns/{slug}.
    """
    return {
        "characterCount":    len(adn.description or ""),
        "hasUsageGuide":     bool(adn.usage_guide),
        "hasExampleOutputs": bool(adn.example_outputs),
    }


def _build_stream_url(track: Track) -> str:
    """
    Construit l'URL streamable côté frontend.

    Stratégie 2026-05-05 (révisée) :

      1. Si on a un audio_url valide → on le retourne tel quel (URL R2
         publique pub-XXX.r2.dev qui marche déjà côté browser quand
         configurée correctement). C'est le cas par défaut le plus
         fréquent pour les nouveaux uploads.

      2. Si pas d'audio_url mais on a une r2_key + le service R2
         backend est configuré (secrets dispos) → on génère l'URL
         proxy /watt/stream/<key> qui streame le fichier same-origin.

      3. Si ni l'un ni l'autre → URL vide, le frontend affichera
         "Audio en cours de traitement".

    Le proxy en option 2 est un fallback pour les cas où l'URL R2
    publique n'a pas été stockée correctement au moment de l'upload.
    Il évite de servir une URL morte si la r2_key existe.

    Avant ce fix : on retournait TOUJOURS le proxy si r2_key existait,
    ce qui retournait 503 quand R2 n'était pas configuré côté Railway
    → audio cassé partout. Maintenant on privilégie l'URL R2 directe
    déjà connue.
    """
    # Lot H — version d'écoute publique en priorité.
    if getattr(track, "apercu_key", None):
        from app.services.apercu_audio import url_ecoute

        return url_ecoute(track.apercu_key)
    if track.audio_url:
        return track.audio_url
    if track.r2_key:
        # Fallback proxy seulement si on a la clé sans URL — évite 503.
        # Import local pour éviter de tirer boto3 si pas utilisé.
        try:
            from app.services.r2 import is_configured
            if is_configured():
                return f"/watt/stream/{track.r2_key}"
        except Exception:
            pass
    return ""


def _track_to_flask_dict(track: Track, artist: Optional[User] = None) -> dict:
    """
    Convertit un Track FastAPI vers la forme attendue par le JS Flask.

    Flask track.to_dict() :
      {id, name, genre, streamUrl, plays, uploadedAt, date}
      (S-05, 2026-09-02 : `r2Key` retiré — clé de stockage interne, aucun
      consommateur front ; streamUrl suffit à l'écoute.)

    Sprint 1 enrichi (2026-05-04) :
      - coverUrl : URL R2 de la pochette (NULL = fallback couleur côté UI)
      - promptId : lien vers le prompt vendable (NULL = track écoutable
        seulement, pas achetable). Le détail du prompt (title, price,
        platform, etc.) est récupéré via le payload artist.prompts —
        promptId sert de pointeur pour matcher track ↔ prompt côté front.
    """
    public_id = track.legacy_id or str(track.id)
    uploaded_ms = int(track.created_at.timestamp() * 1000) if track.created_at else 0
    date_fr = track.created_at.strftime("%-d %b") if track.created_at else ""

    out = {
        "id":         public_id,
        "name":       track.title,
        "genre":      "",  # pas de genre par track dans le modèle FastAPI — vide pour compat
        "streamUrl":  _build_stream_url(track),
        "plays":      track.plays or 0,
        "uploadedAt": uploaded_ms,
        "date":       date_fr,
        # Sprint 1 — pivot écoute
        "coverUrl":   track.cover_url or "",
        "color":      track.color or "",
        "trackUuid":         str(track.id),  # UUID réel — utilisé par /playlists/{id}/tracks
        "promptId":          str(track.prompt_id) if track.prompt_id else None,
        # Carte ID enrichie : mood/tags + plateforme IA d'origine, affichés
        # sur la carte avant achat (migrations 0038 + 0048).
        "tags":              track.tags or "",
        "platform":          track.platform or "",
        # Prix de la recette liée — injecté a posteriori par les endpoints
        # qui font un batch query sur Prompt (tracks-recent, /watt/artists).
        # Vaut None si la track n'a pas de prompt ou si non encore injecté.
        "promptPriceCredits": None,
        # C2 — drapeau beat (étagère /beats) + BPM pour les cards.
        "isBeat":            bool(track.is_beat or track.beat_id),
        "bpm":               track.bpm,
    }
    if artist is not None:
        out["artistName"] = artist.artist_name or ""
        out["artistSlug"] = _derive_artist_slug(artist)
    return out


async def _enrich_tracks_dualite(db: AsyncSession, tracks_out: list, rows: list) -> None:
    """
    DUALITÉ ADN (chantier B, 2026-07-01) — enrichit chaque track dict avec :

      - adnMusique : {"has": bool, "price": int|None}
          L'artiste a-t-il un ADN MUSICAL publié (Adn, sommet de la pyramide
          sonore, 1 par artiste) ? price = son price_credits.
      - adnVisuel  : {"has": bool, "price": int|None}
          L'artiste a-t-il un ADN VISUEL publié (VisualAdn, sommet de la
          pyramide visuelle, 1 par artiste) ? price = son price_credits.
      - playlistTag : {"playlistId", "playlistTitle", "playlistColor"}
          Première playlist PUBLIQUE contenant ce son (tag univers cliquable).
          Les playlists publiques ne contiennent que les sons de leur owner
          (invariant modèle) → filtrer visibility='public' suffit à garantir
          que le tag pointe bien vers une playlist de l'artiste du son.

    `tracks_out` et `rows` sont parallèles : tracks_out[i] provient de rows[i]
    = (Track, User). On zippe pour réinjecter sans re-requêter.

    Design badges (front) : ces champs alimentent 2 badges d'angle sur la card
    (musique haut-gauche, visuel haut-droite). Dégradé gracieux mono-artiste :
    si un seul ADN existe, l'autre badge devient une INVITATION (face manquante).
    """
    if not tracks_out:
        return

    artist_ids = {a.id for _, a in rows}
    track_ids = [t.id for t, _ in rows]

    music_adn: dict = {}
    visual_adn: dict = {}
    if artist_ids:
        m_rows = (await db.execute(
            select(Adn.artist_id, Adn.price_credits).where(
                Adn.artist_id.in_(artist_ids),
                Adn.is_published.is_(True),
                Adn.is_deleted.is_(False),
            )
        )).all()
        music_adn = {r.artist_id: r.price_credits for r in m_rows}

        v_rows = (await db.execute(
            select(VisualAdn.artist_id, VisualAdn.price_credits).where(
                VisualAdn.artist_id.in_(artist_ids),
                VisualAdn.is_published.is_(True),
                VisualAdn.is_deleted.is_(False),
            )
        )).all()
        visual_adn = {r.artist_id: r.price_credits for r in v_rows}

    playlist_by_track: dict = {}
    if track_ids:
        p_rows = (await db.execute(
            select(
                PlaylistTrack.track_id,
                Playlist.id.label("pl_id"),
                Playlist.title.label("pl_title"),
                Playlist.color.label("pl_color"),
            )
            .join(Playlist, Playlist.id == PlaylistTrack.playlist_id)
            .where(
                PlaylistTrack.track_id.in_(track_ids),
                Playlist.visibility == "public",
            )
            .order_by(PlaylistTrack.added_at)
        )).all()
        for r in p_rows:
            if r.track_id not in playlist_by_track:
                playlist_by_track[r.track_id] = {
                    "playlistId":    str(r.pl_id),
                    "playlistTitle": r.pl_title or "",
                    "playlistColor": r.pl_color or "",
                }

    for (t, a), td in zip(rows, tracks_out):
        td["adnMusique"] = {
            "has":   a.id in music_adn,
            "price": music_adn.get(a.id),
        }
        td["adnVisuel"] = {
            "has":   a.id in visual_adn,
            "price": visual_adn.get(a.id),
        }
        pl = playlist_by_track.get(t.id)
        if pl:
            td["playlistTag"] = pl


async def _count_tracks_for_artist(db: AsyncSession, artist_id) -> int:
    stmt = select(func.count(Track.id)).where(Track.artist_id == artist_id, _visible())
    return int((await db.execute(stmt)).scalar() or 0)


async def _sum_plays_for_artist(db: AsyncSession, artist_id) -> int:
    stmt = select(func.coalesce(func.sum(Track.plays), 0)).where(
        Track.artist_id == artist_id, _visible()
    )
    return int((await db.execute(stmt)).scalar() or 0)


# ──────────────────────────────────────────────────────────────────────────
# JWT optionnel — renvoie None si pas connecté (au lieu de 401)
# ──────────────────────────────────────────────────────────────────────────

_optional_oauth = OAuth2PasswordBearer(tokenUrl="/auth/login", auto_error=False)


async def _optional_current_user(
    token: str | None = Depends(_optional_oauth),
    db: AsyncSession = Depends(get_db),
) -> User | None:
    """Viewer optionnel — LECTURE seulement (Lot A, M1).

    Mêmes contrôles que get_current_user (version de jeton, compte suspendu)
    mais None au lieu d'une erreur. Toute écriture utilise get_current_user.
    """
    from app.auth.jwt import resolve_optional_user

    return await resolve_optional_user(db, token)


# ──────────────────────────────────────────────────────────────────────────
# Endpoints
# ──────────────────────────────────────────────────────────────────────────

@router.get("/tracks-catalog")
async def tracks_catalog(db: AsyncSession = Depends(get_db)) -> dict:
    """Catalogue des univers officiels — Lot G : cache court (45 s) en
    mémoire, la réponse ne dépend pas du visiteur."""
    from app.core.cache_court import cache_accueil

    return await cache_accueil.obtenir("tracks-catalog", lambda: _tracks_catalog(db))


async def _tracks_catalog(db: AsyncSession) -> dict:
    """
    Équivalent direct de `GET /tracks.json` côté Flask.

    Renvoie le catalogue complet WATT groupé par univers, dans la forme
    exacte du fichier tracks.json historique :
      {
        "sunset-lover": {
           "label": "SUNSET LOVER",
           "folder": "SUNSET LOVER",
           "r2_folder": "SUNSET LOVER",
           "theme": "sunset-lover",
           "tracks": [{id, file, name, duration, url}, ...]
        },
        ...
      }
    """
    stmt = (
        select(Track)
        .where(Track.universe.is_not(None), _visible())
        .order_by(Track.universe, Track.title)
    )
    tracks = (await db.execute(stmt)).scalars().all()

    out: dict = {}
    for slug, meta in UNIVERSES_META.items():
        out[slug] = {**meta, "tracks": []}

    for t in tracks:
        univ_slug = t.universe
        if univ_slug not in out:
            continue
        out[univ_slug]["tracks"].append({
            "id":        t.legacy_id or str(t.id),
            "trackUuid": str(t.id),           # UUID réel pour wishlist/playlist
            # Lot H : jamais la clé de l'original d'un son protégé.
            "file":      ((t.apercu_key or t.r2_key or "").split("/", 1)[-1]),
            "name":      t.title,
            "duration":  t.duration_seconds,
            "url":       _build_stream_url(t),
            # 2026-07-01 — pochette du son (posée via /tracks PATCH cover_url).
            # Sans ce champ, les playlists officielles n'affichaient jamais les
            # covers (le front lit track.cover_url dans loadTrack / mini-bar).
            "cover_url": t.cover_url or "",
            "coverUrl":  t.cover_url or "",   # alias camelCase (parité front)
        })
    return out


@router.get("/jeu/catalogue")
async def catalogue_jeu(
    request: Request, response: Response, db: AsyncSession = Depends(get_db),
) -> dict:
    """Catalogue du jeu WATT City : un son visible d'un monde officiel = une carte.

    Lecture seule et publique, mêmes sons que /watt/tracks-catalog. `id` est
    l'identifiant permanent du son : le jeu garde l'`id` et relit `listenUrl`
    à chaque partie, car l'adresse d'écoute peut changer (Lot H).
    `rarity` reste null tant que les niveaux de rareté ne sont pas décidés.

    `sale` = ce qui s'achète depuis la carte (recette, image, Œuvre) au prix
    public, ou null. L'achat passe par les routes du site (`buyUrl`), avec le
    compte WATT du joueur ; le prix réel y est recalculé.
    """
    from app.core.cache_court import cache_accueil
    from app.services.jeu_catalogue import ventes_par_son

    catalogue = await cache_accueil.obtenir("tracks-catalog", lambda: _tracks_catalog(db))
    ids = [_uuid_module.UUID(t["trackUuid"]) for m in catalogue.values() for t in m["tracks"]]
    ventes = await cache_accueil.obtenir("jeu-ventes", lambda: ventes_par_son(db, ids))

    # Le jeu est ouvert depuis une autre adresse que le site. Réponse publique,
    # sans donnée de compte : toute origine peut la lire (sans identifiants).
    response.headers["Access-Control-Allow-Origin"] = "*"
    response.headers["Cache-Control"] = "public, max-age=60"

    base = (settings.PUBLIC_BASE_URL or str(request.base_url)).rstrip("/")

    def absolue(url: str) -> str:
        return f"{base}{url}" if url.startswith("/") else url

    worlds = []
    cards = []
    for slug, monde in catalogue.items():
        worlds.append({"id": slug, "name": monde["label"], "count": len(monde["tracks"])})
        for t in monde["tracks"]:
            vente = ventes.get(t["trackUuid"], {})
            cards.append({
                "id":        t["trackUuid"],
                "title":     t["name"],
                "world":     slug,
                "duration":  t["duration"],
                "coverUrl":  absolue(t["cover_url"]),
                "listenUrl": absolue(t["url"]),
                "rarity":    None,
                "artist":    vente.get("artist"),
                "pageUrl":   absolue(vente["pageUrl"]) if vente else None,
                "sale":      vente.get("sale"),
            })
    return {"version": 1, "worlds": worlds, "cards": cards}


@router.get("/jeu/acces")
async def acces_jeu(current_user: User = Depends(get_current_user)) -> dict:
    """Adresse du jeu pour un compte autorisé, sinon 404. Autorisés : les
    admins, et les invités (JEU_INVITES) dont l'email est confirmé, pour que
    personne n'entre en s'inscrivant avec l'adresse d'un invité."""
    invite = (current_user.email_verified
              and (current_user.email or "").lower() in settings.jeu_invites_set)
    if not (is_admin_user(current_user) or invite):
        raise HTTPException(status_code=404, detail="Page introuvable")
    return {"url": settings.JEU_URL or None}


@router.get("/artists")
async def list_artists(db: AsyncSession = Depends(get_db)) -> dict:
    """Artistes publics — Lot G : cache court (45 s) en mémoire, la réponse
    ne dépend pas du visiteur."""
    from app.core.cache_court import cache_accueil

    return await cache_accueil.obtenir("artists", lambda: _list_artists(db))


async def _list_artists(db: AsyncSession) -> dict:
    """
    Équivalent de `GET /api/artists`.
    Renvoie {'artists': [...]} triés par total de plays décroissant.

    Chantier 1 : seuls les profils `profile_public = TRUE` sont renvoyés.
    Tant qu'aucun artiste n'a publié, la liste est vide — le hub principal
    affiche alors son empty state ("Bientôt des profils ici"). C'est la
    sémantique attendue : pas de fuite de comptes brouillons / privés.
    """
    # Sous-requête : pour chaque artist_id, somme des plays + nb de tracks
    subq = (
        select(
            Track.artist_id.label("aid"),
            func.coalesce(func.sum(Track.plays), 0).label("total_plays"),
            func.count(Track.id).label("track_count"),
        )
        .where(_visible())
        .group_by(Track.artist_id)
        .subquery()
    )

    # Sous-requête : pour chaque artist_id, nombre d'abonnés
    followers_subq = (
        select(
            UserFollow.followee_id.label("uid"),
            func.count(UserFollow.id).label("followers_count"),
        )
        .group_by(UserFollow.followee_id)
        .subquery()
    )

    stmt = (
        select(
            User,
            subq.c.total_plays,
            subq.c.track_count,
            followers_subq.c.followers_count,
        )
        # P1-B9 (2026-04-28) : OUTER JOIN sur la sous-requête tracks pour
        # que les artistes publiés sans track (vendent uniquement ADN /
        # voix / prompts) apparaissent quand même dans la marketplace.
        # Avant : INNER JOIN excluait silencieusement les profils sans
        # track — bug constaté sur compte officiel Smyle (4 playlists
        # historiques retirées) et sur tout compte fraîchement créé.
        # `total_plays` et `track_count` sont déjà protégés par `or 0`
        # plus bas, donc le fallback NULL est géré côté Python.
        .outerjoin(subq, User.id == subq.c.aid)
        .outerjoin(followers_subq, User.id == followers_subq.c.uid)
        .where(User.profile_public.is_(True))
        # Phase 2 refonte marketplace : le compte officiel Smyle reste
        # toujours en tête de liste, puis tri par plays décroissants.
        .order_by(
            desc(User.is_official),
            desc(subq.c.total_plays),
            desc(User.created_at),
        )
        .limit(50)
    )
    rows = (await db.execute(stmt)).all()

    artists = []
    for user, total_plays, track_count, followers_count in rows:
        artists.append({
            "id":             str(user.id),
            "userId":         str(user.id),
            "slug":           _derive_artist_slug(user),
            "artistName":     user.artist_name or "",
            "genre":          user.genre or "",
            "bio":            user.bio or "",
            "city":           user.city or "",
            # On garde avatarColor pour la compat du JS existant, ET on expose
            # brandColor qui est le nom "canonique" attendu par la refonte.
            "avatarColor":    user.brand_color or "",
            "brandColor":     user.brand_color or "",
            "soundcloud":     user.soundcloud or "",
            "instagram":      user.instagram or "",
            "youtube":        user.youtube or "",
            "plays":          int(total_plays or 0),
            "trackCount":     int(track_count or 0),
            "followersCount": int(followers_count or 0),
            "profilePublic":  True,
            # Phase 2 refonte marketplace : flag officiel Smyle. Le front
            # l'utilise pour afficher le checkmark coloré de confiance.
            "isOfficial":     bool(user.is_official),
            # Page /artistes (2026-06-11) — chips CONNECT inline : le front
            # filtre par rôles (casquettes migration 0018). + avatarUrl que
            # la card lisait déjà sans jamais le recevoir.
            "roles":          list(user.roles) if user.roles else [],
            "avatarUrl":      user.avatar_url or "",
            "created_at":     user.created_at.isoformat() if user.created_at else None,
        })

    # Enrichissement : ADN publié de chaque artiste (pour badge 🧬 marketplace)
    # Une seule requête groupée plutôt que N requêtes par artiste.
    artist_ids = [a["userId"] for a in artists]
    if artist_ids:
        from app.models.adn import Adn as _Adn
        adn_rows = (await db.execute(
            select(_Adn.artist_id, _Adn.id, _Adn.price_credits)
            .where(
                _Adn.artist_id.in_(artist_ids),
                _Adn.is_published.is_(True),
                _Adn.is_deleted.is_(False),
            )
        )).all()
        adn_by_artist = {str(r.artist_id): {"adnId": str(r.id), "adnPrice": r.price_credits} for r in adn_rows}
        for a in artists:
            adn_info = adn_by_artist.get(a["userId"])
            a["artistAdnId"]    = adn_info["adnId"]    if adn_info else None
            a["artistAdnPrice"] = adn_info["adnPrice"] if adn_info else None

        # Enrichissement ADN VISUEL (badge marketplace, mirror ADN musical).
        from app.models.visual_adn import VisualAdn as _VisualAdn
        v_rows = (await db.execute(
            select(_VisualAdn.artist_id, _VisualAdn.id, _VisualAdn.price_credits)
            .where(
                _VisualAdn.artist_id.in_(artist_ids),
                _VisualAdn.is_published.is_(True),
                _VisualAdn.is_deleted.is_(False),
            )
        )).all()
        visual_adn_by_artist = {
            str(r.artist_id): {"id": str(r.id), "price": r.price_credits}
            for r in v_rows
        }
        for a in artists:
            v_info = visual_adn_by_artist.get(a["userId"])
            a["artistVisualAdnId"]    = v_info["id"]    if v_info else None
            a["artistVisualAdnPrice"] = v_info["price"] if v_info else None

    return {"artists": artists}


async def build_artist_detail_payload(
    db: AsyncSession,
    target: User,
    slug: str,
    viewer: User | None,
) -> dict:
    """
    Construit le payload "artist" complet consommé par `/u/<slug>` (mode
    owner ET mode visiteur) et par les endpoints publish/unpublish dans
    follows.py.

    Isolé en helper pour garantir que les deux routes (GET détail + POST
    publish/unpublish) servent strictement la même shape au front. Sans
    ça, le front doit faire un 2e appel après publish pour re-synchroniser,
    et on a vu que ça casse (symptôme "l'interface revient à création").

    `viewer` détermine :
      - `isSelf`           : viewer.id == target.id
      - `isFollowing`      : présence d'un UserFollow (follower=viewer, followee=target)
    Passer `viewer=target` (cas publish/unpublish) donne `isSelf=True`.
    """
    is_self = viewer is not None and viewer.id == target.id

    # Tracks de l'artiste
    # Lot A (E3) : ni les sons supprimés ni les sons retirés par la
    # modération — même pour le créateur (ils ont quitté son profil).
    stmt_tracks = (
        select(Track)
        .where(Track.artist_id == target.id, _visible())
        .order_by(desc(Track.created_at))
        .limit(200)
    )
    tracks = (await db.execute(stmt_tracks)).scalars().all()
    total_plays = sum(t.plays or 0 for t in tracks)

    # Batch query — playlist publique de rattachement pour chaque track.
    # On ne prend que les playlists publiques de l'artiste. Si un track
    # appartient à plusieurs playlists, on prend la première (added_at ASC).
    playlist_by_track: dict = {}
    if tracks:
        track_ids = [t.id for t in tracks]
        pt_stmt = (
            select(
                PlaylistTrack.track_id,
                Playlist.id.label("pl_id"),
                Playlist.title.label("pl_title"),
                Playlist.color.label("pl_color"),
            )
            .join(Playlist, Playlist.id == PlaylistTrack.playlist_id)
            .where(
                PlaylistTrack.track_id.in_(track_ids)
                & (Playlist.owner_id == target.id)
                & (Playlist.visibility == "public")
            )
            .order_by(PlaylistTrack.added_at)
        )
        for row in (await db.execute(pt_stmt)).all():
            if row.track_id not in playlist_by_track:
                playlist_by_track[row.track_id] = {
                    "playlistId":    str(row.pl_id),
                    "playlistTitle": row.pl_title or "",
                    "playlistColor": row.pl_color or "",
                }

    # Rank = nombre d'artistes qui ont strictement plus de plays, +1
    rank_subq = (
        select(
            Track.artist_id,
            func.coalesce(func.sum(Track.plays), 0).label("tp"),
        )
        .where(_visible())
        .group_by(Track.artist_id)
        .subquery()
    )
    stmt_rank = select(func.count()).select_from(rank_subq).where(
        rank_subq.c.tp > total_plays
    )
    rank = int((await db.execute(stmt_rank)).scalar() or 0) + 1

    # Compteurs follow
    followers_count = int(
        (await db.execute(
            select(func.count(UserFollow.id)).where(
                UserFollow.followee_id == target.id
            )
        )).scalar() or 0
    )
    following_count = int(
        (await db.execute(
            select(func.count(UserFollow.id)).where(
                UserFollow.follower_id == target.id
            )
        )).scalar() or 0
    )

    # is_following : le viewer suit-il déjà cet artiste ?
    is_following = False
    if viewer is not None and not is_self:
        existing = (await db.execute(
            select(UserFollow.id).where(
                (UserFollow.follower_id == viewer.id)
                & (UserFollow.followee_id == target.id)
            )
        )).scalar_one_or_none()
        is_following = existing is not None

    # Échantillon d'abonnés (6 derniers) pour la section "Réseau" de la page
    # artiste refondue. On renvoie le minimum pour afficher une mini-carte :
    # id, slug, nom, brandColor. Pas de plays/trackCount pour rester léger.
    stmt_sample = (
        select(User)
        .join(UserFollow, UserFollow.follower_id == User.id)
        .where(UserFollow.followee_id == target.id)
        # Lot I (RGPD) : un profil privé n'apparaît pas dans le réseau public
        # d'un autre (même règle que routers/follows.py).
        .where(User.profile_public.is_(True))
        .order_by(desc(UserFollow.created_at))
        .limit(6)
    )
    sample_users = (await db.execute(stmt_sample)).scalars().all()
    followers_sample = [
        {
            "id":         str(u.id),
            "slug":       _derive_artist_slug(u),
            # Lot I : jamais le début de l'email (RGPD) — « Membre » à défaut.
            "artistName": u.artist_name or "Membre",
            "brandColor": u.brand_color or "",
        }
        for u in sample_users
    ]

    # ─── Chantier "DNA unlock sur profil" ───────────────────────────────────
    # On expose ici l'ADN publié (si présent) + un compteur de prompts
    # publiés, pour que le profil `/u/<slug>` puisse afficher :
    #   - la cellule "🧬 Débloquer l'ADN" si artist.adn existe
    #   - le bandeau "N recettes Suno à débloquer" si promptsForSale > 0
    # Si l'user ne vend rien : adn = None et promptsForSale = 0
    #   → le front n'affiche simplement RIEN (pas de placeholder).
    #
    # On ne renvoie JAMAIS `prompt_text`, `lyrics`, `full_prompt` ou
    # `description` intégrale de l'ADN : ce sont des contenus gated, qu'on
    # débloque via /unlocks/adns/{id} ou /unlocks/prompts/{id}. On se limite
    # à un teaser (200 premiers chars) pour la carte publique.
    adn_stmt = select(Adn).where(
        (Adn.artist_id == target.id)
        & (Adn.is_published == True)  # noqa: E712
        & (Adn.is_deleted == False)  # noqa: E712
    )
    published_adn = (await db.execute(adn_stmt)).scalar_one_or_none()
    adn_payload: dict | None = None
    if published_adn is not None:
        # 2026-05-13 — Calcul rareté (4 tiers) + stock vendu si édition limitée.
        from app.services.marketplace import compute_rarity_tier
        rarity_tier = compute_rarity_tier(published_adn.max_supply)
        sold_count = 0
        if published_adn.max_supply is not None:
            from app.models.owned_adn import OwnedAdn  # noqa: WPS433
            sold_count = int((await db.execute(
                select(func.count(OwnedAdn.adn_id)).where(
                    OwnedAdn.adn_id == published_adn.id
                )
            )).scalar_one() or 0)
        # Pas de teaser exposé : longueur + prix + meta booléens + rareté
        # (S-04 : gate partagé avec /watt/adns via _adn_public_teaser).
        max_sup = published_adn.max_supply
        adn_payload = {
            "id":               str(published_adn.id),
            **_adn_public_teaser(published_adn),
            "priceCredits":     published_adn.price_credits,
            "createdAt":        published_adn.created_at.isoformat() if published_adn.created_at else None,
            # 2026-05-13 — Rareté + IA pour badges UI publique.
            "aiReference":      published_adn.ai_reference,
            "maxSupply":        max_sup,
            "soldCount":        sold_count if max_sup is not None else None,
            "availableCount":   (max_sup - sold_count) if max_sup is not None else None,
            "isExclusive":      max_sup == 1,
            "isLimited":        max_sup is not None and max_sup > 1,
            "isSoldOut":        max_sup is not None and sold_count >= max_sup,
            # 2026-05-13 — Tier de rareté (Mythic/Legendary/Limited/Open/Unlimited)
            "rarityTier":       rarity_tier,
        }

    # ADN VISUEL publié (sommet de la pyramide visuelle). Gaté EXACTEMENT
    # comme l'ADN musical : on n'expose JAMAIS description / palette /
    # example_outputs (génome) — uniquement characterCount + style + prix +
    # meta booléens + rareté. Révélé après achat via /me/library/visual-adns.
    from app.models.visual_adn import VisualAdn as _VisualAdn
    visual_adn_stmt = select(_VisualAdn).where(
        (_VisualAdn.artist_id == target.id)
        & (_VisualAdn.is_published == True)  # noqa: E712
        & (_VisualAdn.is_deleted == False)  # noqa: E712
    )
    published_visual_adn = (
        await db.execute(visual_adn_stmt)
    ).scalar_one_or_none()
    visual_adn_payload: dict | None = None
    if published_visual_adn is not None:
        from app.services.marketplace import compute_rarity_tier
        v_rarity_tier = compute_rarity_tier(published_visual_adn.max_supply)
        v_sold_count = 0
        if published_visual_adn.max_supply is not None:
            from app.models.owned_visual_adn import OwnedVisualAdn  # noqa: WPS433
            v_sold_count = int((await db.execute(
                select(func.count(OwnedVisualAdn.visual_adn_id)).where(
                    OwnedVisualAdn.visual_adn_id == published_visual_adn.id
                )
            )).scalar_one() or 0)
        v_max_sup = published_visual_adn.max_supply
        visual_adn_payload = {
            "id":               str(published_visual_adn.id),
            "characterCount":   len(published_visual_adn.description or ""),
            "priceCredits":     published_visual_adn.price_credits,
            # style PUBLIC (badge) ; palette GATÉE (jamais exposée ici).
            "style":            published_visual_adn.style,
            "hasUsageGuide":    bool(published_visual_adn.usage_guide),
            "hasExampleOutputs": bool(published_visual_adn.example_outputs),
            "createdAt":        published_visual_adn.created_at.isoformat() if published_visual_adn.created_at else None,
            "aiReference":      published_visual_adn.ai_reference,
            "maxSupply":        v_max_sup,
            "soldCount":        v_sold_count if v_max_sup is not None else None,
            "availableCount":   (v_max_sup - v_sold_count) if v_max_sup is not None else None,
            "isExclusive":      v_max_sup == 1,
            "isLimited":        v_max_sup is not None and v_max_sup > 1,
            "isSoldOut":        v_max_sup is not None and v_sold_count >= v_max_sup,
            "rarityTier":       v_rarity_tier,
        }

    # Prompts publiés de l'artiste (meta seulement — prompt_text/lyrics gated).
    # On ramène jusqu'à 50 items, suffisant pour tous les cas raisonnables
    # (au-delà, l'UI fera un "voir plus" via un endpoint paginé dédié).
    prompts_stmt = (
        select(Prompt)
        .where(
            (Prompt.artist_id == target.id)
            & (Prompt.is_published == True)  # noqa: E712
            & (Prompt.is_deleted == False)  # noqa: E712
            # C4 (séparation son/image) — la section "prompts publiés" du
            # profil ne liste QUE des recettes audio. Les images ont leur
            # propre surface (/images) et ne doivent jamais y apparaître.
            & (Prompt.product_type != "image")
        )
        .order_by(desc(Prompt.created_at))
        .limit(50)
    )
    prompts_rows = (await db.execute(prompts_stmt)).scalars().all()
    from app.services.marketplace import compute_rarity_tier
    # C4 « Oeuvre complete » — image liee a chaque son (apercu public only :
    # id/previewKey/prix). Batch : on charge les images partenaires en UNE
    # requete (pas de N+1). Aucune recette/original n'est exposee.
    _linked_img_ids = [
        p.linked_prompt_id for p in prompts_rows if p.linked_prompt_id is not None
    ]
    _linked_imgs_by_id: dict = {}
    if _linked_img_ids:
        _img_rows = (await db.execute(
            select(Prompt).where(
                Prompt.id.in_(_linked_img_ids),
                Prompt.is_deleted.is_(False),
                Prompt.product_type == "image",
            )
        )).scalars().all()
        _linked_imgs_by_id = {img.id: img for img in _img_rows}

    def _linked_image_for(p: Prompt) -> dict | None:
        img = _linked_imgs_by_id.get(p.linked_prompt_id) if p.linked_prompt_id else None
        if img is None:
            return None
        return {
            "id":           str(img.id),
            "previewKey":   img.preview_r2_key or "",
            "priceCredits": img.price_credits,
            # Carte ID binaire (07/07) : provenance de la face visuelle.
            "imagePlatform": img.image_platform,
        }

    # Map son_prompt_id -> linkedImage, pour injecter aussi dans les cards
    # tracks (qui matchent par promptId). Reste apercu-only (anti-fuite).
    _linked_image_by_son_id = {
        p.id: _linked_image_for(p)
        for p in prompts_rows
        if p.linked_prompt_id is not None
    }
    # Lot 2 (0093) — images liées directement à un MORCEAU (son sans recette).
    from app.services.links import track_images_for_cards as _track_imgs

    _img_by_track_id = await _track_imgs(db, [t.id for t in tracks])

    def _li_track(t):
        return _linked_image_by_son_id.get(t.prompt_id) or _img_by_track_id.get(t.id)

    prompts_payload = [
        {
            "id":           str(p.id),
            "title":        p.title,
            "description":  p.description or "",
            "priceCredits": p.price_credits,
            "hasLyrics":    bool(p.lyrics),
            # Rareté/supply (2026-06-08) — comme les ADN.
            "maxSupply":    p.max_supply,
            "rarityTier":   compute_rarity_tier(p.max_supply),
            # P1-F4 publique partielle (révision 2026-05-04 PR3) :
            # SEULS les réglages "non-reproductibles" sont publics. Ceux
            # qui permettraient à l'acheteur de cloner le son sans payer
            # restent gated jusqu'à l'unlock.
            #
            # PUBLICS (utiles à l'évaluation, pas suffisants pour cloner) :
            "promptPlatform":      p.prompt_platform,
            "promptModelVersion":  p.prompt_model_version,
            "promptVocalGender":   p.prompt_vocal_gender,
            # C4 « Oeuvre complete » — image liee (apercu only) + flag.
            "linkedImage":         _linked_image_for(p),
            "isOeuvreComplete":    p.linked_prompt_id is not None
                                    and _linked_image_for(p) is not None,
            # Nature du lien : True = « ne ensemble » (le son ne s'affiche pas
            # en carte individuelle ; il n'existe que via l'oeuvre / la track
            # card). Le front s'en sert pour ne PAS rendre de carte recette
            # autonome dupliquee. L'achat separe (track card 🧬) reste ouvert.
            "bundleExclusive":     bool(p.bundle_exclusive),
            #
            # GATED (cœur de la recette — révélés seulement après unlock
            # via /library qui consomme PromptRead complet) :
            #   - prompt_weirdness
            #   - prompt_style_influence
            #   - prompt_text complet
            #   - lyrics complets
            #
            # Le frontend artiste.js ne doit PLUS afficher ces 2 champs
            # sur la card publique — ils ne sont plus dans le payload.
        }
        for p in prompts_rows
    ]
    prompts_for_sale = len(prompts_payload)

    return {
        "id":             str(target.id),
        "userId":         str(target.id),
        "slug":           slug,
        "artistName":     target.artist_name or "",
        "genre":          target.genre or "",
        "bio":            target.bio or "",
        "city":           target.city or "",
        "avatarColor":    target.brand_color or "",  # compat JS historique
        "brandColor":     target.brand_color or "",  # nom canonique
        # Chantier "Profil artiste type" (migration 0017) — thème page publique
        "profileBgColor":    target.profile_bg_color    or "",
        "profileBrandColor": target.profile_brand_color or "",
        # Chantier "Profil artiste type" (migration 0016) — médias + influences + socials étendus
        "avatarUrl":      target.avatar_url or "",
        "coverPhotoUrl":  target.cover_photo_url or "",
        "influences":     target.influences or "",
        # Chantier "Page unifiée" — section "Mon univers" éditable sur /u/<slug>
        "universeDescription": target.universe_description or "",
        # Chantier "Positionnement fan/artiste" (migration 0018) — casquettes
        # déclarées par l'utilisateur (artiste, producteur, topliner, ...).
        # JSON array stocké en DB. None (pas encore choisi) → array vide
        # côté front pour simplifier le rendu (chips absents).
        "roles":          list(target.roles) if target.roles else [],
        "soundcloud":     target.soundcloud or "",
        "instagram":      target.instagram or "",
        "youtube":        target.youtube or "",
        "tiktok":         target.tiktok or "",
        "spotify":        target.spotify or "",
        "twitterX":       target.twitter_x or "",
        "plays":          total_plays,
        "trackCount":     len(tracks),
        "rank":           rank,
        "followersCount": followers_count,
        "followingCount": following_count,
        "followersSample": followers_sample,
        "isFollowing":    is_following,
        "isSelf":         is_self,
        "profilePublic":  bool(target.profile_public),
        # Phase 2 refonte marketplace : flag officiel Smyle. Le front
        # affiche le checkmark coloré sur le profil et le priorise dans
        # la vitrine d'accueil.
        "isOfficial":     bool(target.is_official),
        "created_at":     target.created_at.isoformat() if target.created_at else None,
        "tracks":         [
            {
                **_track_to_flask_dict(t),
                **(playlist_by_track.get(t.id) or {}),
                # C4 « Oeuvre complete » — image liee injectee aussi sur la
                # card track (le front matche par promptId). Apercu only.
                # Lot 2 : ou image liée directement au MORCEAU (sans recette).
                "linkedImage":      _li_track(t),
                "isOeuvreComplete": _li_track(t) is not None,
                "oeuvreId":         (_li_track(t) or {}).get("id"),
            }
            for t in tracks
        ],
        # Chantier "DNA unlock sur profil" — présents si l'artiste vend,
        # None / 0 / [] sinon. Le front cache la section correspondante
        # si vide. On ne renvoie JAMAIS prompt_text / lyrics en clair :
        # ces champs restent gated jusqu'à /unlocks/prompts/{id}.
        "adn":            adn_payload,
        # ADN VISUEL artiste (gaté) — sommet de la pyramide visuelle.
        "visualAdn":      visual_adn_payload,
        "promptsForSale": prompts_for_sale,
        "prompts":        prompts_payload,
        # Boutique : voix publiées + playlists avec ADN en vente
        "voices":         await _build_voices_payload(db, target.id),
        "playlistsForSale": await _build_playlists_for_sale_payload(db, target.id),
    }


async def _build_voices_payload(db, artist_id) -> list[dict]:
    """Voix publiées par l'artiste pour la section boutique."""
    rows = (await db.execute(
        select(Voice)
        .where(
            (Voice.artist_id == artist_id)
            & (Voice.is_published.is_(True))
            & (Voice.is_deleted.is_(False))
        )
        .order_by(desc(Voice.created_at))
        .limit(20)
    )).scalars().all()
    return [
        {
            "id":           str(v.id),
            "name":         v.name,
            "style":        v.style or "",
            "genres":       list(v.genres or []),
            "license":      v.license or "",
            "priceCredits": v.price_credits,
            "previewUrl":   v.preview_url or "",
        }
        for v in rows
    ]


async def _build_playlists_for_sale_payload(db, artist_id) -> list[dict]:
    """Playlists avec ADN en vente pour la section boutique."""
    rows = (await db.execute(
        select(Playlist)
        .where(
            (Playlist.owner_id == artist_id)
            & (Playlist.adn_for_sale.is_(True))
        )
        .order_by(desc(Playlist.created_at))
        .limit(20)
    )).scalars().all()
    return [
        {
            "id":       str(p.id),
            "title":    p.title,
            "color":    p.color or "#cc88ff",
            "adnPrice": p.adn_price or 0,
        }
        for p in rows
    ]


@router.get("/artists/{slug}")
async def get_artist(
    slug: str,
    viewer: User | None = Depends(_optional_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """
    Équivalent de `GET /api/artists/<slug>`.
    Renvoie {'artist': {…, rank, tracks: [...]}}.

    Chantier 1 :
    - Le profil n'est servi publiquement QUE si profile_public = TRUE.
      Exception : le viewer authentifié peut toujours voir SON propre
      profil même non-publié (preview wattboard).
    - Renvoie en plus followersCount, followingCount, isFollowing
      (false si pas de viewer ou si viewer == artiste).

    Le payload lui-même est construit par `build_artist_detail_payload` —
    même code que les réponses de publish/unpublish pour garantir que le
    front n'a jamais à faire un 2e appel pour se resynchroniser.
    """
    # Récupérer TOUS les users et trouver celui dont le slug dérivé matche.
    # Comme le slug est dérivé (pas stocké), on doit parcourir. OK pour < 1000 users.
    #
    # Chantier "Page unifiée" : on ne filtre PLUS sur artist_name IS NOT NULL,
    # car un user fraîchement inscrit n'a pas encore rempli son nom d'artiste
    # et doit pouvoir atterrir sur /artiste/<email-local-part> pour CRÉER son
    # profil en mode owner. Le gating visibilité publique (plus bas) protège
    # toujours les fans : un profil non publié reste invisible pour les tiers.
    stmt_all = select(User)
    users = (await db.execute(stmt_all)).scalars().all()

    # Résolution DÉTERMINISTE en cas de slugs en doublon (homonymes).
    # Incident 2026-06-07 : deux comptes "Smyle" → /u/smyle tombait sur le
    # doublon VIDE car ce scan renvoyait le 1er match dans un ordre DB non
    # garanti (réordonné par le backfill du parrainage, migration 0042).
    # On préfère le compte OFFICIEL, puis le plus ancien (created_at).
    matches = [u for u in users if _derive_artist_slug(u) == slug]
    if not matches:
        raise HTTPException(status_code=404, detail="Artiste introuvable")
    matches.sort(key=lambda u: (not bool(u.is_official), u.created_at))

    # Gatekeeping visibilité : on renvoie le 1er homonyme VISIBLE pour ce
    # viewer (public, OU son propre profil même non publié — preview wattboard).
    target: User | None = None
    for u in matches:
        if u.profile_public or (viewer is not None and viewer.id == u.id):
            target = u
            break
    if target is None:
        # Tous les homonymes sont privés et le viewer n'en possède aucun.
        raise HTTPException(status_code=404, detail="Artiste introuvable")

    payload = await build_artist_detail_payload(db, target, slug, viewer)
    return {"artist": payload}


@router.get("/tracks-recent")
async def tracks_recent(
    limit: int = 12,
    beats_only: bool = False,
    track: Optional[str] = None,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """
    Équivalent de `GET /api/tracks/recent` — les N derniers sons tous
    artistes confondus, pour la playlist communautaire de l'accueil.

    Filtre P1-F2 (2026-05-03) : on n'inclut que les tracks d'artistes
    avec `profile_public = TRUE`. Cohérent avec /watt/artists qui filtre
    déjà ainsi. Sans ce filtre, un compte fraîchement créé dont le profil
    n'est pas encore publié verrait ses sons fuités sur la home publique.

    `limit` accepté en query (1-50). Default 12 pour conserver la shape
    historique consommée par ui/hub/community.js et ui/panels/agent.js.

    Liens directs (02/11) : `track=<id public>` (UUID ou legacy_id, la valeur
    `id` renvoyée par cet endpoint) ne renvoie QUE ce son, avec exactement les
    mêmes filtres de visibilité et le même enrichissement. Sert au lien
    partageable `/sons?son=<id>` quand le son n'est pas dans les 100 derniers.
    Son introuvable / non visible → `{"tracks": []}` (aucune fuite).
    """
    safe_limit = max(1, min(int(limit or 12), 100))
    stmt = (
        select(Track, User)
        .join(User, User.id == Track.artist_id)
        .where(User.profile_public.is_(True), _visible())
        .order_by(desc(Track.created_at))
        .limit(safe_limit)
    )
    if track is not None:
        cle = str(track).strip()[:128]
        if not cle:
            return {"tracks": []}
        try:
            stmt = stmt.where(Track.id == _uuid_module.UUID(cle))
        except ValueError:
            stmt = stmt.where(Track.legacy_id == cle)
    # C2 — étagère /beats : sons flagués beat (nouveau drapeau) OU liés à
    # un produit beat legacy (beat_id, pré-C2).
    if beats_only:
        from sqlalchemy import or_ as _or

        stmt = stmt.where(
            _or(Track.is_beat.is_(True), Track.beat_id.isnot(None))
        )
    rows = (await db.execute(stmt)).all()
    tracks_out = [_track_to_flask_dict(t, a) for t, a in rows]

    # Batch-fetch du prix des recettes liées (promptId → priceCredits).
    # Une seule requête pour tous les tracks ayant un prompt_id.
    prompt_ids = [
        t.prompt_id for t, _ in rows if t.prompt_id is not None
    ]
    if prompt_ids:
        from app.models.prompt import Prompt as _Prompt
        price_rows = (await db.execute(
            select(_Prompt.id, _Prompt.price_credits)
            .where(_Prompt.id.in_(prompt_ids))
        )).all()
        price_by_id = {str(r.id): r.price_credits for r in price_rows}
        for td in tracks_out:
            if td.get("promptId"):
                td["promptPriceCredits"] = price_by_id.get(td["promptId"])

    # BINARITÉ CARTES (1.2, 2026-07-07) — image liée (œuvre) + provenance
    # visuelle pour le socle binaire des cards son. Aperçu only (anti-fuite) :
    # image publiée et non supprimée uniquement. 2 requêtes batch.
    if prompt_ids:
        from app.models.prompt import Prompt as _Prompt
        link_rows = (await db.execute(
            select(_Prompt.id, _Prompt.linked_prompt_id, _Prompt.bundle_exclusive)
            .where(
                _Prompt.id.in_(prompt_ids),
                _Prompt.linked_prompt_id.isnot(None),
            )
        )).all()
        linked_ids = [r.linked_prompt_id for r in link_rows]
        imgs_by_id = {}
        if linked_ids:
            img_rows = (await db.execute(
                select(
                    _Prompt.id, _Prompt.price_credits,
                    _Prompt.preview_r2_key, _Prompt.image_platform,
                )
                .where(
                    _Prompt.id.in_(linked_ids),
                    _Prompt.product_type == "image",
                    _Prompt.is_published.is_(True),
                    _Prompt.is_deleted.is_(False),
                )
            )).all()
            imgs_by_id = {r.id: r for r in img_rows}
        linked_by_son_id = {}
        for r in link_rows:
            img = imgs_by_id.get(r.linked_prompt_id)
            if img is None:
                continue
            linked_by_son_id[str(r.id)] = {
                "id":              str(img.id),
                "previewKey":      img.preview_r2_key or "",
                "priceCredits":    img.price_credits,
                "imagePlatform":   img.image_platform,
                "bundleExclusive": bool(r.bundle_exclusive),
            }
        for td in tracks_out:
            li = linked_by_son_id.get(td.get("promptId") or "")
            td["linkedImage"] = li
            td["isOeuvreComplete"] = li is not None
            td["oeuvreId"] = li["id"] if li else None

    # Lot 2 (0093) — image liée directement au MORCEAU (son sans recette).
    from app.services.links import track_images_for_cards as _track_imgs

    _by_track = await _track_imgs(db, [t.id for t, _ in rows])
    for (t, _), td in zip(rows, tracks_out):
        if not td.get("linkedImage") and t.id in _by_track:
            li = _by_track[t.id]
            td["linkedImage"] = li
            td["isOeuvreComplete"] = True
            td["oeuvreId"] = li["id"]

    # DUALITÉ ADN (B) — badges musique/visuel + tag playlist par son.
    await _enrich_tracks_dualite(db, tracks_out, rows)

    return {"tracks": tracks_out}


async def _note_listen(request: Request, db: AsyncSession) -> None:
    try:
        from app.auth.jwt import bearer_from_request, resolve_optional_user
        from app.services.activity import note_activity

        user = await resolve_optional_user(db, bearer_from_request(request))
        if user is None:
            return
        note_activity(user.id, listened=True)
    except Exception:  # noqa: BLE001
        return


# Lot A — anti-gonflage des écoutes : limite par IP (limiteur partagé de
# l'API) + dédoublonnage court IP + son. Import ici (pas en tête) pour garder
# le bloc d'imports du module inchangé.
from app.core.ratelimit import client_ip as _client_ip  # noqa: E402
from app.core.ratelimit import limiter as _limiter  # noqa: E402

LIMIT_PLAYS = "60/minute"
# Une même IP qui relance le même son dans cette fenêtre ne compte qu'une
# fois (en mémoire, par worker : filet anti-boucle, pas une comptabilité).
PLAY_DEDUP_SECONDS = 30
_PLAY_DEDUP_MAX = 20000
_recent_plays: dict[tuple[str, str], float] = {}


def _play_already_counted(ip: str, track_id: str) -> bool:
    """Vrai si (ip, son) a déjà compté une écoute dans la fenêtre ; sinon
    enregistre l'écoute et renvoie False."""
    import time

    now = time.monotonic()
    if len(_recent_plays) > _PLAY_DEDUP_MAX:
        limite = now - PLAY_DEDUP_SECONDS
        for k in [k for k, t in _recent_plays.items() if t < limite]:
            _recent_plays.pop(k, None)
        if len(_recent_plays) > _PLAY_DEDUP_MAX:
            _recent_plays.clear()
    cle = (ip, track_id)
    vu = _recent_plays.get(cle)
    if vu is not None and now - vu < PLAY_DEDUP_SECONDS:
        return True
    _recent_plays[cle] = now
    return False


@router.post("/plays/{public_id}")
@_limiter.limit(LIMIT_PLAYS)
async def increment_plays(
    public_id: str, request: Request, db: AsyncSession = Depends(get_db)
) -> dict:
    """
    Équivalent de `POST /api/watt/plays/<id>` (P1-F8).

    Incrémente le compteur de plays d'une track. `public_id` peut être :
    - un legacy_id (ex. 'sl-sw001amberdrivedriftwav')
    - un UUID (pour les tracks uploadées après migration)

    Note : pas de plays_total agrégé sur User côté FastAPI — la somme est
    calculée à la volée dans /watt/artists et build_artist_detail_payload
    via func.sum(Track.plays). Donc on n'a qu'un seul compteur à toucher.

    Pas d'auth : un play est anonyme par design (catalogue d'écoute public).
    Le throttling éventuel est laissé à un middleware en aval (Cloudflare).

    Atomicité : on évite la race "lecture +1 → écriture" en faisant un
    UPDATE arithmétique direct via .update() — comme ça deux plays
    simultanés finissent bien à +2 même si la transaction overlapping est
    planifiée par Postgres.
    """
    # Lookup par legacy_id en priorité (cas majoritaire — tracks legacy WATT).
    track = (await db.execute(
        select(Track).where(Track.legacy_id == public_id)
    )).scalar_one_or_none()

    # Fallback UUID si pas trouvé via legacy_id (tracks uploadées post-migration)
    if track is None:
        try:
            import uuid
            uid = uuid.UUID(public_id)
            track = (await db.execute(
                select(Track).where(Track.id == uid)
            )).scalar_one_or_none()
        except (ValueError, AttributeError):
            track = None

    if track is None or track.is_deleted or track.taken_down_at is not None:
        # Lot A (E3) : un son retiré ne compte plus d'écoutes.
        return {"ok": False, "plays": 0}

    # Lot 2 — « écouter en étant connecté » compte comme action d'un actif.
    # L'écoute reste ANONYME dans play_events ; seul le drapeau du jour
    # (user_activity_days.listened) est posé si un jeton valide accompagne la
    # requête. Best-effort, jamais bloquant.
    await _note_listen(request, db)

    # Lot A — même IP + même son dans la fenêtre courte : pas de +1 (le
    # drapeau d'activité ci-dessus reste posé : l'écoute a bien eu lieu).
    if _play_already_counted(_client_ip(request), str(track.id)):
        return {"ok": True, "plays": int(track.plays or 0)}

    # Incrément arithmétique direct (anti-race) — équivalent à
    # `UPDATE tracks SET plays = COALESCE(plays, 0) + 1 WHERE id = :id`.
    # Le re-fetch ensuite renvoie la valeur committée fraîche.
    from sqlalchemy import update
    await db.execute(
        update(Track)
        .where(Track.id == track.id)
        .values(plays=func.coalesce(Track.plays, 0) + 1)
    )

    # Vraies stats (2026-06-10) : chaque play insère AUSSI un événement
    # horodaté play_events → la courbe 7j/30j du dashboard devient réelle
    # (avant : données simulées côté front). Anonyme — pas de user ni d'IP.
    # Best-effort : un échec ici ne casse pas le compteur total.
    try:
        from app.models.play_event import PlayEvent
        db.add(PlayEvent(track_id=track.id))
    except Exception:
        pass

    await db.commit()
    await db.refresh(track)
    return {"ok": True, "plays": int(track.plays or 0)}


@router.get("/me/plays-history")
async def my_plays_history(
    days: int = 30,
    db: AsyncSession = Depends(get_db),
    token: str | None = Depends(OAuth2PasswordBearer(tokenUrl="/auth/login", auto_error=False)),
) -> dict:
    """
    Courbe d'écoutes RÉELLE de l'artiste connecté (chantier vraies stats,
    2026-06-10) : nombre de plays par jour sur ses tracks, sur `days` jours
    (1..90), zéros inclus pour les jours sans écoute.

    Réponse : {"days": N, "since": "YYYY-MM-DD", "series": [int, ...]}
    (series[0] = il y a N-1 jours … series[-1] = aujourd'hui, fuseau UTC).

    Les écoutes antérieures au déploiement de play_events n'existent pas
    dans la table : la courbe démarre à cette date (assumé — le TOTAL
    affiché ailleurs reste Track.plays, lui complet).
    """
    from datetime import datetime, timedelta, timezone

    from app.models.play_event import PlayEvent

    # Auth manuelle (le router watt-compat n'a pas de dépendance auth
    # globale) : token requis, résolu par email comme partout.
    from app.auth.jwt import resolve_optional_user

    user = await resolve_optional_user(db, token)
    if user is None:
        return {"days": 0, "since": None, "series": []}

    days = max(1, min(int(days or 30), 90))
    now = datetime.now(timezone.utc)
    since = (now - timedelta(days=days - 1)).replace(
        hour=0, minute=0, second=0, microsecond=0
    )

    rows = (await db.execute(
        select(
            func.date_trunc("day", PlayEvent.created_at).label("day"),
            func.count(PlayEvent.id),
        )
        .join(Track, Track.id == PlayEvent.track_id)
        .where(
            Track.artist_id == user.id,
            PlayEvent.created_at >= since,
        )
        .group_by("day")
    )).all()
    by_day = {row[0].date().isoformat(): int(row[1]) for row in rows}

    series = []
    for i in range(days):
        d = (since + timedelta(days=i)).date().isoformat()
        series.append(by_day.get(d, 0))

    return {"days": days, "since": since.date().isoformat(), "series": series}


@router.get("/stats")
async def global_stats(db: AsyncSession = Depends(get_db)) -> dict:
    """
    Équivalent de `GET /api/watt/stats` (n'existait pas côté Flask, 404).

    Compteurs globaux WATT pour les widgets d'accueil.
    """
    total_tracks = int(
        (await db.execute(select(func.count(Track.id)).where(_visible()))).scalar() or 0
    )
    total_artists = int(
        (await db.execute(
            select(func.count(func.distinct(Track.artist_id))).where(_visible())
        )).scalar() or 0
    )
    total_plays = int(
        (await db.execute(
            select(func.coalesce(func.sum(Track.plays), 0)).where(_visible())
        )).scalar() or 0
    )
    return {
        "tracks":  total_tracks,
        "artists": total_artists,
        "plays":   total_plays,
    }


@router.get("/me/stats")
async def my_stats(
    user: User | None = Depends(_optional_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """
    Équivalent de `GET /api/watt/me/stats`.

    Stats personnelles de l'artiste connecté. Renvoie des zéros si pas de
    JWT fourni — le widget s'affiche quand même, juste vide.
    """
    if user is None:
        return {"authenticated": False, "tracks": 0, "plays": 0, "rank": None}

    track_count = await _count_tracks_for_artist(db, user.id)
    plays = await _sum_plays_for_artist(db, user.id)

    # Rank parmi tous les artistes
    rank_subq = (
        select(
            Track.artist_id,
            func.coalesce(func.sum(Track.plays), 0).label("tp"),
        )
        .where(_visible())
        .group_by(Track.artist_id)
        .subquery()
    )
    stmt_rank = select(func.count()).select_from(rank_subq).where(
        rank_subq.c.tp > plays
    )
    rank = int((await db.execute(stmt_rank)).scalar() or 0) + 1

    return {
        "authenticated": True,
        "tracks": track_count,
        "plays":  plays,
        "rank":   rank,
        "artistName": user.artist_name or "",
        "brandColor": user.brand_color or "",
    }


@router.delete("/tracks/{public_id}")
async def delete_track(
    public_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """
    Équivalent de `DELETE /api/watt/tracks/<id>` — suppression depuis le
    profil (artiste.js).

    Lot A (2026-10-07) : suppression DOUCE, identique à `DELETE /tracks/{id}`
    du tableau de bord (services.tracks.soft_delete_track) : le son quitte
    toutes les listes, la recette liée est retirée de la vente si elle n'est
    portée par aucun autre son, et RIEN n'est effacé du stockage (plus aucune
    purge R2 ici). Auth complète (get_current_user : version de jeton,
    compte suspendu) ; seul le créateur peut supprimer.
    """
    from app.services.tracks import soft_delete_track

    stmt = select(Track).where(Track.legacy_id == public_id)
    track = (await db.execute(stmt)).scalar_one_or_none()

    if track is None:
        try:
            import uuid
            uid = uuid.UUID(public_id)
            track = (await db.execute(select(Track).where(Track.id == uid))).scalar_one_or_none()
        except (ValueError, AttributeError):
            track = None

    if track is None or track.is_deleted:
        raise HTTPException(status_code=404, detail="Track introuvable")

    if track.artist_id != user.id:
        raise HTTPException(status_code=403, detail="Pas ton son")

    await soft_delete_track(db, track)
    await db.commit()
    return {"ok": True}


# ──────────────────────────────────────────────────────────────────────────
# Marketplace — DNA Playlists (Adn) + Prompts
# ──────────────────────────────────────────────────────────────────────────

# Lot E (2026-10-09) — GET /watt/adns (liste publique des ADN) RETIRÉE :
# aucun appel côté front (vérifié sur tous les .js/.html), et elle faisait
# 3 requêtes par ADN (N+1). La fiche /watt/adns/{slug} reste en place.


@router.get("/adns/{slug}")
async def get_adn(slug: str, db: AsyncSession = Depends(get_db)) -> dict:
    """
    Fiche complete d'une DNA Playlist, par slug artiste.

    Inclut : l'ADN + les N prompts publics de l'artiste + les 20 dernieres
    tracks exemples (pour preview).
    """
    # Retrouver l'artiste par slug (parcours — OK pour < 1000 artistes)
    stmt_users = select(User).where(
        (User.artist_name.is_not(None)) | (User.email.like("%@smyleplay.local"))
    )
    users = (await db.execute(stmt_users)).scalars().all()

    # Résolution déterministe en cas de slugs en doublon (cf. get_artist) :
    # compte officiel d'abord, puis le plus ancien.
    matches = [u for u in users if _derive_artist_slug(u) == slug]
    if not matches:
        raise HTTPException(status_code=404, detail="Artiste introuvable")
    matches.sort(key=lambda u: (not bool(u.is_official), u.created_at))
    target = matches[0]

    # ADN
    adn_stmt = select(Adn).where(
        (Adn.artist_id == target.id) & (Adn.is_published == True)  # noqa: E712
    )
    adn = (await db.execute(adn_stmt)).scalar_one_or_none()
    if adn is None:
        raise HTTPException(status_code=404, detail="DNA Playlist non publiée")

    # Prompts publics de l'artiste (recettes audio uniquement — C4 séparation
    # son/image : les images ne sont pas listées sur cette surface audio).
    prompts_stmt = (
        select(Prompt)
        .where(
            (Prompt.artist_id == target.id)
            & (Prompt.is_published == True)  # noqa: E712
            & (Prompt.product_type != "image")
            # C4 « Oeuvre complete » — surface publique : pas de carte
            # individuelle pour un son « ne ensemble » (bundle_exclusive).
            & (Prompt.bundle_exclusive == False)  # noqa: E712
        )
        .order_by(Prompt.title)
    )
    prompts = (await db.execute(prompts_stmt)).scalars().all()

    # Tracks exemples (20 plus recentes)
    tracks_stmt = (
        select(Track)
        .where(Track.artist_id == target.id, _visible())
        .order_by(desc(Track.created_at))
        .limit(20)
    )
    tracks = (await db.execute(tracks_stmt)).scalars().all()

    universe = tracks[0].universe if tracks else ""

    return {
        "adn": {
            "id":             str(adn.id),
            "slug":           slug,
            "artistId":       str(target.id),
            "artistName":     target.artist_name or "",
            "brandColor":     target.brand_color or "",
            # S-04 — génome gaté : longueur + booléens, jamais le contenu.
            **_adn_public_teaser(adn),
            "priceCredits":   adn.price_credits,
            "universe":       universe,
            "createdAt":      adn.created_at.isoformat() if adn.created_at else None,
        },
        "prompts": [
            {
                "id":           str(p.id),
                "title":        p.title,
                "description":  p.description or "",
                "priceCredits": p.price_credits,
                # Flag UI : indique si des paroles existent (sans les révéler)
                "hasLyrics":    bool(p.lyrics),
                # prompt_text et lyrics volontairement omis — gated (unlock requis)
            }
            for p in prompts
        ],
        "tracks": [_track_to_flask_dict(t) for t in tracks],
    }


@router.get("/prompts")
async def list_prompts(
    universe: str | None = None,
    limit: int = 100,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """
    Liste publique des prompts (Prompt.is_published = True).

    Params query optionnels :
      - universe=sunset-lover | jungle-osmose | night-city | hit-mix

    Renvoie {'prompts': [...]} avec le prompt_text OMIS (gated).
    """
    stmt = (
        select(Prompt, User)
        .join(User, User.id == Prompt.artist_id)
        .where(Prompt.is_published == True)  # noqa: E712
        # C4 (séparation son/image) — catalogue public des recettes audio :
        # jamais d'images (elles ont leur propre surface /images).
        .where(Prompt.product_type != "image")
        # C4 « Oeuvre complete » — pas de carte individuelle pour un son
        # « ne ensemble » (bundle_exclusive) : il n'apparait que via l'oeuvre.
        .where(Prompt.bundle_exclusive.is_(False))
        # Lot M — un profil retiré de la vitrine n'a plus de recette listée.
        .where(User.profile_public.is_(True))
    )

    if universe:
        # Filtre via l'univers des tracks de l'artiste : on ne veut garder
        # que les prompts dont l'artiste possede au moins une track dans
        # l'univers demande (ce qui colle parce qu'on a 1 user-univers).
        univ_artists_stmt = (
            select(Track.artist_id)
            .where(Track.universe == universe, _visible())
            .distinct()
        )
        univ_artists = (await db.execute(univ_artists_stmt)).scalars().all()
        if not univ_artists:
            return {"prompts": []}
        stmt = stmt.where(Prompt.artist_id.in_(univ_artists))

    stmt = stmt.order_by(Prompt.title).limit(max(1, min(limit, 500)))
    rows = (await db.execute(stmt)).all()

    prompts = []
    for prompt, artist in rows:
        prompts.append({
            "id":           str(prompt.id),
            "title":        prompt.title,
            "description":  prompt.description or "",
            "priceCredits": prompt.price_credits,
            "artistId":     str(artist.id),
            "artistSlug":   _derive_artist_slug(artist),
            "artistName":   artist.artist_name or "",
            "brandColor":   artist.brand_color or "",
            # Flag UI : indique si des paroles existent (sans les divulguer)
            "hasLyrics":    bool(prompt.lyrics),
        })
    return {"prompts": prompts}


@router.get("/prompts/{prompt_id}")
async def get_prompt(prompt_id: str, db: AsyncSession = Depends(get_db)) -> dict:
    """
    Fiche publique d'un prompt.

    GATED — JAMAIS exposes sans preuve d'unlock :
      - prompt_text  (la recette Suno exacte)
      - lyrics       (les paroles complètes pour les morceaux vocaux)

    Le flag `hasLyrics` est sûr : il dit juste s'il existe des paroles
    sans les révéler. Permet à l'UI de poser un badge 🎤 "Avec paroles".
    """
    try:
        import uuid as _uuid
        pid = _uuid.UUID(prompt_id)
    except (ValueError, AttributeError):
        raise HTTPException(status_code=400, detail="ID prompt invalide")

    stmt = (
        select(Prompt, User)
        .join(User, User.id == Prompt.artist_id)
        .where(Prompt.id == pid)
    )
    row = (await db.execute(stmt)).one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Prompt introuvable")

    prompt, artist = row
    if not prompt.is_published:
        raise HTTPException(status_code=404, detail="Prompt non publié")
    # C4 (séparation son/image) — cette fiche dessert une recette audio. Une
    # image a sa propre fiche via /images : on renvoie 404 pour un id image.
    if prompt.product_type == "image":
        raise HTTPException(status_code=404, detail="Prompt introuvable")
    # C4 « Oeuvre complete » — une fiche individuelle publique d'un produit
    # « ne ensemble » (bundle_exclusive) n'est pas servie : il n'existe
    # publiquement que via l'oeuvre. L'achat separe passe par /unlocks (non
    # filtre) et reste possible.
    if prompt.bundle_exclusive:
        raise HTTPException(status_code=404, detail="Prompt introuvable")

    # C4 « Oeuvre complete » — image liee (apercu public only : id/previewKey/prix).
    from app.services.links import linked_image_payload
    linked_image = await linked_image_payload(db, prompt)

    return {
        "prompt": {
            "id":           str(prompt.id),
            "title":        prompt.title,
            "description":  prompt.description or "",
            "priceCredits": prompt.price_credits,
            "artistId":     str(artist.id),
            "artistSlug":   _derive_artist_slug(artist),
            "artistName":   artist.artist_name or "",
            "brandColor":   artist.brand_color or "",
            "hasLyrics":    bool(prompt.lyrics),
            # C4 « Oeuvre complete » — image liee + flag.
            "linkedImage":      linked_image,
            "isOeuvreComplete": linked_image is not None,
        }
    }


# ──────────────────────────────────────────────────────────────────────────────
# Upload d'image vers R2 — port de l'ancien endpoint Flask /api/watt/upload-image
# Utilisé par dashboard.js (_uploadTrackCover, _uploadDashIdImage)
#                  artiste.js (avatar / cover depuis /u/<slug>)
# kind : 'avatar' | 'cover' | 'track-cover'
# ──────────────────────────────────────────────────────────────────────────────

_IMAGE_MIME: dict[str, str] = {
    "jpg":  "image/jpeg",
    "jpeg": "image/jpeg",
    "png":  "image/png",
    "webp": "image/webp",
    "gif":  "image/gif",
}
# Étape 5 : taille max dans config.py (UPLOAD_MAX_AVATAR_MB, défaut 5 Mo) ;
# le type réel est contrôlé par app.core.fichiers (signature + Pillow).
_FORMATS_AVATAR = ("jpg", "png", "webp", "gif")


@router.post("/upload-image")
@limiter.limit(LIMIT_UPLOAD)
async def upload_image(
    request: Request,
    file: UploadFile = File(...),
    userId: str = Form(default=""),
    kind: str = Form(default="image"),
    current_user: User = Depends(get_current_user),
):
    """
    Upload d'image vers R2 (avatar, cover, track-cover).

    Remplace l'ancien endpoint Flask /api/watt/upload-image.
    Le frontend l'appelle via fetch() direct (pas apiFetch) car il
    envoie un FormData multipart — pas un JSON.

    Retourne : { "url": "/watt/images/<key>", "key": "<key>" }
    Le front stocke l'URL et la passe ensuite à PATCH /users/me ou
    PATCH /tracks/{id} selon le contexte.
    """
    from app.services.r2 import is_configured

    if not is_configured():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="R2 storage not configured",
        )

    # ── Contrôle du fichier (étape 5) ─────────────────────────────────────────
    # Taille bornée, type RÉEL par signature (le Content-Type et le nom envoyés
    # sont ignorés), refus SVG/HTML/scripts, image décodable. L'extension et le
    # type MIME stockés sont déduits du CONTENU.
    data = await lire_fichier_borne(file, max_octets(settings.UPLOAD_MAX_AVATAR_MB))
    ext = await asyncio.to_thread(verifier_image, data, _FORMATS_AVATAR)
    mime = mime_pour(ext)

    # ── Clé R2 unique par kind ────────────────────────────────────────────────
    # Lot A (C1) : dossier au nom du compte → la propriété du fichier se
    # vérifie ensuite côté serveur (services.media_ownership). Les dossiers
    # réservés (originaux payants, aperçus) ne sont jamais choisissables.
    from app.services.media_ownership import image_prefix

    uid = _uuid_module.uuid4().hex
    r2_key = f"{image_prefix(kind, current_user.id)}/{uid}.{ext}"

    # ── Upload R2 (hors boucle asyncio, délais courts — Lot E) ───────────────
    await _envoyer_ou_503(r2_key, data, mime)

    return {"url": f"/watt/images/{r2_key}", "key": r2_key}


@router.post("/upload-playlist-cover")
@limiter.limit(LIMIT_UPLOAD)
async def upload_playlist_cover(
    request: Request,
    file: UploadFile = File(...),
    userId: str = Form(default=""),
    name: str = Form(default="cover"),
    current_user: User = Depends(get_current_user),
):
    """
    Upload d'une vidéo de cover de playlist vers R2 (max 25 Mo).

    Port 1:1 de l'ancien endpoint Flask /api/watt/upload-playlist-cover.
    Le générique /watt/upload-image refuse les vidéos (image/* uniquement),
    d'où cette route dédiée. La durée (<= 3s) est validée côté front ;
    côté serveur on valide la taille (<= 25 Mo) et le type RÉEL (signature).

    Retourne : { "ok": true, "cover_url": "/watt/stream/<key>", "r2_key": "<key>" }
    Le front fait ensuite PATCH /playlists/{id} avec la cover_video_url.
    """
    from app.services.r2 import is_configured

    if not is_configured():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="R2 storage not configured",
        )

    # ── Contrôle du fichier (étape 5) ─────────────────────────────────────────
    # Taille bornée (UPLOAD_MAX_VIDEO_MB, défaut 25 Mo) + type RÉEL par
    # signature (MP4 / MOV / WebM) ; l'extension du nom envoyé est ignorée.
    data = await lire_fichier_borne(file, max_octets(settings.UPLOAD_MAX_VIDEO_MB))
    ext = verifier_video(data)
    mime = mime_pour(ext, video=True)

    # ── Clé R2 : PLAYLISTS/<id du compte>/<uuid>.<ext> ────────────────────────
    # Étape 5 : nom 100 % généré côté serveur. Avant, le dossier venait du
    # champ `userId` du formulaire (fourni par le client) et le nom du champ
    # `name` ; ils sont désormais ignorés.
    uid = _uuid_module.uuid4().hex
    r2_key = f"PLAYLISTS/{current_user.id}/{uid}.{ext}"

    # ── Upload R2 (hors boucle asyncio, délais courts — Lot E) ───────────────
    await _envoyer_ou_503(r2_key, data, mime)

    return {"ok": True, "cover_url": f"/watt/playlist-video/{r2_key}", "r2_key": r2_key}


# Parcours V1 — vidéos de couverture de playlist. Elles étaient renvoyées sur
# le lecteur AUDIO (/watt/stream), qui refuse tout ce qui n'est pas un son :
# elles ne s'affichaient jamais. Route dédiée, bornée aux seules vidéos de
# playlist (dossier PLAYLISTS/<id du compte>/<nom généré>.<mp4|mov|webm>).
_PLAYLIST_VIDEO_RE = _re_slug.compile(
    r"^PLAYLISTS/[0-9a-fA-F-]{32,36}/[0-9a-f]{32}\.(mp4|mov|webm)$"
)


@router.get("/playlist-video/{key:path}")
async def serve_playlist_video(key: str):
    m = _PLAYLIST_VIDEO_RE.match(key or "")
    if m is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
    public_base = settings.effective_r2_public_base_url
    if public_base:
        from urllib.parse import quote

        return RedirectResponse(
            url=f"{public_base}/{quote(key, safe='/')}",
            status_code=status.HTTP_302_FOUND,
        )
    from app.services.r2 import get_r2_client, is_configured

    client = get_r2_client() if is_configured() else None
    if client is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="R2 storage not configured",
        )
    try:
        obj = client.get_object(Bucket=settings.R2_BUCKET, Key=key)
    except Exception:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
    ext = m.group(1)

    def _iter_chunks():
        try:
            for chunk in obj["Body"].iter_chunks(chunk_size=65536):
                yield chunk
        finally:
            try:
                obj["Body"].close()
            except Exception:
                pass

    return StreamingResponse(
        _iter_chunks(),
        media_type=mime_pour(ext, video=True),
        headers={"Cache-Control": "public, max-age=86400"},
    )


# ──────────────────────────────────────────────────────────────────────────────
# Proxy images R2 — même principe que /watt/stream/{key} pour l'audio.
# Évite CORS/CSP lorsque l'image est chargée via <img src="/watt/images/…">.
# Cache 24h côté browser (les images R2 sont immuables par UUID dans la clé).
# ──────────────────────────────────────────────────────────────────────────────

# Lot G — aperçus des produits retirés par la modération, gardés 30 s en
# mémoire : le proxy d'images ne fait pas une requête en base par image.
_APERCUS_RETIRES_TTL = 30.0
_apercus_retires_cache: dict = {"cles": frozenset(), "expire": 0.0}


def oublier_apercus_retires() -> None:
    """À appeler après un retrait ou une restauration (même process)."""
    _apercus_retires_cache["expire"] = 0.0


async def apercus_retires() -> frozenset:
    import time

    from sqlalchemy import text as _text

    from app.database import SessionLocal

    maintenant = time.monotonic()
    if maintenant < _apercus_retires_cache["expire"]:
        return _apercus_retires_cache["cles"]
    try:
        async with SessionLocal() as db:
            rows = (await db.execute(_text(
                "SELECT p.preview_r2_key AS k FROM prompts p "
                "WHERE p.taken_down_at IS NOT NULL AND p.preview_r2_key IS NOT NULL "
                "UNION SELECT g.preview_r2_key FROM prompt_gallery_images g "
                "JOIN prompts p ON p.id = g.prompt_id "
                "WHERE p.taken_down_at IS NOT NULL AND g.preview_r2_key IS NOT NULL"
            ))).all()
        _apercus_retires_cache["cles"] = frozenset(r.k for r in rows)
        _apercus_retires_cache["expire"] = maintenant + _APERCUS_RETIRES_TTL
    except Exception:  # noqa: BLE001 — base indisponible : on garde la dernière liste
        pass
    return _apercus_retires_cache["cles"]


@router.get("/images/{key:path}")
async def serve_image(key: str):
    """
    Proxy une image R2 PUBLIQUE par sa clé (ex. 'images/avatar/abc123.webp').

    SÉCURITÉ (Phase 0 lancement, 2026-07-23) : ce proxy servait N'IMPORTE quelle
    clé du bucket. Comme l'original d'une image payante (`images/originals/{uid}`)
    partage l'UUID de son aperçu public (`images/previews/{uid}`), la clé de
    l'original se déduisait de l'aperçu → l'original se téléchargeait sans achat.
    On borne désormais ce proxy aux objets images PUBLICS uniquement :
      - autorisé : préfixe `images/` (aperçus, avatars, covers, track-covers…)
      - BLOQUÉ  : `images/originals/` (payant → passe par /images/{id}/download,
                  gaté sur la possession) et toute clé hors `images/`.
    """
    # Gate dur : seuls les objets images publics sont servables ici.
    # Lot G : clé ambiguë (« .. », « // »…) refusée (cle_sure).
    from app.services.media_ownership import cle_sure

    if (not cle_sure(key) or not key.startswith("images/")
            or key.startswith("images/originals/")):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Not found",
        )
    # Lot G : aperçu d'un produit retiré par la modération → plus servi.
    if key.startswith("images/previews/") and key in await apercus_retires():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Not found",
        )

    # HOTFIX covers (2026-07-25) : rediriger vers l'objet R2 PUBLIC directement
    # plutôt que de le streamer via le client boto3 backend. Ce proxy dépendait
    # des secrets R2 + du middleware ASGI et a fait disparaître les covers à
    # plusieurs reprises (get_object échoue → 404, alors que l'objet public
    # existe et se sert parfaitement — c'est déjà comme ça que marchent les
    # audio_url). La gate ci-dessus continue de bloquer images/originals/.
    public_base = settings.effective_r2_public_base_url
    if public_base:
        from urllib.parse import quote

        return RedirectResponse(
            url=f"{public_base}/{quote(key, safe='/')}",
            status_code=status.HTTP_302_FOUND,
        )

    # Fallback (dev/local sans domaine public configuré) : ancien proxy boto3.
    from app.services.r2 import flux_objet, ouvrir_objet

    obj = await ouvrir_objet(key, detail_404="Image non trouvée.")

    ext = key.rsplit(".", 1)[-1].lower() if "." in key else ""
    mime = _IMAGE_MIME.get(ext, "image/jpeg")

    headers: dict[str, str] = {"Cache-Control": "public, max-age=86400"}
    if obj.get("ContentLength"):
        headers["Content-Length"] = str(obj["ContentLength"])

    return StreamingResponse(flux_objet(obj), media_type=mime, headers=headers)


# ──────────────────────────────────────────────────────────────────────────────
# Upload audio — port des anciens endpoints Flask /api/watt/upload
# et /api/watt/upload-voice.
#
# /watt/upload       → upload d'un fichier audio de track (wav/mp3/m4a…)
#                       Retourne { url, key, mock }
# /watt/upload-voice → upload d'un sample voix (même pipeline R2, prefix différent)
#                       Retourne { sample_url, preview_url, url, key, mock }
#
# Les URLs retournées pointent vers /watt/stream/{key} (proxy same-origin).
# ──────────────────────────────────────────────────────────────────────────────

# Étape 5 : tailles max dans config.py (UPLOAD_MAX_AUDIO_MB = 50 Mo,
# UPLOAD_MAX_VOICE_MB = 20 Mo) ; type réel contrôlé par app.core.fichiers.


async def _envoyer_ou_503(r2_key: str, data: bytes, mime: str) -> None:
    """Lot E — envoi R2 hors boucle ; stockage en panne → 503 lisible."""
    from app.services.r2 import R2Indisponible, envoyer_objet, http_503_r2

    try:
        await envoyer_objet(r2_key, data, mime)
    except R2Indisponible:
        raise http_503_r2()


def _slugify_name(name: str, max_len: int = 40) -> str:
    """Slugifie un nom pour l'utiliser dans une clé R2 (ASCII safe)."""
    s = unicodedata.normalize("NFD", name.lower())
    s = "".join(c for c in s if unicodedata.category(c) != "Mn")
    s = _re_slug.sub(r"[^a-z0-9]+", "-", s).strip("-")
    return s[:max_len] or "track"


def _audio_duration_seconds(data: bytes) -> float | None:
    """Durée du fichier audio en secondes (2 décimales), ou None.

    P2 « durée audio » (2026-07-30) : en mode R2 le scanner ne peut pas
    calculer la durée (fichier distant) → on la calcule ICI, à l'upload,
    pendant qu'on tient les octets. Best-effort STRICT : toute erreur
    (format exotique, ffmpeg absent en dev) → None, l'upload n'échoue
    jamais pour ça. pydub s'appuie sur ffmpeg-headless (auto-installé par
    nixpacks via la dep pydub, cf. nixpacks.toml).
    """
    if not data:
        return None
    # Lot I — ffprobe lit la durée SANS décoder le son. Avant, pydub décodait
    # tout le fichier en mémoire (≈ 0,5 Go pour un MP3 de 50 Mo) : quelques
    # envois simultanés pouvaient faire tomber le serveur. pydub ne sert plus
    # que de secours si ffprobe est absent (développement).
    import shutil

    ffprobe = shutil.which("ffprobe")
    if ffprobe:
        import os
        import subprocess  # noqa: S404 — arguments fixes, aucun shell
        import tempfile

        try:
            with tempfile.NamedTemporaryFile(prefix="watt-duree-", delete=False) as f:
                f.write(data)
                chemin = f.name
            try:
                out = subprocess.run(  # noqa: S603
                    [ffprobe, "-v", "error", "-show_entries", "format=duration",
                     "-of", "default=noprint_wrappers=1:nokey=1", chemin],
                    capture_output=True, timeout=30, check=True,
                ).stdout.decode().strip()
            finally:
                os.unlink(chemin)
            duree = float(out)
            return round(duree, 2) if duree > 0 else None
        except Exception:
            return None
    try:
        import io

        from pydub import AudioSegment

        return round(len(AudioSegment.from_file(io.BytesIO(data))) / 1000.0, 2)
    except Exception:
        return None


async def _upload_audio_to_r2(
    file: UploadFile,
    name: str,
    r2_prefix: str,
    max_bytes: int,
) -> dict:
    """
    Logique commune d'upload audio vers R2.
    Retourne { url, key, duration_seconds } ou lève HTTPException.
    """
    from app.services.r2 import is_configured

    # Mode sans R2 (dev local) — renvoie un mock pour ne pas bloquer l'UI
    if not is_configured():
        return {"url": None, "key": f"{r2_prefix}/mock.wav", "mock": True}

    # ── Contrôle du fichier (étape 5) ─────────────────────────────────────────
    # Taille bornée + type RÉEL par signature (le Content-Type et le nom
    # envoyés sont ignorés) ; l'extension stockée vient du contenu.
    data = await lire_fichier_borne(file, max_bytes)
    ext = verifier_audio(data)
    mime = mime_pour(ext)

    slug = _slugify_name(name)
    uid = _uuid_module.uuid4().hex[:12]
    r2_key = f"{r2_prefix}/{slug}-{uid}.{ext}"

    await _envoyer_ou_503(r2_key, data, mime)

    # Durée calculée hors event-loop (décodage audio = CPU-bound).
    duration = await asyncio.to_thread(_audio_duration_seconds, data)

    stream_url = f"/watt/stream/{r2_key}"
    return {"url": stream_url, "key": r2_key, "mock": False, "duration_seconds": duration}


@router.post("/upload")
@limiter.limit(LIMIT_UPLOAD)
async def upload_audio(
    request: Request,
    file: UploadFile = File(...),
    name: str = Form(default="track"),
    userId: str = Form(default=""),
    current_user: User = Depends(get_current_user),
):
    """
    Upload d'un fichier audio de track vers R2.
    Remplace Flask /api/watt/upload.
    Retourne { url, key, mock }.
    """
    # Lot A (C1) : fichier rangé sous tracks/<id du compte>/ — seule une clé
    # de ce dossier sera acceptée à la création du son (POST /tracks/).
    from app.services.media_ownership import track_audio_prefix

    result = await _upload_audio_to_r2(
        file, name, r2_prefix=track_audio_prefix(current_user.id),
        max_bytes=max_octets(settings.UPLOAD_MAX_AUDIO_MB),
    )
    return result


@router.post(
    "/upload-voice",
    # Lot I : les voix sont masquées au lancement → pas d'envoi de fichiers.
    dependencies=[Depends(require_launch_item("voix"))],
)
@limiter.limit(LIMIT_UPLOAD)
async def upload_voice_sample(
    request: Request,
    file: UploadFile = File(...),
    name: str = Form(default="voice"),
    userId: str = Form(default=""),
    current_user: User = Depends(get_current_user),
):
    """
    Upload d'un sample voix vers R2.
    Remplace Flask /api/watt/upload-voice.
    Retourne { sample_url, preview_url, url, key, mock }.
    preview_url = null (génération 30s non implémentée — à faire avec FFmpeg).
    """
    result = await _upload_audio_to_r2(
        file, name, r2_prefix="voices", max_bytes=max_octets(settings.UPLOAD_MAX_VOICE_MB)
    )
    return {
        **result,
        "sample_url":  result["url"],
        "preview_url": None,  # TODO: générer clip 30s via FFmpeg
    }
