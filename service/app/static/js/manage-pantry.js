// Manage Pantry (/ui/add) page logic. Lives in a static file, not inline in
// add.html, so the kiosk browser caches it (immutable, ?v= busted) and reuses
// its compiled bytecode across reloads instead of re-parsing ~28KB of inline
// script on every visit; the HTML the server renders and gzips per request
// shrinks by the same amount. Loaded as a classic script at the end of <body>,
// exactly where the inline version sat, so execution order and the globals the
// page's onclick= handlers use are unchanged.
//
// Server-rendered flags ride in on the #manage-pantry-config div: this file
// must stay template-free.
var _mpConfig = (document.getElementById('manage-pantry-config') || {}).dataset || {};
const cameraScanner = PR.cameraBarcodeScanner;
let pendingFile = null;
let queue = [];   // array of item objects
// Scanned items wait here, in the page only, until they are imported. The
// kiosk's return-to-home timer checks this and stays put while any are left.
(window.PRUnsaved = window.PRUnsaved || []).push(() => queue.length > 0);

// Items whose best-by date was typed by hand in the review list. Kept apart
// from the items themselves, which are sent to the server as they are.
const _handDated = new WeakSet();

// A queued item's size as its box shows it: "64 Ounce" from a photo, or the
// text typed into the box.
function queueSize(item) {
  if (item.package_size == null || item.package_size === '') return '';
  return item.package_unit ? `${item.package_size} ${item.package_unit}` : String(item.package_size);
}

// A field edited in the review list writes straight back to its queue item.
// `el` is the box itself, passed for Qty so a bad entry can be put back.
function setQueueField(i, field, value, el) {
  const item = queue[i];
  if (!item) return;
  if (field === 'quantity') {
    // A blanked box parses to NaN, which goes to the server as null and gets
    // the whole batch refused. Keep the amount the line had and show it again.
    const n = parseFloat(value);
    if (!Number.isFinite(n) || n <= 0) {
      if (el) el.value = item.quantity;
      return;
    }
    item.quantity = n;
  } else if (field === 'best_by_date') {
    item.best_by_date = value || null;
    // A date typed here is the person's own: no estimate badge, and a later
    // storage change may extend it but never shortens it.
    item.best_by_source = null;
    if (value) _handDated.add(item); else _handDated.delete(item);
  } else if (field === 'storage_type') {
    // Picking an area replaces the product's own place (a Lazy Susan).
    if (value === 'home') return;
    const from = item.storage_type;
    item.storage_type = value;
    item.home_location_id = null;
    item.home_location = null;
    if (from !== value) followStorage(i, item, from);
  } else if (field === 'size') {
    // Typed text goes to the server as it is, which reads it ("64 oz").
    item.package_size = value.trim() || null;
    item.package_unit = null;
  } else item[field] = value;
}

// The date was estimated for the storage the scan guessed. When the storage
// is changed here, ask for the date the new area's shelf-life rule gives, so
// chicken moved to Frozen does not keep its fridge date.
async function followStorage(i, item, from) {
  try {
    const r = await fetch('analyze/best-by', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        name: item.name || '', category: item.category || '',
        from_storage: from || '', to_storage: item.storage_type || '',
        best_by_date: item.best_by_date || null, hand_set: _handDated.has(item),
      }),
    });
    if (!r.ok) return;
    const answer = await r.json();
    // Only if the row still shows this item in this storage.
    if (!answer.best_by_date || queue[i] !== item) return;
    item.best_by_date = answer.best_by_date;
    item.best_by_source = 'default';
    _handDated.delete(item);
    const dateEl = document.getElementById('queue-date-' + i);
    if (dateEl) {
      dateEl.value = answer.best_by_date;
      dateEl.classList.add('field-saved');
      setTimeout(() => dateEl.classList.remove('field-saved'), 800);
    }
  } catch (e) { /* the date stays as it was */ }
}
// A typed size, read by the server: {package_size, package_unit, size} or
// {error}. Unreachable, the text goes through as it is and import reads it.
async function readSize(typed) {
  const text = (typed || '').trim();
  if (!text) return { package_size: null, package_unit: null, size: '' };
  try {
    const r = await fetch('inventory/size?text=' + encodeURIComponent(text));
    const body = await r.json();
    if (r.status === 422) return { error: body.detail || 'That is not a size.' };
    if (r.ok) return body;
  } catch (e) { /* offline: fall through */ }
  return { package_size: text, package_unit: null, size: text };
}

// Marks a size box as unreadable (message) or fine (null).
function markSize(box, message) {
  box.classList.toggle('is-invalid', !!message);
  if (message) box.setAttribute('aria-invalid', 'true'); else box.removeAttribute('aria-invalid');
  const hint = box.parentElement && box.parentElement.querySelector('.invalid-feedback');
  if (hint) hint.textContent = message || '';
}

// A size typed into a queued item's box is checked right away, so one the
// server cannot read is marked in its box rather than lost at import.
async function setQueueSize(i, box) {
  const item = queue[i];
  if (!item) return;
  const read = await readSize(box.value);
  if (read.error) {
    item.package_size = null;
    item.package_unit = null;
    markSize(box, read.error);
    return;
  }
  item.package_size = read.package_size;
  item.package_unit = read.package_unit;
  box.value = read.size;
  markSize(box, null);
}

// Whether label printing is turned on (FoodAssistant-fb8x). Gates the
// "Print labels for this batch" affordance shown after an import.
const PRINTING_ENABLED = _mpConfig.printing === '1';

// ------------------------------------------------------------------ modes --
// The four mode tabs ARE the shared scanner mode (pending/scanner-mode): the
// same mode routes a USB scanner's scans on every device and shows on the
// Stream Deck's mode key. Picking a tab POSTs the mode; the page also polls
// so a mode changed from the deck (or another screen) moves the tab here.
const MODES = ['inventory', 'consume', 'shopping', 'audit'];
const MODE_LABELS = {
  inventory: 'Stock up', consume: 'Use stock',
  shopping: 'Shopping list', audit: 'Audit stock',
};
let currentMode = 'inventory';

// The status line of the pane currently showing, so camera and scan feedback
// lands where the user is looking whatever the mode.
const SCAN_STATUS_IDS = {
  inventory: 'barcode-status', consume: 'consume-status',
  shopping: 'shopping-status', audit: 'audit-scan-status',
};
function scanStatusId() {
  return SCAN_STATUS_IDS[currentMode] || 'barcode-status';
}

// The camera card is authored inside the Stock up pane, but every mode scans
// (a phone has no other scanner), so it follows the active pane: back to its
// own slot for Stock up, top of the pane otherwise. Stop a running camera
// before changing what its scans do.
let cameraHome = null;
function placeCameraCard(mode) {
  const card = document.getElementById('camera-scan-card');
  if (!card) return;
  if (!cameraHome) cameraHome = { parent: card.parentNode, next: card.nextSibling };
  const target = mode === 'inventory' ? cameraHome.parent
    : document.getElementById('mode-pane-' + mode);
  if (!target || card.parentNode === target) return;
  cameraScanner.stop();
  if (mode === 'inventory') {
    card.classList.remove('mb-3');
    target.insertBefore(card, cameraHome.next);
  } else {
    card.classList.add('mb-3');
    target.insertBefore(card, target.firstChild);
  }
}

function applyMode(mode) {
  if (!MODES.includes(mode)) mode = 'inventory';
  const changed = mode !== currentMode;
  currentMode = mode;
  MODES.forEach(m => {
    const tab = document.getElementById('mode-tab-' + m);
    const pane = document.getElementById('mode-pane-' + m);
    if (tab) {
      tab.classList.toggle('active', m === mode);
      tab.setAttribute('aria-checked', m === mode ? 'true' : 'false');
    }
    if (pane) pane.classList.toggle('d-none', m !== mode);
  });
  placeCameraCard(mode);
  // Bounce the tile that just became active so a mode change (from a NeoKey,
  // the deck, or a tap) is unmistakable on the panel; restart the animation if
  // one is mid-flight so rapid presses each register.
  if (changed) {
    const active = document.getElementById('mode-tab-' + mode);
    if (active) {
      active.classList.remove('mode-bounce');
      void active.offsetWidth;
      active.classList.add('mode-bounce');
    }
  }
  const liveMode = document.getElementById('scanner-live-mode');
  if (liveMode) liveMode.textContent = MODE_LABELS[mode] || mode;
  if (mode === 'audit') refreshAuditSummary();
}

// A NeoKey press while already on this page fires a navigate event that does
// not reload us (same page); ha-events.js turns that into a 'pr-nav-signal' so
// we resync the mode and bounce the tile right away instead of waiting for the
// slower shared-loop reconcile.
window.addEventListener('pr-nav-signal', function () { refreshMode(); });

async function selectMode(mode) {
  const previous = currentMode;
  applyMode(mode);   // switch instantly; the POST confirms
  try {
    const r = await fetch('pending/scanner-mode', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ mode }),
    });
    if (r.ok) {
      const state = await r.json();
      if (state.mode && state.mode !== currentMode) applyMode(state.mode);
    } else {
      // The server refused, so it is still in the old mode and a scan now
      // would be handled there. Show that mode again at once, with the reason.
      const why = await prErrText(r);
      if (currentMode === mode) applyMode(previous);
      showStatus(scanStatusId(), 'Could not switch mode. ' + PR.esc(why), 'warning');
    }
  } catch (e) { /* offline: the poll will reconcile */ }
}

// The repeating polls on this page go through PR.poller (lib/dom.js): a slow
// answer never stacks a second request, each request has a deadline, and it
// is dropped when the page is left.
let _modeTick = null;
function refreshMode() {
  if (!_modeTick) _modeTick = PR.poller(fetchMode);
  return _modeTick();
}

async function fetchMode(signal) {
  try {
    const r = await fetch('pending/scanner-mode', { signal });
    if (!r.ok) return;
    const state = await r.json();
    if (state.mode && state.mode !== currentMode) applyMode(state.mode);
  } catch (e) { /* ignore */ }
}

// Prefer the consolidated kiosk poll so a mode changed from the deck or another
// screen moves the tab here; fall back to the dedicated 5s scanner-mode poll
// without the shared loop. Picking a tab still POSTs pending/scanner-mode above.
if (window.PRKioskStatus) {
  window.PRKioskStatus.subscribe((s) => {
    if (s && s.scanner_mode && s.scanner_mode.mode && s.scanner_mode.mode !== currentMode) {
      applyMode(s.scanner_mode.mode);
    }
  }, { interval: 5000, wants: ['scanner_mode'] });
} else {
  refreshMode();
  // The focus/visibility hooks below already resync a returning tab, so the
  // steady poll can skip hidden tabs entirely.
  setInterval(() => { if (!document.hidden) refreshMode(); }, 5000);
  window.addEventListener('focus', refreshMode);
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden) refreshMode();
  });
}

// --------------------------------------------------------- scan session ----
// While this page is open it holds the scan session alive with a heartbeat, so
// a serial (UART) scanner reads continuously (the host reader watches
// scan_active in /gadgets/config). The ping fires on mount and every ~10s;
// closing the page stops the pings and the session expires on its own, which
// is what turns the scanner off. A confirmed-active heartbeat reveals the
// "Scanner live" banner so the user can see scanning is running.
// The public demo refuses every change, this heartbeat included, so it never
// starts there.
let scanPingStopped = document.documentElement.dataset.demo === '1';
let _pingTick = null;
function pingScanSession() {
  if (!_pingTick) _pingTick = PR.poller(sendScanPing);
  return _pingTick();
}

async function sendScanPing(signal) {
  if (document.hidden || scanPingStopped) return;
  try {
    const r = await fetch('pending/scan-session/ping', { method: 'POST', signal });
    if (!r.ok) {
      // The public demo refuses every change, this heartbeat included, and
      // will refuse it every time: stop asking instead of every 10 seconds.
      if (r.status === 403) {
        const body = await r.json().catch(() => ({}));
        if (body && body.error === 'demo_read_only') scanPingStopped = true;
      }
      return;
    }
    const s = await r.json();
    const banner = document.getElementById('scanner-live-banner');
    if (banner) banner.classList.toggle('d-none', !s.active);
  } catch (e) { /* offline: the next ping retries; the session lapses meanwhile */ }
}
pingScanSession();
setInterval(pingScanSession, 10000);
window.addEventListener('focus', pingScanSession);
document.addEventListener('visibilitychange', () => {
  if (!document.hidden) pingScanSession();
});

// ---------------------------------------------------------- live scans -----
// Fast-ack scanning (FoodAssistant-x61t): an inventory scan is stored instantly
// as a placeholder and the name is looked up in the background. Each scan
// appends a row here reading "Saved, looking up...", and a short poll of the
// Pending list updates the row in place to the product name once enrichment
// lands. No reload, so a continuous scan just keeps stacking rows.
const liveScans = new Map();   // pending id -> {barcode, name, enriching}
let _enrichTimer = null;

function renderLiveScans() {
  const list = document.getElementById('scan-live-list');
  if (!list) return;
  if (liveScans.size === 0) { list.classList.add('d-none'); list.innerHTML = ''; return; }
  list.classList.remove('d-none');
  // Newest first, capped so a long session does not grow without bound.
  const rows = Array.from(liveScans.entries()).reverse().slice(0, 12);
  list.innerHTML = rows.map(([id, s]) => {
    const body = s.enriching
      ? `<span class="spinner-border spinner-border-sm me-1"></span>Saved, looking up… <span class="text-muted">(${PR.esc(s.barcode)})</span>`
      : (s.failed
          ? `<i class="bi bi-question-circle text-warning me-1"></i>Saved as <strong>${PR.esc(s.name)}</strong> <span class="text-muted">(fix on Pending)</span>`
          : `<i class="bi bi-check-circle text-success me-1"></i><strong>${PR.esc(s.name)}</strong>`);
    return `<li class="list-group-item py-1 px-0 small bg-transparent">${body}</li>`;
  }).join('');
}

function trackLiveScan(item, enriching) {
  if (!item || item.id == null) return;
  liveScans.set(item.id, {
    barcode: item.barcode || '',
    name: item.name || '',
    enriching: !!enriching,
    failed: !!item.lookup_failed,
  });
  renderLiveScans();
  if (enriching) ensureEnrichPoll();
}

function ensureEnrichPoll() {
  if (_enrichTimer) return;
  _enrichTimer = setInterval(pollEnrichingRows, 2000);
}

let _enrichTick = null;
function pollEnrichingRows() {
  if (!_enrichTick) _enrichTick = PR.poller(fetchEnrichingRows);
  return _enrichTick();
}

async function fetchEnrichingRows(signal) {
  const pendingIds = Array.from(liveScans.entries())
    .filter(([, s]) => s.enriching).map(([id]) => id);
  if (pendingIds.length === 0) { clearInterval(_enrichTimer); _enrichTimer = null; return; }
  try {
    const r = await fetch('pending/', { signal });
    if (!r.ok) return;
    const data = await r.json();
    const byId = new Map((data.items || []).map(it => [it.id, it]));
    let changed = false;
    for (const id of pendingIds) {
      const it = byId.get(id);
      const cur = liveScans.get(id);
      if (!it) {
        // The row was deleted (committed or removed) before we saw the name:
        // stop tracking it rather than spinning forever.
        liveScans.delete(id); changed = true; continue;
      }
      if (!it.enriching) {
        cur.name = it.name; cur.enriching = false; cur.failed = !!it.lookup_failed;
        queueLookupToast(cur);
        changed = true;
      }
    }
    if (changed) renderLiveScans();
  } catch (e) { /* transient: the next tick retries */ }
}

// -------------------------------------------------------- client adaption --
// A kiosk panel has no camera and no file picker: the USB scanner (or a
// phone via the QR code) is the input there, so the camera-scanner card and
// the Photo/Receipt tab are hidden. Elsewhere, camera controls stay but the
// live-scan button is feature-detected (getUserMedia needs a secure context).
const isKiosk = (() => {
  try { return localStorage.getItem('kioskMode') === 'true'; } catch (e) { return false; }
})();
const hasCamera = !!(navigator.mediaDevices && navigator.mediaDevices.getUserMedia);

document.addEventListener('DOMContentLoaded', () => {
  if (!hasCamera) {
    const b = document.getElementById('startScanBtn');
    if (b) b.classList.add('d-none');
  }
  if (isKiosk) {
    const card = document.getElementById('camera-scan-card');
    if (card) card.classList.add('d-none');
    const photoTab = document.getElementById('photoTabItem');
    if (photoTab) photoTab.classList.add('d-none');
    const hint = document.getElementById('kiosk-scan-hint');
    if (hint) hint.classList.remove('d-none');
  }
});

// ------------------------------------------------------------------- scan --
// One entry point for every barcode on this page (manual fields, wedge
// bursts, camera decodes). The server routes the scan by the shared mode;
// the response's status tells us which pane's feedback to update, so a scan
// that raced a mode change still lands its message somewhere sensible.
// Resolves false when the scan never reached the server or it answered with an
// error, so a typed code can be put back in its box (see scanFromBox).
async function submitScan(code) {
  code = (code || '').trim();
  if (!code) return true;
  const statusId = scanStatusId();
  const statusEl = document.getElementById(statusId);
  if (statusEl) showStatus(statusId, '<span class="spinner-border spinner-border-sm me-1"></span>Working...', 'info');
  let result;
  try {
    const r = await fetch('pending/scan', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ barcode: code, quantity: 1, source: 'scanner' }),
    });
    if (!r.ok) {
      const err = await r.json().catch(() => ({}));
      if (statusEl) showStatus(statusId, `Error: ${PR.esc(err.detail || r.statusText)}`, 'warning');
      return false;
    }
    result = await r.json();
  } catch (e) {
    if (statusEl) showStatus(statusId, 'Scan failed: ' + PR.esc(String(e)), 'danger');
    return false;
  }
  handleScanResult(code, result);
  return true;
}

function handleScanResult(code, result) {
  // A grocycode label scan consumes in ANY mode, so its feedback targets the
  // pane the user is actually looking at, not just the consume pane.
  const paneStatusId = scanStatusId();
  switch (result.status) {
    case 'queued':
    case 'merged':
      showInventoryResult(result);
      break;
    case 'consumed':
      showStatus(result.message ? paneStatusId : 'consume-status',
        result.message ? PR.esc(result.message)
          : `Consumed <strong>${PR.esc(result.name || code)}</strong> (1 off stock)`, 'success');
      if (result.log_offer) offerLogAsEaten(result.log_offer);
      addRecent('consume-recent', `<i class="bi bi-check-circle text-success me-1"></i>${PR.esc(result.name || code)}`);
      break;
    case 'consume_failed':
      if (result.confirm && result.suggestion) {
        offerLinkAndConsume(paneStatusId, result);
        break;
      }
      showStatus(paneStatusId,
        `Could not consume <strong>${PR.esc(result.name || code)}</strong>: ${PR.esc(result.error || 'unknown barcode or no stock')}`, 'warning');
      break;
    case 'shopping_added':
      showStatus('shopping-status', `Added <strong>${PR.esc(result.name || code)}</strong> to the shopping list`, 'success');
      addRecent('shopping-recent', `<i class="bi bi-cart-plus text-success me-1"></i>${PR.esc(result.name || code)}`);
      break;
    case 'shopping_failed':
      showStatus('shopping-status', `Could not add <strong>${PR.esc(result.name || code)}</strong>: ${PR.esc(result.error || '')}`, 'warning');
      break;
    case 'matched':
      showStatus('audit-scan-status', `<strong>${PR.esc(result.name || code)}</strong> matched (count ${result.count})`, 'success');
      refreshAuditSummary();
      break;
    case 'unexpected':
      showStatus('audit-scan-status', `<strong>${PR.esc(result.name || code)}</strong> is not expected at this location (count ${result.count})`, 'warning');
      refreshAuditSummary();
      break;
    case 'no_audit_session':
      showStatus('audit-scan-status', 'No audit in progress. Pick a location first.', 'warning');
      refreshAuditSummary();
      break;
    case 'rejected':
      showStatus(scanStatusId(), 'That scan looked like several barcodes run together; try again.', 'warning');
      break;
    default:
      showInventoryResult(result);
  }
}

// A use-up scan of a barcode no product carries yet (FoodAssistant-um1zc).
// The server only suggests the product whose name matches, so nothing comes
// off stock until the cook confirms; the confirm links the barcode, so the
// next scan of the same item goes straight through. Built as DOM so the
// product name never lands inside an attribute.
function offerLinkAndConsume(statusId, result) {
  const status = document.getElementById(statusId);
  if (!status) return;
  const name = result.suggestion.name || result.barcode;
  cameraScanner.showToast('Close the camera to review the suggested product. Nothing has been used up yet.', 'warning');
  status.innerHTML = '';
  const box = document.createElement('div');
  box.className = 'alert alert-warning py-2 px-2 mb-0 small';
  const msg = document.createElement('div');
  msg.innerHTML = `This barcode is not linked to anything in your pantry yet. `
    + `Link it to <strong>${PR.esc(name)}</strong> and use one up?`;
  const row = document.createElement('div');
  row.className = 'mt-2 d-flex gap-2 flex-wrap';
  const yes = document.createElement('button');
  yes.type = 'button';
  yes.className = 'btn btn-sm btn-warning';
  yes.dataset.action = 'consume-link';
  yes.innerHTML = '<i class="bi bi-link-45deg me-1"></i>Link and use up';
  const no = document.createElement('button');
  no.type = 'button';
  no.className = 'btn btn-sm btn-outline-secondary';
  no.textContent = 'Not this one';
  row.appendChild(yes);
  row.appendChild(no);
  box.appendChild(msg);
  box.appendChild(row);
  status.appendChild(box);
  no.addEventListener('click', () => {
    showStatus(statusId, 'Nothing was used up.', 'secondary');
  });
  yes.addEventListener('click', async () => {
    yes.disabled = true; no.disabled = true;
    let reply;
    try {
      const r = await fetch(result.confirm.url || 'pending/consume-link', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({
          barcode: result.confirm.barcode,
          product_id: result.confirm.product_id,
          quantity: result.confirm.quantity || 1,
        }),
      });
      reply = await readJson(r);
    } catch (e) {
      yes.disabled = false; no.disabled = false;
      showStatus(statusId, 'Could not link it: ' + PR.esc(String(e.message || e)), 'warning');
      return;
    }
    if (reply.status === 'consumed') {
      showStatus(statusId, `Linked and consumed <strong>${PR.esc(reply.name || name)}</strong> (1 off stock)`, 'success');
      if (reply.log_offer) offerLogAsEaten(reply.log_offer);
      addRecent('consume-recent', `<i class="bi bi-check-circle text-success me-1"></i>${PR.esc(reply.name || name)}`);
    } else {
      showStatus(statusId, `Could not consume <strong>${PR.esc(reply.name || name)}</strong>: ${PR.esc(reply.error || 'no stock')}`, 'warning');
    }
  });
}

// One-tap calorie logging after a use-up scan (FoodAssistant-4mi3): when the
// consume reply carries the product's real calorie data, offer to add it to
// the nutrition journal. No data means no button; nothing is ever guessed.
// The button is built as DOM (listener holds the offer), so a product name
// never lands inside an onclick attribute.
function offerLogAsEaten(offer) {
  const status = document.getElementById('consume-status');
  if (!status || !offer || offer.calories == null) return;
  const wrap = document.createElement('div');
  wrap.className = 'mt-2';
  const btn = document.createElement('button');
  btn.type = 'button';
  btn.className = 'btn btn-sm btn-outline-success';
  btn.innerHTML = `<i class="bi bi-heart-pulse me-1"></i>Log as eaten: ${Math.round(offer.calories)} kcal`
    + (offer.basis ? ` <span class="text-secondary">(${PR.esc(offer.basis)})</span>` : '');
  btn.title = `Add ${offer.name} to today's nutrition journal`;
  btn.addEventListener('click', async () => {
    btn.disabled = true;
    try {
      const r = await fetch('nutrition/log', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({
          name: offer.name, servings: 1, calories: offer.calories,
          protein: offer.protein, carbs: offer.carbs, fat: offer.fat,
          source: 'barcode',
        }),
      });
      await readJson(r);
      wrap.innerHTML = `<span class="text-success small"><i class="bi bi-check2-circle me-1"></i>`
        + `${PR.esc(offer.name)} added to today's journal.</span>`;
    } catch (e) {
      // Keep the button so the tap can be retried; say why it failed beside it.
      btn.disabled = false;
      note.innerHTML = `<span class="text-warning small ms-2">Could not log it: ${PR.esc(String(e.message || e))}</span>`;
    }
  });
  const note = document.createElement('span');
  wrap.appendChild(btn);
  wrap.appendChild(note);
  status.appendChild(wrap);
}

function addRecent(listId, html) {
  const list = document.getElementById(listId);
  if (!list) return;
  list.classList.remove('d-none');
  const li = document.createElement('li');
  li.className = 'list-group-item py-1 px-0 small bg-transparent';
  li.innerHTML = html;
  list.insertBefore(li, list.firstChild);
  while (list.children.length > 8) list.removeChild(list.lastChild);
}

var _barcodeSavedCount = 0;

// Pull the current pending count and update the navbar badge.
function refreshPendingBadge() {
  fetch('pending/count').then(r => r.json()).then(d => {
    const b = document.getElementById('pending-nav-badge');
    if (b && d.count > 0) { b.textContent = d.count; b.classList.remove('d-none'); }
  }).catch(() => {});
}

function showInventoryResult(result) {
  const item = result.item || {};
  const name = item.name || '';
  const merged = result.status === 'merged';
  // A fast-acked new scan is still resolving its name in the background, so the
  // status line says so honestly instead of flashing the "Unknown (...)"
  // placeholder; the live list row fills in the name when the lookup lands.
  const enriching = !!(result.enriching || item.enriching);
  showStatus('barcode-status',
    enriching ? `<span class="spinner-border spinner-border-sm me-1"></span>Saved <strong>${PR.esc(item.barcode || '')}</strong>, looking up…`
      + (merged ? ' (quantity increased)' : '')
    : merged ? `<strong>${PR.esc(name)}</strong> (quantity bumped, already pending)`
             : `Saved: <strong>${PR.esc(name)}</strong>`,
    'success', enriching ? 'Barcode saved' : undefined);
  if (!merged || enriching) trackLiveScan(item, enriching);
  _barcodeSavedCount++;
  const badge = document.getElementById('barcode-saved-badge');
  const wrap = document.getElementById('barcode-saved-count');
  if (badge) badge.textContent = _barcodeSavedCount;
  if (wrap) wrap.classList.remove('d-none');
  refreshPendingBadge();
}

// Send the code typed into a scan box. The box is cleared right away so the
// next scan starts clean, but a scan that failed puts the code back (unless
// something new has been typed since), so it does not have to be typed again.
// The restored code is selected: a handheld scanner types straight into the
// box, and its next scan must replace the old code, not run on after it.
async function scanFromBox(inputId) {
  const input = document.getElementById(inputId);
  if (!input) return;
  const code = input.value.trim();
  if (!code) return;
  input.value = '';
  const sent = await submitScan(code);
  if (!sent && input.value === '') {
    input.value = code;
    if (document.activeElement === input) input.select();
  }
}

function lookupBarcode() { return scanFromBox('barcodeInput'); }

function consumeScan() { return scanFromBox('consumeInput'); }

function shoppingScan() { return scanFromBox('shoppingBarcodeInput'); }

function auditScan() { return scanFromBox('auditInput'); }

// ------------------------------------------------------- shopping by name --
// As you type, offer matching item names in a datalist: your Grocy product
// names, or Mealie food names on a Mealie-backed list. This is a convenience
// only: the input stays a plain text box, so a slow or failed fetch just
// means no suggestions and free text still adds exactly as before.
let _shoppingSuggestTimer = null;
function shoppingSuggest(value) {
  const q = (value || '').trim();
  if (_shoppingSuggestTimer) clearTimeout(_shoppingSuggestTimer);
  const list = document.getElementById('shoppingNameSuggestions');
  if (!list) return;
  if (q.length < 2) { list.innerHTML = ''; return; }
  _shoppingSuggestTimer = setTimeout(async () => {
    try {
      const r = await fetch('mealie/foods/suggest?q=' + encodeURIComponent(q));
      if (!r.ok) return;
      const data = await r.json();
      const names = (data && data.suggestions) || [];
      list.innerHTML = names.map(n => `<option value="${PR.esc(n)}"></option>`).join('');
    } catch (e) { /* fail soft: leave the input a plain text box */ }
  }, 250);
}

// Quick-add a named item straight to the default shopping list, the
// same list a shopping-mode scan lands on.
async function addShoppingByName() {
  const input = document.getElementById('shoppingNameInput');
  if (!input) return;
  const note = input.value.trim();
  if (!note) return;
  showStatus('shopping-status', '<span class="spinner-border spinner-border-sm me-1"></span>Adding...', 'info');
  try {
    const lr = await fetch('mealie/shopping');
    if (!lr.ok) throw new Error('shopping list unavailable');
    const data = await lr.json();
    // An outage arrives as an honest error field; show that rather than
    // claiming there is no list (FoodAssistant-2cmm).
    if (data.error) throw new Error(data.error);
    const listId = data.list && data.list.id;
    if (!listId) throw new Error('no shopping list yet');
    const r = await fetch('mealie/shopping/items', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ list_id: listId, note }),
    });
    if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || r.statusText);
    showStatus('shopping-status', `Added <strong>${PR.esc(note)}</strong> to the shopping list`, 'success');
    addRecent('shopping-recent', `<i class="bi bi-cart-plus text-success me-1"></i>${PR.esc(note)}`);
    input.value = '';
  } catch (e) {
    showStatus('shopping-status', 'Could not add item: ' + PR.esc(String(e.message || e)), 'warning');
  }
}

// ------------------------------------------------------------ audit state --
// The Audit tab is a front door to the existing audit flow: it shows whether
// a count is running (and where) and hands off to /ui/audit for the location
// pick and the full matched/missing/unexpected view.
async function refreshAuditSummary() {
  const inactive = document.getElementById('audit-inactive');
  const active = document.getElementById('audit-active');
  if (!inactive || !active) return;
  let s = { active: false };
  try {
    const r = await fetch('audit/status');
    if (r.ok) s = await r.json();
  } catch (e) { /* leave inactive */ }
  inactive.classList.toggle('d-none', !!s.active);
  active.classList.toggle('d-none', !s.active);
  if (s.active) {
    document.getElementById('audit-location').textContent = s.location || '';
    const c = s.counts || {};
    document.getElementById('audit-counts').textContent =
      `${c.seen || 0} of ${c.expected || 0} seen, ${c.missing || 0} missing, ${c.unexpected || 0} unexpected`;
  }
}

// ------------------------------------------------------- keyboard wedge ----
// Global keyboard-wedge capture. USB and Bluetooth HID barcode scanners type
// the code as a fast burst of keystrokes ending in Enter. Capture that burst
// anywhere on this page (not just when a field is focused) and route it
// through submitScan, so the scan follows the active mode tab. Only a rapid
// burst is treated as a scan, so ordinary typing is never hijacked.
(function () {
  var buf = '';
  var last = 0;
  var GAP_MS = 50;   // real keystrokes are slower than a scanner's output
  document.addEventListener('keydown', function (e) {
    if (e.ctrlKey || e.altKey || e.metaKey) return;
    var ae = document.activeElement;
    var inField = ae && (ae.tagName === 'INPUT' || ae.tagName === 'TEXTAREA' || ae.tagName === 'SELECT');
    var now = Date.now();
    if (now - last > GAP_MS) buf = '';   // a gap starts a fresh burst
    last = now;
    if (e.key === 'Enter') {
      if (!inField && buf.length >= 6) {
        submitScan(buf);
        e.preventDefault();
      }
      buf = '';
      return;
    }
    if (e.key.length === 1) buf += e.key;
  });
})();

async function decodeBarcodePhoto(input) {
  const file = input.files[0];
  if (!file) return;
  input.value = '';
  showStatus(scanStatusId(), '<span class="spinner-border spinner-border-sm me-1"></span>Decoding barcode...', 'info');
  try {
    await cameraScanner.loadDecoder();
    // Same format hints as the live scanner: fewer formats to try means a
    // better hit rate on a soft or glary photo (FoodAssistant-fvuy).
    const decoder = new Html5Qrcode("reader", {
      formatsToSupport: [
        Html5QrcodeSupportedFormats.EAN_13, Html5QrcodeSupportedFormats.EAN_8,
        Html5QrcodeSupportedFormats.UPC_A, Html5QrcodeSupportedFormats.UPC_E,
        Html5QrcodeSupportedFormats.CODE_128, Html5QrcodeSupportedFormats.CODE_39,
        Html5QrcodeSupportedFormats.QR_CODE,
      ],
      verbose: false,
    });
    const result = await decoder.scanFileV2(file, /* showImage */ false);
    await submitScan(result.decodedText);
  } catch(e) {
    showStatus(scanStatusId(),
      'No barcode found in photo. Get closer, fill the frame with the barcode, and avoid glare.', 'warning');
  }
}

function startScanner() {
  return cameraScanner.start({
    title: 'Camera Scanner · ' + MODE_LABELS[currentMode],
    onScan: submitScan,
    onError: (message, type) => showStatus(scanStatusId(), PR.esc(message)
      + (type === 'warning' ? ' Use the barcode box or a scanner instead.' : ''), type),
  });
}

function queueLookupToast(scan) {
  cameraScanner.queueResult(
    `<div>Barcode <strong>${PR.esc(scan.barcode)}</strong></div>`
      + (scan.failed ? 'Could not identify this product. The scan is still saved in Pending.'
                     : `<strong>${PR.esc(scan.name)}</strong>`),
    scan.failed ? 'warning' : 'success',
    scan.failed ? 'Lookup failed · earlier scan' : 'Product found · earlier scan');
}

// Photo Upload
// The photo drop zone lights up while a file is dragged over it.
function photoDragOver(e, zone) {
  e.preventDefault();
  zone.style.borderColor = '#0d6efd';
}

function photoDragLeave(zone) {
  zone.style.borderColor = '';
}

function handleDrop(e) {
  e.preventDefault();
  e.currentTarget.style.borderColor = '';
  const file = e.dataTransfer.files[0];
  if (file) setPhotoFile(file);
}

function handleFileSelect(input) {
  if (input.files[0]) setPhotoFile(input.files[0]);
}

function setPhotoFile(file) {
  pendingFile = file;
  const reader = new FileReader();
  reader.onload = e => {
    document.getElementById('preview-img').src = e.target.result;
    document.getElementById('photo-preview').classList.remove('d-none');
  };
  reader.readAsDataURL(file);
  document.getElementById('analyzeBtn').disabled = false;
}

async function analyzePhoto() {
  if (!pendingFile) return;
  const type = document.querySelector('input[name=photoType]:checked').value;
  const endpoint = type === 'receipt' ? 'analyze/receipt' : 'analyze/food';

  const what = type === 'receipt' ? 'receipt' : 'photo';
  showStatus('photo-status', `<span class="spinner-border spinner-border-sm me-1"></span>Analyzing ${what}...`, 'info');
  document.getElementById('analyzeBtn').disabled = true;

  const fd = new FormData();
  fd.append('file', pendingFile);

  try {
    const r = await fetch(endpoint, { method: 'POST', body: fd });
    const result = await readJson(r);
    if (type === 'receipt') {
      // A receipt often has many items and takes a while to review, so save the
      // parsed items straight to Pending. They stay put even if you leave this
      // page, and you review, edit, and import them from the Pending list, the
      // same as a barcode scan (FoodAssistant-dq4j).
      const pr = await fetch('pending/items', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ items: result.items, source: 'receipt' }),
      });
      const saved = await readJson(pr);
      showStatus('photo-status',
        `Saved <strong>${saved.added}</strong> item(s) to <a href="ui/pending">Pending</a>: review and import from there.`,
        'success');
      refreshPendingBadge();
    } else {
      addToQueue(result.items);
      showStatus('photo-status',
        `Found <strong>${result.items.length}</strong> item(s). Added to import queue.`, 'success');
    }
    pendingFile = null;
    document.getElementById('photo-preview').classList.add('d-none');
  } catch(e) {
    showStatus('photo-status', 'Analysis failed: ' + (e && e.message ? e.message : e), 'danger');
    document.getElementById('analyzeBtn').disabled = false;
  }
}

// Manual Entry
async function addManualItem() {
  const nameBox = document.getElementById('manual-name');
  const name = nameBox.value.trim();
  if (!name) {
    // Point at the box itself rather than raising a dialog over the form.
    nameBox.classList.add('is-invalid');
    nameBox.setAttribute('aria-invalid', 'true');
    nameBox.focus();
    return;
  }
  clearManualNameError();
  const sizeBox = document.getElementById('manual-size');
  const size = await readSize(sizeBox.value);
  if (size.error) {
    markSize(sizeBox, size.error);
    sizeBox.focus();
    return;
  }
  markSize(sizeBox, null);
  addToQueue([{
    name,
    quantity: parseFloat(document.getElementById('manual-qty').value) || 1,
    unit: document.getElementById('manual-unit').value || 'item',
    package_size: size.package_size,
    package_unit: size.package_unit,
    category: document.getElementById('manual-category').value,
    storage_type: document.getElementById('manual-storage').value,
    best_by_date: document.getElementById('manual-bestby').value || null,
    brand: document.getElementById('manual-brand').value || null,
    notes: document.getElementById('manual-notes').value || null,
    confidence: 1.0,
  }]);
  document.getElementById('manual-name').value = '';
  document.getElementById('manual-size').value = '';
  document.getElementById('manual-brand').value = '';
  document.getElementById('manual-notes').value = '';
  document.getElementById('manual-bestby').value = '';
}

function clearManualNameError() {
  const nameBox = document.getElementById('manual-name');
  nameBox.classList.remove('is-invalid');
  nameBox.removeAttribute('aria-invalid');
}

// Queue Management
function addToQueue(items) {
  document.getElementById('import-status').innerHTML = '';
  queue.push(...items);
  renderQueue();
  document.getElementById('results-section').classList.remove('d-none');
}

function removeFromQueue(i) {
  queue.splice(i, 1);
  renderQueue();
  if (queue.length === 0) document.getElementById('results-section').classList.add('d-none');
}

function clearQueue() {
  queue = [];
  renderQueue();
  document.getElementById('results-section').classList.add('d-none');
}

function renderQueue() {
  document.getElementById('queue-count').textContent = queue.length;
  const list = document.getElementById('results-list');
  if (queue.length === 0) { list.innerHTML = ''; return; }

  list.innerHTML = queue.map((item, i) => `
    <div class="card mb-2">
      <div class="card-body py-2">
        <div class="row g-2 align-items-center">
          <div class="col-md-2">
            <input class="form-control form-control-sm" value="${PR.esc(item.name)}"
                   data-on-change="setQueueField(${i}, 'name', this.value)" placeholder="Name">
          </div>
          <div class="col-6 col-md-1">
            <input class="form-control form-control-sm" type="number" value="${item.quantity}"
                   data-on-change="setQueueField(${i}, 'quantity', this.value, this)" placeholder="Qty" min="0.01" step="0.01">
          </div>
          <div class="col-6 col-md-1">
            <input class="form-control form-control-sm" value="${PR.esc(item.unit||'item')}"
                   data-on-change="setQueueField(${i}, 'unit', this.value)" placeholder="Unit">
          </div>
          <div class="col-6 col-md-1">
            <input class="form-control form-control-sm" value="${PR.esc(queueSize(item))}"
                   data-on-change="setQueueSize(${i}, this)" placeholder="Size each"
                   aria-label="Size of each, like 64 oz" title="What one holds, like 64 oz, 500 g or 1.5 L">
            <div class="invalid-feedback"></div>
          </div>
          <div class="col-md-2">
            <select class="form-select form-select-sm" data-on-change="setQueueField(${i}, 'category', this.value)">
              ${categoryOptions(item.category)}
            </select>
          </div>
          <div class="col-md-2">
            <select class="form-select form-select-sm" data-on-change="setQueueField(${i}, 'storage_type', this.value)">
              ${queueStorageOptions(item)}
            </select>
          </div>
          <div class="col-md-2">
            <input class="form-control form-control-sm" type="date" id="queue-date-${i}" value="${item.best_by_date||''}"
                   data-on-change="setQueueField(${i}, 'best_by_date', this.value)" title="Best by date">
          </div>
          <div class="col-md-1 text-end">
            <button class="btn btn-sm btn-outline-danger btn-icon" data-on-click="removeFromQueue(${i})" title="Remove">
              <i class="bi bi-x-lg"></i>
            </button>
          </div>
        </div>
        ${item.brand ? `<div class="text-muted small mt-1 ms-1">${PR.esc(item.brand)}</div>` : ''}
      </div>
    </div>
  `).join('');
}

// True while an import is on its way, so a double tap cannot post the same
// queue twice and stock everything twice.
let _importing = false;

async function importAll() {
  if (queue.length === 0 || _importing) return;
  _importing = true;
  const btn = document.getElementById('btn-import-all');
  if (btn) btn.disabled = true;
  showStatus('import-status', '<span class="spinner-border spinner-border-sm me-1"></span>Importing...', 'info');
  try {
    const r = await fetch('inventory/import', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ items: queue }),
    });
    // An error reply has no results to count: show the server's reason.
    if (!r.ok) throw new Error(await prErrText(r));
    const result = await r.json();
    const ok = result.results.filter(r => r.status === 'ok').length;
    const err = result.results.filter(r => r.status === 'error').length;
    // Product ids of everything that imported cleanly, for a batch label print.
    const printedIds = result.results
      .filter(r => r.status === 'ok' && r.product_id != null)
      .map(r => r.product_id);
    // An item Grocy already keeps in another unit, with no conversion from
    // the one typed, went in as typed in Grocy's unit: say so.
    const notes = result.results.filter(r => r.status === 'ok' && r.unit_note)
      .map(r => ' ' + PR.esc(r.unit_note)).join('');
    if (err === 0) {
      showStatus('import-status', `✅ Added ${ok} item(s) to your inventory.${notes}`,
        notes ? 'warning' : 'success');
      clearQueue();
    } else {
      const errs = result.results.filter(r => r.status === 'error').map(r => r.error).join('; ');
      // Keep only the lines that failed, so Import all again retries those
      // without adding the ones that already went in a second time.
      const sent = queue;
      const failed = new Set(result.results.filter(r => r.status === 'error').map(r => r.index));
      queue = sent.filter((_, i) => failed.has(i));
      renderQueue();
      showStatus('import-status', `⚠️ ${ok} imported, ${err} failed: ${PR.esc(errs)}. ` +
        `The ones that failed are still listed.${notes}`, 'warning');
    }
    offerBatchLabels(printedIds);
  } catch(e) {
    showStatus('import-status', 'Could not add those items. ' + PR.esc(prReason(e)), 'danger');
  } finally {
    _importing = false;
    if (btn) btn.disabled = false;
  }
}

// After an import, offer to print a label for the whole batch at once
// (FoodAssistant-fb8x). Only rendered when printing is turned on and something
// actually imported; clicking sends every product id to the batch endpoint.
//
// A batch bigger than BATCH_CONFIRM_THRESHOLD asks first (FoodAssistant-np6o):
// it is easy to end up with a big queue after a receipt scan, and running the
// label printer for dozens of labels by one stray click is worth a check. The
// server enforces the same threshold (POST /printing/label/batch answers
// {needs_confirmation: true, count} instead of printing), so confirmed: true
// is always sent once the user has agreed, and the server-side check below is
// a fallback in case the two thresholds ever drift.
const BATCH_CONFIRM_THRESHOLD = 5;

function offerBatchLabels(productIds) {
  if (!PRINTING_ENABLED || !productIds || productIds.length === 0) return;
  const holder = document.getElementById('import-status');
  const btn = document.createElement('button');
  btn.className = 'btn btn-outline-secondary btn-sm mt-2';
  btn.innerHTML = `<i class="bi bi-printer me-1"></i>Print labels for this batch (${productIds.length})`;
  btn.onclick = async () => {
    if (productIds.length > BATCH_CONFIRM_THRESHOLD &&
        !(await PR.confirmBox(`Print ${productIds.length} labels now?`, { ok: 'Print' }))) {
      return;
    }
    btn.disabled = true;
    btn.innerHTML = '<span class="spinner-border spinner-border-sm me-1"></span>Printing...';
    try {
      const send = async (confirmed) => {
        const r = await fetch('printing/label/batch', {
          method: 'POST',
          headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({ product_ids: productIds, confirmed }),
        });
        return { r, d: await r.json().catch(() => ({})) };
      };
      let { r, d } = await send(true);
      if (r.ok && d.needs_confirmation) {
        // Fallback path: the server wanted a confirm we did not already give
        // (thresholds drifted). Ask once more, then send confirmed for real.
        if (!(await PR.confirmBox(`Print ${d.count} labels now?`, { ok: 'Print' }))) {
          btn.disabled = false;
          btn.innerHTML = `<i class="bi bi-printer me-1"></i>Print labels for this batch (${productIds.length})`;
          return;
        }
        ({ r, d } = await send(true));
      }
      if (!r.ok || !d.ok) throw new Error(d.detail || d.error || r.statusText);
      btn.className = 'btn btn-outline-success btn-sm mt-2';
      btn.innerHTML = `<i class="bi bi-check-lg me-1"></i>Sent ${d.printed} label(s)`;
    } catch (e) {
      btn.disabled = false;
      btn.className = 'btn btn-outline-danger btn-sm mt-2';
      btn.innerHTML = `<i class="bi bi-printer me-1"></i>Print failed: ${e.message}`;
    }
  };
  holder.appendChild(document.createElement('br'));
  holder.appendChild(btn);
}

// Helpers
const CATEGORIES = ['Poultry','Meat','Seafood','Dairy','Produce','Grains','Condiments','Beverages','Snacks','Frozen','Canned','Other'];
const STORAGES   = ['refrigerated','frozen','room_temp','dry'];
const STORAGE_LABELS = {refrigerated:'Refrigerated', frozen:'Frozen', room_temp:'Room Temp', dry:'Dry'};

function categoryOptions(selected) {
  return CATEGORIES.map(c =>
    `<option value="${c}" ${c===selected?'selected':''}>${c}</option>`
  ).join('');
}

function storageOptions(selected) {
  return STORAGES.map(s =>
    `<option value="${s}" ${s===selected?'selected':''}>${STORAGE_LABELS[s]}</option>`
  ).join('');
}

// The storage choices for one queued item. A product that already lives in a
// place of your own keeps it, listed first and selected until another area is
// picked.
function queueStorageOptions(item) {
  if (!item.home_location) return storageOptions(item.storage_type);
  return `<option value="home" selected>${PR.esc(item.home_location)}</option>`
    + storageOptions(null);
}

function showStatus(id, html, type, toastTitle) {
  const el = document.getElementById(id);
  if (!el) return;
  el.innerHTML = `<div class="alert alert-${type} py-1 px-2 mb-0 small">${html}</div>`;
  if (type !== 'info' && Object.values(SCAN_STATUS_IDS).includes(id)) cameraScanner.showToast(html, type, toastTitle);
}

// A human message for a reply we could not read as JSON, keyed on the HTTP
// status. This is what turns a bare "SyntaxError: The string did not match the
// expected pattern" (WebKit's JSON.parse failure) into something a cook can act
// on: an expired phone session over the tunnel, a photo too big for a proxy in
// front, or the server / AI taking too long (FoodAssistant-3w02).
function friendlyHttpError(status) {
  if (status === 401) return 'Your session has expired. Reload the page and sign in again.';
  if (status === 413) return 'That photo is too large to upload. Try again with a smaller photo.';
  if (status === 502 || status === 503 || status === 504) {
    return 'The server or AI service did not respond in time. Wait a moment, then try again.';
  }
  return `The server returned an unexpected response (HTTP ${status}). Try again in a moment.`;
}

// Pull a string message out of an error body, tolerating FastAPI's {detail},
// the demo/plain {message}/{error} shapes, and a nested {detail:{detail}}.
function errorDetail(data) {
  if (!data || typeof data !== 'object') return '';
  let d = data.detail;
  if (d == null) d = data.message || data.error;
  if (d && typeof d === 'object') d = d.detail || d.message || '';
  return typeof d === 'string' ? d : '';
}

// Read a fetch Response that is meant to be JSON WITHOUT letting a non-JSON
// body throw a raw parse error onto the banner. The body is read once as text
// and parsed defensively: a plain-text 500 from the app, or an HTML 413/502/504
// from a reverse proxy (Pangolin, on the tunnelled main server), no longer
// blows up JSON.parse. On an error status we prefer the server's own honest
// detail when it sent JSON, and fall back to a status-based message otherwise.
async function readJson(r) {
  const raw = await r.text();
  let data = null;
  try { data = raw ? JSON.parse(raw) : null; } catch (_) { data = null; }
  if (r.ok) {
    if (data === null) throw new Error(friendlyHttpError(r.status));
    return data;
  }
  if (r.status === 401) throw new Error(friendlyHttpError(401));
  throw new Error(errorDetail(data) || friendlyHttpError(r.status));
}

