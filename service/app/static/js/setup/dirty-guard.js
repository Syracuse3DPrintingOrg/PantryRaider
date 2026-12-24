// Warn before leaving Settings with unsaved changes (FoodAssistant-1jzp). A real
// edit to a settings field marks its section as changed; a successful save
// clears the section the save was pressed in, and nothing else, so saving one
// section never silences the warning for another that is still unsaved.
// We settle briefly first so the page's own init (which sets field values
// programmatically) does not look like a user edit.
(function () {
  var root = document.getElementById('settings-root');
  if (!root) return;
  var SECTION = '.set-panel, .section-card';
  var changed = [];          // the sections (or panes) holding unsaved edits
  var lastPressed = null;    // where the last click landed: the Save in use

  function sectionOf(el) {
    if (!el || !el.closest) return root;
    return el.closest(SECTION) || el.closest('.tab-pane') || root;
  }
  function mark(e) {
    var s = sectionOf(e.target);
    if (changed.indexOf(s) === -1) changed.push(s);
  }
  // A save clears its own section. A Save button that sits outside every
  // section (a whole-pane save) clears everything inside its pane.
  function saved() {
    var where = lastPressed || root;
    changed = changed.filter(function (s) {
      return !(s === where || where.contains(s));
    });
  }

  setTimeout(function () {
    root.addEventListener('input', mark);
    root.addEventListener('change', mark);
    // Dragging a key, a menu entry or a tile changes the page without
    // either event above.
    root.addEventListener('drop', mark);
  }, 400);
  root.addEventListener('click', function (e) { lastPressed = sectionOf(e.target); }, true);

  // Any successful POST to a settings-save endpoint means that section is saved.
  var SAVE_RE = /(setup\/save|setup\/cameras|setup\/ha\/|setup\/theme|setup\/scale|setup\/mode|setup\/storage-categories|setup\/update|admin\/logging|setup\/security|api\/credentials)/;
  var _fetch = window.fetch;
  window.fetch = function (url, opts) {
    var p = _fetch.apply(this, arguments);
    try {
      var method = (opts && (opts.method || '')).toUpperCase();
      if (method === 'POST' && SAVE_RE.test(String(url || ''))) {
        p.then(function (r) { if (r && r.ok) saved(); }).catch(function () {});
      }
    } catch (e) { /* never let tracking break a real request */ }
    return p;
  };
  window.addEventListener('beforeunload', function (e) {
    if (changed.length) { e.preventDefault(); e.returnValue = ''; return ''; }
  });
  // The kiosk's return-to-home timer asks this before it leaves a page.
  (window.PRUnsaved = window.PRUnsaved || []).push(function () { return changed.length > 0; });
})();
