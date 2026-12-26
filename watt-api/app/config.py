from pydantic_settings import BaseSettings, SettingsConfigDict

# ── Garde-fou SECRET_KEY (S-09, audit A §M1) ─────────────────────────────────
# Le JWT est signé HS256 avec SECRET_KEY : qui la connaît forge un jeton pour
# n'importe quel compte, compte officiel compris. L'ancienne garde de main.py
# ne refusait QUE la valeur littérale "dev-secret-change-in-production" —
# donc `cp .env.example .env` (SECRET_KEY=change-this-to-a-long-random-string)
# passait, et la CI signait avec une clé de 15 octets (PyJWT 2.13 émet
# InsecureKeyLengthWarning en dessous de 32 octets, taille du bloc HS256).
_WEAK_SECRETS = {
    "dev-secret-change-in-production",
    "change-this-to-a-long-random-string",
    "changeme",
    "change-me",
    "secret",
    "ci-flask-secret",
    "test",
    "password",
}

# HS256 = HMAC-SHA256 : une clé plus courte que la sortie du hash (32 octets)
# n'apporte aucune sécurité supplémentaire. C'est le seuil de PyJWT.
SECRET_KEY_MIN_BYTES = 32


def assert_secret_key_strong(key: str | None) -> None:
    """Lève RuntimeError si la clé est absente, un placeholder, ou trop courte.

    Appelée au boot du serveur (app.main.create_app). Les migrations Alembic
    importent app.config mais PAS app.main : la CI migrations n'est pas
    affectée.
    """
    k = (key or "").strip()
    if not k or k.lower() in _WEAK_SECRETS or "change" in k.lower():
        raise RuntimeError(
            "SECRET_KEY absente ou égale à un placeholder public. Définis une "
            "SECRET_KEY forte et aléatoire dans les variables d'environnement "
            "avant de démarrer le serveur (génère-la avec : "
            "python -c \"import secrets; print(secrets.token_urlsafe(48))\")."
        )
    n = len(k.encode("utf-8"))
    if n < SECRET_KEY_MIN_BYTES:
        raise RuntimeError(
            f"SECRET_KEY trop courte ({n} octets) : minimum "
            f"{SECRET_KEY_MIN_BYTES} octets pour HS256. Génère-la avec : "
            "python -c \"import secrets; print(secrets.token_urlsafe(48))\"."
        )



class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    ENVIRONMENT: str = "development"

    # Lot A (2026-10-07) — documentation interactive de l'API (/docs, /redoc,
    # /openapi.json). FERMÉE par défaut, donc en production : elle listait
    # toutes les routes publiquement. À mettre à true seulement en local
    # (`API_DOCS_ENABLED=true` dans le .env de développement).
    API_DOCS_ENABLED: bool = False

    DATABASE_URL: str

    # Clerk : optionnel — non utilisé en prod actuelle (auth via JWT interne).
    # Si activation future de Clerk, définir ces vars en env Railway.
    CLERK_SECRET_KEY: str | None = None
    CLERK_JWKS_URL: str | None = None

    SENTRY_DSN: str | None = None

    # --- Emails transactionnels (Resend) — chantier hygiène revenu 2026-06-10.
    # Sans clé : les emails sont DÉSACTIVÉS proprement (aucune erreur, aucun
    # envoi) — le produit fonctionne à l'identique. Avec clé mais sans domaine
    # vérifié : Resend n'autorise l'envoi que vers l'adresse du compte Resend
    # (mode test) — suffisant tant que le domaine WATT n'est pas déposé.
    RESEND_API_KEY: str | None = None
    # Expéditeur par défaut : domaine de test Resend. À remplacer par
    # "WATT <hello@domaine-officiel>" quand le domaine sera déposé + vérifié.
    EMAIL_FROM: str = "WATT <onboarding@resend.dev>"

    # --- JWT ---
    # Défaut dev-friendly ; en prod DOIT être défini via SECRET_KEY env var.
    SECRET_KEY: str = "dev-secret-change-in-production"
    JWT_ALGORITHM: str = "HS256"
    # Lot G (décision de Tom) : session de 7 jours (avant : 60 minutes, on
    # était déconnecté en pleine écoute). Révocable à tout moment par
    # `token_version` (changement de mot de passe, suppression de compte).
    JWT_EXPIRE_MINUTES: int = 7 * 24 * 60

    # --- Vérification d'email (Phase A — ouverture gratuite) ─────────────
    # NON bloquant par défaut. Tant que False, le login n'exige PAS un email
    # vérifié : on n'enferme pas dehors les comptes bêta déjà créés. Le passer
    # à True (via env Railway, sans redéploiement de code) exigera un email
    # vérifié pour se connecter — à n'activer qu'une fois l'envoi d'emails
    # fiable (domaine WATT vérifié côté Resend) et une page /verifier-email en
    # place, sinon des comptes légitimes seraient bloqués.
    REQUIRE_EMAIL_VERIFIED: bool = False

    # --- CORS ---
    # Liste d'origines autorisées, séparées par des virgules dans le .env.
    # Défaut dev-friendly : Flask local (:8080) et éventuels fronts alternatifs.
    # En prod on met l'URL Railway ici.
    CORS_ALLOWED_ORIGINS: str = (
        "http://localhost:8080,"
        "http://127.0.0.1:8080,"
        "http://localhost:5000,"
        "http://localhost:3000"
    )

    # --- Cloudflare R2 (stockage audio) ---
    # Deux conventions de nommage coexistent :
    #   - Noms "modernes" FastAPI  : R2_ACCESS_KEY_ID / R2_SECRET_ACCESS_KEY / R2_ENDPOINT_URL
    #   - Noms legacy Railway      : R2_ACCESS_KEY / R2_SECRET_KEY / R2_ACCOUNT_ID
    # Les propriétés ci-dessous résolvent automatiquement les deux formes pour
    # ne jamais avoir à retoucher les secrets Railway.
    R2_ACCESS_KEY_ID: str | None = None      # nom moderne (prioritaire)
    R2_ACCESS_KEY: str | None = None          # alias legacy Railway
    R2_SECRET_ACCESS_KEY: str | None = None  # nom moderne (prioritaire)
    R2_SECRET_KEY: str | None = None          # alias legacy Railway
    R2_ENDPOINT_URL: str | None = None       # URL complète (prioritaire)
    R2_ACCOUNT_ID: str | None = None         # alias legacy → construit l'URL
    R2_BUCKET: str = "smyle-play-audio"
    # --- Bucket PRIVÉ pour les IMAGES ORIGINALES payantes ------------------
    # Sécurité (2026-07-25) : l'original d'une image (`images/originals/{uid}`)
    # partage l'UUID de son aperçu public → sa clé est DEVINABLE. Tant qu'il vit
    # dans le bucket PUBLIC, il est atteignable sans achat via l'URL r2.dev.
    # On l'isole donc dans un bucket PRIVÉ dédié. Le service public
    # (audio/covers/aperçus) reste sur R2_BUCKET, inchangé.
    #   • Non défini → effective_private_bucket retombe sur R2_BUCKET : AUCUNE
    #     rupture avant que Tom crée le bucket privé + lance la migration.
    #   • Défini → les originaux sont écrits/lus dans ce bucket privé (lecture
    #     avec fallback public le temps de la migration).
    R2_PRIVATE_BUCKET: str | None = None
    # Domaine PUBLIC r2.dev du bucket (le même que celui des audio_url stockés,
    # ex. https://pub-XXXX.r2.dev). Sert à rediriger le proxy d'images publiques
    # vers l'objet R2 public directement, au lieu de le streamer via le client
    # boto3 backend (fragile : dépend des secrets R2 + du middleware ASGI, a
    # déjà cassé les covers 2 fois). Surchargeable par variable d'env.
    R2_PUBLIC_BASE_URL: str = "https://pub-5d7696b1acd74214b3314fdcab40121f.r2.dev"

    @property
    def effective_private_bucket(self) -> str:
        """Bucket des IMAGES ORIGINALES payantes.

        Retourne R2_PRIVATE_BUCKET s'il est défini, sinon retombe sur le bucket
        public R2_BUCKET — transition sans rupture tant que Tom n'a pas créé le
        bucket privé (les originaux restent alors dans le public, exactement
        comme aujourd'hui). Une fois R2_PRIVATE_BUCKET défini + la migration
        lancée, les originaux vivent dans le bucket privé.
        """
        return self.R2_PRIVATE_BUCKET or self.R2_BUCKET

    @property
    def effective_r2_public_base_url(self) -> str | None:
        base = (self.R2_PUBLIC_BASE_URL or "").strip().rstrip("/")
        return base or None

    @property
    def effective_r2_access_key_id(self) -> str | None:
        return self.R2_ACCESS_KEY_ID or self.R2_ACCESS_KEY

    @property
    def effective_r2_secret_access_key(self) -> str | None:
        return self.R2_SECRET_ACCESS_KEY or self.R2_SECRET_KEY

    @property
    def effective_r2_endpoint_url(self) -> str | None:
        if self.R2_ENDPOINT_URL:
            return self.R2_ENDPOINT_URL
        if self.R2_ACCOUNT_ID:
            return f"https://{self.R2_ACCOUNT_ID}.r2.cloudflarestorage.com"
        return None

    @property
    def jeu_invites_set(self) -> set[str]:
        return {e.strip().lower() for e in self.JEU_INVITES.split(",") if e.strip()}

    @property
    def cors_origins_list(self) -> list[str]:
        """Retourne la liste des origines CORS, en nettoyant les espaces."""
        return [
            origin.strip()
            for origin in self.CORS_ALLOWED_ORIGINS.split(",")
            if origin.strip()
        ]

    # --- MODE LANCEMENT (masquage RÉVERSIBLE des points d'entrée) ─────────
    # Source unique de vérité pour masquer/rallumer des mécaniques encore
    # vides ou trop avancées à l'ouverture publique. RIEN n'est supprimé : on
    # masque seulement le point d'entrée. Réversibilité par item via env.
    #   • MODE_LANCEMENT = True  → mode lancement actif = on masque par défaut.
    #   • SHOW_<ITEM>    = True  → rallume l'item même en mode lancement.
    #   • MODE_LANCEMENT = False → tout est rallumé (fin du lancement).
    # Un item est VISIBLE si : (not MODE_LANCEMENT) or SHOW_<ITEM>.
    # Défauts : tout masqué (MODE_LANCEMENT=True, tous les SHOW_* à False).
    # ── Brique 1 — marché interne en Smyles ──────────────────────────────
    # Quand FEATURE_MARKET_SMYLES est FALSE (défaut), la commission plateforme
    # continue de se comporter exactement comme avant : elle est tracée au
    # ledger (`transactions.platform_fee`) et n'est créditée à personne.
    # Quand elle passe à TRUE, cette même commission est encaissée par le compte
    # trésorerie société (bucket NON retirable). Aucun autre comportement ne
    # change : ni les prix, ni le split, ni la part vendeur.
    # Bascule réversible : repasser à FALSE arrête l'encaissement sans rien
    # casser (les montants déjà encaissés restent acquis et reconstructibles
    # depuis le ledger).
    FEATURE_MARKET_SMYLES: bool = False

    MODE_LANCEMENT: bool = True
    SHOW_PALIERS: bool = False
    SHOW_RESALE: bool = False
    SHOW_PACKS: bool = False
    SHOW_VOIX: bool = False
    SHOW_TROC: bool = False
    SHOW_THE_PLAN: bool = False
    # Lot 1 (plan de pré-lancement, 23/09) — construites mais CACHÉES au
    # lancement, rallumées une par une (sorties mensuelles décidées par
    # l'agent analytique). « Caché = inerte » : une mécanique cachée ne crédite
    # plus rien en arrière-plan (trophées : grant coupé dans le service ;
    # série quotidienne : seule sa route crédite). Données existantes intactes,
    # elles réapparaissent au rallumage.
    # Lot 3 (décision Tom 23/09) : VISIBLE au lancement — c'est le seul moyen
    # d'acheter un ADN. L'interrupteur est gardé pour pouvoir le couper.
    # Coordonnées de l'éditeur affichées sur /legal. Renseignées dans les
    # variables Railway (jamais dans le dépôt, qui est public). Vides → texte
    # de repli « communiqué sur demande » (à éviter en production).
    EDITEUR_ADRESSE: str = ""
    EDITEUR_TELEPHONE: str = ""
    # Lot L — identité légale exigée avant toute vente réelle (garde-fou :
    # l'achat par carte reste fermé tant que ADRESSE + SIREN + MÉDIATEUR ne
    # sont pas renseignés). MEDIATEUR = texte affiché tel quel dans les CGV,
    # ex. « CM2C, 49 rue de Ponthieu, 75008 Paris — www.cm2c.net ».
    EDITEUR_SIREN: str = ""
    EDITEUR_MEDIATEUR: str = ""
    # Adresse publique du site (liens de paiement, emails). Évite de dépendre
    # de l'en-tête Host derrière le proxy.
    PUBLIC_BASE_URL: str = ""
    # Lot L — conditions d'achat par carte (relâchables par variable).
    ACHAT_MAJEUR_REQUIS: bool = True
    ACHAT_EXIGE_EMAIL_VERIFIE: bool = True
    # Lot O (03/11) — plafond anti-fraude des comptes récents (0 = aucun).
    ACHAT_PLAFOND_24H_CENTS: int = 30000
    ACHAT_COMPTE_RECENT_JOURS: int = 30
    # Lot L : OFF — les ADN sont masqués (SHOW_ADN), leurs offres aussi.
    SHOW_OFFRES_ADN: bool = False    # offres sur ADN (/adn-offers)
    # Lot J (21/10/2026) — simplification : les ADN (musical, visuel, de
    # playlist) ne sont plus proposés à la création ni mis en avant sur les
    # cartes au lancement. Rien n'est supprimé : SHOW_ADN=true les rallume.
    SHOW_ADN: bool = False
    SHOW_MESSAGERIE: bool = False   # messagerie privée (/messages)
    SHOW_SERIE: bool = False        # série quotidienne (/streak)
    SHOW_TROPHEES: bool = False     # trophées + leurs récompenses en Smyles
    SHOW_BEATS: bool = False        # création / achat de beats, packs recette+beat
    SHOW_ALBUMS: bool = False       # albums + ADN d'album
    # Refonte de l'interface (nov. 2026) — nouvel habillage livré lot par
    # lot. Fermé par défaut ; indépendant de MODE_LANCEMENT (couper le mode
    # lancement ne l'allume pas). SHOW_REFONTE=true charge ui/pwa/refonte.css.
    SHOW_REFONTE: bool = False
    # S-11 (2026-09-04, annexe A §M5) — l'achat de Smyles est masqué tant
    # que Stripe n'est pas branché : /credits/grant répond 403 à tout
    # compte non is_official, donc la modale d'achat promettait une
    # transaction impossible. Rallumable par SHOW_ACHAT_SMYLES=true.
    SHOW_ACHAT_SMYLES: bool = False
    # K-08 (2026-09-04, annexe B §5) — tout ce qui chiffre en EUROS est un
    # item de mode lancement a part entiere : page /tarifs, grille
    # « Repere SMYLES » du dashboard, previews « ≈ X€ ». Tant que Stripe
    # n'est pas branche, ces surfaces annoncent une conversion que rien
    # n'honore. Rallumable par SHOW_EUROS=true.
    SHOW_EUROS: bool = False

    # ── Brique 2 — programme PIONNIER ────────────────────────────────────
    # false (défaut) : aucun effet du statut Pionnier. Pas d'attribution en
    # direct, pas de compteur public, et le taux Pionnier (10 %) N'EST PAS
    # appliqué aux ventes — même pour un compte qui aurait déjà un rang.
    # L'action admin de rattrapage, elle, reste utilisable flag OFF : c'est
    # précisément l'ordre recommandé (rattrapage d'abord, puis activation).
    # true : attribution en direct à la première publication, compteur
    # « places restantes » public, et taux Pionnier appliqué.
    FEATURE_PIONEER: bool = False
    # Lot I — le rang Pionnier EN DIRECT exige un code d'invitation à usage
    # unique (app/services/pioneer_codes.py). true (défaut) : lancement « sur
    # invitation » ; false : retour au « premier qui publie ». Le rattrapage
    # admin des créateurs bêta n'exige jamais de code.
    PIONEER_CODE_REQUIRED: bool = True

    # ── Brique 5 — achat de Smyles par carte (Stripe Checkout), Lot 3 ────
    # Clés UNIQUEMENT par variables d'environnement (Railway) — jamais dans le
    # code ni dans git. Sans clé secrète, l'achat répond 503 « indisponible ».
    # Clés de TEST (sk_test_…) tant que Tom n'a pas son compte réel.
    STRIPE_SECRET_KEY: str | None = None
    STRIPE_WEBHOOK_SECRET: str | None = None
    STRIPE_PUBLISHABLE_KEY: str | None = None
    # Mention de franchise en base de TVA (micro-entreprise), affichée sur la
    # page de paiement et reprise sur le reçu Stripe. À activer si Tom est en
    # franchise (art. 293 B du CGI).
    MENTION_TVA_FRANCHISE: bool = False

    # Lot 2 — date d'ouverture publique (AAAA-MM-JJ). Sert au tableau « Prêt à
    # sortir » (critère « 6 mois depuis le lancement » de la sortie M6).
    DATE_LANCEMENT: str = "2026-11-01"

    # ══ Étape 3 — moteurs de croissance (chaque brique OFF par défaut) ════
    # Tous les comptages d'« actifs » utilisent la définition UNIQUE de
    # `launch_readiness.SQL_CTE_ACTIFS` (même chiffre que « Prêt à sortir »).

    # ── Objectif collectif « 1000 actifs » (Brique 3) ─────────────────────
    # false : l'endpoint public /objectif/actifs répond 404 et la barre de
    # progression reste masquée. true : barre publique (accueil + tableau de
    # bord). Franchir un palier n'ouvre AUCUN retrait : simple affichage.
    FEATURE_GOAL: bool = False
    GOAL_CIBLE_ACTIFS: int = 1000
    GOAL_PALIERS: list[int] = [500, 1000, 2500]
    # Date limite annoncée publiquement pour l'ouverture du retrait en euros.
    GOAL_RETRAIT_AU_PLUS_TARD: str = "2027-05-01"

    # ── Seuil d'abonnés pour vendre (Brique 4) ────────────────────────────
    # false : tout le monde peut mettre en vente (comportement actuel).
    # true : pour METTRE EN VENTE un contenu payant, il faut un nombre
    # d'abonnés RÉELS qui dépend de la taille de la plateforme (en actifs).
    # Paliers [actifs minimum, abonnés requis], lus du plus grand au plus petit.
    FEATURE_SELL_GATE: bool = False
    SELL_GATE_PALIERS: list[tuple[int, int]] = [
        (0, 5), (500, 15), (2000, 30), (10000, 50),
    ]
    # Jour d'activation du seuil (AAAA-MM-JJ). DROITS ACQUIS : un créateur qui
    # avait déjà un contenu payant créé AVANT cette date garde le droit de
    # vendre. À renseigner le jour où FEATURE_SELL_GATE passe à true. Vide =
    # « maintenant » (tout contenu payant existant donne le droit).
    SELL_GATE_DEPUIS: str = ""

    # ── Jeu WATT City (page /jeu) ─────────────────────────────────────────
    # Adresse du jeu, sur une AUTRE origine que le site (stockage Cloudflare).
    # Vide = la page dit que la ville se prépare.
    JEU_URL: str = ""
    # Emails des comptes invités, séparés par des virgules. Les comptes admin
    # entrent toujours ; tous les autres reçoivent un 404.
    JEU_INVITES: str = ""

    # ── Quêtes de parrainage (Brique 2, volet quêtes) ─────────────────────
    # false : aucune quête versée, progression masquée. true : paliers de
    # filleuls ACTIFS → Smyles PROMO (non retirables), une seule fois par
    # palier et par parrain. [filleuls actifs requis, Smyles versés].
    FEATURE_QUETES_PARRAINAGE: bool = False
    QUETES_PARRAINAGE_PALIERS: list[tuple[int, int]] = [(3, 30), (10, 100), (25, 250)]
    # Palier qui donne le badge « Ambassadeur ».
    QUETES_PARRAINAGE_PALIER_AMBASSADEUR: int = 25
    # Plafond GLOBAL anti-abus : Smyles de quêtes versés sur 24 h glissantes,
    # toute la plateforme confondue. Au-delà, le versement attend (il sera
    # repris à la visite suivante du parrain, rien n'est perdu).
    QUETES_PARRAINAGE_PLAFOND_24H: int = 30000

    # ══ Étape 5 — sécurité ═══════════════════════════════════════════════

    # ── Limitation anti-attaques (rate limit) ─────────────────────────────
    # REDIS_URL vide (cas actuel en prod) : compteur en MÉMOIRE, propre à
    # chaque worker uvicorn (2 workers → limite effective ≈ 2×) et remis à
    # zéro à chaque redéploiement — un avertissement est écrit au démarrage.
    # REDIS_URL défini (ex. ${{Redis.REDIS_URL}} sur Railway) : compteur
    # PARTAGÉ entre les workers et conservé entre deux déploiements. Si Redis
    # tombe, la limite repasse automatiquement en mémoire (aucun blocage).
    REDIS_URL: str | None = None
    # Limites par famille (syntaxe « N/période », plusieurs séparées par « ; »).
    # Clé = IP réelle du client (cf. app.core.ratelimit.client_ip).
    # Calibrage : assez bas pour casser un robot, assez haut pour qu'un lieu
    # partagé (Wi-Fi d'une soirée de lancement, opérateur mobile qui met
    # beaucoup d'abonnés derrière une même IP) ne bloque pas des humains.
    # Modifiables par variable d'environnement sans toucher au code.
    RATE_LIMIT_LOGIN: str = "8/minute;60/hour"
    RATE_LIMIT_REGISTER: str = "10/hour;40/day"
    RATE_LIMIT_FORGOT_PASSWORD: str = "3/15minutes;10/day"
    RATE_LIMIT_RESEND_VERIFICATION: str = "3/15minutes;10/day"
    RATE_LIMIT_RESET_PASSWORD: str = "10/hour"
    RATE_LIMIT_UPLOAD: str = "15/minute;120/hour"
    RATE_LIMIT_PURCHASE: str = "20/minute;300/hour"

    # ── Politique de sécurité du navigateur (CSP) ─────────────────────────
    # false (défaut) : la CSP est envoyée en « Report-Only » — le navigateur
    # SIGNALE les violations (console + POST /securite/csp-rapport → logs)
    # mais ne bloque rien. true : la même politique BLOQUE. À allumer par Tom
    # après vérification (aucune violation dans les logs sur les pages clés).
    CSP_ENFORCE: bool = False

    # ── Contrôle des fichiers envoyés (tailles max par type, en Mo) ───────
    UPLOAD_MAX_IMAGE_MB: int = 20     # images IA vendables + galerie
    UPLOAD_MAX_AVATAR_MB: int = 5     # avatar, bannière, pochette (/watt/upload-image)
    UPLOAD_MAX_AUDIO_MB: int = 50     # sons (/watt/upload)
    UPLOAD_MAX_VOICE_MB: int = 20     # échantillons de voix (/watt/upload-voice)
    UPLOAD_MAX_VIDEO_MB: int = 25     # vidéo de couverture de playlist
    # Plafond d'une requête d'envoi complète (plusieurs fichiers d'une galerie
    # compris) : refusée AVANT d'être écrite sur le disque du serveur.
    UPLOAD_MAX_REQUEST_MB: int = 300
    # Garde-fou mémoire : une image de plus de N pixels est refusée (son
    # aperçu serait décodé en entier en mémoire — bombe de décompression).
    # Lot E : 40 Mpx (≈ 160 Mo décodée en RGBA, contre 360 Mo à 90 Mpx) —
    # largement au-dessus d'une photo de téléphone (12 à 24 Mpx).
    UPLOAD_MAX_IMAGE_PIXELS: int = 40_000_000

    def _item_visible(self, show: bool) -> bool:
        """VISIBLE si le mode lancement est désactivé, ou si l'item est
        explicitement rallumé via son drapeau SHOW_*."""
        return (not self.MODE_LANCEMENT) or show

    def launch_flags_dict(self) -> dict[str, bool]:
        """Dict des booléens VISIBLE finaux consommé par le front (et l'API).
        True = l'item doit être affiché ; False = masqué."""
        return {
            "paliers": self._item_visible(self.SHOW_PALIERS),
            "resale": self._item_visible(self.SHOW_RESALE),
            "packs": self._item_visible(self.SHOW_PACKS),
            "voix": self._item_visible(self.SHOW_VOIX),
            "troc": self._item_visible(self.SHOW_TROC),
            "thePlan": self._item_visible(self.SHOW_THE_PLAN),
            "achatSmyles": self._item_visible(self.SHOW_ACHAT_SMYLES),
            "euros": self._item_visible(self.SHOW_EUROS),
            "offresAdn": self._item_visible(self.SHOW_OFFRES_ADN),
            "adn": self._item_visible(self.SHOW_ADN),
            "messagerie": self._item_visible(self.SHOW_MESSAGERIE),
            "serie": self._item_visible(self.SHOW_SERIE),
            "trophees": self._item_visible(self.SHOW_TROPHEES),
            "beats": self._item_visible(self.SHOW_BEATS),
            "albums": self._item_visible(self.SHOW_ALBUMS),
            # Pas de _item_visible : la refonte ne s'allume que sur demande.
            "refonte": bool(self.SHOW_REFONTE),
        }


settings = Settings()
