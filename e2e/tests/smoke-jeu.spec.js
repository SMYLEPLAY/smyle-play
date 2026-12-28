// @ts-check
const { test, expect } = require('@playwright/test');
const { bootSessionAuthentifiee } = require('./_helpers');

// SMOKE — page cachée du jeu (/jeu). Un faux jeu, servi par une autre adresse,
// demande un achat par message ; la page ouvre la fenêtre d'achat WATT et
// renvoie le résultat. Accès, catalogue et achat sont interceptés : on teste
// le dialogue jeu ↔ page (l'achat réel est couvert par les tests serveur).

const JEU = 'https://jeu-watt.example';
const RECETTE = '22222222-2222-2222-2222-222222222222';
const FAUX_JEU = `<!doctype html><body><script>
  window.recus = [];
  addEventListener('message', (e) => window.recus.push({ de: e.origin, ...e.data }));
  window.dire = (m) => parent.postMessage({ watt: 1, ...m }, '*');
  window.dire({ type: 'pret' });
</script>`;

async function _token(request) {
  const email = `e2e-jeu-${Date.now()}-${Math.floor(Math.random() * 1e6)}@smyleplay.example`;
  const password = 'Test123456';
  const reg = await request.post('/auth/register', { data: { email, password, accept_terms: true, age_confirmed: true } });
  expect(reg.status(), await reg.text()).toBe(201);
  return (await (await request.post('/auth/login', { data: { email, password } })).json()).access_token;
}

async function _ouvrir(page, request) {
  const appels = [];
  await bootSessionAuthentifiee(page, await _token(request));
  await page.route('**/watt/jeu/acces', (r) => r.fulfill({ json: { url: `${JEU}/index.html` } }));
  await page.route('**/watt/jeu/catalogue', (r) => r.fulfill({ json: { version: 1, worlds: [], cards: [
    { id: 'carte-1', title: 'Néon', artist: { name: 'SMYLE', slug: 'smyle' },
      sale: { recipe: { id: RECETTE, price: 15, buyUrl: '' }, image: null, oeuvre: null } },
  ] } }));
  await page.route('**/unlocks/prompts/**', (r) => {
    appels.push({ url: r.request().url(), corps: r.request().postDataJSON() });
    return r.fulfill({ status: 201, json: { ok: true } });
  });
  await page.route(`${JEU}/**`, (r) => r.fulfill({ contentType: 'text/html', body: FAUX_JEU }));
  await page.goto('/jeu');
  await expect(page.locator('#jeu-solde')).toHaveText('50 Smyles');
  const jeu = () => page.frames().find((f) => f.url().startsWith(JEU));
  await expect.poll(() => !!jeu()).toBe(true);
  const recus = (type) => jeu().evaluate((t) => window.recus.filter((m) => m.type === t), type);
  return { appels, jeu, recus };
}

test('le jeu demande, la page vend, le jeu reçoit la réponse', async ({ page, request }) => {
  const { appels, jeu, recus } = await _ouvrir(page, request);
  await expect.poll(async () => (await recus('compte'))[0]?.solde).toBe(50);

  // Le prix envoyé par le jeu est ignoré : celui du catalogue s'affiche.
  await jeu().evaluate(() => window.dire({ type: 'acheter', carte: 'carte-1', offre: 'recipe', prix: 1 }));
  await expect(page.locator('#pd-overlay .pd-title')).toHaveText('Néon');
  await expect(page.locator('#pd-overlay .pd-price')).toHaveText('15');
  expect(appels, 'rien ne part sans le clic du joueur').toHaveLength(0);

  await page.locator('#pd-overlay .pd-confirm').click();
  await expect.poll(async () => (await recus('achat')).map((m) => m.ok)).toEqual([true]);
  expect(appels).toHaveLength(1);
  expect(appels[0].url).toContain(`/unlocks/prompts/${RECETTE}`);
  expect(appels[0].corps.prix_attendu).toBe(15);
  await expect.poll(async () => (await recus('fenetre')).map((m) => m.ouverte)).toEqual([true, false]);

  // Annuler, puis demander ce qui n'est pas en vente.
  await jeu().evaluate(() => window.dire({ type: 'acheter', carte: 'carte-1', offre: 'recipe' }));
  await page.locator('#pd-overlay .pd-cancel').click();
  await expect.poll(async () => (await recus('achat')).map((m) => m.motif)).toEqual([null, 'annule']);
  await jeu().evaluate(() => window.dire({ type: 'acheter', carte: 'carte-1', offre: 'image' }));
  await expect.poll(async () => (await recus('achat')).map((m) => m.motif)).toEqual([null, 'annule', 'indisponible']);
  expect(appels).toHaveLength(1);
});

test('la galerie du jeu est la bibliothèque WATT', async ({ page, request }) => {
  const { jeu, recus } = await _ouvrir(page, request);
  await jeu().evaluate(() => window.dire({ type: 'galerie' }));
  await expect.poll(async () => (await recus('galerie'))[0]).toMatchObject({ ok: true, items: [] });
  await jeu().evaluate(() => window.dire({ type: 'ouvrir-galerie' }));
  await expect(page.locator('#jeu-galerie iframe')).toHaveAttribute('src', '/library');
  await page.locator('#jeu-galerie-fermer').click();
  await expect(page.locator('#jeu-galerie')).toBeHidden();
});

test('le jeu peut ouvrir une page WATT et enregistrer une photo', async ({ page, request }) => {
  const { jeu } = await _ouvrir(page, request);
  await jeu().evaluate(() => {
    document.body.innerHTML = '<a id="page" target="_blank" rel="noopener">Page WATT</a>' +
      '<a id="photo" download="photo.png" href="data:image/png;base64,AAAA">Photo</a>';
  });
  await jeu().evaluate((u) => document.getElementById('page').setAttribute('href', u), new URL('/legal', page.url()).href);
  const cadre = page.frameLocator('#jeu-scene iframe');
  const [onglet] = await Promise.all([page.context().waitForEvent('page'), cadre.locator('#page').click()]);
  await expect(onglet).toHaveURL(/\/legal/);
  await page.bringToFront();
  const [photo] = await Promise.all([page.waitForEvent('download'), cadre.locator('#photo').click()]);
  expect(photo.suggestedFilename()).toBe('photo.png');
});

test('compte non autorisé : la ville reste fermée', async ({ page, request }) => {
  await bootSessionAuthentifiee(page, await _token(request));
  await page.goto('/jeu');
  await expect(page.locator('#jeu-etat h1')).toHaveText('La ville n’est pas encore ouverte');
  await expect(page.locator('#jeu-scene iframe')).toHaveCount(0);
});
