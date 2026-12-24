// Initialization
// Kiosk first-time setup: reveal the on-screen wizard if the user opts out of
// finishing setup from a phone (cssj).
function showKioskWizard() {
  document.getElementById('kiosk-setup-hint')?.classList.add('d-none');
  document.getElementById('wizard-root')?.classList.remove('d-none');
}

// Deep-link compatibility (docs/design/settings-reorg.md): old #pane-* hashes
// resolve to the current pane id here, so bookmarks, docs links, and in-app
// links keep landing on the right pane when a pane is renamed. Add a row
// ('pane-old-name': 'pane-new-name') in the same change that renames a pane.
const PANE_HASH_ALIASES = {
  // Original (pre-reorg) pane ids:
  'pane-theme': 'pane-appearance',
  'pane-navigation': 'pane-appearance',
  'pane-display': 'pane-screen',
  'pane-ai': 'pane-scanning',
  'pane-hardware': 'pane-scanning',
  'pane-personalization-storage': 'pane-inventory',
  // Home Assistant now has its own pane (FoodAssistant-s6q); the old anchor
  // lands there. Cameras stay in the (relabelled) Connections pane.
  'pane-homeassistant': 'pane-home-assistant',
  'pane-cameras': 'pane-connections',
  // Forager sign-in and remote access now live in their own pane, so the old
  // tunnel and cloud anchors land there (on a main install; a satellite has no
  // Forager pane and falls back to the default menu).
  'pane-tunnel': 'pane-forager',
  'pane-cloud': 'pane-forager',
  // Wi-Fi and the two hostname fields moved to the dedicated Network pane
  // (FoodAssistant-42n4); the satellite upstream cards stay in the Fleet pane.
  'pane-upstream': 'pane-devices',
  'pane-data': 'pane-backups',
  // The Stream Deck editor is a sub-area of the Start Page pill; init() flips
  // the toggle to the deck when the raw hash names it.
  'pane-streamdeck': 'pane-start-page',
  // Mealie and the recipe sources moved to the Recipes pane under Kitchen, so
  // the old Recipes anchor lands there (the taste tuning already lived there).
  'pane-recipes': 'pane-personalization-recipes',
};
function _resolvePaneHash(hash) {
  if (!hash || !hash.startsWith('#pane-')) return hash;
  const id = hash.slice(1);
  return '#' + (PANE_HASH_ALIASES[id] || id);
}

// One always-visible settings menu, grouped under four plain-language
// headings (Kitchen, This Device, Connections, System). The old two-menu
// Personalization/Settings toggle is gone: everything is one click away, so
// nothing (Wi-Fi in particular) is buried behind a toggle. This helper just
// restores every pill and heading after a search filters them.
function _showAllMenuItems() {
  document.querySelectorAll('.side-menu [data-bs-toggle="pill"], .side-menu .menu-heading, .side-menu .menu-static-link')
    .forEach(function (el) { el.classList.remove('d-none'); });
}

// The Stream Deck menu entry (Devices group, Pi only, FoodAssistant-gn6g):
// the ONE way into the deck editor, which lives as a sub-area of the Start
// Page pane with no pill of its own. Setting the hash first lets the pill's
// shown handler land on the deck side once the pane transition completes;
// flipping the sub-area directly here mid-transition raced Bootstrap's own
// class changes, which could leave the click looking like a dead end. When
// the pill is already active no shown event fires, so flip directly then.
// Works with no deck attached: the pane's connected toggle still renders.
function openStreamDeckSettings() {
  // Path spelled out on purpose; see the note at the hash update below.
  const here = window.location.pathname + window.location.search;
  try { history.replaceState(null, '', here + '#pane-streamdeck'); } catch (e) { }
  const pill = document.getElementById('pill-deckstart');
  if (!pill) return;
  // The editor's script lazy-loads on first use (FoodAssistant-0hwez), so
  // everything it defines is called through loadPaneScript's then.
  if (pill.classList.contains('active')) {
    loadPaneScript('deck-editor.js', function () {
      try { showDeckStart('deck'); } catch (e) { }
    });
  } else {
    try { bootstrap.Tab.getOrCreateInstance(pill).show(); }
    catch (e) {
      pill.click();
      loadPaneScript('deck-editor.js', function () {
        try { showDeckStart('deck'); } catch (e2) { }
      });
    }
  }
  loadPaneScript('deck-editor.js', function () {
    if (typeof _sdLoadProfiles === 'function') {
      try { _sdLoadProfiles(); } catch (e) { }
    }
  });
  window.scrollTo({ top: 0, behavior: 'smooth' });
}

// Side-menu pills whose panes load their scripts or status on first open.
function printingPaneOpen() {
  loadPrintQueues();
  refreshLabelPreview();
  loadDecorativeIcons();
  bluetoothPrintPaneOpen();
  loadPaneScript('label-designer.js', function () { ldInit(); });
}

function startPagePaneOpen() {
  loadPaneScript('deck-editor.js', function () {
    showDeckStart('start');
    if (SETUP_DATA.is_pi) _sdLoadProfiles();
  });
}

function camerasPaneOpen() {
  loadPaneScript('cameras-ha.js', function () {
    _camPresetChanged();
    _camPrefillScanCidr();
  });
}

// Open a settings pane by id from the Overview landing cards (FoodAssistant-jcnh).
// Clicking the real side-menu pill (rather than showing the pane directly) keeps
// the sidebar highlight in sync and runs that pill's own onclick loaders.
function openSettingsPane(paneId) {
  const pill = document.querySelector('.side-menu [data-bs-target="#' + paneId + '"]');
  if (pill) {
    try { bootstrap.Tab.getOrCreateInstance(pill).show(); }
    catch (e) { pill.click(); return; }
    // getOrCreateInstance().show() does not fire the pill's click action, so
    // run it too for panes that lazy-load status on open.
    const action = pill.getAttribute('data-on-click');
    if (action) {
      try { PR.runAction(action, pill, null); } catch (e) { console.error(e); }
    }
  }
  window.scrollTo({ top: 0, behavior: 'smooth' });
}

// Settings search: filters the side menu to panes whose title, section
// headers, setting names, hints or field labels contain every word typed, and
// outlines the matching rows, panels and cards so the hit is findable inside
// a long pane. The first matching row is scrolled into view. The group
// headings are hidden while a search is active (their pills are filtered
// individually). Clearing the box restores the full grouped menu.
// What a pane is searched by. The set-* classes are the captions the srow
// and panel macros draw, which is where most settings get their name.
var _SEARCH_TEXT = '.pane-intro, .section-title, .block-head, label, ' +
  '.set-row-name, .set-row-hint, .set-panel-title, .set-panel-desc';
// What gets outlined, most specific first.
var _SEARCH_HITS = ['.set-row', '.set-panel', '.section-card'];
let _settingsSearchIndex = null;  // [{pill, panes, text}]
let _settingsSearchBuilt = 0;
function _buildSettingsSearchIndex() {
  _settingsSearchIndex = [];
  _settingsSearchBuilt = Date.now();
  document.querySelectorAll('.side-menu [data-bs-toggle="pill"]').forEach(function (pill) {
    const target = pill.getAttribute('data-bs-target') || '';
    const pane = target ? document.querySelector(target) : null;
    if (!pane) return;
    const panes = [pane];
    // The Stream Deck editor has no pill of its own; it is reached through
    // the Start Page pill's toggle, so index its text under that pill.
    if (pill.id === 'pill-deckstart') {
      const sub = document.getElementById('pane-streamdeck');
      if (sub) panes.push(sub);
    }
    const parts = [pill.textContent];
    panes.forEach(function (p) {
      p.querySelectorAll(_SEARCH_TEXT).forEach(function (el) {
        parts.push(el.textContent);
      });
    });
    _settingsSearchIndex.push({ pill: pill, panes: panes, text: parts.join(' ').toLowerCase() });
  });
}
function _clearSearchHits() {
  document.querySelectorAll('.search-hit').forEach(function (el) {
    el.classList.remove('search-hit');
  });
}
function _hasEveryWord(text, words) {
  text = (text || '').toLowerCase();
  for (var i = 0; i < words.length; i++) {
    if (text.indexOf(words[i]) === -1) return false;
  }
  return true;
}
// Outline what matches inside one pane: the rows that name the setting when
// there are any, otherwise the panels, otherwise the older section cards.
// Returns the first outlined element.
function _markSearchHits(pane, words) {
  for (var i = 0; i < _SEARCH_HITS.length; i++) {
    var first = null;
    pane.querySelectorAll(_SEARCH_HITS[i]).forEach(function (el) {
      if (!_hasEveryWord(el.textContent, words)) return;
      el.classList.add('search-hit');
      if (!first) first = el;
    });
    if (first) return first;
  }
  return null;
}
function settingsSearch(q) {
  q = (q || '').trim().toLowerCase();
  // Rows a pane's script drew since the last search are picked up too.
  if (_settingsSearchIndex === null || Date.now() - _settingsSearchBuilt > 2000) {
    _buildSettingsSearchIndex();
  }
  _clearSearchHits();
  if (!q) {
    // Back to the full grouped menu; the active pane stays where it is.
    _showAllMenuItems();
    return;
  }
  var words = q.split(/\s+/);
  // Hide the group headings while filtering; each pill is shown or hidden on
  // its own match below, so a heading over an empty group would just be noise.
  // The static shortcut entries (Stream Deck) have no pane of their own to
  // match, so they hide with the headings.
  document.querySelectorAll('.side-menu .menu-heading, .side-menu .menu-static-link')
    .forEach(function (el) { el.classList.add('d-none'); });
  var firstHit = null;
  var activeEntry = null;
  _settingsSearchIndex.forEach(function (entry) {
    var hit = _hasEveryWord(entry.text, words);
    entry.pill.classList.toggle('d-none', !hit);
    if (!hit) return;
    entry.firstMark = null;
    entry.panes.forEach(function (p) {
      var mark = _markSearchHits(p, words);
      if (mark && !entry.firstMark) entry.firstMark = mark;
    });
    if (!firstHit) firstHit = entry;
    if (entry.pill.classList.contains('active')) activeEntry = entry;
  });
  // Show a matching pane so its outlined rows are visible; keep the current
  // pane when it already matches, to avoid jumping around mid-typing.
  if (firstHit && !activeEntry) {
    try { bootstrap.Tab.getOrCreateInstance(firstHit.pill).show(); }
    catch (e) { firstHit.pill.click(); }
  }
  var shown = activeEntry || firstHit;
  if (shown && shown.firstMark && shown.firstMark.scrollIntoView) {
    // After the pane has been shown, so there is something to scroll to.
    var mark = shown.firstMark;
    setTimeout(function () {
      try { mark.scrollIntoView({ block: 'center', behavior: 'smooth' }); } catch (e) {}
    }, 60);
  }
}

// Failsafe: never leave the menu/content hidden, even if init() throws before
// it reaches the reveal step. A blank Settings page is worse than a brief flash.
function _revealMenu() {
  document.querySelectorAll('.menu-initializing').forEach(function (el) {
    el.classList.remove('menu-initializing');
  });
}
setTimeout(_revealMenu, 1500);

// Panes whose script lazy-loads on first open (FoodAssistant-0hwez); see
// loadPaneScript in helpers.js. Keyed by the pill's pane target. The shown
// handler below loads the file however the pane was reached (pill click, a
// #pane-* hash, a search hit, openSettingsPane), so the pane's buttons always
// have their functions by the time they can be pressed. cameras-ha.js serves
// two panes: the camera tools live on Connections and the Home Assistant
// helpers on its own pane.
const PANE_LAZY_SCRIPTS = {
  'pane-start-page': 'deck-editor.js',
  'pane-printing': 'label-designer.js',
  'pane-connections': 'cameras-ha.js',
  'pane-home-assistant': 'cameras-ha.js',
};

(function init() {
  // Keep the Stream Deck sub-pane from lingering: it has no pill of its own
  // (it is reached through the Start Page pill's toggle), so clear it whenever
  // any other pane opens. Attached before the hash activation below so the very
  // first show (which can fire without a transition while the menu is still
  // hidden) is caught.
  document.querySelectorAll('.side-menu [data-bs-toggle="pill"]').forEach(p => {
    p.addEventListener('shown.bs.tab', () => {
      const lazy = PANE_LAZY_SCRIPTS[(p.getAttribute('data-bs-target') || '').slice(1)];
      if (lazy) loadPaneScript(lazy);
      if (p.id !== 'pill-deckstart') {
        const deck = document.getElementById('pane-streamdeck');
        if (deck) deck.classList.remove('active', 'show');
      }
      // Keep the URL hash on the open pane (FoodAssistant-wcc4). Several saves
      // reload the page (theme, display, background, start page, navigation);
      // without a hash the reload landed back on the Overview pane. With the
      // hash always current, the activation below reopens the same pane after
      // any reload. replaceState avoids piling history entries and page jumps.
      // A raw #pane-streamdeck hash is kept while its host pill activates so
      // the deck-editor bookmark below still lands on the deck.
      const target = p.getAttribute('data-bs-target') || '';
      if (target.startsWith('#pane-')
          && !(p.id === 'pill-deckstart' && window.location.hash === '#pane-streamdeck')
          && window.location.hash !== target) {
        // Spell the path out (FoodAssistant-6upk). A bare "#pane-x" is a
        // relative URL, so replaceState resolves it against this page's
        // <base href="<ingress path>/"> and rewrites the address to the site
        // root. The saves that reload (theme, display, background) then came
        // back on the home page instead of the pane the user was editing.
        const here = window.location.pathname + window.location.search;
        try { history.replaceState(null, '', here + target); } catch (e) { }
      }
    });
  });
  // Opening the Start Page pill programmatically (a hash or a
  // search hit skips its onclick) still initializes the right sub-area; a raw
  // #pane-streamdeck hash lands on the deck editor.
  const _dsPill = document.getElementById('pill-deckstart');
  if (_dsPill) _dsPill.addEventListener('shown.bs.tab', () =>
    loadPaneScript('deck-editor.js', () =>
      showDeckStart(window.location.hash === '#pane-streamdeck' ? 'deck' : 'start')));

  // Activate the pane a #pane-* hash asks for, then reveal the content, so a
  // later failure in any optional init step cannot leave the page blank.
  // Renamed panes resolve through PANE_HASH_ALIASES first; with one grouped
  // menu there is no menu to switch, so the default active pane (Overview, the
  // landing) stands unless a hash names another.
  try {
    var hash0 = _resolvePaneHash(window.location.hash);
    var hashBtn0 = (hash0 && hash0.startsWith('#pane-'))
      ? document.querySelector('.side-menu [data-bs-target="' + hash0 + '"]') : null;
    if (hashBtn0) {
      try { bootstrap.Tab.getOrCreateInstance(hashBtn0).show(); }
      catch (e) { hashBtn0.click(); }
    }
  } catch (e) { }
  _revealMenu();

  // Each initializer below serves its own card and none depends on the ones
  // after it, so run them independently: a throw in one (an element missing
  // on the first-run wizard page, say) must not silence the rest. The
  // wizard's "Continue with Google" button was once hidden exactly this way,
  // by an earlier step failing before _initCloudMeta() ran.
  var _step = function (fn) { try { fn(); } catch (e) { } };
  _step(showProvider);
  _step(showRecipeSource);
  _step(scannerTypeChanged);
  _step(renderNavEditor);
  if (!IS_SATELLITE) {
    _step(tunnelModeChanged);
    _step(_initTunnelStatus);
  }
  // Surface an available update as soon as Settings opens (Pi appliance or
  // server), so the card shows new software is ready without the user pressing
  // anything. Runs wherever the availability line exists; a satellite has no
  // such control.
  if (typeof checkSatelliteUpdate === 'function' && document.getElementById('update-avail')) {
    checkSatelliteUpdate(null);
  }
  // Reflect the saved debug-logging state in its toggle.
  if (typeof _loadLoggingState === 'function') _loadLoggingState();
  // Reflect this device's on-screen-events choice in its selector.
  if (typeof _haInitDeviceEvents === 'function') _haInitDeviceEvents();
  // Show current AI token usage against any budget.
  if (typeof _loadAiUsage === 'function') _loadAiUsage();
  // Forager link state and quota, when this install is linked.
  if (typeof _loadCloudStatus === 'function') _loadCloudStatus();
  // Forager remote-access card, when linked on a Pi appliance.
  if (typeof _loadTunnelStatus === 'function') _loadTunnelStatus();
  // Forager sign-in extras: reveal "Continue with Google" when the cloud
  // offers it, and surface a ?cloud_error= message from a sign-in bounce.
  if (typeof _initCloudMeta === 'function') _initCloudMeta();
  if (typeof _showCloudReturnNotice === 'function') _showCloudReturnNotice();

  // Settings form only: update auth hint on load
  if (IS_CONFIGURED) toggleAuthRequired();

  // If we arrived via a #pane-* hash, scroll it into view (the menu and pane
  // were already selected at the top of init(); a #pane-streamdeck bookmark
  // flips to the deck editor via the pill's shown handler above).
  var hash = _resolvePaneHash(window.location.hash);
  if (hash && hash.startsWith('#pane-')) {
    setTimeout(function() {
      var el = document.getElementById(hash.slice(1));
      if (el) el.scrollIntoView({behavior: 'smooth', block: 'start'});
    }, 120);
  }
})();

document.addEventListener('DOMContentLoaded', initAiModelPickers);
document.addEventListener('DOMContentLoaded', checkApStatus);
document.addEventListener('DOMContentLoaded', loadApConfig);
document.addEventListener('DOMContentLoaded', loadHardwareDetect);
document.addEventListener('DOMContentLoaded', _updateGrocyOpenLink);
document.addEventListener('DOMContentLoaded', _initSyncTimes);
document.addEventListener('DOMContentLoaded', function () {
  const owns = document.getElementById('appliance_stand_mixer');
  if (owns) owns.addEventListener('change', syncStandMixerAttachments);
  syncStandMixerAttachments();
});

// Turn every info() icon into a Bootstrap tooltip so long help text collapses
// into a hover/tap popup instead of stretching a pane. Safe to call again after
// injecting new markup (it skips already-initialised icons).
function initTooltips(root) {
  if (!window.bootstrap || !bootstrap.Tooltip) return;
  (root || document).querySelectorAll('[data-bs-toggle="tooltip"]').forEach(el => {
    if (!bootstrap.Tooltip.getInstance(el)) new bootstrap.Tooltip(el);
  });
}
document.addEventListener('DOMContentLoaded', () => initTooltips());
