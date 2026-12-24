import re
from datetime import datetime
from typing import Literal
from urllib.parse import quote
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, HttpUrl, computed_field, field_validator

# Étape 2 — format couleur hex "#RRGGBB" utilisé partout (track.color,
# futures extensions UI). Regex volontairement stricte (6 chars, majuscules
# ou minuscules) pour éviter les formats à 3 chars ou sans dièse. Null reste
# permis et signifie "hérite de la brandColor de l'artiste".
HEX_COLOR_RE = r"^#[0-9a-fA-F]{6}$"

# S-03 sécurité (2026-09-02) — validateur d'URL média partagé (audio_url,
# cover_url des tracks ; avatar_url / cover_photo_url des profils).
#
# Ces valeurs finissent dans des attributs `src="…"` construits en innerHTML
# côté front (accueil non connecté, cartes Top Artistes, écran d'échange).
# Une valeur libre comme `x" onerror="alert(1)` sort de l'attribut : XSS
# stocké chez tout visiteur. Le validateur est la barrière serveur, en plus
# des échappeurs front (S-01/S-02).
#
# Formes acceptées :
#   - URL relative de proxy same-origin : /watt/stream/<clé R2> ou
#     /watt/images/<clé R2> (émises par POST /watt/upload et /watt/upload-image,
#     clés slugifiées ASCII + éventuels espaces/`%` des anciennes clés) ;
#   - URL absolue http(s) (ex. anciennes lignes `https://pub-….r2.dev/…`).
# Tout le reste (javascript:, data:, chemin relatif hors proxy, guillemets,
# chevrons, backtick, antislash, caractères de contrôle) → ValueError → 422.
_MEDIA_URL_RELATIVE_RE = re.compile(r"^/watt/(stream|images)/[A-Za-z0-9._%/ -]+$")
# Caractères de contrôle (0x00-0x1F, 0x7F) + délimiteurs d'attribut HTML.
# L'espace reste toléré (anciennes clés R2 « Mon Son.wav » ; inoffensif
# dans un attribut une fois les guillemets bannis).
_FORBIDDEN_URL_CHARS = set('"\'<>`\\') | {chr(c) for c in range(0, 32)} | {chr(127)}

TRACK_PLATFORMS = ("suno", "udio", "riffusion", "stable_audio", "elevenlabs", "autre")
# Monde officiel d'un son : range le son dans /watt/tracks-catalog (accueil) et
# dans le catalogue du jeu WATT City. Réservé au compte officiel et aux
# administrateurs (vérifié dans services.tracks). Hit Mix n'est plus affiché.
TrackUniverse = Literal["sunset-lover", "jungle-osmose", "night-city"]
TrackPlatform = Literal["suno", "udio", "riffusion", "stable_audio", "elevenlabs", "autre"]


def validate_media_url(v: str | None) -> str | None:
    """Valide une URL média (proxy /watt/… ou http(s) absolue). Vide → None."""
    if v is None:
        return None
    v = v.strip()
    if v == "":
        return None
    if any(ch in _FORBIDDEN_URL_CHARS for ch in v):
        raise ValueError("URL média invalide")
    if v.startswith("/"):
        if not _MEDIA_URL_RELATIVE_RE.match(v):
            raise ValueError(
                "URL relative non autorisée (attendu /watt/stream/… ou /watt/images/…)"
            )
        return v
    try:
        u = HttpUrl(v)  # lève si schéma absent / javascript: / data:
    except Exception as exc:  # pydantic ValidationError ou ValueError selon la version
        raise ValueError("URL média invalide (http(s):// attendu)") from exc
    if u.scheme not in ("http", "https"):
        raise ValueError("Schéma d'URL non autorisé")
    return v



# Lot G — prix maximal d'un pack « recette + beat » : deux produits au prix
# maximal d'un produit (150 Smyles chacun).
PACK_PRICE_MAX = 300

class TrackCreate(BaseModel):
    title: str = Field(min_length=1, max_length=255)
    full_prompt: str = Field(min_length=1)
    # Optionnel ; null = fallback brandColor. Validé par la longueur
    # VARCHAR(7) en base + la regex Pydantic pour garantir l'intégrité.
    color: str | None = Field(default=None, pattern=HEX_COLOR_RE)
    # Sprint 1 PR2 (2026-05-04) — migration POST track Flask → FastAPI.
    # audio_url + r2_key sont les retours de l'upload R2 du fichier audio
    # (endpoint Flask /api/watt/upload existant). On accepte aussi
    # cover_url (endpoint Flask /api/watt/upload-image) pour la pochette,
    # et prompt_id pour lier à un prompt préexistant si dispo.
    audio_url: str | None = Field(default=None, max_length=2048)
    # P2 durée audio (2026-07-30) — renvoyée par POST /watt/upload (calcul
    # serveur pydub) et repostée telle quelle par le front. Borne 10 h.
    duration_seconds: float | None = Field(default=None, ge=0, le=36000)
    r2_key: str | None = Field(default=None, max_length=500)
    cover_url: str | None = Field(default=None, max_length=2048)
    prompt_id: UUID | None = None
    # Tags libres — séparés par des virgules ("chill, dark, guitare, 90bpm")
    tags: str | None = Field(default=None, max_length=500)
    # Plateforme/IA d'origine du son. S-03 (2026-09-02) : enum stricte —
    # aucun CHECK DB n'existe (le `ck_tracks_platform_enum` cité autrefois
    # n'est dans aucune migration) et la valeur est interpolée dans le HTML
    # de la fiche publique (artiste.js, badges.js). Mêmes valeurs que le
    # <select> du dashboard et que PromptPlatform. Vide → None.
    platform: TrackPlatform | None = Field(default=None)
    # C2 — drapeau de placement « beat » (étagère /beats) + BPM optionnel.
    # Le beat n'est PLUS un produit distinct : la recette est LE produit.
    is_beat: bool = False
    bpm: int | None = Field(default=None, ge=40, le=300)
    universe: TrackUniverse | None = None

    @field_validator("platform", mode="before")
    @classmethod
    def normalize_platform(cls, v):
        # "" (select non renseigné) → None ; on normalise la casse/espaces
        # avant la validation Literal.
        if v is None:
            return None
        if isinstance(v, str):
            v = v.strip().lower()
            return v or None
        return v

    @field_validator("audio_url", "cover_url")
    @classmethod
    def validate_media_urls(cls, v: str | None) -> str | None:
        return validate_media_url(v)


class TrackUpdate(BaseModel):
    """
    PATCH partiel d'un track. Permet d'attacher un prompt_id après coup
    (workflow dashboard : créer track → créer prompt → PATCH track avec
    prompt_id obtenu) ou de mettre à jour la cover.
    """

    title: str | None = Field(default=None, min_length=1, max_length=255)
    color: str | None = Field(default=None, pattern=HEX_COLOR_RE)
    cover_url: str | None = Field(default=None, max_length=2048)
    prompt_id: UUID | None = None
    # C1 WattBoard v3 (2026-06-10) — liaison beat. Le workflow création
    # Audio (modes "Beat seul" / "Recette + beat") crée le track, puis le
    # beat (POST /artist/me/beats), puis lie les deux ici. Les colonnes
    # tracks.beat_id / tracks.pack_price_credits existaient en DB depuis la
    # migration beats mais n'étaient PAS écrivables via l'API (gap détecté
    # à l'audit C1). Ownership du beat vérifiée dans services.tracks.
    beat_id: UUID | None = None
    # Prix du pack recette+beat (crédits). Pertinent seulement si le track
    # a un prompt_id ET un beat_id — consommé par POST /pack/{track_id}/buy.
    # Lot G : plafonné à PACK_PRICE_MAX (recette + beat au prix maximal).
    pack_price_credits: int | None = Field(default=None, ge=1, le=PACK_PRICE_MAX)
    # Tags libres — séparés par des virgules ("chill, dark, guitare, 90bpm")
    tags: str | None = Field(default=None, max_length=500)
    # C2 — drapeau beat + BPM modifiables après coup.
    is_beat: bool | None = None
    bpm: int | None = Field(default=None, ge=40, le=300)
    universe: TrackUniverse | None = None
    # S-03 — même enum stricte que TrackCreate (le PATCH n'écrit le champ
    # que s'il est envoyé : exclude_unset côté service).
    platform: TrackPlatform | None = Field(default=None)

    @field_validator("platform", mode="before")
    @classmethod
    def normalize_platform(cls, v):
        if v is None:
            return None
        if isinstance(v, str):
            v = v.strip().lower()
            return v or None
        return v

    @field_validator("cover_url")
    @classmethod
    def validate_cover_url(cls, v: str | None) -> str | None:
        return validate_media_url(v)


class DNARead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    full_prompt: str


class TrackRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    title: str
    audio_url: str | None
    # Lot A (2026-10-07) — clé de stockage interne : lue pour calculer
    # `stream_url`, mais JAMAIS renvoyée au navigateur (exclude=True). Le
    # front écoute via `stream_url` (ou `audio_url`).
    r2_key: str | None = Field(default=None, exclude=True)
    # Lot H — version d'écoute publique ; quand elle existe, r2_key est
    # l'original sous clé secrète et ne sert JAMAIS d'adresse d'écoute.
    apercu_key: str | None = Field(default=None, exclude=True)
    color: str | None
    cover_url: str | None = None
    prompt_id: UUID | None = None
    # C1 — exposés pour le front (cards beat /beats en C2, drawer pack).
    beat_id: UUID | None = None
    pack_price_credits: int | None = None
    # Prix du prompt lié — None si pas de prompt ou non injecté.
    # Peuplé uniquement dans les endpoints playlist detail.
    prompt_price_credits: int | None = None
    tags: str | None = None
    platform: str | None = None
    # C2 — drapeau beat + BPM (cards /beats).
    is_beat: bool = False
    bpm: int | None = None
    universe: str | None = None
    created_at: datetime

    @computed_field  # type: ignore[misc]
    @property
    def stream_url(self) -> str:
        """URL de stream à utiliser côté frontend.

        Priorité :
          1. Proxy same-origin /watt/stream/{r2_key} (pas de CORS, pas de CSP)
             → préféré dès que r2_key est disponible.
          2. URL R2 directe audio_url (fallback si pas de r2_key).
          3. Chaîne vide si aucune des deux n'est disponible.

        La r2_key est encodée segment par segment pour gérer les espaces
        et caractères spéciaux (tirets, accents…) dans les noms de fichiers.
        """
        cle = self.apercu_key or self.r2_key
        if cle:
            encoded = "/".join(quote(seg, safe="") for seg in cle.split("/"))
            return f"/watt/stream/{encoded}"
        if self.audio_url:
            return self.audio_url
        return ""


class TrackWithDNA(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    track: TrackRead
    dna: DNARead
