/* ─────────────────────────────────────────────────────────────────────────
   Page du jeu WATT City (/jeu) : relie le jeu au compte WATT.

   Le jeu vit dans un cadre servi par une autre adresse et parle à cette page
   par messages (window.postMessage). Il ne reçoit jamais le jeton, le texte
   d'une recette ou un moyen d'acheter seul : il DEMANDE, cette page affiche la
   fenêtre d'achat WATT, et c'est le joueur qui confirme.

   Jeu → page   { watt: 1, type: … }
     pret                         le jeu écoute : la page répond « compte »
     acheter  { carte, offre }    carte = id du catalogue ;
                                  offre = 'recipe' | 'image' | 'oeuvre'
     galerie                      demande la liste des achats
     ouvrir-galerie               affiche la bibliothèque WATT par-dessus

   Page → jeu   { watt: 1, type: … }
     compte   { nom, solde }
     fenetre  { ouverte }         mettre le jeu en pause / reprendre
     achat    { carte, offre, ok, motif }   motif si ok = false :
              'indisponible' | 'deja-achete' | 'a-toi' | 'erreur' | 'annule'
     galerie  { ok, items: [{ id, titre, artiste, type, coverUrl, date }] }

   Le prix ne vient jamais du jeu : il est relu dans le catalogue, puis
   revérifié par le serveur au moment de l'achat.
   ───────────────────────────────────────────────────────────────────────── */
(function () {
  'use strict';

  var CATALOGUE = '/watt/jeu/catalogue';
  var PAR_PAGE = 100;
  var cadre = null;
  var origine = null;
  var occupe = false;

  function $(id) { return document.getElementById(id); }

  function envoyer(type, donnees) {
    if (!cadre || !cadre.contentWindow) return;
    cadre.contentWindow.postMessage(Object.assign({ watt: 1, type: type }, donnees || {}), origine);
  }

  function etat(titre, texte, bouton, action) {
    var boite = $('jeu-etat');
    boite.textContent = '';
    var h = document.createElement('h1'); h.textContent = titre; boite.appendChild(h);
    var p = document.createElement('p'); p.textContent = texte; boite.appendChild(p);
    if (bouton) {
      var b = document.createElement('button');
      b.type = 'button'; b.textContent = bouton; b.addEventListener('click', action);
      boite.appendChild(b);
    }
    boite.hidden = false;
  }

  // ── Compte ──────────────────────────────────────────────────────────────
  async function direCompte() {
    try {
      var moi = await window.apiFetch('/users/me');
      $('jeu-solde').textContent = moi.credits_balance + ' Smyles';
      envoyer('compte', { nom: moi.artist_name || '', solde: moi.credits_balance });
    } catch (_) { /* session expirée : session-guard.js affiche le bandeau */ }
  }

  // ── Achat ───────────────────────────────────────────────────────────────
  async function trouverOffre(carteId, offre) {
    var cat = await window.apiFetch(CATALOGUE, { auth: false });
    var carte = (cat.cards || []).find(function (c) { return c.id === carteId; });
    var vente = carte && carte.sale && carte.sale[offre];
    if (!vente) return { motif: 'indisponible' };
    var prix = vente.price;
    if (offre === 'oeuvre') {
      // Prix pour CE joueur : une moitié déjà achetée change l'offre.
      var o = await window.apiFetch('/watt/oeuvres/' + encodeURIComponent(vente.id));
      var b = o.bundle;
      if (!b) return { motif: 'indisponible' };
      if (b.mode === 'possedee') return { motif: 'deja-achete' };
      if (b.mode === 'createur') return { motif: 'a-toi' };
      prix = b.priceCredits;
    }
    return { carte: carte, vente: vente, prix: prix };
  }

  async function acheter(msg) {
    var carteId = String(msg.carte || '');
    var offre = String(msg.offre || '');
    function repondre(ok, motif) {
      envoyer('achat', { carte: carteId, offre: offre, ok: ok, motif: motif || null });
    }
    if (['recipe', 'image', 'oeuvre'].indexOf(offre) === -1) { repondre(false, 'indisponible'); return; }
    if (occupe) return;               // une seule fenêtre d'achat à la fois
    occupe = true;
    var r;
    try { r = await trouverOffre(carteId, offre); } catch (_) { r = { motif: 'erreur' }; }
    if (r.motif) { occupe = false; repondre(false, r.motif); return; }

    var achete = false;
    envoyer('fenetre', { ouverte: true });
    window.PurchaseDrawer.open({
      type: offre === 'recipe' ? 'son' : offre,
      id: r.vente.id,
      title: r.carte.title,
      price: r.prix,
      artistName: r.carte.artist && r.carte.artist.name,
      onSuccess: function () { achete = true; repondre(true); direCompte(); },
      onClose: function () {
        // La fermeture précède onSuccess : on laisse passer la réussite.
        setTimeout(function () {
          occupe = false;
          if (!achete) repondre(false, 'annule');
          envoyer('fenetre', { ouverte: false });
          if (cadre) cadre.focus();
        }, 0);
      },
    });
    // Le clavier quitte le jeu pour la fenêtre d'achat.
    var annuler = document.querySelector('#pd-overlay .pd-cancel');
    if (annuler) annuler.focus();
  }

  // ── Galerie (la bibliothèque WATT, la même que sur le site) ─────────────
  async function direGalerie() {
    try {
      var items = [], page = 1, total = 0;
      do {
        var r = await window.apiFetch('/me/library/prompts?page=' + page + '&per_page=' + PAR_PAGE);
        if (!r.items.length) break;
        items = items.concat(r.items);
        total = r.total;
        page += 1;
      } while (items.length < total);
      envoyer('galerie', { ok: true, items: items.map(function (i) {
        var img = i.product_type === 'image';
        return {
          id: i.prompt_id, titre: i.title, artiste: (i.artist && i.artist.artist_name) || '',
          type: img ? 'image' : 'recipe', coverUrl: absolue(i.cover_url), date: i.unlocked_at,
        };
      }) });
    } catch (_) { envoyer('galerie', { ok: false, items: [] }); }
  }

  function absolue(url) { return url ? new URL(url, location.origin).href : ''; }

  function ouvrirGalerie() {
    var boite = $('jeu-galerie');
    if (!boite.hidden) return;
    var f = document.createElement('iframe');
    f.src = '/library'; f.title = 'Ma bibliothèque WATT';
    boite.appendChild(f);              // rechargée à chaque ouverture
    boite.hidden = false;
    envoyer('fenetre', { ouverte: true });
    $('jeu-galerie-fermer').focus();
  }

  function fermerGalerie() {
    var boite = $('jeu-galerie');
    if (boite.hidden) return;
    boite.hidden = true;
    var f = boite.querySelector('iframe'); if (f) f.remove();
    envoyer('fenetre', { ouverte: false });
    direCompte();
    if (cadre) cadre.focus();
  }

  // ── Messages du jeu ─────────────────────────────────────────────────────
  window.addEventListener('message', function (e) {
    if (!cadre || e.source !== cadre.contentWindow || e.origin !== origine) return;
    var m = e.data;
    if (!m || m.watt !== 1) return;
    if (m.type === 'pret') direCompte();
    else if (m.type === 'acheter') acheter(m);
    else if (m.type === 'galerie') direGalerie();
    else if (m.type === 'ouvrir-galerie') ouvrirGalerie();
  });

  // ── Ouverture ───────────────────────────────────────────────────────────
  function lancer(url) {
    var u;
    try { u = new URL(url); } catch (_) { u = null; }
    // Jamais le jeu à la même adresse que le site : il pourrait lire le jeton.
    if (!u || u.origin === location.origin) {
      etat('La ville se prépare', 'Le jeu n’est pas encore branché ici.');
      return;
    }
    origine = u.origin;
    cadre = document.createElement('iframe');
    cadre.title = 'WATT City';
    // popups : liens « Page WATT » dans un nouvel onglet normal ;
    // downloads : photo prise dans le jeu.
    cadre.setAttribute('sandbox', 'allow-scripts allow-same-origin allow-pointer-lock ' +
      'allow-popups allow-popups-to-escape-sandbox allow-downloads');
    cadre.setAttribute('allow', 'autoplay; gamepad');
    cadre.src = u.href;
    $('jeu-etat').hidden = true;
    $('jeu-bar').hidden = false;
    $('jeu-scene').appendChild(cadre);
    direCompte();
  }

  async function demarrer() {
    $('jeu-btn-galerie').addEventListener('click', ouvrirGalerie);
    $('jeu-galerie-fermer').addEventListener('click', fermerGalerie);
    // Plein écran demandé par la PAGE : sinon la fenêtre d'achat serait cachée.
    $('jeu-btn-plein').addEventListener('click', function () {
      if (document.fullscreenElement) document.exitFullscreen();
      else if (document.documentElement.requestFullscreen) document.documentElement.requestFullscreen();
      if (cadre) cadre.focus();
    });

    if (!window.getAuthToken()) {
      etat('WATT City', 'Connecte-toi avec ton compte WATT pour entrer dans la ville.', 'Me connecter', function () {
        window.SmyleGate.openSignup({ tab: 'login' });
      });
      return;
    }
    try {
      var acces = await window.apiFetch('/watt/jeu/acces');
      lancer(acces.url);
    } catch (err) {
      if (err && err.status === 404) {
        etat('La ville n’est pas encore ouverte', 'Elle ouvrira bientôt. En attendant, la musique est sur WATT.', 'Aller sur WATT', function () { location.href = '/'; });
      } else if (err && err.status === 401) {
        etat('WATT City', 'Ta session a expiré.', 'Me reconnecter', function () { window.SmyleGate.openSignup({ tab: 'login' }); });
      } else {
        etat('Petit souci', 'La ville ne répond pas pour le moment.', 'Réessayer', function () { location.reload(); });
      }
    }
  }

  demarrer();
})();
