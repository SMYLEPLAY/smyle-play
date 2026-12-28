/* ═══════════════════════════════════════════════════════════════════════════
   C2 (2026-06-12) — DRAWER D'ACHAT UNIFIÉ · window.PurchaseDrawer
   ─────────────────────────────────────────────────────────────────────────
   UN seul composant d'achat pour toute la plateforme : récap produit,
   3 repères (écoute libre · achat = recette, ou fichier + recette pour un beat · provenance IA),
   marché primaire/secondaire (sons), confirmation, erreurs humanisées.

   Usage :
     PurchaseDrawer.open({
       type:  'son' | 'adn-artist' | 'voix' | 'playlist',
       id:    '<uuid produit>',
       title: 'Nom affiché',
       price: 120,                    // Smyles (affichage)
       artistName: 'Nom artiste',     // optionnel
       platform:   'suno',            // optionnel (provenance)
       onSuccess:  (resp) => {},      // optionnel
     });

   Dépendances souples : window.apiFetch (Bearer), window.showToast /
   smyleToast, window.openAuthModal. Tout est optionnel → dégradation propre.
   Auto-injecte son CSS (pd-*) : fonctionne sur toutes les pages.
   ═══════════════════════════════════════════════════════════════════════ */
(function () {
  'use strict';

  var ENDPOINTS = {
    'son':        '/unlocks/prompts/',
    // C4 ③ — une image est une ligne `prompts` (product_type='image') : achat
    // via le MÊME endpoint d'unlock prompt (mint #X/N inclus). On distingue
    // juste le type pour adapter les repères/toasts.
    'image':      '/unlocks/prompts/',
    'voix':       '/unlocks/voices/',
  };
  // K-04 (2026-09-04, annexe B §M17) — 'adn-artist', 'visual-adn' et 'playlist'
  // ne figurent plus ici : ces trois types sont routés vers AdnOfferModal par
  // OFFER_ONLY_TYPES ci-dessous, et leurs routes d'unlock direct répondent
  // 410 Gone (« ADN uniquement sur offre »). Une table qui les citait encore
  // laissait croire à un chemin d'achat direct qui n'existe plus.
  var TYPE_LABELS = {
    'son':        '🧬 Recette',
    'beat':       '🥁 Beat · fichier + licence',
    'image':      '🖼️ Recette + image originale',
    'adn-artist': '🧬 ADN d’artiste',
    'visual-adn': '🎨 ADN visuel d’artiste',
    'voix':       '🎙 Voix',
    'playlist':   '🎚 ADN de playlist',
  };
  var SUCCESS_TOASTS = {
    'son':        'Recette débloquée 🔓 — retrouve-la dans ta bibliothèque',
    'beat':       'Beat débloqué 🔓 — fichier + licence dans ta bibliothèque',
    'image':      'Image débloquée 🔓 — recette + original dans ta bibliothèque',
    'adn-artist': 'ADN débloqué 🧬 — retrouve-le dans ta bibliothèque',
    'visual-adn': 'ADN visuel débloqué 🎨 — retrouve-le dans ta bibliothèque',
    'voix':       'Voix débloquée 🎙 — retrouve-la dans ta bibliothèque',
    'playlist':   'ADN Playlist débloqué 🎚 — retrouve-le dans ta bibliothèque',
  };
  // Lot K — équivalent en euros affiché à côté du prix en Smyles DÈS QUE
  // l'achat de Smyles par carte est ouvert (avant, aucun euro n'est en jeu).
  // Base : pack de 500 Smyles à 35 € (0,07 € le Smyle) ; le prix réel dépend
  // du pack acheté (0,065 à 0,08 €), d'où le « ≈ ».
  var EUR_PAR_SMYLE = 0.07;
  function _eurosVisibles() { return !!(window.WATT_LAUNCH && window.WATT_LAUNCH.achatSmyles); }
  function _enEuros(n) {
    var e = Math.round(Number(n) * EUR_PAR_SMYLE * 100) / 100;
    return '≈ ' + e.toFixed(2).replace('.', ',') + ' €';
  }
  var PLATFORM_LABELS = { suno: 'Suno', udio: 'Udio', riffusion: 'Riffusion', stable_audio: 'Stable Audio', elevenlabs: 'ElevenLabs Music', midjourney: 'Midjourney', dalle: 'DALL·E', flux: 'Flux', stable_diffusion: 'Stable Diffusion', chatgpt: 'ChatGPT', ideogram: 'Ideogram', leonardo: 'Leonardo', firefly: 'Adobe Firefly', google: 'Google (Imagen / Nano Banana)', recraft: 'Recraft', seedream: 'Seedream', grok: 'Grok', autre: 'Autre' };

  function _esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }

  function _toast(msg, type) {
    if (window.smyleToast) return window.smyleToast(msg, { type: type || 'info' });
    if (window.showToast) return window.showToast(msg);
  }

  /* C4 Œuvre complète — bloc « produit lié » (achat séparé). Sur un drawer
     IMAGE : montre le SON lié (opts.linkedSound). Sur un drawer SON : montre
     l'IMAGE liée (opts.linkedImage). Ne révèle QUE titre/aperçu/prix : aucune
     recette. Le bouton réouvre le drawer du partenaire (achat indépendant). */
  function _linkedBlockHtml(type, opts) {
    var ls = opts.linkedSound, li = opts.linkedImage;
    if (type === 'image' && ls && ls.id) {
      var cover = ls.coverUrl
        ? '<img class="pd-linked-thumb" src="' + _esc(ls.coverUrl) + '" alt="" />'
        : '<span class="pd-linked-thumb pd-linked-thumb--ph">🎵</span>';
      return '<div class="pd-linked" data-link-kind="son" data-link-id="' + _esc(ls.id) + '">' +
        cover +
        '<div class="pd-linked-meta"><span class="pd-linked-kicker">🎵 Son lié</span>' +
        '<span class="pd-linked-title">' + _esc(ls.title || 'Son lié') + '</span>' +
        (ls.priceCredits != null ? '<span class="pd-linked-price">' + _esc(ls.priceCredits) + ' Smyles</span>' : '') +
        '</div><button type="button" class="pd-linked-go">Écouter / voir</button></div>';
    }
    if (type === 'son' && li && li.id) {
      var prev = li.previewKey
        ? '<img class="pd-linked-thumb" src="/watt/images/' + _esc(li.previewKey) + '" alt="" />'
        : '<span class="pd-linked-thumb pd-linked-thumb--ph">🖼</span>';
      return '<div class="pd-linked" data-link-kind="image" data-link-id="' + _esc(li.id) + '">' +
        prev +
        '<div class="pd-linked-meta"><span class="pd-linked-kicker">🖼 Visuel lié</span>' +
        '<span class="pd-linked-title">Image liée</span>' +
        (li.priceCredits != null ? '<span class="pd-linked-price">' + _esc(li.priceCredits) + ' Smyles</span>' : '') +
        '</div><button type="button" class="pd-linked-go">Voir l\'image</button></div>';
    }
    return '';
  }

  function _injectCss() {
    if (document.getElementById('pd-styles')) return;
    var s = document.createElement('style');
    s.id = 'pd-styles';
    s.textContent =
      '.pd-overlay{position:fixed;inset:0;background:rgba(8,6,18,.72);backdrop-filter:blur(3px);z-index:1300;display:flex;align-items:flex-end;justify-content:center;animation:pdFade .18s ease}' +
      '@media(min-width:640px){.pd-overlay{align-items:center}}' +
      '@keyframes pdFade{from{opacity:0}to{opacity:1}}' +
      '.pd-box{width:100%;max-width:430px;background:#16121f;border:1px solid rgba(124,92,255,.28);border-radius:18px 18px 0 0;padding:22px 22px 18px;position:relative;animation:pdUp .22s ease;box-shadow:0 -8px 48px rgba(0,0,0,.5)}' +
      '@media(min-width:640px){.pd-box{border-radius:18px}}' +
      '@keyframes pdUp{from{transform:translateY(24px);opacity:0}to{transform:translateY(0);opacity:1}}' +
      '.pd-close{position:absolute;top:10px;right:14px;background:none;border:none;color:#a09cb8;font-size:22px;cursor:pointer;line-height:1}' +
      '.pd-kicker{font-size:.72rem;font-weight:700;letter-spacing:.08em;text-transform:uppercase;color:#8b7bd8;margin:0 0 4px}' +
      '.pd-title{margin:0 0 2px;font-size:1.12rem;color:#f3f0ff;font-weight:700}' +
      '.pd-artist{margin:0 0 12px;font-size:.82rem;color:#a09cb8}' +
      '.pd-desc{margin:0 0 12px;font-size:.86rem;line-height:1.45;color:#c9c5dd;font-style:italic}' +
      '.pd-reperes{list-style:none;margin:0 0 12px;padding:10px 12px;border:1px solid rgba(255,255,255,.07);border-radius:12px;background:rgba(255,255,255,.025);display:flex;flex-direction:column;gap:6px}' +
      '.pd-reperes li{font-size:.8rem;color:#cfc9e0;display:flex;gap:7px;align-items:baseline}' +
      '.pd-market{font-size:.78rem;color:#a79fc0;line-height:1.6;margin:0 0 12px;min-height:0}' +
      '.pd-price-row{display:flex;align-items:baseline;gap:6px;margin:0 0 14px}' +
      '.pd-price{font-size:1.7rem;font-weight:800;color:#cbb3ff}' +
      '.pd-price-unit{font-size:.85rem;color:#8b7bd8;font-weight:600}' +
      '.pd-price-eur{font-size:.8rem;color:#a09cb8;margin-left:6px}' +
      '.pd-actions{display:flex;gap:10px}' +
      '.pd-cancel{flex:0 0 auto;padding:11px 16px;border-radius:11px;border:1px solid rgba(255,255,255,.14);background:none;color:#cfc9e0;font-weight:600;cursor:pointer}' +
      '.pd-confirm{flex:1;padding:11px 16px;border-radius:11px;border:none;background:linear-gradient(135deg,#7c5cff,#9d4dff);color:#fff;font-weight:700;cursor:pointer;font-size:.95rem}' +
      '.pd-confirm:disabled{opacity:.55;cursor:default}' +
      '.pd-note{margin:10px 0 0;font-size:.72rem;color:#7d7794;text-align:center}' +
      /* C4 Œuvre complète — bloc produit lié (bleu électrique WATT). */
      '.pd-linked{display:flex;align-items:center;gap:10px;margin:0 0 12px;padding:8px 10px;border:1px solid rgba(0,85,255,.4);border-radius:12px;background:rgba(0,85,255,.08);cursor:pointer}' +
      '.pd-linked:hover{background:rgba(0,85,255,.14)}' +
      '.pd-linked-thumb{width:42px;height:42px;border-radius:8px;object-fit:cover;flex:0 0 auto;display:flex;align-items:center;justify-content:center;background:rgba(255,255,255,.06);font-size:18px}' +
      '.pd-linked-meta{flex:1;min-width:0;display:flex;flex-direction:column;gap:1px}' +
      '.pd-linked-kicker{font-size:.66rem;font-weight:700;letter-spacing:.04em;color:#6da4ff;text-transform:uppercase}' +
      '.pd-linked-title{font-size:.84rem;color:#f3f0ff;font-weight:600;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}' +
      '.pd-linked-price{font-size:.72rem;color:#a09cb8}' +
      '.pd-linked-go{flex:0 0 auto;padding:6px 10px;border-radius:9px;border:1px solid rgba(0,85,255,.5);background:none;color:#9dc0ff;font-size:.74rem;font-weight:600;cursor:pointer}';
    document.head.appendChild(s);
  }

  function close() {
    var ov = document.getElementById('pd-overlay');
    if (ov && ov.parentNode) ov.parentNode.removeChild(ov);
    document.removeEventListener('keydown', _onEsc);
  }

  function _onEsc(e) { if (e.key === 'Escape') close(); }

  // OFFRES-ADN (2026-07-03) : les ADN ne s'achètent plus en direct
  // (backend 410) — vente sur proposition uniquement. Le drawer redirige
  // ces types vers le modal « Faire une offre » (étape 3).
  var OFFER_ONLY_TYPES = {
    'playlist':   'playlist_adn',
    'visual-adn': 'visual_adn',
    'adn-artist': 'profile_adn',
  };
  function _knownType(t) { return !!(ENDPOINTS[t] || OFFER_ONLY_TYPES[t]); }

  // Lot M — Wishlist / J'aime / + Playlist directement dans le panneau
  // d'achat. Le son a besoin de l'identifiant du MORCEAU (opts.trackId) ;
  // l'image se like par son propre identifiant.
  function _socialHtml(type, id, opts) {
    var b = [];
    if (opts.trackId) {
      b.push('<button type="button" class="like-btn watt-soc" data-like-btn="' + _esc(opts.trackId) + '"><span class="watt-soc-lbl">Wishlist</span></button>');
      b.push('<button type="button" class="add-to-pl-btn watt-soc" data-add-to-playlist="' + _esc(opts.trackId) + '"><span class="watt-soc-lbl">Playlist</span></button>');
    }
    if (type === 'image' && id) {
      b.push('<button type="button" class="like-btn watt-soc" data-img-like-btn="' + _esc(id) + '"><span class="watt-soc-lbl">J\'aime</span></button>');
    }
    return b.length ? '<div class="watt-soc-row pd-social">' + b.join('') + '</div>' : '';
  }

  // Décision 02/11 — un SON donne la recette (pas le fichier) ; un BEAT donne
  // le fichier sous licence. Le panneau le dit AVANT l'achat ; la nature du
  // produit est confirmée par la fiche publique (fichier_inclus).
  function _achatSonHtml(beat) {
    return beat
      ? 'Achat = <strong>le fichier du beat + sa recette</strong>, téléchargeable depuis ta bibliothèque.'
      : 'Achat = <strong>la recette</strong> pour créer ton propre son. Le son s’écoute sur WATT, son fichier audio n’est pas inclus.';
  }
  function _licenceSonHtml(beat) {
    return beat
      ? '📜 <span>Licence beat : utilisable dans <strong>tes morceaux, même publiés ou vendus</strong> · crédit « prod. by » obligatoire · Content ID interdit (sauf exclusivité) · revente du fichier interdite (<a href="/legal#cgu" target="_blank" rel="noopener">CGU art. 11</a>).</span>'
      : '📜 <span>La recette est réutilisable dans <strong>tes créations</strong>, même publiées ou vendues — revente telle quelle interdite (<a href="/legal#cgu" target="_blank" rel="noopener">CGU art. 11</a>).</span>';
  }
  function _confirmerNatureSon(ov, id, opts) {
    if (!window.apiFetch || opts.isBeat != null) return;
    window.apiFetch('/catalog/prompts/' + encodeURIComponent(id), { auth: false }).then(function (d) {
      if (!d || !d.fichier_inclus || !ov.parentNode) return;
      var k = ov.querySelector('.pd-kicker'); if (k) k.textContent = TYPE_LABELS.beat;
      var a = ov.querySelector('#pd-li-achat'); if (a) a.innerHTML = '🔓 <span>' + _achatSonHtml(true) + '</span>';
      var l = ov.querySelector('#pd-li-licence'); if (l) l.innerHTML = _licenceSonHtml(true);
      ov.dataset.beat = '1';
    }).catch(function () { /* silencieux : le libellé « recette » reste */ });
  }

  function open(opts) {
    opts = opts || {};
    // K-04 — un type « offre uniquement » n'est plus dans ENDPOINTS : sans ce
    // test il retomberait sur 'son' et lancerait un achat direct.
    var type  = _knownType(opts.type) ? opts.type : 'son';
    var id    = opts.id;
    if (!id) return;
    if (OFFER_ONLY_TYPES[type]) {
      if (window.AdnOfferModal) {
        window.AdnOfferModal.open({
          targetType: OFFER_ONLY_TYPES[type],
          targetId:   id,
          title:      opts.title || null,
          artistName: opts.artistName || null,
        });
      } else {
        _toast('🤝 Cet ADN se vend sur proposition — fais une offre depuis sa fiche.', 'info');
      }
      return;
    }
    if (document.getElementById('pd-overlay')) return;
    _injectCss();

    var price  = (opts.price != null && isFinite(opts.price)) ? opts.price : null;
    var title  = opts.title || 'Cet exemplaire';
    var platformKey = (opts.platform || '').trim().toLowerCase();
    // Lot J — la règle de réutilisation (CGU art. 11) est dite AVANT l'achat.
    var _LICENCE_LI = '<li>📜 <span>Réutilisable dans <strong>tes créations</strong>, même publiées ou vendues — revente telle quelle interdite (<a href="/legal#cgu" target="_blank" rel="noopener">CGU art. 11</a>).</span></li>';
    var platformLbl = PLATFORM_LABELS[platformKey] || (platformKey || null);

    var reperes;
    if (type === 'image') {
      // C4 ③ — repères image : aperçu public, achat = recette + original,
      // provenance, + règle d'honnêteté (résultats similaires, jamais identiques).
      reperes =
        '<li>👁️ <span>L’aperçu reste <strong>public pour tout le monde</strong> — tu achètes la possession, pas la vue.</span></li>' +
        '<li>🔓 <span>Achat = <strong>recette + image originale</strong>, téléchargeable depuis ta bibliothèque.</span></li>' +
        '<li>⚡ <span>Provenance déclarée' + (platformLbl ? ' : <strong>' + _esc(platformLbl) + '</strong>' : ' (IA nommée sur la fiche)') + '.</span></li>' +
        '<li>♻️ <span>Honnêteté : une recette donne des <strong>résultats similaires, jamais identiques</strong>.</span></li>' +
        _LICENCE_LI;
    } else {
      reperes =
        '<li>🎧 <span>L’écoute est <strong>libre avec un compte gratuit</strong> — tu achètes la possession, pas l’accès.</span></li>' +
        (type === 'voix'
          ? '<li>🔓 <span>Achat = <strong>le fichier voix complet</strong> (la preview 30 s devient intégrale).</span></li>'
          : '<li id="pd-li-achat">🔓 <span>' + _achatSonHtml(!!opts.isBeat) + '</span></li>') +
        '<li>⚡ <span>Provenance déclarée' + (platformLbl ? ' : <strong>' + _esc(platformLbl) + '</strong>' : ' (IA nommée sur la fiche)') + '.</span></li>' +
        (type === 'voix' ? '' : '<li id="pd-li-licence">' + _licenceSonHtml(!!opts.isBeat) + '</li>');
    }

    var ov = document.createElement('div');
    ov.id = 'pd-overlay';
    ov.className = 'pd-overlay';
    ov.innerHTML =
      '<div class="pd-box" role="dialog" aria-modal="true" aria-label="Confirmer l’achat">' +
        '<button class="pd-close" aria-label="Fermer">&times;</button>' +
        '<p class="pd-kicker">' + _esc(TYPE_LABELS[(type === 'son' && opts.isBeat) ? 'beat' : type]) + '</p>' +
        '<h3 class="pd-title">' + _esc(title) + '</h3>' +
        (opts.artistName ? '<p class="pd-artist">par ' + _esc(opts.artistName) + '</p>' : '<p class="pd-artist"></p>') +
        (opts.desc ? '<p class="pd-desc">' + _esc(opts.desc) + '</p>' : '') +
        _socialHtml(type, id, opts) +
        '<ul class="pd-reperes">' + reperes + '</ul>' +
        '<div class="pd-market" id="pd-market"></div>' +
        _linkedBlockHtml(type, opts) +
        '<div class="pd-price-row"><span class="pd-price">' + (price != null ? price : '—') + '</span><span class="pd-price-unit">Smyles</span>' +
          (_eurosVisibles() && price != null ? '<span class="pd-price-eur">' + _esc(_enEuros(price)) + '</span>' : '') + '</div>' +
        '<div class="pd-actions">' +
          '<button class="pd-cancel" type="button">Annuler</button>' +
          '<button class="pd-confirm" type="button">Débloquer' + (price != null ? ' · ' + price : '') + ' ⚡</button>' +
        '</div>' +
        '<p class="pd-note">Exemplaire ajouté à ta bibliothèque immédiatement après achat.</p>' +
      '</div>';
    document.body.appendChild(ov);
    try { if (window.SmylePlaylists && window.SmylePlaylists.refreshLiked) window.SmylePlaylists.refreshLiked(); } catch (_) {}
    if (type === 'son') _confirmerNatureSon(ov, id, opts);

    ov.addEventListener('click', function (e) { if (e.target === ov) close(); });
    ov.querySelector('.pd-close').addEventListener('click', close);
    ov.querySelector('.pd-cancel').addEventListener('click', close);
    document.addEventListener('keydown', _onEsc);

    // C4 — clic sur le produit lié : ferme ce drawer et ouvre celui du
    // partenaire (achat séparé). Le partenaire est un autre prompt.
    var linkedEl = ov.querySelector('.pd-linked');
    if (linkedEl) {
      linkedEl.addEventListener('click', function () {
        var kind = linkedEl.getAttribute('data-link-kind');
        var lid  = linkedEl.getAttribute('data-link-id');
        if (!lid) return;
        close();
        var partner = (kind === 'son')
          ? (opts.linkedSound || {}) : (opts.linkedImage || {});
        open({
          type:  (kind === 'son') ? 'son' : 'image',
          id:    lid,
          title: partner.title || (kind === 'son' ? 'Son lié' : 'Image liée'),
          price: partner.priceCredits,
        });
      });
    }

    // Marché primaire/secondaire — modèle fiche canonique. Sons ET images
    // (toutes deux des lignes `prompts`, donc /resale/prompt/{id}/market gère
    // l'édition limitée #X/N et les reventes de la même façon).
    if ((type === 'son' || type === 'image') && window.apiFetch) {
      (function () {
        window.apiFetch('/resale/prompt/' + encodeURIComponent(id) + '/market').then(function (m) {
          var el = document.getElementById('pd-market');
          if (!el || !m) return;
          var parts = [];
          // Statut du vendeur (art. L111-7 II du Code de la consommation),
          // dit AVANT l'achat. Absent de la réponse → rien d'affiché.
          if (m.seller_pro === true) {
            parts.push('🏢 Vendu par un <strong>professionnel</strong>');
          } else if (m.seller_pro === false) {
            parts.push('👤 Vendu par un <strong>particulier</strong> : le droit de rétractation et les garanties du droit de la consommation ne s’appliquent pas à cet achat (<a href="/legal#fonctionnement" target="_blank" rel="noopener">CGU art. 8 bis</a>)');
          }
          if (m.is_limited) {
            if (m.supply_left > 0) parts.push('🎟️ Édition limitée · <strong>' + m.supply_left + '/' + m.max_supply + '</strong> au prix officiel');
            else parts.push('🔴 Édition limitée <strong>épuisée</strong> en primaire');
          } else {
            parts.push('♾️ Édition ouverte');
          }
          // MODE_LANCEMENT — le marché secondaire n'est pas VISIBLE : on
          // n'annonce pas une revente sur laquelle l'acheteur ne peut pas
          // cliquer. Défensif : drapeau absent → masqué.
          var _resaleOn = !!(window.WATT_LAUNCH && window.WATT_LAUNCH.resale);
          if (_resaleOn && m.secondary && m.secondary.length) {
            parts.push('♻️ <strong>' + m.secondary.length + '</strong> en revente · à partir de <strong>' + m.secondary_from + ' Smyles</strong>');
          }
          el.innerHTML = parts.join('<br>');
          if (m.is_limited && !(m.supply_left > 0)) {
            var btn = ov.querySelector('.pd-confirm');
            if (btn) {
              btn.disabled = true;
              btn.textContent = (_resaleOn && m.secondary && m.secondary.length) ? 'Épuisé · dispo en revente' : 'Épuisé';
            }
          }
        }).catch(function () { /* silencieux */ });
      })();
    }

    ov.querySelector('.pd-confirm').addEventListener('click', function () {
      // Parcours V1 : un visiteur qui débloque ouvre l'inscription.
      if (window.SmyleGate && !window.SmyleGate.requireAccount()) { close(); return; }
      var btn = ov.querySelector('.pd-confirm');
      btn.disabled = true;
      btn.textContent = 'Déblocage…';
      if (!window.apiFetch) { _toast('Connexion indisponible. Recharge la page.', 'error'); btn.disabled = false; return; }
      // Lot G — le prix affiché est envoyé : s'il a changé, le serveur
      // refuse (409) et smyleAcheter propose de confirmer le nouveau prix.
      var _achat = (window.smyleAcheter && (type === 'son' || type === 'image'))
        ? window.smyleAcheter(ENDPOINTS[type] + encodeURIComponent(id), price)
        : window.apiFetch(ENDPOINTS[type] + encodeURIComponent(id), { method: 'POST' });
      _achat.then(function (resp) {
        close();
        var msg = (resp && resp.perk_applied)
          ? 'Débloqué avec perk ADN −30 % 🔓'
          : SUCCESS_TOASTS[(type === 'son' && (opts.isBeat || ov.dataset.beat === '1')) ? 'beat' : type];
        _toast(msg, 'success');
        // Badge "owned" sur toutes les cards du produit (pattern marketplace).
        try {
          document.querySelectorAll('.mp-recipe-badge[data-prompt-id="' + (window.CSS && CSS.escape ? CSS.escape(String(id)) : String(id)) + '"]').forEach(function (el) {
            el.classList.add('is-owned');
            el.title = 'Débloqué ✓';
          });
        } catch (_) {}
        // Solde topbar — refresh best-effort.
        try { if (window.SmyleBalance && window.SmyleBalance.refresh) window.SmyleBalance.refresh(); } catch (_) {}
        if (typeof opts.onSuccess === 'function') { try { opts.onSuccess(resp); } catch (_) {} }
      }).catch(function (err) {
        btn.disabled = false;
        btn.textContent = 'Débloquer' + (price != null ? ' · ' + price : '') + ' ⚡';
        var status = err && err.status;
        if (err && err.annule) {
          _toast('Achat annulé : le prix a changé.', 'info');
          return;
        }
        if (status === 401) {
          close();
          if (window.SmyleGate) { window.SmyleGate.requireAccount(); }
          else {
            _toast('Crée ton compte pour acheter — ta bibliothèque garde tes exemplaires.', 'error');
            try { if (window.openAuthModal) window.openAuthModal('signup'); } catch (_) {}
          }
        } else if (status === 402) {
          var d = err.body && err.body.detail;
          // Lot L : si l'achat de Smyles est ouvert, on propose directement
          // les packs ; sinon, le parrainage.
          var _achatOuvert = !!(window.WATT_LAUNCH && window.WATT_LAUNCH.achatSmyles)
            && typeof window.openCreditsBuyModal === 'function';
          _toast((d && typeof d === 'object')
            ? 'Solde insuffisant — il te faut ' + d.required + ' Smyles, tu en as ' + d.available + '.' +
              (_achatOuvert ? '' : ' Invite un ami : +20 Smyles pour toi et pour lui.')
            : 'Solde de Smyles insuffisant.' + (_achatOuvert ? '' : ' Invite un ami : +20 Smyles pour toi et pour lui.'), 'error');
          if (_achatOuvert) { try { close(); window.openCreditsBuyModal((d && typeof d === 'object' && d.required != null) ? { manque: d.required - d.available } : undefined); } catch (_) {} }
        } else if (status === 409 && err.body && err.body.detail && err.body.detail.code === 'prix_change') {
          _toast(err.body.detail.message + ' — réessaie.', 'error');
        } else if (status === 409) {
          _toast('Tu possèdes déjà cet exemplaire — il est dans ta bibliothèque.', 'info');
        } else {
          var dd = err && err.body && err.body.detail;
          _toast(typeof dd === 'string' ? dd : 'Achat impossible pour le moment. Réessaie.', 'error');
        }
      });
    });
  }

  window.PurchaseDrawer = { open: open, close: close };
})();
