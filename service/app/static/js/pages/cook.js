// What Can I Cook page (templates/cook.html).
// Server values arrive in the page's #cook-data JSON block.
const COOK_DATA = JSON.parse(document.getElementById('cook-data').textContent);
// The public demo's Mealie is not reachable from a visitor's browser, so it
// offers no Open Mealie links.
const MEALIE_URL = document.documentElement.dataset.demo === '1' ? null : COOK_DATA.mealie_url;
const LIBRARY_NAME = COOK_DATA.library_name;

// Preference state
let cVal = 3, sVal = 3, tVal = 3, pVal = 3;
// Per-factor on/off: unchecking keeps the slider value but excludes the
// factor from the suggestion request. All on by default.
let prefOn = {complexity: true, spice: true, time: true, portions: true};
let activeDiets = new Set();
let activeCuisines = new Set();
let activeTags = new Set();
let prefsOpen = false;
let prefsDebounce = null;

const PREF_SLIDER_IDS = {complexity: 'pref-complexity', spice: 'pref-spice',
                         time: 'pref-time', portions: 'pref-portions'};

const COMPLEXITY_LABELS = {1:'Instant Ramen', 2:'Home Cook', 3:'Getting Fancy', 4:'Chef Mode', 5:'Michelin Star'};
const SPICE_LABELS      = {1:'Zero Heat', 2:'A Little Kick', 3:'Flavor Town', 4:'Send Help 🥵', 5:'Inferno'};
const TIME_LABELS       = {1:'≤15 min', 2:'≤30 min', 3:'~1 hour', 4:'~2 hours', 5:'No limit'};
const PORTIONS_LABELS   = {1:'1–2 servings', 2:'2–3 servings', 3:'4–6 servings', 4:'8–10 servings', 5:'12+ servings'};

function togglePrefs() {
  prefsOpen = !prefsOpen;
  document.getElementById('cook-prefs-panel').classList.toggle('open', prefsOpen);
  const chevron = document.getElementById('prefs-chevron');
  chevron.className = prefsOpen ? 'bi bi-chevron-up ms-1' : 'bi bi-chevron-down ms-1';
}

function updatePrefLabels() {
  document.getElementById('lbl-complexity').textContent = COMPLEXITY_LABELS[cVal];
  document.getElementById('lbl-spice').textContent      = SPICE_LABELS[sVal];
  document.getElementById('lbl-time').textContent       = TIME_LABELS[tVal];
  document.getElementById('lbl-portions').textContent   = PORTIONS_LABELS[pVal];
  const anyDisabled = Object.values(prefOn).some(on => !on);
  const hasIng = ((document.getElementById('pref-include')?.value || '').trim()
    || (document.getElementById('pref-exclude')?.value || '').trim());
  const nonDefault = cVal !== 3 || sVal !== 3 || tVal !== 3 || pVal !== 3
    || anyDisabled || activeDiets.size > 0 || activeCuisines.size > 0 || activeTags.size > 0
    || hasIng;
  document.getElementById('prefs-active-badge').classList.toggle('d-none', !nonDefault);
}

function applyPrefToggle(factor) {
  // Grey out and disable the slider when its factor is off, without touching
  // the slider's value so the choice is preserved.
  const on = prefOn[factor];
  const slider = document.getElementById(PREF_SLIDER_IDS[factor]);
  slider.disabled = !on;
  slider.closest('.pref-row').classList.toggle('disabled', !on);
}

function toggleDiet(el) {
  const diet = el.dataset.diet;
  if (activeDiets.has(diet)) {
    activeDiets.delete(diet);
    el.classList.remove('active');
  } else {
    activeDiets.add(diet);
    el.classList.add('active');
  }
  savePrefs();
  updatePrefLabels();
  scheduleRefresh();
}

function toggleCuisine(el) {
  const c = el.dataset.cuisine;
  if (activeCuisines.has(c)) {
    activeCuisines.delete(c);
    el.classList.remove('active');
  } else {
    activeCuisines.add(c);
    el.classList.add('active');
  }
  savePrefs();
  updatePrefLabels();
  scheduleRefresh();
}

// Occasion / dish-type / extra tags (AI-only steering). These do not change the
// stock/external search, so toggling one does not trigger a suggestion refresh;
// they apply the next time the AI path runs (Ask AI, Generate, Surprise me).
function toggleTag(el) {
  const t = el.dataset.tag;
  if (activeTags.has(t)) {
    activeTags.delete(t);
    el.classList.remove('active');
  } else {
    activeTags.add(t);
    el.classList.add('active');
  }
  savePrefs();
  updatePrefLabels();
}

function savePrefs() {
  const prefs = JSON.stringify({
    complexity: cVal, spice: sVal, time: tVal, portions: pVal,
    enabled: {...prefOn},
    diets: [...activeDiets], cuisines: [...activeCuisines], tags: [...activeTags],
    include: document.getElementById('pref-include')?.value || '',
    exclude: document.getElementById('pref-exclude')?.value || '',
  });
  try {
    localStorage.setItem('cookPrefs', prefs);
  } catch (e) { /* no storage: the choices last until the page closes */ }
}

function loadPrefs() {
  try {
    const raw = localStorage.getItem('cookPrefs');
    if (!raw) return;
    const p = JSON.parse(raw);
    cVal = p.complexity || 3;
    sVal = p.spice     || 3;
    tVal = p.time      || 3;
    pVal = p.portions  || 3;
    const en = p.enabled || {};
    for (const f of Object.keys(prefOn)) {
      prefOn[f] = en[f] !== false;   // default on for older saved blobs
    }
    activeDiets = new Set(p.diets || []);
    activeCuisines = new Set(p.cuisines || []);
    activeTags = new Set(p.tags || []);
    const incEl = document.getElementById('pref-include');
    const excEl = document.getElementById('pref-exclude');
    if (incEl) incEl.value = p.include || '';
    if (excEl) excEl.value = p.exclude || '';
  } catch (_) {}
  document.getElementById('pref-complexity').value = cVal;
  document.getElementById('pref-spice').value      = sVal;
  document.getElementById('pref-time').value       = tVal;
  document.getElementById('pref-portions').value   = pVal;
  for (const f of Object.keys(prefOn)) {
    document.getElementById('on-' + f).checked = prefOn[f];
    applyPrefToggle(f);
  }
  document.querySelectorAll('.diet-pill').forEach(el => {
    el.classList.toggle('active', activeDiets.has(el.dataset.diet));
  });
  document.querySelectorAll('.cuisine-pill').forEach(el => {
    el.classList.toggle('active', activeCuisines.has(el.dataset.cuisine));
  });
  document.querySelectorAll('.tag-pill').forEach(el => {
    el.classList.toggle('active', activeTags.has(el.dataset.tag));
  });
  updatePrefLabels();
}

function resetPrefs() {
  cVal = 3; sVal = 3; tVal = 3; pVal = 3;
  prefOn = {complexity: true, spice: true, time: true, portions: true};
  activeDiets = new Set();
  activeCuisines = new Set();
  activeTags = new Set();
  document.getElementById('pref-complexity').value = 3;
  document.getElementById('pref-spice').value      = 3;
  document.getElementById('pref-time').value       = 3;
  document.getElementById('pref-portions').value   = 3;
  for (const f of Object.keys(prefOn)) {
    document.getElementById('on-' + f).checked = true;
    applyPrefToggle(f);
  }
  document.querySelectorAll('.diet-pill').forEach(el => el.classList.remove('active'));
  document.querySelectorAll('.cuisine-pill').forEach(el => el.classList.remove('active'));
  document.querySelectorAll('.tag-pill').forEach(el => el.classList.remove('active'));
  const incEl = document.getElementById('pref-include');
  const excEl = document.getElementById('pref-exclude');
  if (incEl) incEl.value = '';
  if (excEl) excEl.value = '';
  savePrefs();
  updatePrefLabels();
  scheduleRefresh();
}

function scheduleRefresh() {
  clearTimeout(prefsDebounce);
  prefsDebounce = setTimeout(loadSuggestions, 300);
}

function buildPrefsString() {
  // Disabled factors are excluded entirely (treated as "no preference").
  const complexity = prefOn.complexity ? ['very simple and quick', 'simple', null, 'complex', 'very sophisticated and complex'][cVal - 1] : null;
  const spice      = prefOn.spice ? ['absolutely no spice or heat', 'mild heat', null, 'hot and spicy', 'extremely spicy, lots of chili'][sVal - 1] : null;
  const timeMap    = {1: 'ready in 15 minutes or less', 2: 'ready in 30 minutes or less', 4: 'up to 2 hours cooking time', 5: null};
  const time       = prefOn.time ? timeMap[tVal] : null;
  const portions   = prefOn.portions ? {1: '1-2 servings', 2: '2-3 servings', 4: '8-10 servings', 5: '12 or more servings'}[pVal] : null;
  const diets      = [...activeDiets].join(', ');
  const cuisines   = [...activeCuisines].join(', ');
  const parts = [];
  if (complexity) parts.push(`Recipes should be ${complexity}`);
  if (spice)      parts.push(`spice level: ${spice}`);
  if (time)       parts.push(time);
  if (portions)   parts.push(`serving size: ${portions}`);
  if (diets)      parts.push(`dietary requirements: ${diets}`);
  if (cuisines)   parts.push(`preferred cuisine: ${cuisines}`);
  const tagPhrase = buildTagsPhrase();
  if (tagPhrase)  parts.push(tagPhrase);
  const ingPhrase = buildIngredientPhrase();
  if (ingPhrase)  parts.push(ingPhrase);
  return parts.join('. ');
}

// Map each occasion/dish-type/extra tag to a richer phrase so the AI gets real
// guidance, not just a keyword. Unmapped tags fall back to their own label.
const TAG_PHRASES = {
  'Meal Prep': 'suitable for meal prep (batchable, keeps and reheats well, portionable)',
  'Lunch Box': 'packable for a lunch box (eats well cold or reheated, not messy)',
  'Camping': 'campfire/camping friendly (minimal refrigeration, packable, simple gear)',
  'Picnic': 'picnic friendly (served cold or at room temperature, easy to transport)',
  'Party': 'a crowd-pleasing party dish (scales up, shareable)',
  'Game Day': 'game-day food (finger food, snacks, shareable)',
  'Holiday': 'a festive holiday dish',
  'Date Night': 'an impressive date-night dish for two',
  'Cooks With Wine': 'uses wine as a cooking ingredient',
  'Leftover Friendly': 'leftover friendly (reheats well the next day)',
  'One Pot': 'one-pot or one-pan, minimal cleanup',
  'No Cook': 'no-cook (no stove or oven required)',
  'Budget': 'budget friendly with inexpensive, common ingredients',
  'Air Fryer': 'can be made in an air fryer',
  'Instant Pot': 'can be made in an Instant Pot or electric pressure cooker',
  'Slow Cooker': 'can be made in a slow cooker / crock pot',
  'Grill': 'can be cooked on a grill or BBQ',
  'Sous Vide': 'uses sous vide cooking',
  'Cast Iron': 'can be made in a cast iron pan',
  'Wok': 'can be made in a wok',
  'Stand Mixer': 'practical to make with a stand mixer',
  'Blender': 'can be made with a blender',
  'Toaster Oven': 'can be made in a toaster oven',
  'Microwave Only': 'must be cookable with only a microwave (no stove or oven)',
  'No Oven': 'must not require an oven',
};
const COURSE_TAGS = new Set(['Breakfast', 'Appetizer', 'Soup', 'Salad', 'Main Course',
  'Side Dish', 'Snack', 'Dessert', 'Baked Goods', 'Candy', 'Drink']);

function ingValue(id) {
  return (document.getElementById(id)?.value || '')
    .split(',').map(s => s.trim()).filter(Boolean);
}

function buildIngredientPhrase() {
  const inc = ingValue('pref-include');
  const exc = ingValue('pref-exclude');
  const out = [];
  if (inc.length) out.push(`must use these ingredients: ${inc.join(', ')}`);
  if (exc.length) out.push(`must NOT use these ingredients: ${exc.join(', ')}`);
  return out.join('. ');
}

function buildTagsPhrase() {
  if (!activeTags.size) return '';
  const courses = [...activeTags].filter(t => COURSE_TAGS.has(t));
  const others  = [...activeTags].filter(t => !COURSE_TAGS.has(t)).map(t => TAG_PHRASES[t] || t);
  const out = [];
  if (courses.length) out.push(`dish type: ${courses.join(', ')}`);
  if (others.length)  out.push(`additional requirements: ${others.join('; ')}`);
  return out.join('. ');
}

function buildPrefsParams() {
  // Disabled factors are omitted so the server applies no filter for them
  // (complexity/spice/portions steer the AI only; time filters the external
  // search). Omitting matches each param's "no preference" default.
  const p = new URLSearchParams();
  if (prefOn.complexity) p.set('complexity', cVal);
  if (prefOn.spice)      p.set('spice', sVal);
  if (prefOn.time)       p.set('max_time', {1:15, 2:30, 3:0, 4:120, 5:0}[tVal] || 0);
  if (prefOn.portions)   p.set('portions', pVal);
  if (activeDiets.size) p.set('dietary', [...activeDiets].join(','));
  if (activeCuisines.size) p.set('cuisine', [...activeCuisines].join(','));
  return p;
}

// Wire up slider events
['pref-complexity','pref-spice','pref-time','pref-portions'].forEach(id => {
  document.getElementById(id).addEventListener('input', function() {
    if (id === 'pref-complexity') cVal = +this.value;
    if (id === 'pref-spice')      sVal = +this.value;
    if (id === 'pref-time')       tVal = +this.value;
    if (id === 'pref-portions')   pVal = +this.value;
    updatePrefLabels();
    savePrefs();
    scheduleRefresh();
  });
});

// Wire up per-factor on/off checkboxes
Object.keys(prefOn).forEach(factor => {
  document.getElementById('on-' + factor).addEventListener('change', function() {
    prefOn[factor] = this.checked;
    applyPrefToggle(factor);
    updatePrefLabels();
    savePrefs();
    scheduleRefresh();
  });
});

const TIER_META = {
  ready:    {label: 'Ready to Cook',       icon: 'bi-check-circle',  color: 'success',
             desc: 'Everything is already in stock.',
             empty: 'Nothing cookable from stock alone yet.'},
  staples:  {label: 'With Pantry Staples', icon: 'bi-egg-fried',     color: 'info',
             desc: 'In stock plus basics like eggs, butter, flour, and spices.',
             empty: 'Nothing within reach of basic staples.'},
  shopping: {label: 'Worth a Shop Run',    icon: 'bi-cart-plus',     color: 'warning',
             desc: 'Uses up your perishables but needs a few extra ingredients.',
             empty: 'No recipes found that use your perishables.'},
};

let cardSeq = 0;
// Suggestion objects by card id, so the in-app quick view can open the right
// recipe from a click without another round trip to list them.
const cookCards = {};

// Per-ingredient breakdown (FoodAssistant-x1tt): each ingredient the recipe
// needs is tagged with what you already own. Items in your Grocy stock get an
// "In stock" chip, items on your staples list (the things you always keep on
// hand) get an "On hand" chip, and the rest form the short buy list. A link
// drops straight into the staples settings so you can teach it what you always
// have. The owned/needed split mirrors what the suggestion ranker already
// computed on the server (matched + staples vs unmatched).
function ownRow(name, cls, icon, label, title) {
  return `<div class="d-flex justify-content-between align-items-center gap-2 small py-1">
      <span class="text-truncate">${PR.esc(name)}</span>
      <span class="badge ${cls} flex-shrink-0" title="${PR.esc(title)}"><i class="bi ${icon} me-1"></i>${PR.esc(label)}</span>
    </div>`;
}

function ingredientDetail(s, cid) {
  const inStock = (s.matched_ingredients || []).map(n =>
    ownRow(n, 'text-bg-success', 'bi-check2-circle', 'In stock', 'Already in your inventory'));
  const onHand = (s.staple_ingredients || []).map(n =>
    ownRow(n, 'text-bg-info', 'bi-house-heart', 'On hand', 'On your staples list, assumed on hand'));
  const owned = inStock.concat(onHand);
  const need = s.unmatched_ingredients || [];
  const needRows = need.map(n =>
    ownRow(n, 'text-bg-warning', 'bi-cart', 'Buy', 'Not in stock or on your staples list'));
  const buyList = need.length
    ? `<div class="small text-secondary fw-semibold mt-2 mb-1"><i class="bi bi-cart-plus me-1"></i>Shopping list</div>${needRows.join('')}`
    : `<div class="small text-success mt-2"><i class="bi bi-check2-all me-1"></i>You own everything for this one.</div>`;
  const staplesLink = `<div class="small mt-2 pt-2 border-top">
      <a href="setup#pane-recipe-tuning" class="text-decoration-none">
        <i class="bi bi-sliders me-1"></i>Add things you always keep on hand</a>
    </div>`;
  return `
    <a class="small text-secondary" data-bs-toggle="collapse" href="#ing-${cid}" role="button">
      <i class="bi bi-list-ul me-1"></i>${Number(s.total_ingredients) || 0} ingredients
    </a>
    <div class="collapse mt-1" id="ing-${cid}">
      ${owned.join('')}${buyList}${staplesLink}
    </div>`;
}

function actions(s, tier) {
  const missing = (s.unmatched_ingredients || []).length;
  const matched = (s.matched_ingredients || []).length;
  const btns = [];
  // Recipe ids, slugs and names reach the handlers as attribute-escaped JSON
  // literals (PR.escAttrJs), never as hand-quoted strings.
  const idArg = PR.escAttrJs(s.external_id);
  const srcArg = PR.escAttrJs(s.source);
  const slugArg = PR.escAttrJs(s.slug);
  if (s.source === 'themealdb' || s.source === 'spoonacular' ||
      String(s.source || '').startsWith('catalog:')) {
    // A web recipe (or one from a recipe database the user added) can be
    // cooked straight away (set as the Current Recipe) without first saving
    // it to Mealie (FoodAssistant-wqef).
    btns.push(`<button class="btn btn-sm btn-outline-primary" data-on-click="cookExternal(${idArg}, ${srcArg}, false, this)"
      title="Start cooking this recipe (no need to save it first)"><i class="bi bi-fire me-1"></i>Cook</button>`);
    btns.push(`<button class="btn btn-sm btn-outline-secondary pr-tablet-hide" data-on-click="cookExternal(${idArg}, ${srcArg}, true, this)"
      title="Add as another concurrent recipe (appetizer, dessert...)"><i class="bi bi-plus-lg me-1"></i>Add course</button>`);
    // Plain Save is always offered so saving never forces a shopping-list edit;
    // in the shopping tier we add Save + list alongside it (FoodAssistant-j278).
    btns.push(`<button class="btn btn-sm btn-outline-info" data-on-click="importExternal(${idArg}, ${srcArg}, false, this)"
      title="Save this recipe into ${LIBRARY_NAME}"><i class="bi bi-download me-1"></i>Save</button>`);
    if (tier === 'shopping') {
      btns.push(`<button class="btn btn-sm btn-outline-warning" data-on-click="importExternal(${idArg}, ${srcArg}, true, this)"
        title="Save to ${LIBRARY_NAME} and add ${missing} missing ingredients to the shopping list">
        <i class="bi bi-cart-plus me-1"></i>Save + list</button>`);
    }
  } else {
    btns.push(`<button class="btn btn-sm btn-outline-primary" data-on-click="cookThis(${slugArg}, this)"
      title="Start cooking this recipe"><i class="bi bi-fire me-1"></i>Cook</button>`);
    btns.push(`<button class="btn btn-sm btn-outline-secondary pr-tablet-hide" data-on-click="addCourse(${slugArg}, this)"
      title="Add as another concurrent recipe (appetizer, dessert...)"><i class="bi bi-plus-lg me-1"></i>Add course</button>`);
    btns.push(`<button class="btn btn-sm btn-outline-primary" data-on-click="openPlan(${PR.escAttrJs(String(s.id ?? ''))}, ${PR.escAttrJs(s.name)})"
      title="Add to meal plan"><i class="bi bi-calendar-plus me-1"></i>Plan</button>`);
    btns.push(`<button class="btn btn-sm btn-outline-success" data-on-click="cookedRecipe(${slugArg}, ${matched}, this)"
      title="Mark as cooked: consumes the ${matched} matched item${matched !== 1 ? 's' : ''} from inventory">
      <i class="bi bi-check2-circle me-1"></i>Cooked it</button>`);
    if (tier === 'shopping' && missing) {
      btns.push(`<button class="btn btn-sm btn-outline-warning" data-on-click="addMissing(${slugArg}, this)"
        title="Add ${missing} missing ingredient${missing !== 1 ? 's' : ''} to the shopping list">
        <i class="bi bi-cart-plus me-1"></i>${missing}</button>`);
    }
  }
  return btns.join(' ');
}

// In-stock coverage for a suggestion card (FoodAssistant-crxh): how many of
// the recipe's ingredients are already on hand, plus a traffic-light colour so
// the card reads at a glance. Green means nothing is missing beyond pantry
// staples, amber means at least half the ingredients are in stock, red means
// most are missing.
function stockCoverage(s) {
  const have = (s.matched_ingredients || []).length;
  const total = s.total_ingredients || 0;
  const missing = (s.unmatched_ingredients || []).length;
  const pct = total ? Math.round((have / total) * 100) : 0;
  const color = missing === 0 ? 'success'
    : (total && have / total >= 0.5 ? 'warning' : 'danger');
  return {have, total, pct, color};
}

// Unified source chip (FoodAssistant-5frk) and "Made N times" note
// (FoodAssistant-bjps), driven by the backend fields on each suggestion.
function srcBadge(s) {
  if (!s.badge || !s.badge.label) return '';
  return `<span class="badge ${PR.esc(s.badge.css_class)} ms-1">${PR.esc(s.badge.label)}</span>`;
}
function madeNote(s) {
  const n = s.cook_count || 0;
  if (!n) return '';
  const label = n === 1 ? 'Made once' : `Made ${n} times`;
  const when = s.last_cooked_at ? ` title="Last cooked ${PR.esc(String(s.last_cooked_at).slice(0, 10))}"` : '';
  return `<div class="small text-secondary mt-1"${when}><i class="bi bi-check2-circle me-1"></i>${label}</div>`;
}

function suggestionCard(s, tier) {
  const cid = ++cardSeq;
  cookCards[cid] = s;
  const cov = stockCoverage(s);
  // Clicking the title (or photo) opens the recipe in an in-app popup rather
  // than jumping out to Mealie or the web; opening the source is a deliberate
  // button inside that popup instead.
  const title = `<a href="#" class="fw-semibold" data-on-click="openCookPreview(${cid}); return false;"
      title="Open this recipe">${PR.esc(s.name)}</a>${srcBadge(s)}`;
  const img = safeImageUrl(s.image);
  return `
  <div class="card h-100">
    ${img ? `<img src="${PR.esc(img)}" alt="${PR.esc(s.name || 'Recipe')} photo" class="card-img-top" style="height:120px;object-fit:cover;cursor:pointer" loading="lazy" data-on-click="openCookPreview(${cid})" data-on-error="this.remove()">` : ''}
    <div class="card-body py-2 d-flex flex-column">
      <div class="d-flex justify-content-between align-items-start gap-2">
        <div class="min-width-0">${title}</div>
        <span class="badge text-bg-${cov.color} flex-shrink-0" title="Ingredients you already have in stock">
          ${cov.have}/${cov.total}</span>
      </div>
      <div class="small mt-1">
        <span class="fw-semibold">${cov.have} of ${cov.total} in stock</span>
        <div class="progress mt-1" style="height:3px" role="progressbar"
             aria-label="In-stock coverage" aria-valuenow="${cov.pct}" aria-valuemin="0" aria-valuemax="100">
          <div class="progress-bar bg-${cov.color}" style="width:${cov.pct}%"></div>
        </div>
      </div>
      ${(s.expiring_items_used || []).length ? `
        <div class="small urgency-3d mt-1"><i class="bi bi-clock-history me-1"></i>Uses expiring: ${s.expiring_items_used.map(PR.esc).join(', ')}</div>` : ''}
      ${s.description ? `<div class="small text-secondary mt-1 recipe-desc">${PR.esc(s.description)}</div>` : ''}
      ${madeNote(s)}
      <div class="mt-1">${ingredientDetail(s, cid)}</div>
      <div class="mt-auto pt-2 d-flex gap-1 flex-wrap" id="actions-${cid}">${actions(s, tier)}</div>
    </div>
  </div>`;
}

function renderTiers(tiers, containerEl) {
  containerEl.innerHTML = Object.entries(TIER_META).map(([key, m]) => {
    const items = (tiers[key] || []);
    if (!items.length) return '';
    return `
    <div class="col-12 mb-1">
      <div class="d-flex align-items-baseline gap-2 mb-1">
        <h6 class="text-${m.color} mb-0"><i class="bi ${m.icon} me-1"></i>${m.label}</h6>
        <span class="badge text-bg-${m.color}">${items.length}</span>
      </div>
      <div class="row g-2 row-cols-1 row-cols-md-2 row-cols-lg-3 row-cols-xxl-4">
        ${items.map(s => `<div class="col">${suggestionCard(s, key)}</div>`).join('')}
      </div>
    </div>`;
  }).join('');
}

// In-app recipe quick view (FoodAssistant Cook reorg). Opens a saved Mealie
// recipe or a web recipe in the same popup, reusing the recipe-detail endpoints
// the Recipes page already uses. Fails soft: a missing field or a failed fetch
// shows a message and never breaks the page.
let cookPreview = null;   // the suggestion object currently shown in the popup

async function openCookPreview(cid) {
  const s = cookCards[cid];
  if (!s) return;
  cookPreview = s;
  const external = s.source !== 'mealie';
  const show = (id, on) => document.getElementById(id).classList.toggle('d-none', !on);
  show('cpv-loading', true); show('cpv-body', false); show('cpv-error', false);
  document.getElementById('cpv-name').textContent = s.name || 'Recipe';

  // Open in Mealie (saved recipe) or View source (web recipe): one deliberate
  // button, not the default click.
  const openBtn = document.getElementById('cpv-open');
  if (external) {
    openBtn.innerHTML = '<i class="bi bi-box-arrow-up-right me-1"></i>View source';
    openBtn.classList.add('d-none');   // revealed once detail gives a source URL
    openBtn.removeAttribute('href');
  } else {
    openBtn.innerHTML = '<i class="bi bi-box-arrow-up-right me-1"></i>Open in Mealie';
    openBtn.href = `${MEALIE_URL}/g/home/r/${s.slug}`;
    openBtn.classList.toggle('d-none', !MEALIE_URL || !s.slug);
  }

  // Add to cart: only when the recipe actually needs something bought.
  const cartBtn = document.getElementById('cpv-cart');
  const missing = (s.unmatched_ingredients || []).length;
  cartBtn.classList.toggle('d-none', !missing);
  cartBtn.disabled = false;
  cartBtn.className = 'btn btn-outline-warning' + (missing ? '' : ' d-none');
  cartBtn.innerHTML = `<i class="bi bi-cart-plus me-1"></i>Add to cart${missing ? ` (${missing})` : ''}`;

  // Print is one shared button: put it back to its ready state, or the
  // "Sent to printer" from the last recipe would leave it dead for this one.
  // Absent when printing is turned off.
  const printBtn = document.getElementById('cpv-print');
  if (printBtn) {
    printBtn.disabled = false;
    printBtn.className = 'btn btn-outline-secondary';
    printBtn.innerHTML = '<i class="bi bi-printer me-1"></i>Print';
  }

  const cookBtn = document.getElementById('cpv-cook');
  cookBtn.disabled = true;
  cookBtn.className = 'btn btn-primary';
  cookBtn.innerHTML = '<i class="bi bi-fire me-1"></i>Cook';

  new bootstrap.Modal(document.getElementById('cookPreviewModal')).show();

  try {
    const url = external
      ? 'mealie/recipes/external-detail?external_id=' + encodeURIComponent(s.external_id) +
        '&source=' + encodeURIComponent(s.source)
      : 'mealie/recipes/detail?slug=' + encodeURIComponent(s.slug || '');
    const r = await fetch(url);
    const d = await r.json();
    if (!r.ok) throw new Error(d.detail || d.message || r.statusText);
    document.getElementById('cpv-name').textContent = d.name || s.name || 'Recipe';
    const img = document.getElementById('cpv-image');
    const imgSrc = safeImageUrl(d.image || s.image);
    img.classList.toggle('d-none', !imgSrc);
    if (imgSrc) {
      img.src = imgSrc;
      img.alt = (d.name || s.name || 'Recipe') + ' photo';
      img.onerror = () => img.classList.add('d-none');
    }
    document.getElementById('cpv-meta').textContent =
      [d.servings, d.total_time].filter(Boolean).join(' · ');
    document.getElementById('cpv-description').textContent = d.description || s.description || '';
    document.getElementById('cpv-ingredients').innerHTML =
      (d.ingredients || []).map(i => `<li>${PR.esc(i)}</li>`).join('') || '<li class="text-secondary">None listed</li>';
    document.getElementById('cpv-instructions').innerHTML =
      (d.instructions || []).map(x => `<li>${PR.esc(x)}</li>`).join('') || '<li class="text-secondary">None listed</li>';
    // Web recipe: reveal View source when the source hands back a link.
    const sourceUrl = safeLinkUrl(d.source_url);
    if (external && sourceUrl) { openBtn.href = sourceUrl; openBtn.classList.remove('d-none'); }
    show('cpv-loading', false); show('cpv-body', true);
    cookBtn.disabled = false;
  } catch (e) {
    show('cpv-loading', false);
    const err = document.getElementById('cpv-error');
    err.textContent = 'Could not load this recipe: ' + e.message;
    err.classList.remove('d-none');
  }
}

// Cook from the quick view: set the recipe as the Current Recipe. Reuses the
// existing Mealie and web cook flows, which both open the Current Recipe page.
async function cookFromPreview(btn) {
  const s = cookPreview;
  if (!s) return;
  if (s.source === 'mealie') return cookThis(s.slug, btn);
  return cookExternal(s.external_id, s.source, false, btn);
}

function showToast(msg, isError = false) {
  const toast = document.getElementById('cookToast');
  toast.className = `toast align-items-center border-0 text-bg-${isError ? 'danger' : 'success'}`;
  document.getElementById('cookToastMsg').textContent = msg;
  new bootstrap.Toast(toast, { delay: 3000 }).show();
}

// Ask before printing the same recipe again within a minute (FoodAssistant-r1nf).
// Guards an accidental double tap, not deliberate reprints, so it only
// remembers the single most recent id + time.
const RECENT_PRINT_WINDOW_MS = 60000;
let _lastPrinted = null; // {id, at}
async function confirmIfRecentlyPrinted(id) {
  const now = Date.now();
  if (_lastPrinted && _lastPrinted.id === id && (now - _lastPrinted.at) < RECENT_PRINT_WINDOW_MS) {
    if (!(await PR.confirmBox('You printed this less than a minute ago.', { title: 'Print it again?', ok: 'Print' }))) return false;
  }
  _lastPrinted = { id, at: now };
  return true;
}

// Print from the quick view (FoodAssistant-fb8x). Sends the recipe shown in the
// modal to the document printer as a full page. Reads the rendered lists so the
// printout matches exactly what is on screen, for both Mealie and web recipes.
async function printFromPreview(btn) {
  const name = document.getElementById('cpv-name').textContent.trim() || 'Recipe';
  const preview = cookPreview;
  const recipeId = preview ? (preview.slug || preview.external_id || name) : name;
  if (!(await confirmIfRecentlyPrinted(recipeId))) return;
  const ings = [...document.querySelectorAll('#cpv-ingredients li')].map(li => li.textContent.trim());
  const steps = [...document.querySelectorAll('#cpv-instructions li')].map(li => li.textContent.trim());
  const lines = ['Ingredients', ...ings.map(i => `- ${i}`), '', 'Steps',
    ...steps.map((s, idx) => `${idx + 1}. ${s}`)];
  const orig = btn.innerHTML;
  btn.disabled = true;
  btn.innerHTML = '<span class="spinner-border spinner-border-sm"></span>';
  try {
    const r = await fetch('printing/document', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ title: name, text: lines.join('\n') }),
    });
    const d = await r.json().catch(() => ({}));
    if (!r.ok || !d.ok) throw new Error(d.detail || d.error || r.statusText);
    btn.className = 'btn btn-outline-success';
    btn.innerHTML = '<i class="bi bi-check-lg me-1"></i>Sent to printer';
    showToast('Recipe sent to the printer.');
  } catch (e) {
    btn.disabled = false;
    btn.innerHTML = orig;
    showToast('Print failed: ' + e.message, true);
  }
}

// Add to cart from the quick view: put the missing ingredients on the Mealie
// shopping list. A saved recipe reuses add-missing (re-matched against current
// stock); a web recipe adds its already-computed buy list without saving.
// Either way the result shows on the button itself: the popup has one cart
// button for every recipe, so it must stay in the page for the next one.
async function cartFromPreview(btn) {
  const s = cookPreview;
  if (!s) return;
  const saved = s.source === 'mealie';
  const orig = btn.innerHTML;
  btn.disabled = true;
  btn.innerHTML = '<span class="spinner-border spinner-border-sm"></span>';
  try {
    const r = await fetch(saved ? 'mealie/suggest/add-missing' : 'mealie/shopping/add-items', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(saved ? {slug: s.slug} : {items: s.unmatched_ingredients || []}),
    });
    const d = await r.json();
    if (!r.ok) throw new Error(d.detail || d.message || r.statusText);
    btn.className = 'btn btn-success';
    btn.innerHTML = `<i class="bi bi-check-circle me-1"></i>${PR.esc(d.message)}`;
  } catch (e) {
    btn.disabled = false;
    btn.innerHTML = orig;
    PR.notice('Could not add to the cart: ' + e.message);
  }
}

async function loadSuggestions() {
  const el = document.getElementById('tiers');
  const meta = document.getElementById('cook-meta');
  const extSection = document.getElementById('ext-section');
  const extTiers = document.getElementById('ext-tiers');
  el.innerHTML = `<div class="col-12 text-secondary">
    <span class="spinner-border spinner-border-sm me-2"></span>Checking your recipes and the web against current stock…</div>`;
  extSection.classList.add('d-none');
  try {
    const params = buildPrefsParams();
    const r = await fetch('mealie/suggest?' + params.toString());
    if (!r.ok) throw new Error(await prErrText(r));
    const data = await r.json();
    const tiers = data.tiers || {};
    meta.textContent = `${data.recipes_considered} recipes (${data.external_considered} from the web) matched against ${data.inventory_items} inventory items.`;

    // Inventory outage (FoodAssistant-2cmm): the recipes still list, but with
    // no stock to match against every tier reads "worth shopping for". Say so.
    const grocyNote = data.grocy_error
      ? `<div class="col-12"><div class="alert alert-warning mb-2"><i class="bi bi-plug me-2"></i>${PR.esc(data.grocy_error)} Matching against your stock is paused, so recipes may look like they need more shopping than they do.</div></div>`
      : '';

    // Local (Mealie) tiers
    el.innerHTML = grocyNote + Object.entries(TIER_META).map(([key, m]) => {
      const items = tiers[key] || [];
      return `
      <div class="col-12">
        <div class="d-flex align-items-baseline gap-2 mb-1">
          <h5 class="text-${m.color} mb-0"><i class="bi ${m.icon} me-1"></i>${m.label}</h5>
          <span class="badge text-bg-${m.color}">${items.length}</span>
          <span class="small text-secondary d-none d-md-inline">${m.desc}</span>
        </div>
        ${items.length ? `
        <div class="row g-2 row-cols-1 row-cols-md-2 row-cols-lg-3 row-cols-xxl-4">
          ${items.map(s => `<div class="col">${suggestionCard(s, key)}</div>`).join('')}
        </div>` : `<div class="small text-secondary mb-2">${m.empty}</div>`}
      </div>`;
    }).join('');

    // External (web) tiers: rendered separately so local results can't squeeze them out
    const extData = data.external_tiers || {};
    const hasExt = Object.values(extData).some(arr => arr.length > 0);
    if (hasExt) {
      renderTiers(extData, extTiers);
      extSection.classList.remove('d-none');
    }
  } catch (e) {
    el.innerHTML = `<div class="col-12"><div class="alert alert-danger">Could not load suggestions: ${PR.esc(e.message)}</div></div>`;
    meta.textContent = '';
  }
}

// Make a Mealie suggestion the active Current Recipe, then open that page
// (FoodAssistant-1g4l). The backend fetches and normalizes the recipe by slug.
async function cookThis(slug, btn) {
  const orig = btn ? btn.innerHTML : '';
  if (btn) { btn.disabled = true; btn.innerHTML = '<span class="spinner-border spinner-border-sm"></span>'; }
  try {
    const r = await fetch('current-recipe/from-mealie', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({slug}),
    });
    const d = await r.json();
    if (!r.ok) throw new Error(d.detail || d.message || r.statusText);
    window.location.href = 'ui/current-recipe';
  } catch (e) {
    if (btn) { btn.disabled = false; btn.innerHTML = orig; }
    PR.notice('Could not set the current recipe: ' + e.message);
  }
}

// Cook a web recipe that has not been saved to Mealie (FoodAssistant-wqef):
// fetch its full detail, set it as the Current Recipe (or add it as a course),
// then open the recipe page. No Mealie save required.
async function cookExternal(externalId, source, asCourse, btn) {
  const orig = btn ? btn.innerHTML : '';
  if (btn) { btn.disabled = true; btn.innerHTML = '<span class="spinner-border spinner-border-sm"></span>'; }
  try {
    const d = await fetch('mealie/recipes/external-detail?external_id=' +
      encodeURIComponent(externalId) + '&source=' + encodeURIComponent(source)).then(r => r.json());
    if (!d || d.detail) throw new Error((d && d.detail) || 'could not load the recipe');
    const payload = {
      title: d.name || 'Recipe', source: source,
      servings: parseInt(d.servings, 10) || 1,
      ingredients: (d.ingredients || []).map(i => ({ name: i })),
      steps: d.instructions || [],
      notes: d.description || '',
    };
    const endpoint = asCourse ? 'current-recipe/courses' : 'current-recipe';
    const r = await fetch(endpoint, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || r.statusText);
    window.location.href = 'ui/current-recipe';
  } catch (e) {
    if (btn) { btn.disabled = false; btn.innerHTML = orig; }
    PR.notice('Could not cook this recipe: ' + e.message);
  }
}

// Add a Mealie recipe as another concurrent course (FoodAssistant-dbgx), then
// open the in-progress page so the user sees the whole meal.
async function addCourse(slug, btn) {
  const orig = btn ? btn.innerHTML : '';
  if (btn) { btn.disabled = true; btn.innerHTML = '<span class="spinner-border spinner-border-sm"></span>'; }
  try {
    const r = await fetch('current-recipe/from-mealie', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({slug, as_course: true}),
    });
    const d = await r.json();
    if (!r.ok) throw new Error(d.detail || d.message || r.statusText);
    window.location.href = 'ui/current-recipe';
  } catch (e) {
    if (btn) { btn.disabled = false; btn.innerHTML = orig; }
    PR.notice('Could not add the course: ' + e.message);
  }
}

// Load the AI-generated recipe (already in memory client-side) as the active
// Current Recipe via the generic set endpoint, then open that page.
async function cookAiRecipe(btn) {
  if (!aiGeneratedRecipe) return;
  const d = aiGeneratedRecipe;
  const orig = btn ? btn.innerHTML : '';
  if (btn) { btn.disabled = true; btn.innerHTML = '<span class="spinner-border spinner-border-sm"></span>'; }
  try {
    const r = await fetch('current-recipe', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({
        title: d.name || 'AI recipe',
        source: 'ai',
        servings: parseInt(d.servings, 10) || 1,
        ingredients: (d.ingredients || []).map(i => ({name: i})),
        steps: d.instructions || [],
      }),
    });
    if (!r.ok) { const e = await r.json().catch(() => ({})); throw new Error(e.detail || r.statusText); }
    window.location.href = 'ui/current-recipe';
  } catch (e) {
    if (btn) { btn.disabled = false; btn.innerHTML = orig; }
    PR.notice('Could not set the current recipe: ' + e.message);
  }
}

async function cookedRecipe(slug, matchedCount, btn) {
  if (!(await PR.confirmBox(`This consumes ${matchedCount} matched item${matchedCount !== 1 ? 's' : ''} from your inventory.`, { title: 'Mark as cooked?', ok: 'Mark cooked' }))) return;
  const orig = btn.innerHTML;
  btn.disabled = true;
  btn.innerHTML = '<span class="spinner-border spinner-border-sm"></span>';
  try {
    const r = await fetch('mealie/cooked', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({slug}),
    });
    const d = await r.json();
    if (!r.ok) throw new Error(d.detail || d.message || r.statusText);
    btn.outerHTML = `<span class="small text-success align-self-center" title="${PR.esc((d.consumed || []).join(', '))}">
      <i class="bi bi-check-circle me-1"></i>${PR.esc(d.message)}</span>`;
  } catch (e) {
    btn.disabled = false;
    btn.innerHTML = orig;
    PR.notice('That did not go through. ' + prReason(e));
  }
}

async function addMissing(slug, btn) {
  const orig = btn.innerHTML;
  btn.disabled = true;
  btn.innerHTML = '<span class="spinner-border spinner-border-sm"></span>';
  try {
    const r = await fetch('mealie/suggest/add-missing', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({slug}),
    });
    const d = await r.json();
    if (!r.ok) throw new Error(d.detail || d.message || r.statusText);
    btn.outerHTML = `<span class="small text-success align-self-center"><i class="bi bi-check-circle me-1"></i>${PR.esc(d.message)}</span>`;
  } catch (e) {
    btn.disabled = false;
    btn.innerHTML = orig;
    PR.notice('That did not go through. ' + prReason(e));
  }
}

async function importExternal(externalId, source, addToList, btn) {
  const orig = btn.innerHTML;
  btn.disabled = true;
  btn.innerHTML = '<span class="spinner-border spinner-border-sm"></span>';
  try {
    const r = await fetch('mealie/recipes/import-external', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({external_id: externalId, source, add_missing_to_list: addToList}),
    });
    const d = await r.json();
    if (!r.ok) throw new Error(d.detail || d.message || r.statusText);
    btn.outerHTML = `<span class="small text-success align-self-center"><i class="bi bi-check-circle me-1"></i>${PR.esc(d.message)}
      <a href="${PR.esc(d.mealie_url)}/g/home/r/${PR.esc(encodeURIComponent(d.slug || ''))}" target="_blank">View</a></span>`;
  } catch (e) {
    btn.disabled = false;
    btn.innerHTML = orig;
    PR.notice('Import failed: ' + e.message);
  }
}

// Add to meal plan
let planRecipeId = null;

function openPlan(recipeId, name) {
  planRecipeId = recipeId;
  document.getElementById('plan-recipe-name').textContent = name;
  // Today on the kitchen's own calendar. toISOString() gives the UTC date,
  // which is already tomorrow on a US evening.
  const now = new Date();
  document.getElementById('plan-date').value = now.getFullYear() + '-' +
    String(now.getMonth() + 1).padStart(2, '0') + '-' + String(now.getDate()).padStart(2, '0');
  document.getElementById('plan-error').classList.add('d-none');
  new bootstrap.Modal(document.getElementById('planModal')).show();
}

async function savePlan() {
  const err = document.getElementById('plan-error');
  err.classList.add('d-none');
  try {
    const r = await fetch('mealie/mealplan', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({
        date: document.getElementById('plan-date').value,
        entry_type: document.getElementById('plan-type').value,
        recipe_id: planRecipeId,
      }),
    });
    if (!r.ok) throw new Error(await prErrText(r));
    bootstrap.Modal.getInstance(document.getElementById('planModal')).hide();
  } catch (e) {
    err.textContent = e.message;
    err.classList.remove('d-none');
  }
}

// AI inventory-based suggestions
let aiGeneratedRecipe = null;
// Set once the recipe on screen has been saved, so a second click on the Save
// button can never post it again. `url` is its page in Mealie, or empty when
// there is no Mealie to open it in.
let aiSavedRecipe = null;
// The suggestions on screen. Their cards pass an index, never the name itself,
// so a suggestion name cannot turn into code inside an onclick handler.
let aiSuggestions = [];

function openAiSuggestion(i) {
  const s = aiSuggestions[i];
  if (s) openAiPreview(s.name);
}

function aiSuggestionCard(s, i) {
  const uses = s.uses || [];
  return `
        <div class="col">
          <div class="card h-100">
            <div class="card-body py-2 d-flex flex-column">
              <a href="#" class="fw-semibold" data-on-click="openAiSuggestion(${Number(i)}); return false;">${PR.esc(s.name)}</a>
              ${s.description ? `<div class="small text-secondary mt-1">${PR.esc(s.description)}</div>` : ''}
              ${uses.length ? `<div class="small text-success mt-1"><i class="bi bi-check2 me-1"></i>${uses.map(PR.esc).join(', ')}</div>` : ''}
              <div class="mt-auto pt-2">
                <button class="btn btn-sm btn-outline-primary"
                        data-on-click="openAiSuggestion(${Number(i)})">
                  <i class="bi bi-stars me-1"></i>Generate full recipe
                </button>
              </div>
            </div>
          </div>
        </div>`;
}

async function loadAiSuggestions() {
  const btn = document.getElementById('btn-ask-ai');
  const section = document.getElementById('ai-section');
  const cards = document.getElementById('ai-cards');
  btn.disabled = true;
  btn.innerHTML = '<span class="spinner-border spinner-border-sm me-1"></span>Thinking…';
  section.classList.remove('d-none');
  cards.innerHTML = '<div class="col-12 text-secondary"><span class="spinner-border spinner-border-sm me-2"></span>Asking AI for suggestions…</div>';
  try {
    const r = await fetch('mealie/suggest/llm', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({preferences: buildPrefsString(), custom_prompt: aiCustomPrompt()}),
    });
    const d = await r.json();
    if (!r.ok) throw new Error(d.detail || d.message || r.statusText);
    const sug = d.suggestions || [];
    if (!sug.length) {
      cards.innerHTML = '<div class="col-12 text-secondary small">No suggestions returned. Try again or add more inventory items.</div>';
    } else {
      aiSuggestions = sug;
      cards.innerHTML = sug.map(aiSuggestionCard).join('');
    }
  } catch (e) {
    cards.innerHTML = `<div class="col-12"><div class="alert alert-danger">Could not get AI suggestions: ${PR.esc(e.message)}</div></div>`;
  } finally {
    btn.disabled = false;
    btn.innerHTML = '<i class="bi bi-stars me-1"></i>Ask AI';
  }
}


// A recipe image URL fit for an img src: a relative app path or http(s) only,
// so a javascript: or data: value never reaches the page. An unusable URL comes
// back empty. Still pass the result through PR.esc() when it goes into markup.
function safeImageUrl(u) {
  const s = String(u ?? '').trim();
  const scheme = /^([a-z][a-z0-9+.-]*):/i.exec(s);
  if (scheme && !/^https?$/i.test(scheme[1])) return '';
  return s;
}


// A recipe's source link: an absolute http(s) URL or nothing, so a javascript:
// link from an imported or community recipe never becomes a clickable button.
function safeLinkUrl(u) {
  const s = String(u ?? '').trim();
  return /^https?:\/\//i.test(s) ? s : '';
}

// The optional custom AI prompt (FoodAssistant-2mh9). Absent element (no AI
// configured) yields an empty string, so the default prompt is used.
function aiCustomPrompt() {
  return (document.getElementById('ai-custom-prompt')?.value || '').trim();
}

// The full steer for the generate path: the tuned preference pills plus the
// free-text box, so generated recipes honor diet/cuisine/occasion tags too.
function combinedAiPrompt() {
  return [buildPrefsString(), aiCustomPrompt()].filter(Boolean).join('. ');
}

// Random recipe (FoodAssistant-dazq). Design choice: AI-generated random (not a
// pick from the Mealie library) so it always honors the active preferences. If
// a cuisine or dish-type tag is set, the random concept is built from it;
// otherwise a concept is drawn from a broad pool. The AI then writes and names
// the full dish, varied by a per-click nonce.
const SURPRISE_POOL = [
  'a hearty one-pan dinner', 'a comforting noodle bowl', 'a vibrant grain salad',
  'a rustic stew', 'a stuffed flatbread', 'a sheet-pan roast', 'a savory hand pie',
  'a creamy pasta bake', 'a spiced rice skillet', 'a loaded baked potato dish',
  'a bright citrus salad', 'a warming soup', 'a crispy fritter plate',
  'a glazed traybake', 'a smoky taco filling', 'a fragrant curry',
  'a cheesy gratin', 'a quick stir-fry', 'a brothy dumpling bowl', 'a layered casserole',
];

function surpriseMe() {
  const courses = [...activeTags].filter(t => COURSE_TAGS.has(t));
  const cuisines = [...activeCuisines];
  let concept;
  if (courses.length || cuisines.length) {
    const c = cuisines.length ? cuisines[Math.floor(Math.random() * cuisines.length)] : '';
    const d = courses.length ? courses[Math.floor(Math.random() * courses.length)].toLowerCase() : 'dish';
    concept = `a surprising ${c} ${d}`.replace(/\s+/g, ' ').trim();
  } else {
    concept = SURPRISE_POOL[Math.floor(Math.random() * SURPRISE_POOL.length)];
  }
  const nonce = Math.random().toString(36).slice(2, 7);
  openAiPreview(concept, `Invent ONE creative dish and give it a real, appetizing name (do not call it "${concept}"). Variation seed: ${nonce}.`);
}

// Copycat a well-known restaurant dish (FoodAssistant-sk80). Reuses the AI
// generate path with a copycat-styled instruction so the result previews and
// saves exactly like any other generated recipe.
async function copycatDish() {
  const dish = ((await PR.ask(
    'For example "Olive Garden Alfredo", "Chipotle barbacoa", or "In-N-Out animal fries".',
    { title: 'Which restaurant dish do you want a copycat of?', ok: 'Make it' })) || '').trim();
  if (!dish) return;
  openAiPreview(dish,
    'Recreate this as a faithful COPYCAT of the well-known restaurant version: match the ' +
    'flavors, texture, and presentation as closely as you can using common home ingredients ' +
    'and techniques. Call out any signature components or sauces.');
}

async function openAiPreview(name, extraInstruction) {
  aiGeneratedRecipe = null;
  aiSavedRecipe = null;
  const modal = new bootstrap.Modal(document.getElementById('aiPreviewModal'));
  document.getElementById('aipv-name').textContent = `Generating "${name}"…`;
  // A new recipe starts unsaved: put the Save button back as the page drew it,
  // or the green "Saved" from the last recipe would still be showing.
  const saveBtn = document.getElementById('aipv-save');
  if (saveBtn.dataset.unsaved === undefined) saveBtn.dataset.unsaved = saveBtn.innerHTML;
  saveBtn.className = 'btn btn-info';
  saveBtn.innerHTML = saveBtn.dataset.unsaved;
  saveBtn.disabled = true;
  document.getElementById('aipv-cook').disabled = true;
  document.getElementById('aipv-loading').classList.remove('d-none');
  document.getElementById('aipv-body').classList.add('d-none');
  document.getElementById('aipv-error').classList.add('d-none');
  modal.show();
  try {
    const prompt = [combinedAiPrompt(), extraInstruction].filter(Boolean).join('. ');
    const r = await fetch('mealie/recipes/generate', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({name, custom_prompt: prompt}),
    });
    const d = await r.json();
    if (!r.ok) throw new Error(d.detail || d.message || r.statusText);
    aiGeneratedRecipe = d;
    document.getElementById('aipv-name').textContent = d.name || name;
    document.getElementById('aipv-meta').textContent =
      [d.servings, d.total_time].filter(Boolean).join(' · ');
    document.getElementById('aipv-description').textContent = d.description || '';
    document.getElementById('aipv-ingredients').innerHTML =
      (d.ingredients || []).map(i => `<li>${PR.esc(i)}</li>`).join('') || '<li class="text-secondary">None listed</li>';
    document.getElementById('aipv-instructions').innerHTML =
      (d.instructions || []).map(s => `<li>${PR.esc(s)}</li>`).join('') || '<li class="text-secondary">None listed</li>';
    document.getElementById('aipv-loading').classList.add('d-none');
    document.getElementById('aipv-body').classList.remove('d-none');
    document.getElementById('aipv-save').disabled = false;
    document.getElementById('aipv-cook').disabled = false;
  } catch (e) {
    document.getElementById('aipv-loading').classList.add('d-none');
    const err = document.getElementById('aipv-error');
    err.textContent = 'Generation failed: ' + e.message;
    err.classList.remove('d-none');
  }
}

async function saveAiRecipe(btn) {
  if (!aiGeneratedRecipe) return;
  // Already saved: the button now only opens the saved recipe.
  if (aiSavedRecipe) {
    if (aiSavedRecipe.url) window.open(aiSavedRecipe.url, '_blank', 'noopener');
    return;
  }
  const orig = btn.innerHTML;
  btn.disabled = true;
  btn.innerHTML = '<span class="spinner-border spinner-border-sm me-1"></span>Saving…';
  const d = aiGeneratedRecipe;
  try {
    const r = await fetch('mealie/recipes/create', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({
        name: d.name, description: d.description || '',
        servings: d.servings || '', total_time: d.total_time || '',
        ingredients: d.ingredients || [], instructions: d.instructions || [],
      }),
    });
    const res = await r.json();
    if (!r.ok) throw new Error(res.detail || r.statusText);
    // A different recipe was generated while this one saved: the button now
    // belongs to that one and must stay as it is.
    if (aiGeneratedRecipe !== d) return;
    // Only a real Mealie address gives somewhere to open. The built-in recipe
    // book answers with none, and then the button just reads Saved.
    const url = res.mealie_url && res.slug
      ? `${res.mealie_url}/g/home/r/${encodeURIComponent(res.slug)}` : '';
    aiSavedRecipe = {url};
    btn.className = 'btn btn-success';
    btn.innerHTML = url
      ? '<i class="bi bi-check-circle me-1"></i>Saved. Open in Mealie'
      : '<i class="bi bi-check-circle me-1"></i>Saved';
    btn.disabled = !url;
  } catch (e) {
    if (aiGeneratedRecipe === d) {
      btn.disabled = false;
      btn.innerHTML = orig;
    }
    PR.notice('Save failed: ' + e.message);
  }
}

loadPrefs();
loadSuggestions();

// Deep link from the Expiring page's use-it-up ideas (FoodAssistant-w0kh):
// ?generate=<dish name> opens the AI preview for that dish right away, so
// "Cook this" on an idea lands on a full generated recipe, not a blank page.
if (COOK_DATA.ai_configured) {
  const dish = new URLSearchParams(window.location.search).get('generate');
  if (dish && dish.trim()) openAiPreview(dish.trim());
}

// Cook wizard: gate its AI options on the same ai_configured flag the rest of
// the page uses, then load the state machine (it reuses the flows defined above).
window.__cookWizardAi = COOK_DATA.ai_configured;
