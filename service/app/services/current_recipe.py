"""Holder for the single active ("current") recipe.

The main server keeps ONE active recipe so that the Current Recipe tab, Stream
Deck, and satellites can all read the same thing. A recipe is populated from a
Mealie/Grocy recipe, an imported recipe, or an AI recipe, then normalized into
a stable shape (title, source, servings, scaled servings, ingredients, steps,
notes).

The collection persists to a state file under data_dir (FoodAssistant-yurm),
so it survives a restart, and the in-process copy is mtime-invalidated the
same way scanner_mode.py's is (FoodAssistant-0fho): every read stats the file
and re-parses only when it changed underneath the app (a restore, a hand
edit). If data_dir
is not writable (tests, a read-only mount) the module quietly degrades to
process-local in-memory behavior. Keep the I/O at the edges so the core
normalization/scaling stays pure and testable.

Concurrency (FoodAssistant-k7cw): writes are atomic and flushed (durable.py),
and a change made inside a request is written from a thread
(services/state_writer.py) so a slow disk never holds up other requests. Every
mutation's read-modify-write additionally holds the shared write
lock (services/state_lock.py), so two requests changing
the active recipe (or a course) at the same time can no longer lose one of
the updates. Reads stay lock-free: the mtime cache keeps a read at one stat
call.
"""
from __future__ import annotations

import json
import math
import threading
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .state_lock import state_write_lock
from .state_writer import StateWriter


@dataclass
class Ingredient:
    """A single ingredient line. quantity is the BASE (1x servings) amount; the
    scaled amount is derived on read from servings_scale, never stored, so the
    original recipe is never lost when the user scales up and back down.
    section is the ingredient-group heading the line sits under (zq7k), or None
    for an ungrouped line, so the On the Line view can show the recipe's own
    headings (sz4h)."""
    name: str
    quantity: float | None = None
    unit: str | None = None
    section: str | None = None


@dataclass
class ActiveRecipe:
    title: str = ""
    source: str = ""            # e.g. "mealie", "import", "ai", free-form
    id: str | None = None       # upstream id (Mealie slug, etc.) when known
    servings: int = 1           # base servings the quantities are written for
    servings_scale: float = 1.0  # multiplier applied to quantities/servings
    ingredients: list[Ingredient] = field(default_factory=list)
    steps: list[str] = field(default_factory=list)
    notes: str = ""


_lock = threading.Lock()
_active: ActiveRecipe | None = None
# Additional concurrent recipes ("courses": appetizer, dessert, ...) keyed by a
# stable slot id, so a whole meal can be in progress at once (FoodAssistant-dbgx).
# The primary recipe above (_active) is slot 0; these are slots >= 1. Keeping the
# primary separate means every existing single-recipe call (and the Stream Deck
# timer suggestions, which read the primary) keeps working unchanged.
_courses: dict[int, ActiveRecipe] = {}
_next_slot = 1
# The slot id that represents the primary recipe in the multi-recipe API.
PRIMARY_SLOT = 0
# Whether we have tried to load the persisted recipe yet this process. A loaded
# recipe stays active until the user clears or cooks it, surviving a restart
# (FoodAssistant-yurm), so it is read back from disk on first access. _mtime is
# the state file mtime the in-process copy corresponds to, so a later read can
# spot (and pick up) a write made by another worker with a single stat call.
_loaded = False
_mtime: int | None = None
# Writes the state file off the event loop; memory holds the change first.
_writer = StateWriter("current-recipe")


def _recipe_path() -> Path:
    """Path of the persisted current recipe under the app data dir."""
    from ..config import settings
    return Path(settings.data_dir) / "current_recipe.json"


def _from_stored(data: dict) -> ActiveRecipe:
    """Rebuild an ActiveRecipe from its persisted dict (asdict form), preserving
    the servings scale so a restored recipe keeps the user's chosen scale."""
    ings = [
        Ingredient(name=str(i.get("name", "")), quantity=i.get("quantity"),
                   unit=i.get("unit"),
                   section=(str(i.get("section")).strip() or None)
                   if i.get("section") else None)
        for i in (data.get("ingredients") or []) if isinstance(i, dict)
    ]
    return ActiveRecipe(
        title=str(data.get("title", "")), source=str(data.get("source", "")),
        id=data.get("id"), servings=int(data.get("servings", 1) or 1),
        servings_scale=_stored_scale(data.get("servings_scale")),
        ingredients=ings, steps=list(data.get("steps") or []),
        notes=str(data.get("notes", "")),
    )


def _ensure_loaded_locked() -> None:
    """Load the persisted recipes on first access, and RELOAD them whenever the
    state file changed on disk since we last read it, so a write made through
    another worker is visible here. Caller holds the lock.

    Accepts both the new collection format ({primary, courses, next}) and the
    older single-recipe format (a bare recipe dict), so an upgrade keeps a
    recipe that was active before the multi-recipe change."""
    global _active, _courses, _next_slot, _loaded, _mtime
    if _loaded and _writer.busy():
        return  # our own write is on its way; memory is newer than the file
    path = _recipe_path()
    try:
        mtime = path.stat().st_mtime_ns
    except OSError:
        mtime = None
    if _loaded and mtime == _mtime:
        return
    _loaded = True
    if mtime is None:
        # No file. Either nothing was ever persisted (the in-memory state is
        # authoritative, e.g. an unwritable data_dir) or another worker
        # cleared the collection since we last saw the file.
        if _mtime is not None:
            _active, _courses, _mtime = None, {}, None
        return
    try:
        data = json.loads(path.read_text())
        if not data:
            _mtime = mtime
            return
        if isinstance(data, dict) and ("primary" in data or "courses" in data):
            primary = data.get("primary")
            _active = _from_stored(primary) if primary else None
            _courses = {
                int(slot): _from_stored(rd)
                for slot, rd in (data.get("courses") or {}).items()
                if isinstance(rd, dict)
            }
            _next_slot = max([int(data.get("next", 1)), *( [s + 1 for s in _courses] or [1])])
        else:
            # Legacy: the file was a single recipe dict.
            _active = _from_stored(data)
        _mtime = mtime
    except Exception:  # noqa: BLE001 - a torn/corrupt file must not crash the
        pass           # app; keep the in-memory view and retry on the next read


def _persist_locked() -> None:
    """Write the recipe collection (or clear the file) to disk, atomically, and
    remember the resulting mtime. Caller holds the lock. On the event loop the
    write itself runs in a thread; memory already holds the change.
    Best-effort: a write failure leaves the in-memory state authoritative."""
    global _mtime
    try:
        path = _recipe_path()
        if _active is None and not _courses:
            _mtime = None
            _writer.write(path, None, _written)   # removes the file
            return
        blob = {
            "primary": asdict(_active) if _active is not None else None,
            "courses": {str(slot): asdict(r) for slot, r in _courses.items()},
            "next": _next_slot,
        }
        _writer.write(path, json.dumps(blob).encode("utf-8"), _written)
    except Exception:  # noqa: BLE001 - persistence is best-effort
        pass


def _written(mtime: int | None) -> None:
    # No lock here: an inline write can wait for a background one while the
    # caller holds _lock. None means the file was removed or the write failed;
    # either way memory stays the truth.
    global _mtime
    if mtime is not None:
        _mtime = mtime


def _stored_scale(value) -> float:
    """The saved servings scale, or 1 when the file holds something that is
    not a usable number (a state file written before the scale was checked)."""
    try:
        f = float(value or 1.0)
    except (TypeError, ValueError):
        return 1.0
    return f if f > 0 and math.isfinite(f) else 1.0


def _to_float(value) -> float | None:
    """Best-effort numeric coercion for an ingredient quantity. Blank/None and
    unparseable strings (e.g. "to taste") become None so they render as-is."""
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    # "inf" and "nan" parse as floats, and neither can be scaled or sent back
    # as JSON.
    return number if math.isfinite(number) else None


def _normalize_ingredient(raw) -> Ingredient:
    """Accept a dict {name, quantity, unit} or a bare string and return an
    Ingredient. Unknown keys are ignored."""
    if isinstance(raw, str):
        return Ingredient(name=raw.strip())
    name = str(raw.get("name", "")).strip()
    return Ingredient(
        name=name,
        quantity=_to_float(raw.get("quantity")),
        unit=(str(raw.get("unit")).strip() or None) if raw.get("unit") else None,
        section=(str(raw.get("section")).strip() or None) if raw.get("section") else None,
    )


def _normalize(recipe_dict: dict) -> ActiveRecipe:
    """Coerce an arbitrary recipe dict into a clean ActiveRecipe. Tolerant of
    missing keys so callers (Mealie, import, AI) need not all agree on shape."""
    d = recipe_dict or {}
    try:
        servings = int(d.get("servings") or 1)
    except (TypeError, ValueError):
        servings = 1
    if servings < 1:
        servings = 1
    try:
        scale = float(d.get("servings_scale") or 1.0)
    except (TypeError, ValueError):
        scale = 1.0
    if scale <= 0:
        scale = 1.0

    raw_ings = d.get("ingredients") or []
    ingredients = [_normalize_ingredient(i) for i in raw_ings]
    ingredients = [i for i in ingredients if i.name]

    raw_steps = d.get("steps") or []
    steps = [str(s).strip() for s in raw_steps if str(s).strip()]

    rid = d.get("id")
    return ActiveRecipe(
        title=str(d.get("title", "")).strip(),
        source=str(d.get("source", "")).strip(),
        id=str(rid) if rid not in (None, "") else None,
        servings=servings,
        servings_scale=scale,
        ingredients=ingredients,
        steps=steps,
        notes=str(d.get("notes", "")).strip(),
    )


def _serialize(recipe: ActiveRecipe) -> dict:
    """Render an ActiveRecipe to a JSON-friendly dict. Ingredient quantities are
    returned at their BASE value plus a derived scaled_quantity, and a derived
    scaled_servings, so a surface can show either without redoing the math."""
    out = asdict(recipe)
    scale = recipe.servings_scale or 1.0
    for raw, ing in zip(out["ingredients"], recipe.ingredients):
        qty = ing.quantity
        raw["scaled_quantity"] = round(qty * scale, 3) if qty is not None else None
    out["scaled_servings"] = round(recipe.servings * scale, 3)
    return out


def set_active(recipe_dict: dict) -> dict:
    """Replace the active recipe with a normalized copy of recipe_dict and
    return the serialized form."""
    global _active
    normalized = _normalize(recipe_dict)
    with _lock, state_write_lock(_recipe_path()):
        # Refresh first so persisting does not clobber courses another worker
        # added; the explicit set then replaces just the primary.
        _ensure_loaded_locked()
        _active = normalized
        _persist_locked()
        return _serialize(_active)


def get_active() -> dict | None:
    """Return the serialized active recipe, or None when nothing is loaded."""
    with _lock:
        _ensure_loaded_locked()
        if _active is None:
            return None
        return _serialize(_active)


def clear_active() -> None:
    """Forget the active recipe (and remove the persisted copy)."""
    global _active
    with _lock, state_write_lock(_recipe_path()):
        _ensure_loaded_locked()
        _active = None
        _persist_locked()


def _mealie_ingredient(raw: dict) -> dict:
    """Map one Mealie recipeIngredient entry to the {name, quantity, unit} shape.

    A structured entry has food.name plus quantity and unit.name. An
    unstructured one only carries a free-text note/display, which becomes the
    whole name with no quantity."""
    food = raw.get("food") or {}
    unit = raw.get("unit") or {}
    name = str(food.get("name") or "").strip()
    if not name:
        name = str(raw.get("note") or raw.get("display") or "").strip()
        return {"name": name}
    return {
        "name": name,
        "quantity": raw.get("quantity"),
        "unit": (str(unit.get("name")).strip() or None) if unit.get("name") else None,
    }


def _mealie_servings(recipe_yield) -> int:
    """Parse a Mealie recipeYield ('4 servings', '4', 4) into an int >= 1."""
    if isinstance(recipe_yield, (int, float)):
        n = int(recipe_yield)
    else:
        import re as _re
        m = _re.search(r"\d+", str(recipe_yield or ""))
        n = int(m.group()) if m else 1
    return n if n >= 1 else 1


def _positive_number(value) -> float | None:
    """A finite number above zero, or None. Mealie sends 0.0 for an unset
    servings or yield quantity, and a string or None for older records."""
    if isinstance(value, bool):
        return None
    try:
        n = float(value)
    except (TypeError, ValueError):
        return None
    if n != n or n in (float("inf"), float("-inf")) or n <= 0:
        return None
    return n


def _format_number(n: float) -> str:
    """4.0 -> '4', 2.5 -> '2.5'."""
    return str(int(n)) if n == int(n) else f"{n:g}"


def mealie_servings_text(detail: dict) -> str:
    """The servings line for a Mealie recipe, as display text.

    Since Mealie v2 the yield is split three ways: recipeServings (a number),
    recipeYieldQuantity (a number) and recipeYield (only the unit text, such
    as "items", on a scraped recipe). Reading recipeYield alone shows "items"
    as the servings. Preference: recipeServings when set ("4"), then the yield
    quantity with its unit ("12 items"), then whatever recipeYield holds (an
    older or Pantry Raider-written "4 servings"), else ""."""
    d = detail or {}
    servings = _positive_number(d.get("recipeServings"))
    if servings is not None:
        return _format_number(servings)
    unit = str(d.get("recipeYield") or "").strip()
    quantity = _positive_number(d.get("recipeYieldQuantity"))
    if quantity is not None:
        return f"{_format_number(quantity)} {unit}".strip()
    return unit


# Mealie 3.29 keeps a recipe time it can read as seconds (totalTimeSeconds and
# the like) and clears the text, and its database upgrade moves every saved
# recipe over the same way. Pantry Raider reads the text, so an empty text
# field is filled back in from its seconds.
_MEALIE_TIME_SECONDS = (("totalTime", "totalTimeSeconds"),
                        ("prepTime", "prepTimeSeconds"),
                        ("performTime", "performTimeSeconds"))


def duration_text(seconds) -> str:
    """Seconds as words, to the nearest minute: 5400 is "1 hour 30 minutes",
    1200 is "20 minutes". "" when there is no time to show. Pure."""
    n = _positive_number(seconds)
    if n is None:
        return ""
    days, minutes = divmod(max(1, int(round(n / 60))), 1440)
    hours, minutes = divmod(minutes, 60)
    return " ".join(f"{v} {unit}{'' if v == 1 else 's'}"
                    for v, unit in ((days, "day"), (hours, "hour"), (minutes, "minute"))
                    if v)


def with_mealie_time_text(detail: dict) -> dict:
    """A Mealie recipe with each empty time text filled in from its seconds
    (see _MEALIE_TIME_SECONDS). Changes ``detail`` in place and returns it."""
    if isinstance(detail, dict):
        for text_key, seconds_key in _MEALIE_TIME_SECONDS:
            if not str(detail.get(text_key) or "").strip():
                text = duration_text(detail.get(seconds_key))
                if text:
                    detail[text_key] = text
    return detail


def _mealie_serving_base(detail: dict) -> int:
    """The numeric serving base On the Line scales from: recipeServings, then
    recipeYieldQuantity, then the number inside recipeYield."""
    d = detail or {}
    for key in ("recipeServings", "recipeYieldQuantity"):
        n = _positive_number(d.get(key))
        if n is not None:
            return max(1, int(round(n)))
    return _mealie_servings(d.get("recipeYield"))


def from_mealie_detail(detail: dict, slug: str = "") -> dict:
    """Convert a Mealie recipe detail object into the set_active() input shape.

    Tolerant of Mealie's nested ingredient/instruction objects so a recipe can
    be made the Current Recipe straight from its Mealie slug (FoodAssistant-1g4l).

    Ingredient section headings carry through (sz4h): a ``title`` on an entry
    marks a section start (Mealie's own mechanism, which the native store's
    wire mirrors) and the following untitled entries belong to it, so the On
    the Line view can show the recipe's own headings. A recipe with no titles
    yields no section on any ingredient, exactly as before."""
    d = detail or {}
    ings: list[dict] = []
    current_section = None
    for raw in d.get("recipeIngredient") or []:
        if not isinstance(raw, dict):
            continue
        title = str(raw.get("title") or "").strip()
        if title:
            current_section = title
        ing = _mealie_ingredient(raw)
        if not ing.get("name"):
            continue
        if current_section:
            ing["section"] = current_section
        ings.append(ing)
    steps = []
    for s in d.get("recipeInstructions") or []:
        text = (s.get("text") if isinstance(s, dict) else str(s)) or ""
        text = text.strip()
        if text:
            steps.append(text)
    return {
        "title": str(d.get("name") or "").strip(),
        "source": "mealie",
        "id": slug or d.get("slug") or "",
        "servings": _mealie_serving_base(d),
        "ingredients": ings,
        "steps": steps,
        "notes": str(d.get("description") or "").strip(),
        # Carried through for the print document's quick-facts header
        # (FoodAssistant-gm4c); "performTime" is Mealie's raw field name for
        # cook time, the native store already writes cook time as "cookTime".
        "prep_time": str(d.get("prepTime") or "").strip(),
        "cook_time": str(d.get("performTime") or d.get("cookTime") or "").strip(),
        "total_time": str(d.get("totalTime") or "").strip(),
    }


def scale_servings(factor: float) -> dict | None:
    """Set the servings-scale multiplier on the active recipe and return the
    serialized form. Returns None when no recipe is loaded. A non-positive or
    unparseable factor is ignored (kept at the current scale)."""
    with _lock, state_write_lock(_recipe_path()):
        _ensure_loaded_locked()
        if _active is None:
            return None
        try:
            f = float(factor)
        except (TypeError, ValueError):
            f = _active.servings_scale
        if f > 0 and math.isfinite(f):
            _active.servings_scale = f
        _persist_locked()
        return _serialize(_active)


# --- Multiple concurrent recipes (FoodAssistant-dbgx) --------------------

def _slot_recipe_locked(slot: int) -> ActiveRecipe | None:
    """The ActiveRecipe at ``slot`` (primary or a course), or None. Locked."""
    if int(slot) == PRIMARY_SLOT:
        return _active
    return _courses.get(int(slot))


def _serialize_with_slot(recipe: ActiveRecipe, slot: int) -> dict:
    out = _serialize(recipe)
    out["slot"] = int(slot)
    return out


def add_recipe(recipe_dict: dict) -> dict:
    """Add another concurrent recipe (a course) without disturbing the others.

    Returns the serialized recipe with its assigned slot. The first recipe added
    when nothing is active becomes the primary (slot 0), so the single-recipe
    surfaces (the Stream Deck timer suggestions) have something to show."""
    global _active, _next_slot
    normalized = _normalize(recipe_dict)
    with _lock, state_write_lock(_recipe_path()):
        _ensure_loaded_locked()
        if _active is None:
            _active = normalized
            _persist_locked()
            return _serialize_with_slot(_active, PRIMARY_SLOT)
        slot = _next_slot
        _next_slot += 1
        _courses[slot] = normalized
        _persist_locked()
        return _serialize_with_slot(normalized, slot)


def list_all() -> list[dict]:
    """Every recipe in progress, primary first, each tagged with its slot id."""
    with _lock:
        _ensure_loaded_locked()
        out: list[dict] = []
        if _active is not None:
            out.append(_serialize_with_slot(_active, PRIMARY_SLOT))
        for slot in sorted(_courses):
            out.append(_serialize_with_slot(_courses[slot], slot))
        return out


def get_recipe(slot: int) -> dict | None:
    """Serialized recipe at ``slot``, or None when that slot is empty."""
    with _lock:
        _ensure_loaded_locked()
        r = _slot_recipe_locked(slot)
        return _serialize_with_slot(r, slot) if r is not None else None


def clear_recipe(slot: int) -> bool:
    """Clear one recipe by slot. Returns True when something was removed."""
    global _active
    with _lock, state_write_lock(_recipe_path()):
        _ensure_loaded_locked()
        slot = int(slot)
        if slot == PRIMARY_SLOT:
            if _active is None:
                return False
            _active = None
            _persist_locked()
            return True
        if slot in _courses:
            del _courses[slot]
            _persist_locked()
            return True
        return False


def scale_recipe(slot: int, factor: float) -> dict | None:
    """Scale one recipe by slot. Returns the serialized recipe, or None."""
    with _lock, state_write_lock(_recipe_path()):
        _ensure_loaded_locked()
        r = _slot_recipe_locked(slot)
        if r is None:
            return None
        try:
            f = float(factor)
        except (TypeError, ValueError):
            f = r.servings_scale
        if f > 0 and math.isfinite(f):
            r.servings_scale = f
        _persist_locked()
        return _serialize_with_slot(r, slot)
