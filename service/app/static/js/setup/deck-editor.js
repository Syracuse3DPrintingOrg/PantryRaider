// Start Page & Stream Deck sub-areas: the pane toggle switches between the
// on-screen Start Page (#pane-start-page, the pill's own target) and the
// physical Stream Deck editor (#pane-streamdeck). The deck pane has no pill of
// its own, so its active classes are flipped manually.
function showDeckStart(which) {
  const s = document.getElementById('pane-start-page');
  const d = document.getElementById('pane-streamdeck');
  if (which === 'deck' && d) {
    // Bring any custom keys built on the Start Page across to the deck before
    // showing it, so a key made in one editor appears in the other with no reload.
    _deckStartSyncDefs('start-overrides', 'streamdeck-overrides', _sdOverrideRow);
    if (s) s.classList.remove('active', 'show');
    d.classList.add('active', 'show');
    _sdRefreshCustom();
    _renderDeckSuggested();
    // Load the saved layout, rotation, and brightness the first time the deck
    // editor is shown. Without this the editor opens with an empty grid and a
    // 0-rotation default, so a save (even just changing the key style) would
    // post that blank state and wipe the real keys and reset the orientation
    // (FoodAssistant-gbou). Guarded so re-opening the pane keeps in-progress edits.
    if (!_sdLoaded) { _sdLoaded = true; _sdLoadFromConfig(); }
  } else {
    which = 'start';
    if (d) d.classList.remove('active', 'show');
    if (s) s.classList.add('active', 'show');
    _startEditorInit();
    // ...and the same the other way: deck-built custom keys show on the Start Page.
    _deckStartSyncDefs('streamdeck-overrides', 'start-overrides', _startBuildRow);
    _startRenderPalette();
    _startEditorRender();
  }
  document.querySelectorAll('.ds-toggle [data-ds]').forEach(b =>
    b.classList.toggle('active', b.dataset.ds === which));
  // Keep the URL hash on the visible sub-area, so a save that reloads the page
  // (Save Start Page does) comes back to this same editor (FoodAssistant-wcc4).
  const hash = which === 'deck' ? '#pane-streamdeck' : '#pane-start-page';
  if (window.location.hash !== hash) {
    // Keep the path: a bare hash resolves against the page's <base> and would
    // send the reload to the site root (FoodAssistant-6upk).
    const here = window.location.pathname + window.location.search;
    try { history.replaceState(null, '', here + hash); } catch (e) { }
  }
}

// Custom keys are one shared library across the two editors, but each editor
// keeps its own set of builder rows. When the user switches editors, merge the
// rows from the editor being left into the one being entered (the editor just
// used wins on a shared id). No-op when a container is absent (off-Pi there is
// only the Start Page). Grid placements are keyed by id, so rebuilding the rows
// leaves any placements intact.
function _deckStartSyncDefs(fromWrapId, toWrapId, toBuilder) {
  const from = document.getElementById(fromWrapId);
  const to = document.getElementById(toWrapId);
  if (!from || !to) return;
  const merged = new Map();
  for (const row of to.querySelectorAll('.sd-override-row')) {
    const def = _sdDefFromRow(row); if (def) merged.set(def.id, def);
  }
  for (const row of from.querySelectorAll('.sd-override-row')) {
    const def = _sdDefFromRow(row); if (def) merged.set(def.id, def);
  }
  to.innerHTML = '';
  for (const def of merged.values()) to.appendChild(toBuilder(def));
}

// -- On-screen Start Page editor (Pantry Raider) ---------------------------
// _startState is a flat token array (one per key): a built-in action key, a
// "custom:<id>" reference into the shared custom-button store, or "" for blank.
let _startState = null;
// Drag/selection state is shared with the Stream Deck editor via _sdDragSrc so
// both grids use the same cell engine.
const _START_SHAPES = { 6: [3, 2], 15: [5, 3], 32: [8, 4] };

function _startKeyCount() {
  return parseInt(document.getElementById('start_page_keys')?.value || '15', 10) || 15;
}
// Live custom-key definitions from the Start Page's own editor rows (shared
// builder with the deck via _sdOverrideRow / _sdDefFromRow).
function _startCustomDefs() {
  const wrap = document.getElementById('start-overrides');
  if (!wrap) return [];
  const out = [];
  for (const row of wrap.querySelectorAll('.sd-override-row')) {
    const def = _sdDefFromRow(row);
    if (def) out.push(def);
  }
  return out;
}
function _startCustomMeta(def) {
  // Reuse the deck's face metadata (label/icon) so a custom key looks identical
  // on the Start Page and the Stream Deck.
  try { return _sdDefMeta(def); } catch (e) { return { label: def.label || 'Custom', icon: def.icon || 'bi-grid-1x2' }; }
}
// Build a Start Page custom-key editor row from the deck's shared row builder,
// rewiring its delete + change handlers to refresh the Start Page palette.
function _startBuildRow(o) {
  const row = _sdOverrideRow(o || {});
  const del = row.querySelector('.btn-outline-danger');
  if (del) del.onclick = function () { row.remove(); _startRenderPalette(); _startEditorRender(); };
  row.addEventListener('input', () => { _startRenderPalette(); _startEditorRender(); });
  row.addEventListener('change', () => { _startRenderPalette(); _startEditorRender(); });
  return row;
}
function _startAddOverrideRow() {
  const wrap = document.getElementById('start-overrides');
  if (!wrap) return;
  wrap.appendChild(_startBuildRow({}));
  _startRenderPalette();
}
async function _startEditorInit() {
  // Load the deck's own action catalog so the Start Page palette and keys are
  // identical to the Stream Deck (same source, on a Pi it is the host bridge).
  try { await _sdLoadCatalog(); } catch (e) { }
  if (_startState) { _startEditorRender(); _renderStartSuggested(); return; }   // keep edits across pane switches
  const n = _startKeyCount();
  _startState = [];
  const saved = window.START_LAYOUT || [];
  for (let i = 0; i < n; i++) _startState.push(saved[i] || '');
  // No saved arrangement yet: seed the grid from the Glance preset so a switch
  // to Custom layout starts from the current home instead of a blank grid
  // (FoodAssistant-7598). Pages with no deck equivalent stay blank. A fetch
  // failure just leaves the blank grid, same as before.
  if (!saved.some(t => t)) {
    try {
      const r = await fetch('ui/start/glance-seed').then(x => x.json());
      if (r && r.ok && Array.isArray(r.layout)) {
        for (let i = 0; i < n; i++) { if (r.layout[i]) _startState[i] = r.layout[i]; }
      }
    } catch (e) { }
  }
  // Populate the shared custom-key library into the Start Page's own editor.
  const wrap = document.getElementById('start-overrides');
  if (wrap && !wrap.dataset.loaded) {
    const seen = new Set();
    for (const o of (window.START_OVERRIDES || [])) {
      if (!o || !_sdIsCustomId(o.id) || seen.has(o.id)) continue;
      seen.add(o.id);
      wrap.appendChild(_startBuildRow(o));
    }
    wrap.dataset.loaded = '1';
    _sdLoadKeyPolicy();
  }
  _startRenderPalette();
  _startEditorRender();
  _renderStartSuggested();
}
function _startRenderPalette() {
  const wrap = document.getElementById('start-palette');
  if (!wrap) return;
  wrap.innerHTML = '';
  // Coloured draggable chips + group rows, identical in style to the Stream
  // Deck palette so the two editors look the same.
  const makeChip = (tok, label, color, iconCls) => {
    const chip = document.createElement('div');
    chip.style.cssText = [
      'background:' + (color || '#374151'), 'color:#fff', 'border-radius:4px',
      'padding:2px 8px', 'font-size:0.7rem', 'cursor:grab', 'user-select:none',
      'border:1px solid rgba(255,255,255,0.2)',
    ].join(';');
    chip.draggable = true; chip.dataset.tok = tok;
    chip.innerHTML = (iconCls ? '<i class="' + iconCls + ' me-1"></i>' : '') + PR.esc(label);
    chip.addEventListener('dragstart', e => { _sdDragSrc = {type:'palette', name: tok}; e.dataTransfer.effectAllowed = 'copy'; chip.style.opacity = '0.5'; });
    chip.addEventListener('dragend', () => { chip.style.opacity = '1'; });
    chip.addEventListener('click', () => { _sdDragSrc = {type:'palette', name: tok}; chip.style.outline = '2px solid #0dcaf0'; setTimeout(() => chip.style.outline = '', 600); });
    return chip;
  };
  const makeRow = (gname) => {
    const row = document.createElement('div');
    row.className = 'd-flex align-items-center gap-1 flex-wrap';
    const lbl = document.createElement('span');
    lbl.className = 'text-secondary small';
    lbl.style.cssText = 'min-width:90px;font-size:0.65rem;';
    lbl.textContent = gname + ':';
    row.appendChild(lbl);
    return row;
  };
  // Custom keys first (shared with the deck), then the deck's own action catalog
  // grouped exactly like the Stream Deck palette, so the two are identical.
  const customDefs = _startCustomDefs();
  if (customDefs.length) {
    const row = makeRow('Custom');
    customDefs.forEach(def => { const m = _startCustomMeta(def); const ic = m.icon ? 'bi bi-' + String(m.icon).replace(/^bi-/, '') : ''; row.appendChild(makeChip(def.id, m.label, m.color || '#374151', ic)); });
    wrap.appendChild(row);
  }
  const groups = {};
  (Array.isArray(_sdCatalog) ? _sdCatalog : []).forEach(a => { if (_sdIsRetiredAction(a)) return; (groups[a.group || 'Other'] = groups[a.group || 'Other'] || []).push(a); });
  Object.keys(groups).forEach(gname => {
    const row = makeRow(gname);
    groups[gname].forEach(a => row.appendChild(makeChip(a.name, a.label, a.color, _sdIconClass(a))));
    wrap.appendChild(row);
  });
}
function _startEditorRender() {
  const grid = document.getElementById('start-grid');
  if (!grid) return;
  const n = _startKeyCount();
  if (!_startState) { _startEditorInit(); return; }
  // Resize the token array to the chosen key count (truncate or pad with blanks).
  if (_startState.length > n) _startState = _startState.slice(0, n);
  while (_startState.length < n) _startState.push('');
  const [cols] = _START_SHAPES[n] || [5];
  // Match the Stream Deck grid: same column sizing and coloured square keys.
  grid.style.gridTemplateColumns = 'repeat(' + cols + ', minmax(0,1fr))';
  grid.innerHTML = '';
  // Same cell engine as the Stream Deck editor. ctx resolves custom keys from the
  // Start Page's own override rows, allows click-to-place/clear, and omits the
  // deck position badge. Rebuilt each render since _startState may be reassigned.
  const startDefById = id => _startCustomDefs().find(d => d.id === id) || null;
  const ctx = {
    keys: _startState, refresh: _startEditorRender, badge: false, click: true,
    defById: startDefById,
  };
  _startState.forEach((tok, i) => grid.appendChild(_sdMakeCell(ctx, i, tok || 'blank', i)));
}
// -- Suggested Custom Buttons (FoodAssistant-1a8h) --------------------------
// A "Suggested" section on both editors: quick-action buttons learned from
// what the user actually buys (Grocy purchase history) and cooks (the cook
// count tally), served by GET ui/start/suggested and shared by both editors
// (one list, one dismissed set, so an add or dismiss in either place sticks).
let _suggestedCache = null;

async function _loadSuggested(force) {
  if (_suggestedCache && !force) return _suggestedCache;
  try {
    const r = await fetch('ui/start/suggested').then(x => x.json());
    _suggestedCache = (r && r.ok && Array.isArray(r.suggestions)) ? r.suggestions : [];
  } catch (e) { _suggestedCache = []; }
  return _suggestedCache;
}

function _dismissSuggested(id) {
  if (!id) return;
  fetch('ui/start/suggested/dismiss', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({id}),
  }).catch(() => {});
  if (_suggestedCache) _suggestedCache = _suggestedCache.filter(s => s.id !== id);
}

// Renders one suggestion list into `containerId`: a label + reason, a + to
// accept it (onAdd) and an x to dismiss it (removed from view either way).
function _renderSuggestions(containerId, suggestions, onAdd) {
  const wrap = document.getElementById(containerId);
  if (!wrap) return;
  wrap.innerHTML = '';
  if (!suggestions || !suggestions.length) return;
  suggestions.forEach(sug => {
    const card = document.createElement('div');
    card.className = 'd-flex align-items-center gap-2 border rounded p-2';
    const info = document.createElement('div');
    info.className = 'flex-grow-1';
    info.innerHTML =
      '<div class="fw-semibold small">' + PR.esc(sug.label) + '</div>' +
      '<div class="text-secondary" style="font-size:0.72rem;">' + PR.esc(sug.reason) + '</div>';
    card.appendChild(info);
    const addBtn = document.createElement('button');
    addBtn.type = 'button';
    addBtn.className = 'btn btn-outline-success btn-sm';
    addBtn.title = 'Add this button';
    addBtn.innerHTML = '<i class="bi bi-plus-lg"></i>';
    addBtn.onclick = () => { onAdd(sug); card.remove(); };
    card.appendChild(addBtn);
    const xBtn = document.createElement('button');
    xBtn.type = 'button';
    xBtn.className = 'btn btn-outline-secondary btn-sm';
    xBtn.title = 'Dismiss this suggestion';
    xBtn.innerHTML = '<i class="bi bi-x-lg"></i>';
    xBtn.onclick = () => { _dismissSuggested(sug.id); card.remove(); };
    card.appendChild(xBtn);
    wrap.appendChild(card);
  });
}

// Accept a suggestion on the Start Page: drop it into the first empty key. A
// shopping_add suggestion becomes a new custom key (same builder the "Add
// custom key" button uses, just prefilled); a cook_recipe suggestion places
// the existing built-in "Cook" action, same as dragging its palette chip.
function _startAcceptSuggestion(sug) {
  if (!_startState) return;
  const idx = _startState.findIndex(t => !t);
  if (idx === -1) {
    PR.notice('Clear one first, or choose a bigger key count.', { title: 'No empty keys on the Start Page' });
    return;
  }
  if (sug.kind === 'shopping_add') {
    const wrap = document.getElementById('start-overrides');
    if (!wrap) return;
    const row = _startBuildRow(sug.payload || {});
    wrap.appendChild(row);
    _startState[idx] = row.dataset.cid;
  } else if (sug.kind === 'cook_recipe' && sug.payload && sug.payload.token) {
    _startState[idx] = sug.payload.token;
  } else {
    return;
  }
  _startRenderPalette();
  _startEditorRender();
}

// Accept a suggestion on the Stream Deck: same idea, placed into _sdKeys
// (growing the list by one page slot if every existing key is filled).
function _sdAcceptSuggestion(sug) {
  let idx = _sdKeys.findIndex(t => !t || t === 'blank');
  if (idx === -1) { idx = _sdKeys.length; _sdKeys.push('blank'); }
  if (sug.kind === 'shopping_add') {
    const wrap = document.getElementById('streamdeck-overrides');
    if (!wrap) return;
    const row = _sdOverrideRow(sug.payload || {});
    wrap.appendChild(row);
    _sdKeys[idx] = row.dataset.cid;
  } else if (sug.kind === 'cook_recipe' && sug.payload && sug.payload.token) {
    _sdKeys[idx] = sug.payload.token;
  } else {
    return;
  }
  _sdRefreshCustom();
}

async function _renderStartSuggested() {
  const suggestions = await _loadSuggested();
  _renderSuggestions('start-suggested-list', suggestions, _startAcceptSuggestion);
}

async function _renderDeckSuggested() {
  const suggestions = await _loadSuggested();
  _renderSuggestions('streamdeck-suggested-list', suggestions, _sdAcceptSuggestion);
}

// Home style toggle (FoodAssistant-6oew): Glance builds the home screen on
// its own, so the arrange-keys editor only shows in Custom layout mode. The
// editor nodes stay in the DOM (savePaneStartPage still reads them); only the
// visibility flips, live, when the select changes.
function _startModeChanged() {
  const mode = optVal('start_page_mode') || 'glance';
  const custom = mode === 'custom';
  const editor = document.getElementById('start-layout-editor');
  const note = document.getElementById('start-glance-note');
  if (editor) editor.classList.toggle('d-none', !custom);
  if (note) note.classList.toggle('d-none', custom);
  // The grid may not have rendered while hidden; make sure it is live now.
  if (custom) _startEditorRender();
}

function savePaneStartPage(btn) {
  if (!_startState) _startEditorInit();
  return savePane({
    start_page_enabled: chk('start_page_enabled'),
    // Glance (auto home) vs Custom (arrange the grid below). See _pane_start_page.
    start_page_mode:    optVal('start_page_mode') || 'glance',
    start_page_keys:    _startKeyCount(),
    start_page_layout:  _startState.slice(),
    // The custom-key definitions are merged into the shared store (preserving
    // any Stream Deck slot placements) by the server, so a key built here also
    // shows up on the deck. start_loaded_ids lets the server tell a key the user
    // removed here from one added on the deck since this page loaded.
    start_custom_defs:  _startCustomDefs(),
    start_loaded_ids:   (window.START_OVERRIDES || []).map(o => o && o.id).filter(Boolean),
    // Key style + icon treatment are shared with the deck (same settings).
    streamdeck_key_style:  optVal('start_key_style'),
    streamdeck_icon_color: optVal('start_icon_color'),
    // Enabling/disabling the Start Page adds or removes the Start nav tab and
    // changes the home page, so reload so the interface reflects it at once.
  }, btn, 'start-page-result').then((ok) => {
    // A refused key keeps the editor as it is (with the key marked in red)
    // so nothing typed is lost; otherwise reload to show the saved page.
    if (ok) setTimeout(() => location.reload(), 400);
  });
}

// Stream Deck visual key-grid editor
const SD_GRID = { 6: {cols:3, rows:2}, 15: {cols:5, rows:3}, 32: {cols:8, rows:4} };
let _sdCatalog = null;       // [{name,label,kind,group,color,description}]
let _sdKeys = [];            // flat, deck-index order; "blank" for empty
let _sdLoaded = false;       // whether the editor has loaded the saved config
let _sdPage = 0;             // page being edited (the controller paginates _sdKeys)
let _sdDragSrc = null;       // {type:'grid'|'palette', idx?:number, name:string}

async function _sdLoadCatalog() {
  if (_sdCatalog) return _sdCatalog;
  try {
    const r = await fetch('setup/streamdeck/actions').then(x => x.json());
    if (r.ok && Array.isArray(r.actions)) { _sdCatalog = r.actions; return _sdCatalog; }
  } catch (e) { /* fall through to fallback */ }
  // Last-resort list so the editor still renders if the fetch itself fails.
  // The server endpoint already falls back to the bundled generated catalog
  // (service/app/data/deck_catalog.json) off-Pi, so this rarely runs.
  _sdCatalog = [
    {name:'blank',label:'Empty',kind:'blank',group:'System',color:'#1f2937'},
    {name:'expiring',label:'Expiring',kind:'status',group:'Status',color:'#b54708'},
    {name:'pending',label:'Pending',kind:'status',group:'Status',color:'#1d4ed8'},
    {name:'commit',label:'Commit',kind:'trigger',group:'Actions',color:'#15803d'},
    {name:'add',label:'Pantry',kind:'nav',group:'Navigation',color:'#b45309'},
    {name:'inventory',label:'Stock',kind:'nav',group:'Navigation',color:'#0f766e'},
    {name:'cook',label:'Cook',kind:'nav',group:'Navigation',color:'#7e22ce'},
    {name:'recipes',label:'Recipes',kind:'nav',group:'Navigation',color:'#7e22ce'},
    {name:'mealplan',label:'Plan',kind:'nav',group:'Navigation',color:'#7e22ce'},
    {name:'shopping',label:'Shop',kind:'nav',group:'Navigation',color:'#7e22ce'},
    {name:'defaults',label:'Defaults',kind:'nav',group:'Navigation',color:'#7e22ce'},
    {name:'timer_1',label:'Timer 1',kind:'timer',group:'Timers',color:'#0d9488'},
    {name:'timer_2',label:'Timer 2',kind:'timer',group:'Timers',color:'#0d9488'},
    {name:'timer_3',label:'Timer 3',kind:'timer',group:'Timers',color:'#0d9488'},
    {name:'weather',label:'Weather',kind:'weather',group:'Weather',color:'#1e40af'},
    {name:'forecast',label:'Forecast',kind:'forecast',group:'Weather',color:'#0e7490'},
    // Legacy fixed HA slot keys: kept so a saved layout still renders its
    // face, but hidden from the palette (build a custom Home Assistant
    // action key instead).
    {name:'ha_1',label:'HA 1',kind:'ha_entity',group:'Home Assistant',color:'#475569',legacy:true},
    {name:'ha_2',label:'HA 2',kind:'ha_entity',group:'Home Assistant',color:'#475569',legacy:true},
    {name:'ha_3',label:'HA 3',kind:'ha_entity',group:'Home Assistant',color:'#475569',legacy:true},
    {name:'ha_4',label:'HA 4',kind:'ha_entity',group:'Home Assistant',color:'#475569',legacy:true},
    {name:'ha_5',label:'HA 5',kind:'ha_entity',group:'Home Assistant',color:'#475569',legacy:true},
    {name:'brightness',label:'Bright',kind:'system',group:'System',color:'#475569'},
    {name:'page_next',label:'More',kind:'system',group:'System',color:'#334155'},
    {name:'page_prev',label:'Back',kind:'system',group:'System',color:'#334155'},
  ];
  return _sdCatalog;
}

function _sdActionByName(name) {
  if (!_sdCatalog) return null;
  return _sdCatalog.find(a => a.name === name) || null;
}

// Actions hidden from the palettes: the retired ha_1..ha_5 fixed slot keys
// (replaced by custom Home Assistant action keys with the entity picker).
// A saved layout that still holds one keeps rendering and firing; users just
// cannot place NEW ones. The name test covers a Pi whose host bridge still
// serves a catalog without the legacy flag.
function _sdIsRetiredAction(a) {
  return !!(a && (a.legacy || /^ha_[1-5]$/.test(a.name)));
}

// Bootstrap Icons class for a catalog action's glyph (the deck uses the same
// glyph names). Accepts "plus-circle" or "bi-plus-circle"; '' when unset.
function _sdIconClass(action) {
  const g = action && action.icon ? String(action.icon).replace(/^bi-/, '') : '';
  return g ? 'bi bi-' + g : '';
}

function _sdEffectiveDim(count, rotation) {
  const dim = SD_GRID[count] || SD_GRID[15];
  // For 90 or 270 degree rotation the deck is mounted on its side,
  // so the visible grid swaps columns and rows.
  if (rotation === 90 || rotation === 270) return {cols: dim.rows, rows: dim.cols};
  return dim;
}

// Shared grid-cell renderer for BOTH the Stream Deck editor and the on-screen
// Start Page editor, so a key looks and behaves identically in each. `ctx`
// carries the per-editor differences:
//   ctx.keys    - the flat token array this editor mutates (_sdKeys / _startState)
//   ctx.refresh - re-render callback for that editor
//   ctx.badge   - show the 1-based deck position in the corner (deck only)
//   ctx.click   - allow click-to-place / click-to-clear (Start Page only)
// The larger, roomier key style from the Start Page is used for both.

// Dark or light text for a key of this colour: the same rule the deck uses
// (streamdeck theme.py, text_color_for).
function _sdInkFor(hex) {
  const m = /^#?([0-9a-f]{6})$/i.exec(String(hex || '').trim());
  if (!m) return '#ebebeb';
  const lin = i => {
    const c = parseInt(m[1].slice(i, i + 2), 16) / 255;
    return c <= 0.03928 ? c / 12.92 : Math.pow((c + 0.055) / 1.055, 2.4);
  };
  const lum = 0.2126 * lin(0) + 0.7152 * lin(2) + 0.0722 * lin(4);
  return lum > 0.5 ? '#1a1a1a' : '#ebebeb';
}

function _sdMakeCell(ctx, idx, name, displayPos) {
  // idx is the GLOBAL index into ctx.keys (so drag/drop/swap operate on the full
  // paginated list); displayPos is the 1-based key position on the physical deck
  // page shown in the corner badge. Defaults to idx when not paginating.
  if (displayPos === undefined) displayPos = idx;
  // A custom-key id renders from its override definition; everything else is a
  // built-in catalog action. A custom id whose definition was deleted falls
  // back to an empty cell.
  let face, custom = false, iconName = '';
  // Custom-key definitions live in a per-editor override container (the deck's
  // vs the Start Page's), so the lookup is supplied by ctx.
  const defById = ctx.defById || _sdCustomDefById;
  if (_sdIsCustomId(name)) {
    const def = defById(name);
    if (def) {
      const meta = _sdDefMeta(def);
      face = {label: meta.label, color: meta.color};
      iconName = meta.icon;
      custom = true;
    } else {
      face = {name: 'blank', label: 'Empty', color: '#1f2937'};
    }
  } else {
    face = _sdActionByName(name) || {name: 'blank', label: 'Empty', color: '#1f2937'};
  }
  const blank = !custom && face.name === 'blank';
  // The deck picks dark or light text from how bright the key is; the
  // preview does the same, so a pale key is readable here as it is there.
  const ink = _sdInkFor(face.color || '#1f2937');
  const cell = document.createElement('div');
  cell.className = 'rounded position-relative';
  cell.style.cssText = [
    'aspect-ratio:1', 'min-width:74px', 'min-height:74px', 'display:flex',
    'flex-direction:column', 'align-items:center', 'justify-content:center',
    'gap:4px', 'overflow:hidden', `background:${face.color || '#1f2937'}`,
    'cursor:' + (blank && ctx.click ? 'pointer' : 'grab'), 'user-select:none',
    'transition:filter 0.1s', 'border-radius:0.75rem', 'border:2px solid rgba(255,255,255,0.15)',
    (blank ? 'opacity:0.55;border-style:dashed' : ''),
  ].join(';');
  // On the Start Page a blank cell is a click target, not a drag source; on the
  // deck every cell drags (so empty slots can be swapped/moved).
  cell.draggable = ctx.click ? !blank : true;
  cell.dataset.idx = String(idx);

  if (blank && ctx.click) {
    const plus = document.createElement('i');
    plus.className = 'bi bi-plus';
    plus.style.cssText = `color:${ink};opacity:0.6;font-size:1.7rem;line-height:1;`;
    cell.appendChild(plus);
  } else {
    const iconCls = custom
      ? (iconName ? 'bi bi-' + String(iconName).replace(/^bi-/, '') : '')
      : _sdIconClass(face);
    if (iconCls) {
      const ic = document.createElement('i');
      ic.className = iconCls;
      ic.style.cssText = `color:${ink};font-size:1.6rem;line-height:1;`;
      cell.appendChild(ic);
    }
    const lbl = document.createElement('span');
    lbl.style.cssText = `color:${ink};font-size:0.72rem;line-height:1.05;text-align:center;word-break:break-word;padding:0 4px;`;
    lbl.textContent = face.label;
    cell.appendChild(lbl);
  }

  if (custom) {
    const mark = document.createElement('span');
    mark.style.cssText = 'position:absolute;top:3px;left:4px;font-size:0.55rem;color:rgba(255,255,255,0.85);';
    mark.title = 'Custom key';
    mark.innerHTML = '<i class="bi bi-pencil-fill"></i>';
    cell.appendChild(mark);
  }

  if (ctx.badge) {
    const badge = document.createElement('span');
    badge.style.cssText = 'position:absolute;top:3px;right:4px;font-size:0.55rem;color:rgba(255,255,255,0.45);';
    badge.textContent = String(displayPos + 1);
    cell.appendChild(badge);
  }

  cell.title = ctx.click
    ? (blank ? 'Drop or click to place an action here' : (face.label + ' (click to clear)'))
    : '';

  if (ctx.click) {
    cell.addEventListener('click', () => {
      // A selected palette chip (via click) drops into this cell; otherwise a
      // click on a filled cell clears it.
      if (_sdDragSrc && _sdDragSrc.type === 'palette') { ctx.keys[idx] = _sdDragSrc.name; _sdDragSrc = null; }
      else if (!blank) { ctx.keys[idx] = ''; }
      ctx.refresh();
    });
  }

  cell.addEventListener('dragstart', e => {
    _sdDragSrc = {type:'grid', idx, name: ctx.keys[idx] || 'blank'};
    e.dataTransfer.effectAllowed = 'move';
    e.dataTransfer.setData('text/plain', ctx.keys[idx] || 'blank');
    cell.style.opacity = '0.45';
  });
  cell.addEventListener('dragend', () => { cell.style.opacity = '1'; });
  cell.addEventListener('dragover', e => {
    e.preventDefault();
    cell.style.filter = 'brightness(1.5)';
    cell.style.borderColor = 'rgba(255,255,255,0.7)';
    e.dataTransfer.dropEffect = _sdDragSrc?.type === 'grid' ? 'move' : 'copy';
  });
  cell.addEventListener('dragleave', () => {
    cell.style.filter = '';
    cell.style.borderColor = 'rgba(255,255,255,0.15)';
  });
  cell.addEventListener('drop', e => {
    e.preventDefault();
    cell.style.filter = '';
    cell.style.borderColor = 'rgba(255,255,255,0.15)';
    if (!_sdDragSrc) return;
    const tgtIdx = parseInt(cell.dataset.idx, 10);
    if (_sdDragSrc.type === 'grid') {
      const tmp = ctx.keys[tgtIdx] || 'blank';
      ctx.keys[tgtIdx] = ctx.keys[_sdDragSrc.idx] || 'blank';
      ctx.keys[_sdDragSrc.idx] = tmp;
    } else {
      ctx.keys[tgtIdx] = _sdDragSrc.name;
    }
    _sdDragSrc = null;
    ctx.refresh();
  });

  return cell;
}

// Pagination math mirroring layout.build_pages: a flat keys list that fits a
// deck stays one page; otherwise each page reserves its last key for "More" and
// holds `count - 1` editable keys. Trailing blanks do not count toward length.
function _sdPageInfo(count) {
  let len = _sdKeys.length;
  while (len > 0 && (_sdKeys[len - 1] === 'blank' || !_sdKeys[len - 1])) len--;
  if (len <= count) return {usable: count, npages: 1, paginated: false};
  const usable = count - 1;
  return {usable, npages: Math.ceil(len / usable), paginated: true};
}

// The reserved auto "More" key on a paginated page: visible, labelled, but not a
// drag/drop target (the controller manages it). Clicking it flips the editor to
// the next page, like pressing it on the deck.
function _sdMakeMoreCell(displayPos) {
  const cell = document.createElement('div');
  cell.className = 'rounded position-relative';
  cell.style.cssText = [
    'aspect-ratio:1', 'min-width:74px', 'min-height:74px', 'display:flex', 'flex-direction:column',
    'align-items:center', 'justify-content:center', 'gap:4px', 'overflow:hidden',
    'background:#334155', 'cursor:pointer', 'user-select:none',
    'border-radius:0.75rem', 'border:2px dashed rgba(255,255,255,0.35)',
  ].join(';');
  cell.title = 'Auto "More" key (cycles pages on the deck)';
  cell.innerHTML =
    '<i class="bi bi-arrow-repeat" style="color:#fff;font-size:1.6rem;line-height:1;"></i>' +
    '<span style="color:#fff;font-size:0.72rem;line-height:1.05;">More</span>' +
    '<span style="position:absolute;top:3px;right:4px;font-size:0.55rem;color:rgba(255,255,255,0.45);">' +
    String(displayPos + 1) + '</span>';
  cell.addEventListener('click', () => _sdGotoPage(1));
  return cell;
}

function _sdRenderPageNav(info) {
  const nav = document.getElementById('streamdeck-page-nav');
  if (!nav) return;
  if (!info.paginated && info.npages <= 1) {
    // Single page: only offer "Add page" so the user can start a second page.
    nav.classList.remove('d-none');
    nav.innerHTML = '';
    const add = document.createElement('button');
    add.type = 'button';
    add.className = 'btn btn-outline-secondary btn-sm';
    add.innerHTML = '<i class="bi bi-plus-lg me-1"></i>Add page';
    add.onclick = _sdAddPage;
    nav.appendChild(add);
    return;
  }
  nav.classList.remove('d-none');
  nav.innerHTML =
    '<button type="button" class="btn btn-outline-secondary btn-sm" ' +
    (_sdPage <= 0 ? 'disabled' : '') + ' data-on-click="_sdGotoPage(-1)"><i class="bi bi-chevron-left"></i></button>' +
    '<span class="small">Page ' + (_sdPage + 1) + ' of ' + info.npages + '</span>' +
    '<button type="button" class="btn btn-outline-secondary btn-sm" ' +
    (_sdPage >= info.npages - 1 ? 'disabled' : '') + ' data-on-click="_sdGotoPage(1)"><i class="bi bi-chevron-right"></i></button>' +
    '<button type="button" class="btn btn-outline-secondary btn-sm ms-2" data-on-click="_sdAddPage()"><i class="bi bi-plus-lg me-1"></i>Add page</button>';
}

function _sdGotoPage(delta) {
  const total = (() => {
    const count = parseInt(document.getElementById('streamdeck_key_count')?.value || '15', 10);
    const rotation = parseInt(document.getElementById('streamdeck_rotation')?.value || '0', 10);
    const dim = _sdEffectiveDim(count, rotation);
    return dim.cols * dim.rows;
  })();
  const info = _sdPageInfo(total);
  _sdPage = Math.max(0, Math.min(info.npages - 1, _sdPage + delta));
  _sdRenderGrid();
}

// Append a page of empty slots so the user can place keys on a new page. Going
// from one page to two converts the layout to paginated (the previous last key
// becomes the first page's "More" neighbour), exactly as the deck would.
function _sdAddPage() {
  const count = parseInt(document.getElementById('streamdeck_key_count')?.value || '15', 10);
  const rotation = parseInt(document.getElementById('streamdeck_rotation')?.value || '0', 10);
  const dim = _sdEffectiveDim(count, rotation);
  const total = dim.cols * dim.rows;
  const usable = total - 1;
  // Pad so at least one more full editable page exists beyond what is used now.
  let len = _sdKeys.length;
  while (len > 0 && (_sdKeys[len - 1] === 'blank' || !_sdKeys[len - 1])) len--;
  const curPages = len <= total ? 1 : Math.ceil(len / usable);
  const target = (curPages + 1) * usable;
  while (_sdKeys.length < target) _sdKeys.push('blank');
  _sdPage = curPages;   // jump to the new page
  _sdRenderGrid();
}

// Stock key order, mirroring foodassistant_streamdeck.actions.DEFAULT_ORDER.
// Used by the "Reset layout to default" button (FoodAssistant-o7cz). Keep in
// step with actions.py; an extra/missing name is harmless (unknowns are dropped).
const SD_DEFAULT_ORDER = [
  'expiring', 'pending', 'ready', 'shopping_count', 'commit', 'add', 'inventory',
  'cook', 'recipes', 'mealplan', 'shopping', 'meal_today', 'cooked', 'timer_1',
  'timer_2', 'timer_3', 'timer_eggs', 'timer_pasta', 'timer_rice', 'timers_view',
  'convert', 'clock', 'weather', 'forecast', 'health', 'camera', 'screen_off', 'brightness',
];

async function _sdResetLayout() {
  if (!(await PR.confirmBox('Your custom keys are kept in the palette.', { title: 'Reset the key layout to the default arrangement?', ok: 'Reset' }))) return;
  _sdKeys = SD_DEFAULT_ORDER.slice();
  _sdPage = 0;
  await _sdRenderGrid();
}

// Load the editor's grid, rotation, and brightness from the saved deck config
// so it reflects what is actually on the deck. Without this the editor opens
// blank (empty grid, rotation 0) and a save would overwrite the real config
// (FoodAssistant-gbou). Best-effort: on a failed fetch the grid falls back to
// the default layout rather than blanking, and the rotation stays as the
// server rendered it.
async function _sdLoadFromConfig() {
  let cfg = null;
  try {
    const r = await fetch('setup/streamdeck/config').then(x => x.json());
    if (r && r.ok && r.config && typeof r.config === 'object') cfg = r.config;
  } catch (e) { cfg = null; }
  if (cfg) {
    const rot = document.getElementById('streamdeck_rotation');
    if (rot && [0, 90, 180, 270].includes(cfg.rotation)) rot.value = String(cfg.rotation);
    const bri = document.getElementById('streamdeck_brightness');
    if (bri && Number.isFinite(cfg.brightness)) bri.value = String(cfg.brightness);
    if (Array.isArray(cfg.keys) && cfg.keys.length > 0) {
      _sdKeys = cfg.keys.slice();
    }
  }
  if (_sdKeys.length === 0) _sdKeys = SD_DEFAULT_ORDER.slice();
  _sdPage = 0;
  await _sdRenderGrid();
}

async function _sdRenderGrid() {
  await _sdLoadCatalog();
  const grid = document.getElementById('streamdeck-grid');
  const palette = document.getElementById('streamdeck-palette');
  if (!grid) return;

  const count = parseInt(document.getElementById('streamdeck_key_count')?.value || '15', 10);
  const rotation = parseInt(document.getElementById('streamdeck_rotation')?.value || '0', 10);
  const dim = _sdEffectiveDim(count, rotation);

  grid.style.gridTemplateColumns = `repeat(${dim.cols}, minmax(0,1fr))`;

  // The controller paginates _sdKeys across deck pages: when more keys are used
  // than fit, the LAST key of each page becomes an auto "More" key and the rest
  // continue on the next page. Mirror that here so the editor can author every
  // page. `usable` is the editable keys per page (one less when paginated, to
  // leave room for the More key); `total` is the grid cell count.
  const total = dim.cols * dim.rows;
  const info = _sdPageInfo(total);
  if (_sdPage >= info.npages) _sdPage = info.npages - 1;
  if (_sdPage < 0) _sdPage = 0;
  const pageStart = info.paginated ? _sdPage * info.usable : 0;
  // Make sure every editable slot on this page exists in _sdKeys.
  while (_sdKeys.length < pageStart + info.usable) _sdKeys.push('blank');

  grid.innerHTML = '';
  // ctx must be rebuilt each render because _sdKeys can be reassigned; the drop
  // handler mutates ctx.keys in place by index, which stays valid within a render.
  const ctx = {keys: _sdKeys, refresh: _sdRefreshCustom, badge: true, click: false};
  for (let pos = 0; pos < total; pos++) {
    if (info.paginated && pos === total - 1) {
      // Reserved auto "More" key (page cycle); shown but not editable.
      grid.appendChild(_sdMakeMoreCell(pos));
    } else {
      const globalIdx = pageStart + pos;
      grid.appendChild(_sdMakeCell(ctx, globalIdx, _sdKeys[globalIdx] || 'blank', pos));
    }
  }
  _sdRenderPageNav(info);

  // Render grouped palette below the grid. A draggable chip is added per built-in
  // action, plus a "Custom" group with one chip per user-defined custom key, so
  // a custom key is dropped onto the grid exactly like a built-in action.
  if (palette) {
    palette.innerHTML = '';
    const makeChip = (label, color, iconCls, dragName, title) => {
      const chip = document.createElement('div');
      chip.style.cssText = [
        `background:${color || '#374151'}`, 'color:#fff', 'border-radius:4px',
        'padding:2px 8px', 'font-size:0.7rem', 'cursor:grab', 'user-select:none',
        'border:1px solid rgba(255,255,255,0.2)',
      ].join(';');
      chip.draggable = true;
      chip.innerHTML = (iconCls ? `<i class="${iconCls} me-1"></i>` : '') + PR.esc(label);
      if (title) chip.title = title;
      chip.addEventListener('dragstart', e => {
        _sdDragSrc = {type: 'palette', name: dragName};
        e.dataTransfer.effectAllowed = 'copy';
        e.dataTransfer.setData('text/plain', dragName);
        chip.style.opacity = '0.5';
      });
      chip.addEventListener('dragend', () => { chip.style.opacity = '1'; });
      return chip;
    };
    const makeRow = (gname) => {
      const row = document.createElement('div');
      row.className = 'd-flex align-items-center gap-1 flex-wrap';
      const lbl = document.createElement('span');
      lbl.className = 'text-secondary small';
      lbl.style.cssText = 'min-width:90px;font-size:0.65rem;';
      lbl.textContent = gname + ':';
      row.appendChild(lbl);
      return row;
    };

    // Custom keys first, so they are easy to find right under the grid.
    const customDefs = _sdCustomDefs();
    if (customDefs.length) {
      const row = makeRow('Custom');
      for (const def of customDefs) {
        const meta = _sdDefMeta(def);
        const iconCls = meta.icon ? 'bi bi-' + String(meta.icon).replace(/^bi-/, '') : '';
        row.appendChild(makeChip(meta.label, meta.color, iconCls, def.id, 'Custom key (drag onto a grid cell)'));
      }
      palette.appendChild(row);
    }

    const groups = {};
    for (const a of _sdCatalog) {
      if (_sdIsRetiredAction(a)) continue;
      (groups[a.group] = groups[a.group] || []).push(a);
    }
    for (const [gname, items] of Object.entries(groups)) {
      const row = makeRow(gname);
      for (const a of items) {
        row.appendChild(makeChip(a.label, a.color, _sdIconClass(a), a.name, a.description || ''));
      }
      palette.appendChild(row);
    }
  }
}

function _sdCollectKeys() {
  // A custom key occupies its grid slot, but the deck's "keys" list only holds
  // built-in action names (it drops unknown ones, which would shift the layout).
  // So a custom slot is saved as "blank"; its slot-based override fills it.
  const keys = _sdKeys.map(n => (_sdIsCustomId(n) ? 'blank' : n));
  // Trim trailing blanks so we do not persist a full row of empties at the end.
  while (keys.length && keys[keys.length - 1] === 'blank') keys.pop();
  return keys;
}

// Default tile colours per override type, mirroring _OVERRIDE_DEFAULT_COLORS
// and _OVERRIDE_DEFAULT_ICONS in streamdeck/actions.py so the grid preview
// matches what the deck will actually render.
const _SD_OVERRIDE_PREVIEW = {
  ha_action: {color: '#475569', icon: 'house', label: 'HA'},
  timer: {color: '#0d9488', icon: 'stopwatch', label: 'Timer'},
  weather: {color: '#1e40af', icon: 'cloud-sun', label: 'Weather'},
  shopping_add: {color: '#0f766e', icon: 'cart-plus', label: 'Add'},
  macro: {color: '#6d28d9', icon: 'collection-play', label: 'Macro'},
  camera: {color: '#0f172a', icon: 'camera-video', label: 'Camera'},
  media: {color: '#7c3aed', icon: 'play-circle', label: 'Media'},
};

// Media transport actions a "media" override can bind to (mirrors MEDIA_ACTIONS
// in streamdeck/actions.py): value -> {label, icon} for the grid preview.
const _SD_MEDIA_ACTIONS = {
  play_pause: {label: 'Play/Pause', icon: 'play-circle'},
  next: {label: 'Next', icon: 'skip-forward'},
  previous: {label: 'Previous', icon: 'skip-backward'},
  volume_up: {label: 'Volume +', icon: 'volume-up'},
  volume_down: {label: 'Volume -', icon: 'volume-down'},
  stop: {label: 'Stop', icon: 'stop-circle'},
};

// The face a custom key (override definition) should show on the grid and the
// palette: {color, icon, label}, mirroring how the deck renders each type.
function _sdDefMeta(def) {
  const preset = _SD_OVERRIDE_PREVIEW[def.type] || {color: '#374151', icon: '', label: 'Custom'};
  let color = preset.color;
  let icon = def.icon || preset.icon;
  let label = def.label || preset.label;
  if (def.type === 'ha_action' && def.color_off) color = def.color_off;
  if (def.type === 'weather' && def.forecast) { color = '#0e7490'; icon = icon || 'thermometer-half'; if (!def.label) label = 'Forecast'; }
  if (def.type === 'shopping_add' && !def.label && def.item) label = def.item;
  if (def.type === 'macro' && !def.label && Array.isArray(def.actions) && def.actions.length) label = def.actions.length + ' steps';
  if (def.type === 'camera') { if (def.full) icon = icon || 'camera'; if (!def.label) label = def.camera || (def.full ? 'Full' : 'Camera'); }
  if (def.type === 'media') { const m = _SD_MEDIA_ACTIONS[def.action] || _SD_MEDIA_ACTIONS.play_pause; icon = def.icon || m.icon; if (!def.label) label = m.label; }
  return {color, icon, label};
}

// Advanced per-key override rows. Each row is a small inline editor whose
// type-specific fields show or hide as the type dropdown changes.
const _SD_OVERRIDE_TYPES = [
  {value: 'ha_action', label: 'Home Assistant action'},
  {value: 'timer', label: 'Countdown timer'},
  {value: 'weather', label: 'Weather tile'},
  {value: 'shopping_add', label: 'Quick-add shopping item'},
  {value: 'macro', label: 'Macro (run actions in sequence)'},
  {value: 'camera', label: 'Camera feed'},
  {value: 'media', label: 'Media control (Home Assistant)'},
];

// Curated Bootstrap Icons glyphs (names without the "bi-" prefix) offered in
// the HA action icon picker. Hand-picked to cover the common smart-home keys;
// a free-text entry remains available for anything not listed.
const _SD_HA_ICONS = [
  'house', 'lightbulb', 'toggle-on', 'power', 'plug', 'fan', 'thermometer-half',
  'door-open', 'lock', 'tv', 'speaker', 'music-note-beamed', 'bell',
  'fire', 'snow', 'droplet', 'shield-lock', 'star',
];

let _sdCidSeq = 0;

// True when a key name refers to a user-defined custom key (override) rather
// than a built-in action. Custom ids are "c1", "c2", ... so they never collide
// with catalog action names.
function _sdIsCustomId(name) {
  return typeof name === 'string' && /^c\d+$/.test(name);
}

function _sdOverrideRow(o) {
  o = o || {};
  if (!o.id || !_sdIsCustomId(o.id)) {
    o.id = 'c' + (++_sdCidSeq);
  } else {
    // Keep the sequence ahead of any loaded id so a new key never collides.
    const n = parseInt(o.id.slice(1), 10);
    if (Number.isFinite(n) && n > _sdCidSeq) _sdCidSeq = n;
  }
  const row = document.createElement('div');
  row.className = 'border rounded p-2 sd-override-row';
  row.dataset.cid = o.id;
  const typeOpts = _SD_OVERRIDE_TYPES.map(t =>
    `<option value="${t.value}"${o.type === t.value ? ' selected' : ''}>${PR.esc(t.label)}</option>`
  ).join('');
  // Unique ids so multiple rows do not collide on datalist/checkbox ids.
  const uid = 'sdov' + (_sdOverrideRow._seq = (_sdOverrideRow._seq || 0) + 1);
  const iconListId = uid + '-icons';
  const forecastId = uid + '-fc';
  const macroListId = uid + '-macro';
  const camListId = uid + '-cam';
  const camFullId = uid + '-camfull';
  // Camera-name suggestions from the currently configured cameras, so a camera
  // override can pick one by name (free text still works for a not-yet-saved one).
  const camOpts = _sdCollectCameras()
    .map(c => c.name).filter(Boolean)
    .map(n => `<option value="${PR.esc(n)}">`).join('');
  const iconOpts = _SD_HA_ICONS.map(g => `<option value="${PR.esc(g)}">`).join('');
  // Offer the loaded action catalog (minus blank and macro keys, which a macro
  // cannot usefully run) as autocomplete suggestions for the macro field.
  const macroOpts = (Array.isArray(_sdCatalog) ? _sdCatalog : [])
    .filter(a => a.name !== 'blank' && a.kind !== 'macro' && !_sdIsRetiredAction(a))
    .map(a => `<option value="${PR.esc(a.name)}">${PR.esc(a.label || a.name)}</option>`)
    .join('');
  row.innerHTML = `
    <div class="row g-2 align-items-end">
      <div class="col-auto">
        <label class="form-label small mb-1">Type</label>
        <select class="form-select form-select-sm sd-ov-type">${typeOpts}</select>
      </div>
      <div class="col">
        <label class="form-label small mb-1">Label</label>
        <input type="text" class="form-control form-control-sm sd-ov-label" placeholder="Optional" value="${PR.esc(o.label || '')}">
      </div>
      <div class="col-auto">
        <span class="sd-ov-placed badge bg-secondary" title="Drag this key from the palette below onto a grid cell">Not placed</span>
      </div>
      <div class="col-auto">
        <button type="button" class="btn btn-outline-danger btn-sm" title="Delete this custom key" data-on-click="this.closest('.sd-override-row').remove(); _sdRefreshCustom();">
          <i class="bi bi-trash"></i>
        </button>
      </div>
    </div>
    <div class="row g-2 mt-1 sd-ov-fields-ha_action">
      <div class="col-md-6">
        <label class="form-label small mb-1">Entity</label>
        <input type="text" class="form-control form-control-sm sd-ov-entity" list="${uid}-ha-ents" placeholder="Search by name or entity id" value="${PR.esc(o.entity_id || '')}">
        <datalist id="${uid}-ha-ents"></datalist>
        <div class="form-text sd-ov-ha-hint d-none"></div>
      </div>
      <div class="col-md-6">
        <label class="form-label small mb-1">Service</label>
        <input type="text" class="form-control form-control-sm sd-ov-service" list="${uid}-ha-svcs" placeholder="homeassistant.toggle" value="${PR.esc(o.service || '')}">
        <datalist id="${uid}-ha-svcs"></datalist>
      </div>
      <div class="col-auto" style="max-width:130px">
        <label class="form-label small mb-1">On colour</label>
        <input type="color" class="form-control form-control-color form-control-sm sd-ov-color-on" value="${PR.esc(o.color_on || '#15803d')}" title="Background when the entity is on">
      </div>
      <div class="col-auto" style="max-width:130px">
        <label class="form-label small mb-1">Off colour</label>
        <input type="color" class="form-control form-control-color form-control-sm sd-ov-color-off" value="${PR.esc(o.color_off || '#475569')}" title="Background when the entity is off">
      </div>
      <div class="col">
        <label class="form-label small mb-1">Icon</label>
        <input type="text" class="form-control form-control-sm sd-ov-icon" list="${iconListId}" placeholder="house" value="${PR.esc(o.icon || '')}">
        <datalist id="${iconListId}">${iconOpts}</datalist>
      </div>
    </div>
    <div class="row g-2 mt-1 sd-ov-fields-timer">
      <div class="col-auto" style="max-width:160px">
        <label class="form-label small mb-1">Minutes</label>
        <input type="number" min="0" class="form-control form-control-sm sd-ov-minutes" value="${o.minutes != null ? o.minutes : 5}">
      </div>
    </div>
    <div class="row g-2 mt-1 sd-ov-fields-weather align-items-end">
      <div class="col-md-6">
        <label class="form-label small mb-1">Location</label>
        <input type="text" class="form-control form-control-sm sd-ov-location" placeholder="City, zip, or lat,lon (empty = auto)" value="${PR.esc(o.location || '')}">
      </div>
      <div class="col-auto" style="max-width:140px">
        <label class="form-label small mb-1">Units</label>
        <select class="form-select form-select-sm sd-ov-weather-units">
          <option value=""${!o.units ? ' selected' : ''}>Global default</option>
          <option value="f"${o.units === 'f' ? ' selected' : ''}>Fahrenheit (°F)</option>
          <option value="c"${o.units === 'c' ? ' selected' : ''}>Celsius (°C)</option>
        </select>
      </div>
      <div class="col">
        <label class="form-label small mb-1">Icon (optional)</label>
        <input type="text" class="form-control form-control-sm sd-ov-weather-icon" list="${iconListId}" placeholder="cloud-sun" value="${PR.esc(o.icon || '')}">
      </div>
      <div class="col-auto">
        <div class="form-check">
          <input class="form-check-input sd-ov-forecast" type="checkbox" id="${forecastId}"${o.forecast ? ' checked' : ''}>
          <label class="form-check-label small" for="${forecastId}">Show forecast (high/low) instead of current</label>
        </div>
      </div>
    </div>
    <div class="row g-2 mt-1 sd-ov-fields-shopping_add">
      <div class="col-md-8">
        <label class="form-label small mb-1">Item</label>
        <input type="text" class="form-control form-control-sm sd-ov-item" placeholder="Milk" value="${PR.esc(o.item || '')}">
        <div class="form-text">Pressing the key adds this product to the Mealie shopping list.</div>
      </div>
    </div>
    <div class="row g-2 mt-1 sd-ov-fields-macro">
      <div class="col-12">
        <label class="form-label small mb-1">Actions</label>
        <input type="text" class="form-control form-control-sm sd-ov-actions" list="${macroListId}" placeholder="brightness, cook" value="${PR.esc(Array.isArray(o.actions) ? o.actions.join(', ') : (o.actions || ''))}">
        <datalist id="${macroListId}">${macroOpts}</datalist>
        <div class="form-text">Comma-separated action names, run in order on a single press. Other macros are skipped.</div>
      </div>
    </div>
    <div class="row g-2 mt-1 sd-ov-fields-camera">
      <div class="col-md-7">
        <label class="form-label small mb-1">Camera</label>
        <input type="text" class="form-control form-control-sm sd-ov-camera" list="${camListId}" placeholder="(first camera)" value="${PR.esc(o.camera || o.camera_name || '')}">
        <datalist id="${camListId}">${camOpts}</datalist>
        <div class="form-text">Which configured camera to show. Leave blank for the first one. Configure cameras under Connections in the Settings menu.</div>
      </div>
      <div class="col-md-5 d-flex align-items-end">
        <div class="form-check">
          <input class="form-check-input sd-ov-camera-full" type="checkbox" id="${camFullId}"${o.full ? ' checked' : ''}>
          <label class="form-check-label small" for="${camFullId}">Full deck (press to take over every key)</label>
        </div>
      </div>
    </div>
    <div class="row g-2 mt-1 sd-ov-fields-media">
      <div class="col-md-6">
        <label class="form-label small mb-1">Media player entity</label>
        <input type="text" class="form-control form-control-sm sd-ov-media-entity" placeholder="media_player.living_room" value="${PR.esc(o.entity_id || '')}">
      </div>
      <div class="col-md-6">
        <label class="form-label small mb-1">Control</label>
        <select class="form-select form-select-sm sd-ov-media-action">
          ${Object.entries(_SD_MEDIA_ACTIONS).map(([v, m]) => `<option value="${v}"${o.action === v ? ' selected' : ''}>${PR.esc(m.label)}</option>`).join('')}
        </select>
        <div class="form-text">Calls the Home Assistant media_player service on press. Set the connection under Home Assistant.</div>
      </div>
    </div>
    <div class="sd-ov-policy mt-2 d-none"></div>`;
  const typeSel = row.querySelector('.sd-ov-type');
  const sync = () => {
    const t = typeSel.value;
    for (const tt of _SD_OVERRIDE_TYPES) {
      const block = row.querySelector('.sd-ov-fields-' + tt.value);
      if (block) block.classList.toggle('d-none', tt.value !== t);
    }
    _sdRefreshCustom();
  };
  typeSel.addEventListener('change', sync);
  // Refresh the palette chip + any placed grid cells whenever a field changes,
  // so the custom key's look stays in step with its definition.
  row.addEventListener('input', () => _sdRefreshCustom());
  row.addEventListener('change', () => _sdRefreshCustom());
  sync();
  _sdPolicyInit(row, o);
  row.addEventListener('input', () => _sdPolicyRender(row));
  row.addEventListener('change', (ev) => {
    if (ev.target && ev.target.classList.contains('sd-ov-allow')) return;
    _sdPolicyRender(row);
  });
  _sdWireHaPicker(row, uid);
  return row;
}

// -- Home Assistant key policy in the custom-key editor ----------------------
// A key that unlocks, opens or disarms something (or calls an action Pantry
// Raider does not know) runs only when the owner ticks its checkbox; a key
// whose action is not valid does not run at all. The server says how it sees
// each saved key (key_policy, parallel to key_overrides in GET
// setup/streamdeck/config); without that answer (no deck on this device) the
// saved key's own markers say the same. The verdict holds only while the
// row's entity and service are the ones it was given for: an edited row hides
// it until the next save, which reports again.
let _sdPolicyById = {};
let _sdPolicyPromise = null;

function _sdPolicyFromConfig(overrides, policies) {
  if (!Array.isArray(overrides) || !Array.isArray(policies)) return;
  overrides.forEach((o, i) => {
    const p = policies[i];
    if (o && o.id && p && typeof p === 'object') _sdPolicyById[o.id] = p;
  });
}

// Fetch the server's verdicts once per page and apply them to every row.
function _sdLoadKeyPolicy() {
  if (!_sdPolicyPromise) {
    _sdPolicyPromise = fetch('setup/streamdeck/config').then(r => r.json())
      .then(d => {
        const cfg = d && d.config;
        if (cfg) _sdPolicyFromConfig(cfg.key_overrides, cfg.key_policy);
      })
      .catch(() => {})
      .then(() => _sdPolicyApplyAll());
  }
  return _sdPolicyPromise;
}

function _sdPolicyRows() {
  return Array.from(document.querySelectorAll('#streamdeck-overrides .sd-override-row, #start-overrides .sd-override-row'));
}

function _sdPolicyApplyAll() {
  for (const row of _sdPolicyRows()) {
    const p = _sdPolicyById[row.dataset.cid];
    if (p && !row.dataset.policyFromSave && _sdPolicyMatches(row, p)) {
      _sdPolicySet(row, p.verdict, _sdPolicyCalls(p));
    }
  }
}

// The (entity, service) pairs a policy answer names, elevated ones first.
function _sdPolicyCalls(p) {
  const calls = (p && Array.isArray(p.calls)) ? p.calls : [];
  const elevated = calls.filter(c => c && c.verdict === 'elevated');
  return (elevated.length ? elevated : calls).map(c => ({entity_id: c.entity_id || '', service: c.service || ''}));
}

// What the row would call right now, as the server resolves it.
function _sdRowCall(row) {
  const type = row.querySelector('.sd-ov-type')?.value || '';
  if (type === 'ha_action') {
    let entity = row.querySelector('.sd-ov-entity')?.value.trim() || '';
    let service = row.querySelector('.sd-ov-service')?.value.trim() || '';
    if (!entity && !service) return null;
    if (!service) service = 'homeassistant.toggle';
    if (!entity && service.indexOf('.') > 0) entity = service;
    return {entity_id: entity, service};
  }
  if (type === 'media') {
    const entity = row.querySelector('.sd-ov-media-entity')?.value.trim() || '';
    if (!entity) return null;
    const action = row.querySelector('.sd-ov-media-action')?.value || 'play_pause';
    return {entity_id: entity, service: 'media_player.' + ({
      play_pause: 'media_play_pause', next: 'media_next_track', previous: 'media_previous_track',
      volume_up: 'volume_up', volume_down: 'volume_down', stop: 'media_stop',
    }[action] || 'media_play_pause')};
  }
  return null;
}

function _sdRowSig(row) {
  const c = _sdRowCall(row);
  return c ? (c.entity_id + '|' + c.service).toLowerCase().replace(/\s+/g, '') : '';
}

// Whether a server answer was given for what the row calls now (a row
// rebuilt from an edited copy must not inherit the stored key's verdict).
function _sdPolicyMatches(row, p) {
  const calls = (p && Array.isArray(p.calls)) ? p.calls : [];
  if (!calls.length) return true;
  const sig = _sdRowSig(row);
  return calls.some(c => c && ((c.entity_id || '') + '|' + (c.service || '')).toLowerCase().replace(/\s+/g, '') === sig);
}

// Record a verdict for the row's current entity and service, then draw it.
function _sdPolicySet(row, verdict, calls) {
  const box = row.querySelector('.sd-ov-policy');
  const cb = box && box.querySelector('.sd-ov-allow');
  if (cb) row.dataset.allowElevated = cb.checked ? '1' : '0';
  if (box) box.innerHTML = '';
  row.dataset.policyVerdict = verdict || '';
  row.dataset.policyCalls = JSON.stringify(Array.isArray(calls) ? calls : []);
  row.dataset.policySig = _sdRowSig(row);
  _sdPolicyRender(row);
}

function _sdPolicyInit(row, o) {
  if (o.allow_elevated === true) row.dataset.allowElevated = '1';
  if (o.elevated_grandfathered) row.dataset.grandfathered = '1';
  const p = _sdPolicyById[o.id];
  if (p && _sdPolicyMatches(row, p)) { _sdPolicySet(row, p.verdict, _sdPolicyCalls(p)); return; }
  // No server answer yet: the saved key's own markers.
  let verdict = '';
  if (o.disabled_reason === 'invalid') verdict = 'invalid';
  else if (o.allow_elevated === true || o.elevated_grandfathered || o.needs_review) verdict = 'elevated';
  if (verdict) _sdPolicySet(row, verdict, null);
}

// True when the row shows the permission checkbox (its saved verdict applies
// to what it calls now).
function _sdPolicyShowsCheckbox(row) {
  return row.dataset.policyVerdict === 'elevated' && !!row.dataset.policySig
    && row.dataset.policySig === _sdRowSig(row);
}

function _sdPolicyRender(row) {
  const box = row.querySelector('.sd-ov-policy');
  if (!box) return;
  const verdict = row.dataset.policyVerdict || '';
  const current = !!row.dataset.policySig && row.dataset.policySig === _sdRowSig(row);
  if (!verdict || !current) {
    // Keep the owner's tick while they edit, so undoing an edit restores it.
    const cb = box.querySelector('.sd-ov-allow');
    if (cb) row.dataset.allowElevated = cb.checked ? '1' : '0';
    box.innerHTML = '';
    box.classList.add('d-none');
    return;
  }
  if (verdict === 'invalid') {
    box.innerHTML = '<span class="badge bg-danger"><i class="bi bi-x-octagon me-1"></i>Not valid: pick the device again</span>';
    box.classList.remove('d-none');
    return;
  }
  if (verdict !== 'elevated') { box.innerHTML = ''; box.classList.add('d-none'); return; }
  if (box.querySelector('.sd-ov-allow')) { box.classList.remove('d-none'); return; }
  let calls = [];
  try { calls = JSON.parse(row.dataset.policyCalls || '[]'); } catch (e) { calls = []; }
  if (!calls.length) { const c = _sdRowCall(row); if (c) calls = [c]; }
  const entity = calls.map(c => c.entity_id).filter(Boolean).join(', ');
  const service = Array.from(new Set(calls.map(c => c.service).filter(Boolean))).join(', ');
  const cbId = 'sdallow-' + (row.dataset.cid || '') + '-' + (_sdPolicyRender._seq = (_sdPolicyRender._seq || 0) + 1);
  const checked = row.dataset.allowElevated === '1';
  const note = row.dataset.grandfathered === '1'
    ? '<div class="form-text">Allowed during the update. Untick to stop this key.</div>' : '';
  box.innerHTML = `<div class="form-check">
      <input class="form-check-input sd-ov-allow" type="checkbox" id="${cbId}"${checked ? ' checked' : ''}>
      <label class="form-check-label small" for="${cbId}">Let this key control ${PR.esc(entity)} (${PR.esc(service)}). Anyone who can press it can do this.</label>
    </div>${note}`;
  box.classList.remove('d-none');
  box.querySelector('.sd-ov-allow').addEventListener('change', (ev) => {
    row.dataset.allowElevated = ev.target.checked ? '1' : '0';
  });
}

// Mark the rows a save reply names: errors (not valid, nothing in this list
// was saved) and review (needs the owner's tick). Returns true when it marked
// any row as not valid. Called by savePane and the Stream Deck save.
function deckApplySaveErrors(d) {
  const errs = (d && d.errors && Array.isArray(d.errors.streamdeck_key_overrides)) ? d.errors.streamdeck_key_overrides : [];
  const review = (d && d.review && Array.isArray(d.review.streamdeck_key_overrides)) ? d.review.streamdeck_key_overrides : [];
  const rows = _sdPolicyRows();
  const byId = (id) => rows.filter(r => id && r.dataset.cid === String(id));
  let marked = false;
  for (const e of errs) {
    for (const row of byId(e && e.id)) {
      row.dataset.policyFromSave = '1';
      _sdPolicySet(row, 'invalid', null);
      marked = true;
    }
  }
  const reviewCalls = {};
  for (const item of review) {
    if (!item || !item.id) continue;
    (reviewCalls[item.id] = reviewCalls[item.id] || []).push({entity_id: item.entity_id || '', service: item.service || ''});
  }
  for (const id of Object.keys(reviewCalls)) {
    for (const row of byId(id)) {
      row.dataset.policyFromSave = '1';
      row.dataset.allowElevated = '0';
      const box = row.querySelector('.sd-ov-policy');
      if (box) box.innerHTML = '';
      _sdPolicySet(row, 'elevated', reviewCalls[id]);
    }
  }
  return marked;
}
window.deckApplySaveErrors = deckApplySaveErrors;

// -- Home Assistant entity picker for custom HA action keys (FoodAssistant-yzjr)
// One fetch of setup/ha/entities per page load, shared by every builder row
// (deck and Start Page). The server groups the actionable entities by domain
// and includes each one's friendly name, current state, and default service.
let _haEntitiesPromise = null;
function _haEntitiesData() {
  if (!_haEntitiesPromise) {
    _haEntitiesPromise = fetch('setup/ha/entities').then(r => r.json())
      .catch(() => ({ok: false, groups: []}));
  }
  return _haEntitiesPromise;
}

// Turn an ha_action row's plain Entity/Service inputs into a discovery picker:
// the entity datalist offers every actionable HA entity (friendly name,
// domain, state), and picking one prefills the domain's default service (and
// the label, from the friendly name) so the key works with one click. The
// stored shape is unchanged: the same .sd-ov-entity / .sd-ov-service values
// _sdDefFromRow already reads. With no HA connection the datalists stay empty
// and a hint points at Settings; the fields still accept free text.
async function _sdWireHaPicker(row, uid) {
  const entInput = row.querySelector('.sd-ov-entity');
  const svcInput = row.querySelector('.sd-ov-service');
  const labelInput = row.querySelector('.sd-ov-label');
  const hint = row.querySelector('.sd-ov-ha-hint');
  const entList = document.getElementById(uid + '-ha-ents') || row.querySelector('datalist[id$="-ha-ents"]');
  const svcList = document.getElementById(uid + '-ha-svcs') || row.querySelector('datalist[id$="-ha-svcs"]');
  if (!entInput || !svcInput || !entList) return;
  const data = await _haEntitiesData();
  const groups = (data && Array.isArray(data.groups)) ? data.groups : [];
  const setHint = (text) => {
    if (!hint) return;
    hint.textContent = text || '';
    hint.classList.toggle('d-none', !text);
  };
  if (!groups.length) {
    if (data && data.configured === false) setHint(data.hint || 'Connect Home Assistant under Settings to pick entities here.');
    return;
  }
  const byId = {};
  const servicesByDomain = {};
  const needsOk = new Set();
  let opts = '';
  for (const g of groups) {
    servicesByDomain[g.domain] = Array.isArray(g.services) ? g.services : [];
    for (const svc of (Array.isArray(g.needs_permission) ? g.needs_permission : [])) needsOk.add(svc);
    for (const e of (g.entities || [])) {
      byId[e.entity_id] = e;
      opts += `<option value="${PR.esc(e.entity_id)}">${PR.esc(e.name)} (${PR.esc(e.domain)}${e.state ? ': ' + PR.esc(e.state) : ''})</option>`;
    }
  }
  entList.innerHTML = opts;
  const fillServices = (domain) => {
    if (svcList) svcList.innerHTML = (servicesByDomain[domain] || [])
      .map(s => needsOk.has(s)
        ? `<option value="${PR.esc(s)}">Needs your OK</option>`
        : `<option value="${PR.esc(s)}">`).join('');
  };
  const applyEntity = (initial) => {
    const e = byId[entInput.value.trim()];
    if (!e) return;
    fillServices(e.domain);
    // Prefill the default service and a label from the friendly name, but
    // only over an empty field or a previous auto-fill, never over something
    // the user typed or a saved value.
    if (!initial) {
      if (!svcInput.value.trim() || svcInput.value === svcInput.dataset.auto) {
        svcInput.value = e.default_service || '';
        svcInput.dataset.auto = svcInput.value;
      }
      if (labelInput && (!labelInput.value.trim() || labelInput.value === labelInput.dataset.auto)) {
        labelInput.value = e.name || '';
        labelInput.dataset.auto = labelInput.value;
      }
      _sdRefreshCustom();
    }
    setHint(e.name + ' is ' + (e.state || 'unknown') + '.');
  };
  entInput.addEventListener('change', () => applyEntity(false));
  entInput.addEventListener('input', () => applyEntity(false));
  // A row loaded with a saved entity gets its services list and state hint,
  // with the saved service and label left exactly as stored.
  applyEntity(true);
}

function _sdAddOverrideRow(o) {
  const wrap = document.getElementById('streamdeck-overrides');
  if (wrap) wrap.appendChild(_sdOverrideRow(o));
  _sdRefreshCustom();
}

// Re-render the grid and palette (and refresh each custom row's placed badge)
// after a custom key is added, edited, deleted, or moved.
function _sdRefreshCustom() {
  const wrap = document.getElementById('streamdeck-overrides');
  if (wrap) {
    for (const row of wrap.querySelectorAll('.sd-override-row')) {
      const cid = row.dataset.cid;
      const placedAt = _sdKeys.map((n, i) => (n === cid ? i + 1 : 0)).filter(Boolean);
      const badge = row.querySelector('.sd-ov-placed');
      if (badge) {
        if (placedAt.length) {
          badge.className = 'sd-ov-placed badge bg-info';
          badge.textContent = 'Key ' + placedAt.join(', ');
        } else {
          badge.className = 'sd-ov-placed badge bg-secondary';
          badge.textContent = 'Not placed';
        }
      }
    }
  }
  _sdRenderGrid();
}

function _sdRenderOverrides(list, policies) {
  // Load the custom-key library from saved overrides. Each saved entry carries a
  // stable id and (when placed) a slot; dedupe by id for the library and drop
  // placed ids onto the grid. policies (key_policy from the same config
  // answer) says how the key policy sees each one.
  const wrap = document.getElementById('streamdeck-overrides');
  if (!wrap) return;
  _sdPolicyFromConfig(list, policies);
  // The caller's config answer already carried the verdicts: no second read.
  if (Array.isArray(policies) && !_sdPolicyPromise) _sdPolicyPromise = Promise.resolve();
  _sdLoadKeyPolicy();
  wrap.innerHTML = '';
  const seen = new Set();
  for (const o of (Array.isArray(list) ? list : [])) {
    const id = _sdIsCustomId(o.id) ? o.id : null;
    if (id && !seen.has(id)) {
      seen.add(id);
      wrap.appendChild(_sdOverrideRow({...o, id}));
    } else if (!id) {
      // Legacy override without an id: give it one so it joins the library.
      wrap.appendChild(_sdOverrideRow({...o}));
    }
    // Place this entry on its slot, if any (legacy and new both carry slot).
    const slot = parseInt(o.slot, 10);
    const cid = id || wrap.lastChild?.dataset.cid;
    if (cid && Number.isFinite(slot) && slot >= 0 && slot < _sdKeys.length) {
      _sdKeys[slot] = cid;
    }
  }
  _sdRefreshCustom();
}

// One custom key's definition from its editor row: {id, type, ...fields}, with
// no slot (placement lives on the grid). Returns null for an incomplete row.
function _sdDefFromRow(row) {
  const type = row.querySelector('.sd-ov-type')?.value || '';
  const id = row.dataset.cid;
  const label = row.querySelector('.sd-ov-label')?.value.trim() || '';
  const entry = {id, type};
  if (label) entry.label = label;
  if (type === 'ha_action') {
    const entity_id = row.querySelector('.sd-ov-entity')?.value.trim() || '';
    const service = row.querySelector('.sd-ov-service')?.value.trim() || '';
    if (!entity_id && !service) return null;
    if (entity_id) entry.entity_id = entity_id;
    if (service) entry.service = service;
    const color_on = row.querySelector('.sd-ov-color-on')?.value || '';
    const color_off = row.querySelector('.sd-ov-color-off')?.value || '';
    const icon = row.querySelector('.sd-ov-icon')?.value.trim() || '';
    if (color_on) entry.color_on = color_on;
    if (color_off) entry.color_off = color_off;
    if (icon) entry.icon = icon;
  } else if (type === 'timer') {
    entry.minutes = parseInt(row.querySelector('.sd-ov-minutes')?.value || '0', 10) || 0;
  } else if (type === 'weather') {
    const location = row.querySelector('.sd-ov-location')?.value.trim() || '';
    if (location) entry.location = location;
    const units = row.querySelector('.sd-ov-weather-units')?.value || '';
    if (units) entry.units = units;
    const wicon = row.querySelector('.sd-ov-weather-icon')?.value.trim() || '';
    if (wicon) entry.icon = wicon;
    if (row.querySelector('.sd-ov-forecast')?.checked) entry.forecast = true;
  } else if (type === 'shopping_add') {
    const item = row.querySelector('.sd-ov-item')?.value.trim() || '';
    if (!item) return null;
    entry.item = item;
  } else if (type === 'macro') {
    const actions = (row.querySelector('.sd-ov-actions')?.value || '')
      .split(',').map(s => s.trim()).filter(Boolean);
    if (actions.length < 1) return null;
    entry.actions = actions;
  } else if (type === 'camera') {
    const camera = row.querySelector('.sd-ov-camera')?.value.trim() || '';
    if (camera) entry.camera = camera;
    if (row.querySelector('.sd-ov-camera-full')?.checked) entry.full = true;
  } else if (type === 'media') {
    const entity_id = row.querySelector('.sd-ov-media-entity')?.value.trim() || '';
    if (!entity_id) return null;
    entry.entity_id = entity_id;
    entry.action = row.querySelector('.sd-ov-media-action')?.value || 'play_pause';
  } else {
    return null;
  }
  if (type === 'ha_action' || type === 'media') {
    // The permission travels only while the checkbox applies to what the key
    // calls now; otherwise it is left out, and the server keeps a stored
    // permission for an unchanged entity and service.
    if (_sdPolicyShowsCheckbox(row)) {
      const cb = row.querySelector('.sd-ov-allow');
      entry.allow_elevated = cb ? cb.checked : row.dataset.allowElevated === '1';
      if (row.dataset.grandfathered === '1') entry.elevated_grandfathered = true;
    }
  }
  return entry;
}

// All defined custom keys (library), regardless of grid placement.
function _sdCustomDefs() {
  const wrap = document.getElementById('streamdeck-overrides');
  if (!wrap) return [];
  const out = [];
  for (const row of wrap.querySelectorAll('.sd-override-row')) {
    const def = _sdDefFromRow(row);
    if (def) out.push(def);
  }
  return out;
}

function _sdCustomDefById(id) {
  return _sdCustomDefs().find(d => d.id === id) || null;
}

// Save-time override list: each grid cell holding a custom key emits an override
// at that slot, and any custom key not placed anywhere is kept with slot -1 so
// the library survives a reload. The deck applies slot >= 0 and skips the rest.
function _sdCollectOverrides() {
  const defs = _sdCustomDefs();
  const byId = {};
  for (const d of defs) byId[d.id] = d;
  const out = [];
  const placed = new Set();
  _sdKeys.forEach((name, idx) => {
    if (byId[name]) {
      out.push({...byId[name], slot: idx});
      placed.add(name);
    }
  });
  for (const d of defs) {
    if (!placed.has(d.id)) out.push({...d, slot: -1});
  }
  return out;
}

// The fixed ha_1..ha_5 slot editor is retired (FoodAssistant-yzjr): new Home
// Assistant keys are custom ha_action keys built with the entity picker. Any
// streamdeck_ha_slots already saved keep working end to end (settings,
// satellite sync, the deck's slot binding, and the Start Page fire path all
// still honour them); there is just no UI to create or edit them any more.

// Per-camera "pop up on" detection toggles (FoodAssistant-akd0), shared by the
// manual/HA and Reolink row builders below. A camera that reports one of these
// (a Reolink AI detection, or a Home Assistant automation posting to
// /events/camera-detect) pops up on screen through the existing camera pop-up
// channel. Kept as a small class-matched checkbox group (no per-row ids) so it
// works for any number of camera rows without id collisions.
const _CAM_POPUP_TYPES = [['person', 'Person'], ['vehicle', 'Vehicle'], ['animal', 'Animal'], ['visitor', 'Doorbell visitor']];

function _camPopupTypesHtml() {
  return '<div class="col-12 mt-1"><label class="form-label small mb-1">Pop up this camera on</label>' +
    '<div class="d-flex gap-3 flex-wrap">' +
    _CAM_POPUP_TYPES.map(([t, label]) =>
      `<div class="form-check form-check-inline mb-0">` +
      `<input class="form-check-input sd-cam-popup-type" type="checkbox" value="${t}">` +
      `<label class="form-check-label small">${label}</label></div>`
    ).join('') + '</div></div>';
}

// Check the boxes matching a stored popup_types list; called after a row (with
// _camPopupTypesHtml already in its innerHTML) is attached to the document.
function _camSetPopupTypes(div, types) {
  const set = new Set((types || []).map(t => String(t).toLowerCase()));
  div.querySelectorAll('.sd-cam-popup-type').forEach(cb => { cb.checked = set.has(cb.value); });
}

// Read the checked types from a camera row, in the order offered.
function _camReadPopupTypes(row) {
  return Array.from(row.querySelectorAll('.sd-cam-popup-type:checked')).map(cb => cb.value);
}

// Cameras (FoodAssistant-oewn). Each row holds a Name, Stream URL, Snapshot URL,
// plus an optional Entity ID used only by the "From Home Assistant" helper to
// derive the two URLs from the HA base URL/token entered on this pane.
function _sdCameraRow(cam) {
  cam = cam || {};
  const div = document.createElement('div');
  div.className = 'row g-2 align-items-end sd-camera-row';
  div.innerHTML = `
    <div class="col-md-2">
      <label class="form-label small mb-1">Name</label>
      <input type="text" class="form-control form-control-sm sd-cam-name" placeholder="Front door">
    </div>
    <div class="col-md-3">
      <label class="form-label small mb-1">Stream URL</label>
      <input type="text" class="form-control form-control-sm sd-cam-stream" placeholder="http://.../stream.m3u8">
    </div>
    <div class="col-md-3">
      <label class="form-label small mb-1">Snapshot URL</label>
      <input type="text" class="form-control form-control-sm sd-cam-snapshot" placeholder="http://.../snapshot.jpg">
    </div>
    <div class="col-md-3">
      <label class="form-label small mb-1">Entity ID</label>
      <input type="text" class="form-control form-control-sm sd-cam-entity" placeholder="camera.front_door">
    </div>
    <div class="col-md-1 d-flex gap-1">
      <button type="button" class="btn btn-outline-secondary btn-sm" title="From Home Assistant" data-on-click="_sdCameraFromHa(this)"><i class="bi bi-house"></i></button>
      <button type="button" class="btn btn-outline-danger btn-sm" title="Remove" data-on-click="this.closest('.sd-camera-row').remove()"><i class="bi bi-trash"></i></button>
    </div>` + _camPopupTypesHtml();
  div.querySelector('.sd-cam-name').value = cam.name || '';
  div.querySelector('.sd-cam-stream').value = cam.stream_url || '';
  div.querySelector('.sd-cam-snapshot').value = cam.snapshot_url || '';
  div.querySelector('.sd-cam-entity').value = cam.ha_entity || '';
  _camSetPopupTypes(div, cam.popup_types);
  return div;
}

function _sdAddCameraRow(cam) {
  const wrap = document.getElementById('streamdeck-cameras');
  if (wrap) wrap.appendChild(_sdCameraRow(cam));
}

// Read the HA base/token currently in the Interface > Home Assistant fields.
// A blank token means "use the one saved on the server" (the field is never
// pre-filled with the stored secret), so it is only sent when freshly typed.
function _haFormCreds() {
  const base = (document.getElementById('streamdeck_ha_base_url')?.value.trim() || '');
  const token = (document.getElementById('streamdeck_ha_token')?.value.trim() || '');
  return {base_url: base, token: token};
}

// Ask the server to list HA cameras (with URLs built from the saved or freshly
// typed token) so the browser never needs the secret. Returns {ok, cameras|error}.
async function _haDiscover() {
  const r = await fetch('setup/ha/cameras', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(_haFormCreds()),
  });
  return r.json();
}

// Fill a row's Stream and Snapshot URLs from its HA entity. The URLs are built
// on the server (which holds the token), so this works even when the token was
// saved earlier and is not in the form.
async function _sdCameraFromHa(btn) {
  const row = btn.closest('.sd-camera-row');
  if (!row) return;
  const entity = row.querySelector('.sd-cam-entity')?.value.trim() || '';
  if (!entity) return;
  const orig = btn.innerHTML;
  btn.disabled = true; btn.innerHTML = '<span class="spinner-border spinner-border-sm"></span>';
  try {
    const data = await _haDiscover();
    if (data && data.ok) {
      const match = (data.cameras || []).find(c => c.entity_id === entity);
      if (match) {
        row.querySelector('.sd-cam-stream').value = match.stream_url || '';
        row.querySelector('.sd-cam-snapshot').value = match.snapshot_url || '';
        if (!row.querySelector('.sd-cam-name').value.trim()) {
          row.querySelector('.sd-cam-name').value = match.name || '';
        }
      }
    }
  } catch (e) { /* leave the URLs for the user to paste */ }
  finally { btn.disabled = false; btn.innerHTML = orig; }
}

// Preview a discovered camera in a modal before adding it (FoodAssistant-kval).
// HA cameras are fetched through the server proxy (bearer token); an IP camera's
// snapshot URL is loaded directly.
function _camPreview(cam) {
  let modal = document.getElementById('cam-preview-modal');
  if (!modal) {
    modal = document.createElement('div');
    modal.id = 'cam-preview-modal';
    modal.className = 'modal fade';
    modal.tabIndex = -1;
    modal.setAttribute('aria-labelledby', 'cam-preview-title');
    modal.innerHTML =
      '<div class="modal-dialog modal-dialog-centered modal-lg"><div class="modal-content">' +
        '<div class="modal-header"><h5 class="modal-title" id="cam-preview-title">Camera</h5>' +
          '<button type="button" class="btn-close" aria-label="Close" data-bs-dismiss="modal"></button></div>' +
        '<div class="modal-body text-center">' +
          '<img id="cam-preview-img" class="img-fluid rounded" alt="Camera preview" style="max-height:70vh">' +
          '<div id="cam-preview-msg" class="text-secondary small mt-2 d-none"></div>' +
        '</div>' +
      '</div></div>';
    document.body.appendChild(modal);
  }
  document.getElementById('cam-preview-title').textContent = cam.name || cam.entity_id || 'Camera';
  const img = document.getElementById('cam-preview-img');
  const msg = document.getElementById('cam-preview-msg');
  msg.classList.add('d-none');
  img.classList.remove('d-none');
  const showError = (text) => {
    img.removeAttribute('src');
    img.classList.add('d-none');
    msg.textContent = text || 'Could not load a snapshot from this camera.';
    msg.classList.remove('d-none');
  };
  if (cam.postUrl) {
    // Credentialed preview (Reolink): POST the login so it never rides a URL or
    // the page source. The server signs in and streams back the image bytes,
    // which we show through a blob so the secret stays off the page.
    img.removeAttribute('src');
    fetch(cam.postUrl, {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(cam.postBody || {}),
    }).then(async r => {
      const ctype = r.headers.get('content-type') || '';
      if (r.ok && ctype.indexOf('image/') === 0) {
        const blob = await r.blob();
        img.src = URL.createObjectURL(blob);
        img.classList.remove('d-none');
        msg.classList.add('d-none');
        return;
      }
      let text = 'Could not load a snapshot from this camera.';
      try { const j = await r.json(); if (j && (j.error || j.detail)) text = j.error || j.detail; } catch (e) {}
      showError(text);
    }).catch(e => showError('Could not reach the camera: ' + e));
    new bootstrap.Modal(modal).show();
    return;
  }
  const params = new URLSearchParams();
  if (cam.entity_id) params.set('entity', cam.entity_id);
  if (cam.snapshot_url) params.set('snapshot_url', cam.snapshot_url);
  img.src = 'ui/camera/preview?' + params.toString() + '&_=' + Date.now();
  img.onerror = () => showError('Could not load a snapshot from this camera.');
  new bootstrap.Modal(modal).show();
}

// Discover all HA cameras and list them with an Add button each. Already-added
// entities are skipped so the list only offers cameras not yet configured.
async function _sdDiscoverCameras(btn) {
  const out = document.getElementById('cameras-discovered');
  const orig = btn ? btn.innerHTML : '';
  if (btn) { btn.disabled = true; btn.innerHTML = '<span class="spinner-border spinner-border-sm me-1"></span>Searching...'; }
  if (out) out.innerHTML = '';
  try {
    const data = await _haDiscover();
    if (!data || !data.ok) {
      if (out) out.innerHTML = `<span class="text-danger small">${(data && data.error) || 'Discovery failed.'}</span>`;
      return;
    }
    const cams = data.cameras || [];
    if (!cams.length) {
      if (out) out.innerHTML = '<span class="text-secondary small">No camera entities found on Home Assistant.</span>';
      return;
    }
    // Dedup by entity id: an HA camera is bound by its entity, and the server
    // proxies it with the bearer token, so the URLs are not stored.
    const have = new Set(_sdCollectCameras().map(c => c.ha_entity).filter(Boolean));
    const list = document.createElement('div');
    list.className = 'list-group';
    cams.forEach(cam => {
      const already = have.has(cam.entity_id);
      const item = document.createElement('div');
      item.className = 'list-group-item d-flex justify-content-between align-items-center py-1';
      const label = document.createElement('span');
      label.className = 'small';
      label.textContent = `${cam.name} (${cam.entity_id})`;
      const btns = document.createElement('div');
      btns.className = 'd-flex gap-1';
      // Preview the discovered camera before adding it (FoodAssistant-kval).
      const prev = document.createElement('button');
      prev.type = 'button';
      prev.className = 'btn btn-sm btn-outline-info';
      prev.innerHTML = '<i class="bi bi-eye"></i> Preview';
      prev.onclick = () => _camPreview(cam);
      const add = document.createElement('button');
      add.type = 'button';
      add.className = 'btn btn-sm ' + (already ? 'btn-outline-secondary' : 'btn-outline-success');
      add.innerHTML = already ? '<i class="bi bi-check2"></i> Added' : '<i class="bi bi-plus-lg"></i> Add';
      add.disabled = already;
      add.onclick = () => {
        _sdAddCameraRow({name: cam.name, ha_entity: cam.entity_id});
        add.disabled = true;
        add.className = 'btn btn-sm btn-outline-secondary';
        add.innerHTML = '<i class="bi bi-check2"></i> Added';
      };
      btns.appendChild(prev);
      btns.appendChild(add);
      item.appendChild(label);
      item.appendChild(btns);
      list.appendChild(item);
    });
    if (out) { out.appendChild(list); }
  } catch (e) {
    if (out) out.innerHTML = `<span class="text-danger small">${e}</span>`;
  } finally {
    if (btn) { btn.disabled = false; btn.innerHTML = orig; }
  }
}

// Collect the camera rows into a list of non-empty dicts. A row needs at least a
// name or one URL to count; blank rows are skipped.
function _sdCollectCameras() {
  const wrap = document.getElementById('streamdeck-cameras');
  if (!wrap) return [];
  const out = [];
  for (const row of wrap.querySelectorAll('.sd-camera-row')) {
    const name = row.querySelector('.sd-cam-name')?.value.trim() || '';
    // A Reolink camera keeps its login on the server, so its row carries only the
    // host/channel/user (no password). Emit those; the server restores the stored
    // password on save so re-saving the list does not wipe the credentials.
    if (row.querySelector('.sd-cam-source')?.value === 'reolink') {
      const entry = {
        name,
        source: 'reolink',
        host: row.querySelector('.sd-cam-host')?.value.trim() || '',
        port: row.querySelector('.sd-cam-port')?.value.trim() || '',
        channel: parseInt(row.querySelector('.sd-cam-channel')?.value || '0', 10) || 0,
        username: row.querySelector('.sd-cam-username')?.value.trim() || '',
        stream_quality: row.querySelector('.sd-cam-quality')?.value.trim() || 'main',
        popup_types: _camReadPopupTypes(row),
      };
      // device_type/two_way_talk (FoodAssistant-qft4) are set by the server when
      // the camera was added (a best-effort Reolink device-info probe); they
      // ride hidden fields on the row purely so a re-save does not lose them.
      const devType = row.querySelector('.sd-cam-device-type')?.value.trim() || '';
      if (devType) entry.device_type = devType;
      if (row.querySelector('.sd-cam-two-way-talk')?.value) entry.two_way_talk = true;
      out.push(entry);
      continue;
    }
    const stream_url = row.querySelector('.sd-cam-stream')?.value.trim() || '';
    const snapshot_url = row.querySelector('.sd-cam-snapshot')?.value.trim() || '';
    const ha_entity = row.querySelector('.sd-cam-entity')?.value.trim() || '';
    if (!name && !stream_url && !snapshot_url && !ha_entity) continue;
    const entry = {name, stream_url, snapshot_url, popup_types: _camReadPopupTypes(row)};
    // An HA entity binds the camera to Home Assistant; the server proxies it with
    // the bearer token, so no stream/snapshot URL needs to be stored or correct.
    if (ha_entity) entry.ha_entity = ha_entity;
    out.push(entry);
  }
  return out;
}

// Migrate HA settings from a legacy deck config into the form. Credentials are
// server-rendered from app settings (the source of truth), so this only fills
// a field that the server left blank: a deck configured before the credentials
// moved to the server still surfaces its base URL here for one save. The old
// per-slot (ha_1..ha_5) rows are gone; saved ha_slots keep working unchanged.
function _sdLoadHaSettings(cfg) {
  cfg = cfg || {};
  const urlEl = document.getElementById('streamdeck_ha_base_url');
  if (urlEl && !urlEl.value && cfg.ha_base_url) urlEl.value = cfg.ha_base_url;
}

// Save just the Stream Deck weather. Lives outside the "Stream Deck connected"
// gate so a main server with no local deck can set the location its satellite
// decks pull. Persists to settings, and when a deck is attached to THIS device
// also pushes the change straight into its config.toml.
async function saveStreamDeckWeather(btn) {
  const setRes = (html) => document.querySelectorAll('.sd-weather-result')
    .forEach(e => { e.innerHTML = html; });
  setRes('<span class="text-secondary">Saving...</span>');
  const weather_location = document.getElementById('streamdeck_weather_location')?.value || '';
  const weather_units = document.getElementById('streamdeck_weather_units')?.value || 'f';
  const weather_api_base = document.getElementById('weather_api_base')?.value.trim() || '';
  try {
    await fetch('setup/save', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({streamdeck_weather_location: weather_location,
                            streamdeck_weather_units: weather_units,
                            weather_api_base: weather_api_base}),
    });
    if (document.getElementById('has_streamdeck')?.checked) {
      try {
        const cur = await fetch('setup/streamdeck/config').then(x => x.json());
        const base = (cur && cur.ok && cur.config && typeof cur.config === 'object') ? cur.config : {};
        const merged = Object.assign({}, base, {weather_location, weather_units});
        await fetch('setup/streamdeck/config', {
          method: 'POST', headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({config: merged}),
        });
      } catch (e) { /* no local bridge: settings save is enough for satellites */ }
    }
    setRes('<span class="text-success">Saved.</span>');
  } catch (e) {
    setRes('<span class="text-danger">Save failed: ' + e.message + '</span>');
  }
}

async function saveStreamDeckSettings() {
  // Mirror the status to every save-result slot (top and bottom of the editor)
  // so it is visible wherever the user clicked Save.
  const setRes = (html) => document.querySelectorAll('.sd-save-result')
    .forEach(e => { e.innerHTML = html; });
  setRes('<span class="text-secondary">Saving...</span>');
  const has_streamdeck = document.getElementById('has_streamdeck')?.checked || false;
  const streamdeck_key_count = parseInt(document.getElementById('streamdeck_key_count')?.value || '15', 10);
  const streamdeck_idle_timeout = parseInt(document.getElementById('streamdeck_idle_timeout')?.value || '0', 10);
  const logoOffEl = document.getElementById('streamdeck_logo_when_display_off');
  const streamdeck_logo_when_display_off = logoOffEl ? logoOffEl.checked : true;
  const rotation = parseInt(document.getElementById('streamdeck_rotation')?.value || '0', 10);
  const brightness = parseInt(document.getElementById('streamdeck_brightness')?.value || '60', 10);
  const keys = _sdCollectKeys();
  const weather_location = document.getElementById('streamdeck_weather_location')?.value || '';
  const weather_units = document.getElementById('streamdeck_weather_units')?.value || 'f';
  const key_style = document.getElementById('streamdeck_key_style')?.value || 'rich';
  const icon_color = document.getElementById('streamdeck_icon_color')?.value || 'full';
  const key_overrides = _sdCollectOverrides();
  // The HA URL/token live in the Home Assistant pane and are stamped into the
  // deck config by the server, so they are not posted here. Cameras are owned
  // by the Cameras pane. streamdeck_ha_slots is deliberately NOT posted: the
  // slot editor is retired, and leaving the key out of the save preserves any
  // slots a device already has (setup/save only applies fields present).

  try {
    const saveResp = await fetch('setup/save', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({has_streamdeck, streamdeck_key_count, streamdeck_idle_timeout,
                            streamdeck_logo_when_display_off,
                            streamdeck_rotation: rotation,
                            streamdeck_key_overrides: key_overrides,
                            streamdeck_weather_location: weather_location,
                            streamdeck_weather_units: weather_units,
                            streamdeck_key_style: key_style,
                            streamdeck_icon_color: icon_color}),
    });
    let saved = {};
    try { saved = await saveResp.json(); } catch (e) { saved = {}; }
    if (saved && saved.ok === false) throw new Error(saved.detail || saved.error || 'Save failed.');
    // Keys the server refused stay as they were on the server and are marked
    // here, with the edits kept; the deck is left alone until they are fixed.
    const refused = deckApplySaveErrors(saved);
    const keyErrors = saved && saved.errors && Array.isArray(saved.errors.streamdeck_key_overrides)
      && saved.errors.streamdeck_key_overrides.length > 0;
    if (refused || keyErrors) {
      setRes('<span class="text-warning"><i class="bi bi-exclamation-triangle-fill me-1"></i>Saved, except the keys marked in red.</span>');
      return;
    }

    if (has_streamdeck) {
      // Read-modify-write: start from the current on-disk config so keys we do
      // not edit here (the host bridge rewrites the whole config.toml from this
      // posted dict, it does not merge) survive the save. If the GET fails, fall
      // back to posting just the edited fields, as the old behaviour did. The
      // server stamps ha_base_url/ha_token/ha_slots/cameras from settings.
      let base = {};
      try {
        const cur = await fetch('setup/streamdeck/config').then(x => x.json());
        if (cur && cur.ok && cur.config && typeof cur.config === 'object') {
          base = cur.config;
        }
      } catch (e) {
        base = {};
      }
      const merged = Object.assign({}, base, {
        rotation,
        brightness,
        keys: keys.length > 0 ? keys : undefined,
        weather_location,
        weather_units,
        key_overrides,
      });
      await fetch('setup/streamdeck/config', {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({config: merged}),
      });
      // Automatically restart to apply config changes
      await fetch('setup/streamdeck/restart', {method: 'POST'});
    }
    
    const needsTick = saved && saved.review && Array.isArray(saved.review.streamdeck_key_overrides)
      && saved.review.streamdeck_key_overrides.length > 0;
    setRes(needsTick
      ? '<span class="text-warning"><i class="bi bi-exclamation-triangle-fill me-1"></i>Saved. Keys that control a lock, alarm or door run only after you tick their box and save again.</span>'
      : '<span class="text-success"><i class="bi bi-check-circle me-1"></i>Stream Deck settings saved.</span>');
  } catch (e) {
    setRes(`<span class="text-danger">${PR.esc(e && e.message ? e.message : e)}</span>`);
  }
}


async function restartStreamDeck() {
  const el = document.getElementById('streamdeck-save-result');
  if (el) el.innerHTML = '<span class="text-secondary">Restarting service...</span>';
  try {
    const r = await fetch('setup/streamdeck/restart', {method: 'POST'});
    const d = await r.json();
    if (el) el.innerHTML = d.ok
      ? '<span class="text-success"><i class="bi bi-check-circle me-1"></i>Stream Deck service restarted.</span>'
      : `<span class="text-danger">${d.error}</span>`;
  } catch (e) {
    if (el) el.innerHTML = `<span class="text-danger">${e}</span>`;
  }
}

// Stream Deck profile management (FoodAssistant-aqa)
let _sdProfiles = [];

async function _sdLoadProfiles() {
  try {
    const d = await fetch('setup/streamdeck/profiles').then(r => r.json());
    _sdProfiles = (d.profiles || []);
    _sdPopulateProfileSelect();
  } catch (e) {
    // profile list unavailable: leave select empty
  }
}

function _sdPopulateProfileSelect() {
  const sel = document.getElementById('sd-profile-select');
  if (!sel) return;
  const cur = sel.value;
  const keyCount = parseInt(document.getElementById('streamdeck_key_count')?.value || '15', 10);
  sel.innerHTML = '<option value="">(no profile selected)</option>';
  for (const p of _sdProfiles) {
    if (p.deck_size !== keyCount) continue;
    const opt = document.createElement('option');
    opt.value = p.name;
    opt.textContent = p.name;
    if (p.name === cur) opt.selected = true;
    sel.appendChild(opt);
  }
  _sdProfileSelectionChanged();
}

function _sdProfileSelectionChanged() {
  const sel = document.getElementById('sd-profile-select');
  const hasVal = sel && sel.value !== '';
  const loadBtn = document.getElementById('btn-sd-profile-load');
  const delBtn = document.getElementById('btn-sd-profile-delete');
  if (loadBtn) loadBtn.disabled = !hasVal;
  if (delBtn) delBtn.disabled = !hasVal;
}

async function _sdSaveProfile() {
  const el = document.getElementById('sd-profile-result');
  const name = (document.getElementById('sd-profile-name-input')?.value || '').trim();
  if (!name) {
    if (el) el.innerHTML = '<span class="text-warning">Enter a profile name first.</span>';
    return;
  }
  const keyCount = parseInt(document.getElementById('streamdeck_key_count')?.value || '15', 10);
  const key_overrides = _sdCollectOverrides();
  if (el) el.innerHTML = '<span class="text-secondary">Saving...</span>';
  try {
    const r = await fetch('setup/streamdeck/profiles', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({name, deck_size: keyCount, key_overrides}),
    });
    const d = await r.json();
    if (d.ok) {
      if (el) el.innerHTML = `<span class="text-success"><i class="bi bi-check-circle me-1"></i>Profile "${PR.esc(name)}" saved.</span>`;
      await _sdLoadProfiles();
      const sel = document.getElementById('sd-profile-select');
      if (sel) sel.value = name;
      _sdProfileSelectionChanged();
    } else {
      // The refusal can name the keys, whose labels are the owner's own text.
      if (el) el.innerHTML = `<span class="text-danger">${PR.esc(d.error || 'Save failed.')}</span>`;
    }
  } catch (e) {
    if (el) el.innerHTML = `<span class="text-danger">${PR.esc(e && e.message ? e.message : e)}</span>`;
  }
}

async function _sdLoadProfile() {
  const el = document.getElementById('sd-profile-result');
  const sel = document.getElementById('sd-profile-select');
  const name = sel?.value || '';
  if (!name) return;
  const profile = _sdProfiles.find(p => p.name === name);
  if (!profile) {
    if (el) el.innerHTML = '<span class="text-warning">Profile not found.</span>';
    return;
  }
  // Apply profile key_overrides into the override rows
  const container = document.getElementById('streamdeck-overrides');
  if (container && container.children.length) {
    const ok = await PR.confirmBox(
      'The key changes on this page are replaced by the ones in the profile.',
      { title: `Load "${name}" over the current keys?`, ok: 'Load profile' });
    if (!ok) return;
  }
  if (el) el.innerHTML = '<span class="text-secondary">Loading...</span>';
  if (container) {
    container.innerHTML = '';
    for (const o of (profile.key_overrides || [])) _sdAddOverrideRow(o);
  }
  if (el) el.innerHTML = `<span class="text-success"><i class="bi bi-check-circle me-1"></i>Profile "${name}" applied. Save Stream Deck settings to commit.</span>`;
}

async function _sdDeleteProfile() {
  const el = document.getElementById('sd-profile-result');
  const sel = document.getElementById('sd-profile-select');
  const name = sel?.value || '';
  if (!name) return;
  if (!(await PR.confirmBox(`Delete profile "${name}"?`, { ok: 'Delete', danger: true }))) return;
  if (el) el.innerHTML = '<span class="text-secondary">Deleting...</span>';
  try {
    const r = await fetch(`setup/streamdeck/profiles/${encodeURIComponent(name)}`, {method: 'DELETE'});
    const d = await r.json();
    if (d.ok) {
      if (el) el.innerHTML = `<span class="text-success">Profile "${name}" deleted.</span>`;
      await _sdLoadProfiles();
    } else {
      if (el) el.innerHTML = `<span class="text-danger">${d.error || 'Delete failed.'}</span>`;
    }
  } catch (e) {
    if (el) el.innerHTML = `<span class="text-danger">${e}</span>`;
  }
}

// The older HA 1 to HA 5 keys the 0.21 key rules flagged (listed at the top
// of the Start Page pane): Allow, Stop or Remove, saved one key at a time.
document.addEventListener('click', async (ev) => {
  const btn = ev.target && ev.target.closest ? ev.target.closest('[data-ha-slot-action]') : null;
  if (!btn) return;
  const row = btn.closest('.ha-slot-row');
  if (!row) return;
  const action = btn.dataset.haSlotAction;
  if (action === 'remove' && !(await PR.confirmBox('Its button stays on the deck and does nothing.', { title: 'Remove this key?', ok: 'Remove', danger: true }))) return;
  btn.disabled = true;
  try {
    const r = await fetch('setup/ha-slots/' + encodeURIComponent(row.dataset.position), {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({action}),
    });
    let d = {};
    try { d = await r.json(); } catch (e) { d = {}; }
    if (!r.ok || !d.ok) throw new Error(d.error || 'That was not saved.');
    if (action === 'remove') {
      row.remove();
    } else {
      const state = row.querySelector('.ha-slot-state');
      if (state) state.textContent = action === 'allow' ? 'Allowed' : 'Stopped';
    }
    setResult('ha-slot-review-result', true, 'Saved.');
  } catch (e) {
    setResult('ha-slot-review-result', false, (e && e.message) || 'That was not saved.');
  } finally {
    btn.disabled = false;
  }
});
