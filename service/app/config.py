import json
import socket
import threading
import secrets as _secrets
from pathlib import Path
from pydantic import Field, AliasChoices
from pydantic_core import PydanticUndefined
from pydantic_settings import BaseSettings, SettingsConfigDict

# is_raspberry_pi() is lru_cached and reads no files until first called, so a
# module-level import has no import-time cost or side-effects. Importing the
# name here (rather than inside features()) keeps it off the per-render hot path
# and, as in routers.setup, lets tests monkeypatch it.
from .hardware import is_raspberry_pi
from . import durable as _durable

# Single source of truth for the app version (shown in the UI, used by the
# update checker, and reported by FastAPI). Bump on each tagged release.
APP_VERSION = "0.21.215"

# Single source of truth for the product's display name. The internal runtime
# identifiers (systemd units, install paths, the foodassistant_streamdeck
# package) deliberately keep their original slug so deployed devices keep
# updating; only the user-facing brand lives here. The mDNS hostname is the one
# device-local identifier that IS branded: new installs answer at pr.local
# (FoodAssistant-a8fn).
APP_NAME = "Pantry Raider"

# GitHub repo used by the in-app update checker.
GITHUB_REPO = "Syracuse3DPrintingOrg/PantryRaider"

import os as _os


# What happens when settings.json is damaged and no good copy of it parses
# (durable.py keeps settings.json.last-good, and older installs have
# settings.json.bak). Starting on defaults would start with no password, so
# an install that had one would open up to anyone who can reach it, and the
# first save would make that permanent. Instead the app keeps running locked:
# the password is set in memory to a value no password matches (unless
# AUTH_PASSWORD is set in the environment, which then works as usual), and
# every save is refused until the owner puts a good settings.json back.
SETTINGS_LOCKED_PASSWORD = "scrypt$locked-settings-unreadable"
SETTINGS_LOCKED_MESSAGE = (
    "The settings file could not be read and no good copy was found, so "
    "Pantry Raider is locked to keep this kitchen safe and will not save "
    "settings over the damaged file. Put a settings.json from a backup in the "
    "data folder (or move the damaged one aside to start setup again), then "
    "restart Pantry Raider. To get in before then, set AUTH_PASSWORD for the "
    "app and restart it.")

# Set at startup when settings.json was damaged beyond repair (see above).
SETTINGS_DAMAGED = False

# A settings.json that is there but cannot be opened (the wrong owner after a
# restore, a failing disk) is the same danger: the saved password never
# loads. The app locks the same way, and says what to fix.
SETTINGS_UNREADABLE_MESSAGE = (
    "The settings file is there but Pantry Raider is not allowed to open it, "
    "so it is locked to keep this kitchen safe. Give the app's user read and "
    "write access to settings.json in the data folder (a restore run as "
    "another user is the usual cause), then restart Pantry Raider. To get in "
    "before then, set AUTH_PASSWORD for the app and restart it.")
SETTINGS_UNREADABLE = False


class SettingsLockedError(OSError):
    """settings.json is damaged and has no good copy; saving is refused."""


def load_settings_file(sf) -> "_durable.Loaded":
    """Read settings.json, putting it back from its last good copy (or the
    older settings.json.bak) when it is damaged. A file with no good copy is
    left where it is, so every start sees the damage and stays locked."""
    sf = Path(sf)
    return _durable.read_json(
        sf, fallbacks=[sf.with_name("settings.json.bak")],
        what="The settings file", keep_damaged_in_place=True,
        damaged_title="Settings could not be read",
        damaged_body=SETTINGS_LOCKED_MESSAGE)

# The project's product picks page. The Shop page links every pick here rather
# than to a store: Amazon Associates links (and the disclosure that goes with
# them) are only allowed on the website the project registered, never inside
# installable software, so the app itself carries no affiliate tag and builds
# no Amazon links. A static project link, NOT a per-user setting.
GEAR_URL = "https://pantryraider.app/gear"

# Buy Me a Coffee page for supporting Pantry Raider itself. Like the gear
# link above, this is the project owner's static link (the point is support
# for the project), NOT a per-user setting. Surfaced quietly on the About page
# only; a BUYMEACOFFEE_URL env var overrides it, and empty hides the link.
BUYMEACOFFEE_URL = _os.environ.get("BUYMEACOFFEE_URL", "https://www.buymeacoffee.com/syracuse3dprinting").strip()

# UI themes. Each entry carries the Bootstrap 5.3 colour mode (data-bs-theme)
# and an optional vendored Bootswatch stylesheet served from /static. When
# "stylesheet" is None the default Bootstrap CSS is used (native light/dark).
# Bootswatch files are vendored locally (no CDN) under static/vendor/themes/.
THEMES = {
    "pantryraider": {"label": "Pantry Raider (brand)", "mode": "dark", "stylesheet": None,
                   "overlay": "static/vendor/themes/pantryraider.css"},
    "dark":       {"label": "Dark",                "mode": "dark",  "stylesheet": None, "overlay": None},
    "light":      {"label": "Light",               "mode": "light", "stylesheet": None, "overlay": None},
    "darkly":     {"label": "Darkly (fun, dark)",  "mode": "dark",
                   "stylesheet": "static/vendor/themes/darkly.min.css", "overlay": None},
    "cyborg":     {"label": "Cyborg (fun, dark)",  "mode": "dark",
                   "stylesheet": "static/vendor/themes/cyborg.min.css",
                   "overlay": "static/vendor/themes/cyborg-fix.css"},
    "flatly":     {"label": "Flatly (fun, light)", "mode": "light",
                   "stylesheet": "static/vendor/themes/flatly.min.css", "overlay": None},
    "synthwave":  {"label": "Synthwave (neon dark)", "mode": "dark", "stylesheet": None,
                   "overlay": "static/vendor/themes/synthwave.css"},
    "solarized":  {"label": "Solarized (warm light)", "mode": "light", "stylesheet": None,
                   "overlay": "static/vendor/themes/solarized.css"},
    "midnight":   {"label": "Midnight (high-contrast dark)", "mode": "dark", "stylesheet": None,
                   "overlay": "static/vendor/themes/midnight.css"},
    "forest":     {"label": "Forest (soft green dark)", "mode": "dark", "stylesheet": None,
                   "overlay": "static/vendor/themes/forest.css"},
    "ios-light":  {"label": "iOS Light (clean, Apple-like)", "mode": "light", "stylesheet": None,
                   "overlay": "static/vendor/themes/ios-light.css"},
    "ios-dark":   {"label": "iOS Dark (clean, Apple-like)", "mode": "dark", "stylesheet": None,
                   "overlay": "static/vendor/themes/ios-dark.css"},
    "outrun":     {"label": "Outrun (neon dark)", "mode": "dark", "stylesheet": None,
                   "overlay": "static/vendor/themes/outrun.css"},
    "vaporwave":  {"label": "Vaporwave (neon dark)", "mode": "dark", "stylesheet": None,
                   "overlay": "static/vendor/themes/vaporwave.css"},
    # The custom theme has no static stylesheet or overlay file: its colours come
    # from the user-edited swatches stored in Settings (custom_theme_*). base.html
    # emits an inline <style> from those values, layered after base Bootstrap, so
    # it behaves like an overlay built from settings rather than a vendored file.
    # "mode" here is a placeholder; the live mode follows custom_theme_base and is
    # resolved in theme_context (see resolve_theme()).
    "custom":     {"label": "Custom",                 "mode": "dark",  "stylesheet": None, "overlay": None},
}
_DEFAULT_THEME = "pantryraider"

# UI scale presets. The factor is applied as a CSS zoom on the document root so
# the whole interface grows or shrinks uniformly. Lets one build look right on a
# tiny HDMI panel, a countertop touchscreen, or a large monitor without editing
# CSS. Selected in Settings (Interface) and the setup wizard.
UI_SCALES = {
    "small":  {"label": "Small (more fits, smaller text)",      "factor": 0.85},
    "normal": {"label": "Normal",                               "factor": 1.0},
    "large":  {"label": "Large (bigger text and buttons)",      "factor": 1.2},
    "xlarge": {"label": "Extra large (small touchscreens)",     "factor": 1.4},
}
_DEFAULT_UI_SCALE = "normal"

# Orientation of a hardware display attached to the appliance (the Pi's HDMI
# panel). Applied only to the kiosk display, never to a regular browser.
DISPLAY_ROTATIONS = (0, 90, 180, 270)
_DEFAULT_DISPLAY_ROTATION = 0

# Type of hardware display attached to the appliance. The first-boot
# provisioner reads this from settings.json to decide which (if any) panel
# specific boot overlay and touch udev rules to install:
#   generic         - a plain HDMI display (or USB HID touch monitor); no panel
#                     specific overlay is applied. This is the default and
#                     covers most setups.
#   waveshare_hdmi  - a Waveshare HDMI touchscreen Pi HAT. These need a panel
#                     dtoverlay in config.txt plus a touch udev rule so the
#                     controller is recognised as an input device.
#   dsi_7inch       - a MIPI DSI 7-inch panel (official Raspberry Pi 7-inch
#                     touchscreen and 800x480 driver-free clones like the
#                     Hosyond). Bookworm full KMS dropped DSI auto-detection, so
#                     firstboot writes dtoverlay=vc4-kms-dsi-7inch to light it.
#   ads7846_hdmi    - a resistive HDMI panel with an ADS7846 SPI touch
#                     controller (Waveshare 3.5-4 inch HDMI LCD and similar).
#                     The touch is invisible until SPI and the ads7846 overlay
#                     are configured, and auto-detect cannot see it because SPI
#                     is off at first boot, so firstboot writes both.
DISPLAY_TYPES = {
    "generic":        {"label": "Generic display"},
    "waveshare_hdmi": {"label": "Waveshare HDMI touchscreen (USB touch)"},
    "dsi_7inch":      {"label": "MIPI DSI 7-inch touchscreen (official / Hosyond clone)"},
    "ads7846_hdmi":   {"label": "Resistive HDMI touchscreen (ADS7846 SPI, e.g. Waveshare 3.5-4 inch)"},
}
_DEFAULT_DISPLAY_TYPE = "generic"

# Prebuilt hardware setup presets (FoodAssistant-kl5n). Each entry is a bundle
# of hardware settings a user can apply in one click, from the setup wizard or
# the Settings screen, so a known build (a kit we ship, a documented device)
# does not have to be configured field by field. Kept as plain data: the
# "settings" dict maps real Settings keys to the values the preset applies, so
# it is trivial to add a new preset and easy to unit-test that every key is a
# real setting. The apply route saves only the keys listed here, leaving every
# other setting untouched.
#
# The Bandit v1.0: a 7-inch HDMI panel with a driverless USB HID touch (the
# reference build uses a Hosyond 7-inch), mounted in portrait, paired with a
# 15-key Stream Deck turned on its side. The panel needs no vendor overlay, so
# it maps to the generic display type with touch on.
HARDWARE_PRESETS = {
    "bandit-v1": {
        "label": "The Bandit v1.0",
        "description": (
            "A 7-inch USB-touch panel mounted in portrait, paired with a "
            "15-key Stream Deck turned on its side."
        ),
        "settings": {
            "display_rotation": 270,
            "ui_scale": "small",
            "display_type": "generic",
            "display_touch": True,
            "has_streamdeck": True,
            "streamdeck_key_count": 15,
            "streamdeck_rotation": 90,
        },
    },
}

# Placement for the on-screen navigation bar (FoodAssistant-bzuu, -i181).
# "off" hides it; the others dock a FIXED bar to that screen edge, reserving
# layout space so it never overlaps content. A per-device choice overrides this
# default via localStorage. Legacy corner values from the older draggable
# floating menu are still accepted and mapped to an edge by the client.
FLOATING_NAV_POSITIONS = ("off", "bottom", "left", "right")
_LEGACY_NAV_POSITIONS = ("top-left", "top-right", "bottom-left", "bottom-right")
FLOATING_NAV_ORIENTATIONS = ("vertical", "horizontal")

# Whether the on-screen navigation chrome (the floating nav bar) shows at all.
# "auto" hides it only on a Stream-Deck-driven large-scale kiosk, where the deck
# is the navigation surface and the tiny panel is better used for content; the
# top navbar's hamburger stays as an on-screen escape either way.
#   auto   - hide when a Stream Deck is connected AND the UI scale is large/xlarge
#   shown  - always show the floating nav (subject to its own position setting)
#   hidden - never show the floating nav
NAV_VISIBILITY = ("auto", "shown", "hidden")
# New installs hide the on-screen nav bar (FoodAssistant-gn6g): the top bar's
# hamburger already navigates everywhere, so the floating bar is opt-in.
# A value saved in settings.json wins as usual, so existing installs that
# picked auto or shown keep their choice.
_DEFAULT_NAV_VISIBILITY = "hidden"


# Floating timer chips (FoodAssistant-kfda): one small overlay chip per running
# timer, shown on every page so a countdown started anywhere stays visible while
# browsing. "auto" keeps them off at large / extra-large interface scale, where
# a small kiosk panel has no room to spare and the Stream Deck usually shows the
# timers anyway.
#   auto - show, except when the UI scale is large or xlarge
#   on   - always show while a timer is running
#   off  - never show
TIMER_CHIPS = ("auto", "on", "off")
_DEFAULT_TIMER_CHIPS = "auto"


# A curated shortlist of IANA timezones for the settings dropdown, so a user
# rarely has to type one. "" (the default) means "follow the system clock",
# which on a Pi is NTP-synced. Any valid IANA name also works if typed/sent.
COMMON_TIMEZONES = (
    "UTC",
    "America/New_York", "America/Chicago", "America/Denver", "America/Los_Angeles",
    "America/Anchorage", "America/Halifax", "America/Sao_Paulo",
    "Europe/London", "Europe/Paris", "Europe/Berlin", "Europe/Madrid",
    "Europe/Moscow", "Africa/Johannesburg",
    "Asia/Dubai", "Asia/Kolkata", "Asia/Shanghai", "Asia/Tokyo", "Asia/Singapore",
    "Australia/Sydney", "Pacific/Auckland",
)


# How times of day read across the app (the screensaver clock, the weather
# page's hourly strip and sunrise/sunset, "last checked" style timestamps):
#   auto - the existing rendering for each surface (24-hour on the clock and
#          weather strip, the browser locale for browser-rendered stamps)
#   12   - 12-hour with AM/PM (the screensaver shows 3:42 with a small PM)
#   24   - 24-hour (the screensaver shows 15:42)
# Fleet-synced with the timezone (see SATELLITE_PULL_FIELDS): both are "how
# does a time read" choices, and every surface in one kitchen should agree.
CLOCK_FORMATS = ("auto", "12", "24")
_DEFAULT_CLOCK_FORMAT = "auto"

# Which measurements the kitchen reference pages lead with and the AI writes
# recipes in: US customary (cups, ounces, Fahrenheit) or metric (grams,
# milliliters, Celsius). Fleet-wide like the clock format.
UNIT_SYSTEMS = ("us", "metric")
_DEFAULT_UNIT_SYSTEM = "us"

# What the kiosk screensaver draws. "bounce" (the gliding logo and clock) and
# "photos" (the USB slideshow) are the originals; "toasters" (the flying
# toasters homage) and "starfield" (stars streaming from centre) are the retro
# canvas modes. An unknown value falls back to "bounce" both server-side (the
# save validator below) and in the browser (screensaver.js normalizes it), so
# the setting is always safe.
SCREENSAVER_MODES = ("bounce", "photos", "toasters", "starfield")
_DEFAULT_SCREENSAVER_MODE = "bounce"


def format_time_of_day(hour: int, minute: int, clock_format: str) -> str:
    """A wall-clock time as text per the clock_format setting. Pure.

    "12" reads 3:42 PM; "24" (and "auto", the keep-current-behaviour value)
    reads 15:42. Out-of-range values are taken modulo a day so a bad input
    still renders something sane rather than raising."""
    h = int(hour) % 24
    m = int(minute) % 60
    if clock_format == "12":
        suffix = "AM" if h < 12 else "PM"
        return f"{h % 12 or 12}:{m:02d} {suffix}"
    return f"{h:02d}:{m:02d}"


def resolve_timezone(name: str):
    """A ZoneInfo for the configured tz name, the system local zone when unset,
    or None if the name is invalid (caller then falls back to local/UTC).

    Pure and import-safe: zoneinfo is stdlib on 3.9+, and a bad name degrades to
    the system zone rather than raising, so a typo never breaks timestamp
    rendering."""
    from datetime import datetime
    try:
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
    except Exception:
        return None
    if name:
        try:
            return ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError, OSError):
            pass  # fall back to system local
    # System local zone: astimezone() with no argument uses the OS local tz.
    return datetime.now().astimezone().tzinfo


def format_local(epoch: float, name: str = "", fmt: str = "%Y-%m-%d %H:%M %Z",
                 clock_format: str = "auto") -> str:
    """Format a UTC epoch as a local wall-clock string in the given tz name.

    Returns "" for a falsy/invalid epoch so the UI can show "never". Timestamps
    are stored as UTC epochs (unambiguous) and only rendered through here, so the
    displayed zone always follows the timezone setting. When clock_format is
    "12", the %H:%M part of fmt renders as 3:42 PM instead of 15:42; "auto" and
    "24" keep the 24-hour reading."""
    if not epoch:
        return ""
    from datetime import datetime, timezone as _tz
    try:
        dt = datetime.fromtimestamp(float(epoch), _tz.utc)
    except (TypeError, ValueError, OverflowError, OSError):
        return ""
    zone = resolve_timezone(name)
    if zone is not None:
        dt = dt.astimezone(zone)
    if clock_format == "12" and "%H:%M" in fmt:
        # The 12-hour reading contains no % directives, so it is safe to splice
        # into the format string before strftime.
        fmt = fmt.replace("%H:%M", format_time_of_day(dt.hour, dt.minute, "12"))
    return dt.strftime(fmt)


def nav_chrome_hidden(nav_visibility: str, has_streamdeck: bool, ui_scale: str) -> bool:
    """Resolve whether the floating nav should be hidden for this device.

    Named "chrome" to avoid confusion with the nav_hidden setting, which is the
    comma-separated list of individually hidden nav tabs.

    Pure so it can be unit-tested and reused by the template context. "auto"
    hides the on-screen nav on a Stream-Deck kiosk at large or extra-large
    scale, where the deck already navigates and screen space is scarce;
    otherwise the nav shows. New installs default to "hidden"
    (_DEFAULT_NAV_VISIBILITY); a saved setting wins."""
    if nav_visibility == "hidden":
        return True
    if nav_visibility == "shown":
        return False
    return bool(has_streamdeck) and ui_scale in ("large", "xlarge")


def timer_chips_hidden(timer_chips: str, ui_scale: str) -> bool:
    """Resolve whether the floating timer chips are suppressed for this device.

    Pure, like nav_chrome_hidden above, so it can be unit-tested and reused by
    the template context. "auto" (the default) hides the chips at large or
    extra-large interface scale, where a small kiosk panel has no spare room
    and oversize chips would cover content; at every other scale they show
    whenever a timer is running."""
    if timer_chips == "off":
        return True
    if timer_chips == "on":
        return False
    return ui_scale in ("large", "xlarge")

# Deployment modes chosen on the first wizard step. They steer the rest of
# setup and (on a Pi) what the first-boot provisioner installs:
#   server     - Pantry Raider on a general server; connect to separately
#                running Grocy/Mealie. The only non-Pi mode.
#   pi_hosted  - everything runs on this Pi (Pantry Raider + Grocy + Mealie),
#                with or without an attached display (kiosk auto-enables when a
#                display is present, and a display can be added later).
#   pi_remote  - thin client: this device only drives a Stream Deck and/or
#                kiosk pointed at an existing Pantry Raider server on the LAN.
#                No local Docker/Grocy/Mealie; runs on low-spec hardware.
DEPLOYMENT_MODES = {
    "server":    {"label": "Server hosted", "pi": False, "local_stack": True,
                  "remote": False},
    "pi_hosted": {"label": "Pi Hosted",     "pi": True,  "local_stack": True,
                  "remote": False},
    "pi_remote": {"label": "Pi Remote",     "pi": True,  "local_stack": False,
                  "remote": True},
}
_DEFAULT_DEPLOYMENT_MODE = "server"


# Curated, vision-capable model suggestions per provider, newest first. The
# setup UI offers these in a dropdown with the note as guidance and always
# keeps a free-text override for a model not listed here. Update as providers
# ship new models; the override means an outdated list never blocks anyone.
# The first entry of each list should be the one a new install is best off
# with, and it should match the field default on Settings below.
AI_MODELS = {
    "gemini": [
        {"id": "gemini-3.8-flash",       "note": "Fast, low cost, multimodal. Best default for photos and barcodes."},
        {"id": "gemini-3.5-flash-lite",  "note": "Cheapest and fastest; fine for simple labels."},
        {"id": "gemini-4-argon",         "note": "Highest accuracy, slower and pricier. For tricky receipts."},
        {"id": "gemini-2.5-flash",       "note": "Older model. Google only serves it to accounts that already used it."},
        {"id": "gemini-2.5-pro",         "note": "Older model. Google only serves it to accounts that already used it."},
        {"id": "gemini-2.5-flash-lite",  "note": "Older model. Google only serves it to accounts that already used it."},
    ],
    "openai": [
        {"id": "gpt-6-luna",   "note": "Fast, cheap, multimodal. Good default."},
        {"id": "gpt-6.1-sol",  "note": "Higher accuracy for a moderate price."},
        {"id": "gpt-6-astra",  "note": "Most capable for hard images; costs much more."},
    ],
    "anthropic": [
        {"id": "claude-haiku-5-5",   "note": "Fast, cheap, vision-capable. Good default."},
        {"id": "claude-sonnet-5-5",  "note": "Balanced accuracy and cost."},
        {"id": "claude-opus-5-5",    "note": "Most capable; for difficult receipts."},
        {"id": "claude-opus-4-8",    "note": "Previous generation, still capable."},
    ],
    "ollama": [
        {"id": "gemma4:e4b",     "note": "Good default for local vision. About 10 GB of RAM."},
        {"id": "gemma4:e2b",     "note": "Smaller and faster; for low-RAM machines."},
        {"id": "qwen3.5:4b",     "note": "Compact and strong at reading labels and receipts."},
        {"id": "qwen3.5:9b",     "note": "Better accuracy, needs more RAM."},
        {"id": "minicpm-v4.6",   "note": "Tiny and fast; lower accuracy."},
        {"id": "llava:7b",       "note": "Older model. Still works if you already pulled it."},
    ],
}

# AI providers that only read photos, receipts and barcodes and cannot write
# free text (recipes, suggestions, nutrition). Forager's proxy has fixed task
# kinds, none of them writing; see Settings.ai_writes_recipes.
AI_PROVIDERS_WITHOUT_WRITING = frozenset({"cloud"})

# What the app says where a writing feature is unavailable on Forager.
AI_WRITING_UNAVAILABLE_MSG = (
    "Forager reads grocery photos, receipts and barcodes, but it does not "
    "write recipes, recipe ideas or nutrition estimates. To use this, add your "
    "own AI provider key in Settings, Scanning & AI.")


# Retired (or retiring) cloud model ids and what replaces them. A saved
# settings.json, an env var, or a satellite pull can still carry an id the
# provider no longer serves, which would make every AI call fail. Each rule is
# (id prefix, replacement, date the provider shuts the old id down); the id is
# only swapped once that date has arrived, so a model that still works is left
# alone until it stops working. Prefixes cover dated snapshots
# (claude-haiku-4-5-20251001, gemini-2.0-flash-001). Ollama models are never
# remapped: a model the user pulled keeps running locally for as long as they
# keep it.
_RETIRED_AI_MODELS: tuple[tuple[str, str, str], ...] = (
    # Google shut the 1.5 family down on 2025-09-24 (older .env files still
    # carry gemini-1.5-flash) and the 2.0 family on 2026-06-01.
    ("gemini-1.5",            "gemini-3.8-flash",      "2025-09-24"),
    ("gemini-2.0-flash-lite", "gemini-3.5-flash-lite", "2026-06-01"),
    ("gemini-2.0-flash",      "gemini-3.8-flash",      "2026-06-01"),
    # Anthropic retires Claude Haiku 4.5 no sooner than 2026-10-15; the
    # Claude 3 models are already gone.
    ("claude-haiku-4-5",      "claude-haiku-5-5",      "2026-10-15"),
    ("claude-3-haiku",        "claude-haiku-5-5",      "2026-04-19"),
    ("claude-3-5-haiku",      "claude-haiku-5-5",      "2026-02-19"),
    ("claude-3-5-sonnet",     "claude-sonnet-5-5",     "2025-10-28"),
    ("claude-3-7-sonnet",     "claude-sonnet-5-5",     "2026-02-19"),
    ("claude-3-opus",         "claude-opus-5-5",       "2026-01-05"),
    # OpenAI shutdowns, per their deprecations page.
    ("gpt-4.1-nano",          "gpt-6-luna",            "2026-10-23"),
    ("gpt-4o-mini",           "gpt-6-luna",            "2027-01-14"),
    ("gpt-4o",                "gpt-6-luna",            "2027-01-14"),
    ("gpt-4.1-mini",          "gpt-6-luna",            "2027-01-14"),
    ("gpt-4.1",               "gpt-6-luna",            "2027-01-14"),
)

# The settings fields that hold a cloud model id.
_AI_MODEL_FIELDS = ("gemini_model", "openai_model", "anthropic_model", "enrich_model")


def replacement_for_retired_model(model, today=None):
    """The model to use instead of ``model`` if the provider has retired it.

    Returns None when ``model`` is still served (or unknown, or not a string).
    ``today`` is an ISO date string or a date, for tests; it defaults to the
    current date. The longest matching prefix wins so gemini-2.0-flash-lite
    is not caught by the gemini-2.0-flash rule.
    """
    import datetime as _dt
    rule = model_retirement(model)
    if rule is None:
        return None
    if today is None:
        today = _dt.date.today()
    if isinstance(today, str):
        today = _dt.date.fromisoformat(today)
    if today < _dt.date.fromisoformat(rule[1]):
        return None
    return rule[0]


def model_retirement(model):
    """``(replacement, shutdown date)`` for a model id with a known shutdown.

    Returns the rule whether or not the date has passed (None for a model
    with no known shutdown, or not a string), so a caller can warn ahead of
    time. The longest matching prefix wins.
    """
    if not isinstance(model, str) or not model.strip():
        return None
    m = model.strip()
    if m.startswith("models/"):
        m = m[len("models/"):]
    best = None
    for prefix, repl, shutdown in _RETIRED_AI_MODELS:
        if m == prefix or m.startswith(prefix + "-"):
            if best is None or len(prefix) > len(best[0]):
                best = (prefix, repl, shutdown)
    return None if best is None else (best[1], best[2])


def migrate_retired_ai_models(data: dict, today=None) -> dict:
    """The model fields in ``data`` whose ids are retired, mapped to replacements.

    Returns only the changed keys (an empty dict when nothing needs to move),
    so callers can apply and persist exactly those and leave every other
    setting untouched. Pure: ``data`` is not modified.
    """
    changes: dict = {}
    if not isinstance(data, dict):
        return changes
    for key in _AI_MODEL_FIELDS:
        repl = replacement_for_retired_model(data.get(key), today)
        if repl:
            changes[key] = repl
    return changes


# The field defaults before FoodAssistant-dug16 moved them to current models.
# An install that never saved a model id ran on these. If it actually uses
# that provider, the old default is pinned on load so the install keeps the
# model it has been running (an Ollama box keeps llava:7b, which it pulled),
# instead of silently jumping to a model it may not have. A retired pinned id
# is then moved on by the rules above like any saved one.
_PREVIOUS_AI_MODEL_DEFAULTS = {
    "gemini_model": ("gemini", "gemini-2.5-flash"),
    "openai_model": ("openai", "gpt-4o-mini"),
    "ollama_model": ("ollama", "llava:7b"),
}


def previous_default_ai_models(saved: dict) -> dict:
    """Model fields to pin to their old defaults for an existing install.

    ``saved`` is the settings.json content. Only a provider the install uses
    (as its vision or enrichment provider) is pinned, and only when the file
    holds no value for that model (and, for a cloud provider, the file holds
    its API key). Pure.
    """
    if not isinstance(saved, dict) or not saved:
        return {}
    used = {saved.get("vision_provider") or "gemini", saved.get("enrich_provider") or ""}
    pins = {}
    for key, (provider, old) in _PREVIOUS_AI_MODEL_DEFAULTS.items():
        if provider not in used or saved.get(key):
            continue
        # A cloud provider only ran on the old default if it had a key; one
        # with no key yet is better off starting on the new default.
        if provider != "ollama" and not saved.get(f"{provider}_api_key"):
            continue
        pins[key] = old
    return pins


def theme_info(name: str) -> dict:
    """Resolve a theme name to its descriptor, falling back to the default.

    For the "custom" theme the returned ``mode`` follows the stored
    ``custom_theme_base`` ("light"/"dark") so data-bs-theme matches the chosen
    base, rather than the placeholder mode in the THEMES table.
    """
    if name == "custom" or (isinstance(name, str) and name.startswith("custom:")):
        # A custom theme (the live editor "custom", or a saved "custom:<id>")
        # has no vendored stylesheet/overlay; its colours come from swatches.
        colors = resolve_custom_colors(name)
        base = colors.get("base", "dark") if colors else "dark"
        return {"label": "Custom", "mode": base if base in ("light", "dark") else "dark",
                "stylesheet": None, "overlay": None}
    return dict(THEMES.get(name, THEMES[_DEFAULT_THEME]))


# -- Named custom themes (FoodAssistant-nw49) -------------------------------

_CUSTOM_COLOR_KEYS = ("primary", "accent", "bg", "surface", "text")


def _custom_themes_list() -> list[dict]:
    raw = getattr(settings, "custom_themes", []) or []
    return [t for t in raw if isinstance(t, dict) and t.get("id")]


def custom_theme_by_id(theme_id: str) -> dict | None:
    """Return the saved custom theme with this id, or None."""
    for t in _custom_themes_list():
        if t.get("id") == theme_id:
            return t
    return None


def resolve_custom_colors(name: str | None = None) -> dict | None:
    """Colours (base + five swatches) for the active custom theme.

    For ``ui_theme == "custom"`` this is the live swatch buffer; for
    ``"custom:<id>"`` it is the named saved theme's stored colours. Returns
    None when ``name`` is not a custom theme, so callers can branch cheaply.
    """
    if name is None:
        name = getattr(settings, "ui_theme", "")
    if name == "custom":
        return {
            "base":    getattr(settings, "custom_theme_base", "dark"),
            "primary": settings.custom_theme_primary,
            "accent":  settings.custom_theme_accent,
            "bg":      settings.custom_theme_bg,
            "surface": settings.custom_theme_surface,
            "text":    settings.custom_theme_text,
        }
    if isinstance(name, str) and name.startswith("custom:"):
        saved = custom_theme_by_id(name.split(":", 1)[1])
        if saved:
            return {
                "base":    saved.get("base", "dark"),
                "primary": saved.get("primary", settings.custom_theme_primary),
                "accent":  saved.get("accent", settings.custom_theme_accent),
                "bg":      saved.get("bg", settings.custom_theme_bg),
                "surface": saved.get("surface", settings.custom_theme_surface),
                "text":    saved.get("text", settings.custom_theme_text),
            }
    return None


def active_custom_name() -> str:
    """Display name of the active saved custom theme, or '' when none/legacy."""
    name = getattr(settings, "ui_theme", "")
    if isinstance(name, str) and name.startswith("custom:"):
        saved = custom_theme_by_id(name.split(":", 1)[1])
        if saved:
            return str(saved.get("name", ""))
    return ""


def ui_scale_factor(name: str) -> float:
    """Resolve a UI scale name to its zoom factor, falling back to the default."""
    return UI_SCALES.get(name, UI_SCALES[_DEFAULT_UI_SCALE])["factor"]


# Advanced display safe-area inset, one edge in pixels. A kiosk panel can show
# fewer pixels than the browser lays out into (a rotated DSI panel reports a
# wider CSS viewport than the visible screen, so flush-right chrome runs off the
# edge), and some HDMI panels hide a rim behind the bezel. This nudges the kiosk
# content in from an edge. Kept to a sane 0-200 px so a stray value can never
# push the whole interface off-screen. 0 (the default) changes nothing.
DISPLAY_MARGIN_MAX = 200


# Saveable settings where None is a real value ("not known yet") rather than
# "leave this alone". save() and apply() skip None for every other key, so
# without this a token change could never forget the old token's answer.
_NULLABLE_SAVEABLE = frozenset({"ha_token_admin"})


def clamp_display_margin(value) -> int:
    """Clamp a per-edge display margin to a whole number of pixels in 0..MAX.

    Accepts ints, floats, or numeric strings; anything unparseable becomes 0.
    """
    try:
        px = int(round(float(value)))
    except (TypeError, ValueError):
        return 0
    if px < 0:
        return 0
    if px > DISPLAY_MARGIN_MAX:
        return DISPLAY_MARGIN_MAX
    return px


# -- Per-setting metadata -----------------------------------------------------
#
# Every setting declares how it is handled once, on its own field in Settings
# below, and the lists the rest of the app reads (_SAVEABLE,
# SATELLITE_PULL_FIELDS, SATELLITE_WITHHELD_FIELDS, UNSIGNED_COSMETIC_FIELDS,
# SECRET_SETTING_KEYS, and the /setup/save request model) are worked out from
# those fields after the class. A plain ``name: type = default`` field is a
# saved, device-local setting that the settings form does not post; wrap the
# default in setting(...) to say anything more.

_SETTING_META_KEY = "setting"


def setting(default=PydanticUndefined, *, save: bool = True, form=False,
            pull: bool = False, withheld: bool = False, cosmetic: bool = False,
            secret: bool = False, **field_kwargs):
    """A Settings field default carrying how the setting is handled.

    save: persisted to settings.json and restored from it (``_SAVEABLE``).
        Off only for values that come from the host environment alone.
    form: accepted by the /setup/save request. True takes the field's type and
        default; "optional" makes it ``<type> | None = None``, so a section
        that does not post it leaves the stored value alone. Fields whose
        request shape differs further are overridden in routers/setup/_common.py.
    pull: a satellite pulls it from its main server and shows it read-only
        (``SATELLITE_PULL_FIELDS``).
    withheld: a relaying server keeps it to itself (``SATELLITE_WITHHELD_FIELDS``).
    cosmetic: applied by a satellite even from an unsigned settings reply
        (``UNSIGNED_COSMETIC_FIELDS``): look and feel only.
    secret: a credential, redacted from backups and support bundles and never
        rendered back into the page (``SECRET_SETTING_KEYS``).
    """
    if form not in (False, True, "optional"):
        raise ValueError(f"setting(form=...) must be True, False or 'optional', not {form!r}")
    meta = {}
    if not save:
        meta["save"] = False
    if form:
        meta["form"] = form
    for key, on in (("pull", pull), ("withheld", withheld),
                    ("cosmetic", cosmetic), ("secret", secret)):
        if on:
            meta[key] = True
    return Field(default, json_schema_extra={_SETTING_META_KEY: meta}, **field_kwargs)


def setting_meta(field_info) -> dict:
    """The setting(...) metadata of a Settings field, {} for a plain field."""
    extra = field_info.json_schema_extra
    if isinstance(extra, dict):
        meta = extra.get(_SETTING_META_KEY)
        if isinstance(meta, dict):
            return meta
    return {}


# Saved settings that are properties on Settings rather than fields, with the
# same flags setting() takes. mealie_connected is computed live on a server
# and only stored on a satellite, which pulls the server's answer instead of
# its Mealie key.
_PROPERTY_SETTINGS = {
    "mealie_connected": {"pull": True},
}

# Kitchen appliances the user owns, used to steer the AI cook suggestions so it
# only proposes dishes the kitchen can actually make, and to rank the Shop
# page's product picks (FoodAssistant-k2kv). Each entry is
# (key, label, group, default_on). "group" is "major" or "minor" purely for how
# the checklist is laid out; "default_on" pre-checks the everyday items so a new
# install is useful before the user touches anything. Keys are stable ids stored
# in settings.kitchen_appliances; labels can be reworded without a migration.
KITCHEN_APPLIANCES = [
    # Major: the big, common, mostly-assumed kitchen workhorses.
    ("stove", "Stovetop", "major", True),
    ("oven", "Oven", "major", True),
    ("microwave", "Microwave", "major", True),
    ("refrigerator", "Refrigerator", "major", True),
    ("freezer", "Freezer", "major", True),
    ("toaster", "Toaster", "major", True),
    ("blender", "Blender", "major", True),
    ("dishwasher", "Dishwasher", "major", False),
    ("toaster_oven", "Toaster oven", "major", False),
    ("air_fryer", "Air fryer", "major", False),
    ("slow_cooker", "Slow cooker", "major", False),
    ("pressure_cooker", "Pressure cooker / Instant Pot", "major", False),
    ("rice_cooker", "Rice cooker", "major", False),
    ("stand_mixer", "Stand mixer", "major", False),
    ("food_processor", "Food processor", "major", False),
    ("sous_vide", "Sous vide", "major", False),
    ("deep_fryer", "Deep fryer", "major", False),
    ("grill", "Grill / BBQ", "major", False),
    ("smoker", "Smoker", "major", False),
    ("bread_machine", "Bread machine", "major", False),
    ("dehydrator", "Dehydrator", "major", False),
    ("ice_cream_maker", "Ice cream maker", "major", False),
    # Minor: smaller tools and specialty cookware.
    ("immersion_blender", "Immersion blender", "minor", False),
    ("hand_mixer", "Hand mixer", "minor", False),
    ("cast_iron", "Cast iron skillet", "minor", False),
    ("wok", "Wok", "minor", False),
    ("dutch_oven", "Dutch oven", "minor", False),
    ("griddle", "Griddle", "minor", False),
    ("waffle_iron", "Waffle iron", "minor", False),
    ("panini_press", "Panini press", "minor", False),
    ("bun_steamer", "Bun / food steamer", "minor", False),
    ("pizza_stone", "Pizza stone", "minor", False),
    ("mandoline", "Mandoline", "minor", False),
    ("spiralizer", "Spiralizer", "minor", False),
    ("kitchen_scale", "Kitchen scale", "minor", False),
    ("meat_thermometer", "Meat thermometer", "minor", False),
    ("mortar_pestle", "Mortar and pestle", "minor", False),
    ("microplane", "Microplane / zester", "minor", False),
    ("garlic_press", "Garlic press", "minor", False),
    ("rolling_pin", "Rolling pin", "minor", False),
    ("pastry_bag", "Piping / pastry bag", "minor", False),
    ("torch", "Kitchen torch", "minor", False),
    ("pasta_roller", "Pasta roller", "minor", False),
    ("pasta_extruder", "Pasta extruder", "minor", False),
    # Stand-mixer attachments: the common KitchenAid-style add-ons. Grouped on
    # their own so the checklist can label them clearly; each is only useful if
    # you own a compatible stand mixer.
    ("sm_pasta_roller_cutter", "Pasta roller and cutter set", "attachment", False),
    ("sm_meat_grinder", "Meat grinder", "attachment", False),
    ("sm_spiralizer", "Spiralizer attachment", "attachment", False),
    ("sm_food_processor", "Food processor attachment", "attachment", False),
    ("sm_ice_cream_maker", "Ice cream maker attachment", "attachment", False),
    ("sm_grain_mill", "Grain mill", "attachment", False),
    ("sm_sausage_stuffer", "Sausage stuffer", "attachment", False),
]

# Stable id -> label, and the default-on id list, derived once from the catalog.
KITCHEN_APPLIANCE_LABELS = {key: label for key, label, _g, _d in KITCHEN_APPLIANCES}
KITCHEN_APPLIANCE_KEYS = tuple(key for key, *_rest in KITCHEN_APPLIANCES)
DEFAULT_KITCHEN_APPLIANCES = [key for key, _l, _g, default_on in KITCHEN_APPLIANCES if default_on]


def units_clause(unit_system: str) -> str:
    """A short sentence asking the AI to write measurements in metric.

    Returns "" for US units, the AI's usual habit, so the prompt is left as it
    was. Pure, so it is unit-testable without settings.
    """
    if unit_system != "metric":
        return ""
    return (
        "Write every measurement in metric units: grams and kilograms for "
        "weight, milliliters and liters for volume, centimeters for size, and "
        "Celsius for temperatures. Do not use cups, ounces, pounds or Fahrenheit."
    )


def appliances_clause(keys) -> str:
    """A short sentence listing the owned appliances for the AI cook prompt.

    Returns "" when nothing is selected (so the prompt is left unconstrained).
    Unknown ids are dropped, so a stale saved key never leaks into the prompt.
    Pure, so it is unit-testable without settings.
    """
    labels = [KITCHEN_APPLIANCE_LABELS[k] for k in (keys or [])
              if k in KITCHEN_APPLIANCE_LABELS]
    if not labels:
        return ""
    return (
        "Available kitchen appliances: " + ", ".join(labels)
        + ". Prefer recipes that can be made with this equipment; do not require "
        "appliances that are not listed."
    )


# Stream Deck key rendering style (FoodAssistant-fygv). Pushed into the deck's
# config.toml so the controller picks them up. "rich" is a subtle gradient,
# "glass" a glassmorphism panel, "minimal" the flat legacy fill, "clean" a
# plain dark face with no coloured background. icon_color "full" tints glyphs
# with the action accent, "mono" keeps them monochrome, "color" composites the
# bundled full-colour icon (best paired with the "clean" style).
STREAMDECK_KEY_STYLES = ("rich", "minimal", "glass", "clean")
STREAMDECK_ICON_COLORS = ("full", "mono", "color")

_DEFAULT_GROCY_URL = "http://grocy:80"

# Settings.saved_setting_keys's one-entry cache: "entry" holds the stat key
# of the settings.json it last read and the set of keys that file held.
_SAVED_KEYS_CACHE: dict = {}

_LOCALHOST_HOSTS = {"localhost", "127.0.0.1", "::1", "0.0.0.0"}
# Docker-compose service hostnames for the local stack (pi_hosted / server).
# These resolve only inside the compose network, so a browser-facing link
# pointing at one (e.g. http://grocy) is never reachable from a phone or PC.
# Treat them like localhost when rewriting browser links (FoodAssistant-r9r7):
# the API wiring still uses the raw base_url, only the browser link is rewritten
# to the LAN host:port.
_INTERNAL_SERVICE_HOSTS = {"grocy", "mealie", "ollama"}

# The Pi host bridge (see routers/setup) reports the real host hostname. On a
# pi_hosted appliance the app runs in a host-network container whose own
# socket.gethostname() can be the container name (e.g. "foodassistant-service")
# rather than the Pi's LAN hostname, so <that>.local would not resolve. Asking
# the bridge gives the device's actual hostname, whatever the user named it.
_HOST_BRIDGE_URL = "http://127.0.0.1:9299"


# _bridge_hostname memo (FoodAssistant-0hwez): the settings render asks for
# the device hostname several times, and each ask was a fresh synchronous HTTP
# round trip to the bridge (up to its 1.5s timeout when the bridge is busy).
# A hostname changes about never, so one answer (success OR failure) is kept
# for a minute; the hostname-change endpoint invalidates it on the spot.
_BRIDGE_HOSTNAME_TTL = 60.0
_bridge_hostname_cache: tuple[float, str] | None = None  # (asked_at, name)


def invalidate_hostname_cache() -> None:
    """Forget the memoized bridge hostname so the next ask hits the bridge.

    Called after a hostname change lands through the bridge, so links built
    from device_hostname() pick the new name up immediately."""
    global _bridge_hostname_cache
    _bridge_hostname_cache = None


def _bridge_hostname() -> str:
    """Real host hostname from the Pi host bridge, or '' if unavailable.

    Only consulted on a Raspberry Pi appliance (where the bridge runs on
    127.0.0.1:9299 and answers instantly); skipped elsewhere so a missing bridge
    never adds latency to a page render or connection test. Best-effort with a
    short timeout regardless, and memoized for a minute either way so a page
    render never pays for the same answer twice.
    """
    global _bridge_hostname_cache
    try:
        from .hardware import is_raspberry_pi
        if not is_raspberry_pi():
            return ""
    except Exception:
        return ""
    import time as _time
    now = _time.monotonic()
    cached = _bridge_hostname_cache
    if cached is not None and now - cached[0] < _BRIDGE_HOSTNAME_TTL:
        return cached[1]
    name = ""
    try:
        import httpx
        # No X-Bridge-Token here: GET /hostname is on the bridge's exempt
        # read-only list, and services.bridge imports this module, so the
        # token helper cannot be used from config without a circular import.
        r = httpx.get(f"{_HOST_BRIDGE_URL}/hostname", timeout=1.5)
        if r.status_code == 200:
            name = ((r.json() or {}).get("hostname") or "").strip()
    except Exception:
        name = ""
    _bridge_hostname_cache = (now, name)
    return name


def _lan_ip() -> str:
    """This host's outbound LAN address, or '' if it cannot be determined.

    Used as a fallback browser host when no stable hostname is available. It is
    the current address (it can change when DHCP reassigns), so it is only a last
    resort behind the mDNS hostname.
    """
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("8.8.8.8", 80))
            return sock.getsockname()[0]
    except OSError:
        return ""


def device_hostname() -> str:
    """The device's own hostname for building browser-facing links.

    Resolution order, most stable first:
      1. a user-set override (settings.device_hostname), trimmed of any scheme;
      2. the real host hostname reported by the Pi host bridge;
      3. socket.gethostname() (the process view; correct off-appliance).
    Never returns a localhost alias. May return '' if nothing usable is found.
    """
    override = (getattr(settings, "device_hostname", "") or "").strip()
    if override:
        # Accept a bare name or a full host; keep only the hostname portion.
        from urllib.parse import urlparse
        if "://" in override:
            override = urlparse(override).hostname or override
        return override.rstrip("/")
    bridge = _bridge_hostname()
    if bridge and bridge.lower() not in _LOCALHOST_HOSTS:
        return bridge
    name = socket.gethostname().strip()
    if name and name.lower() not in _LOCALHOST_HOSTS:
        return name
    return ""


def browser_host() -> str:
    """Best stable hostname (no port) for LAN browser links.

    Prefers <hostname>.local (stable across DHCP) and falls back to the current
    LAN IP only when no hostname is resolvable. Returns '' if neither is found.
    """
    name = device_hostname()
    if name:
        # Avoid doubling the suffix if the user already entered one.
        if "." in name:
            return name
        return f"{name}.local"
    return _lan_ip()


def _is_lan_url(url: str) -> bool:
    """True when the URL's host is directly reachable from a browser on the LAN.

    That means a private (RFC 1918) IP address or an mDNS (.local) hostname.
    Loopback addresses and compose-internal service names (grocy, mealie) are
    not reachable from another device, and a public hostname is the reverse
    proxy route, not the LAN one, so all of those return False.
    """
    from urllib.parse import urlparse
    host = (urlparse(url).hostname or "").lower()
    if not host or host in _LOCALHOST_HOSTS or host in _INTERNAL_SERVICE_HOSTS:
        return False
    if host.endswith(".local"):
        return True
    import ipaddress
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return ip.is_private and not ip.is_loopback and not ip.is_link_local


def _satellite_link_url(base_url: str, public_url: str, server_host: str, port: int) -> str:
    """Browser link for a backend that lives on a satellite's main server.

    A satellite sits on the same LAN as its server, so links prefer a
    LAN-reachable address over the server's public reverse-proxied URL:
      1. keep the pulled base URL when it is already LAN-reachable (a private
         IP or a .local hostname);
      2. otherwise point at the main server's LAN host on the backend's
         published port (the pulled base is usually the server's
         compose-internal or loopback address, unreachable from here);
      3. fall back to the public URL only when no LAN address is known.
    """
    base = (base_url or "").rstrip("/")
    if base and _is_lan_url(base):
        return base
    if server_host:
        return f"http://{server_host}:{port}"
    if public_url:
        return public_url.rstrip("/")
    return _mdns_rewrite(base, port) if base else ""


def _mdns_rewrite(url: str, port: int) -> str:
    """If url points to localhost, rewrite it to a LAN-reachable browser URL.

    This makes browser-facing links work from other devices on the LAN without
    requiring a static IP. It prefers the current LAN IP, because that works even
    on networks where mDNS (<hostname>.local) does not resolve (FoodAssistant-pmcu,
    FoodAssistant-wjua), and falls back to the mDNS hostname when the IP cannot be
    determined. These links are regenerated on every page render, so a DHCP IP
    change is picked up the next time the page loads. If no host can be resolved
    the original URL is returned unchanged. The loopback address is kept for the
    behind-the-scenes API wiring (grocy_base_url / mealie_base_url); only the
    browser-facing link is rewritten.
    """
    from urllib.parse import urlparse
    parsed = urlparse(url)
    if parsed.hostname in _LOCALHOST_HOSTS or parsed.hostname in _INTERNAL_SERVICE_HOSTS:
        host = _lan_ip() or browser_host()
        if host:
            return f"http://{host}:{port}"
    return url


class Settings(BaseSettings):
    # env_ignore_empty: a variable that is present but EMPTY (the shape every
    # copy of .env.example and the Unraid stack ships, e.g. GROCY_BASE_URL=)
    # must not count as "set". Without it pydantic-settings records the blank
    # in model_fields_set, the settings.json overlay below skips that key, and
    # the install comes back from every restart with the address and keys the
    # setup page saved wiped out.
    model_config = SettingsConfigDict(
        env_file=".env", extra="ignore", env_ignore_empty=True)

    # Vision provider: gemini | ollama | openai | anthropic
    vision_provider: str = setting("gemini", form=True, pull=True)
    gemini_api_key: str = setting("", form=True, pull=True, withheld=True, secret=True)
    gemini_model: str = setting("gemini-3.8-flash", form=True, pull=True)

    ollama_base_url: str = setting("http://ollama:11434", form=True, pull=True, withheld=True)
    ollama_model: str = setting("gemma4:e4b", form=True, pull=True)

    openai_api_key: str = setting("", form=True, pull=True, withheld=True, secret=True)
    openai_model: str = setting("gpt-6-luna", form=True, pull=True)

    anthropic_api_key: str = setting("", form=True, pull=True, withheld=True, secret=True)
    anthropic_model: str = setting("claude-opus-4-8", form=True, pull=True)

    # Additional API keys per cloud provider, beyond the primary key stored in
    # <provider>_api_key above. Maps provider name -> ordered list of extra
    # keys, e.g. {"gemini": ["AIza...second", "AIza...third"]}. The primary key
    # is always tried first; the extras give the app spare keys to fall back to
    # when one is rate-limited or revoked. Set in the setup wizard.
    ai_extra_keys: dict = setting({}, form=True, secret=True)

    # AI token budget (Pantry Raider). A per-calendar-month cap on AI tokens for
    # this instance, for users on their own API key who want to bound spend. 0 =
    # no budget (unlimited). Usage is tracked in data_dir/ai_usage.json; when the
    # month's usage reaches the budget, AI photo/enrichment calls are declined
    # until the next month or the budget is raised. Foundation for cloud per-user
    # quotas.
    ai_token_budget: int = setting(0, form=True)

    # Forager (docs/design/cloud-platform.md). The optional paid
    # AI proxy: link this install to a cloud account and photo analysis,
    # receipt parsing, and barcode enrichment run through the cloud with no
    # API key of your own. cloud_base_url is the cloud service address (env
    # CLOUD_BASE_URL overrides it, mainly for testing against a local or
    # staging cloud). cloud_instance_token is the long-lived bearer token
    # issued when a pairing code is redeemed; non-empty means linked. Both are
    # deliberately per-device (not satellite-synced): each install pairs
    # itself and appears as its own instance on the account.
    cloud_base_url: str = "https://forager.pantryraider.app"
    cloud_instance_token: str = setting("", secret=True)

    # Set only when an account is connected BEFORE first-time setup is finished,
    # the one moment those routes answer without a login. It holds a random
    # marker that also goes into the connecting browser's session, so the save
    # that finishes setup can tell "the owner connected this on the AI step"
    # apart from "someone else on the network connected it while the wizard was
    # still open", and drop the connection in the second case. Cleared the
    # moment setup completes. A secret: it is the browser-binding value that
    # decides whether the connection survives, so it stays out of backups and
    # the support bundle.
    cloud_link_session: str = setting("", secret=True)

    def cloud_linked(self) -> bool:
        """True when this install holds a Forager instance token."""
        return bool(self.cloud_instance_token)

    # Community recipes (Forager, FoodAssistant-l2hk). When the install is
    # linked to a Forager account, the shared community recipe catalog shows up
    # in recipe browsing and search alongside Mealie and the web sources, and a
    # recipe can be shared back to the community. Defaults on so a freshly
    # linked install sees community recipes without extra setup; it only has any
    # effect while linked (each install pairs itself, like the token above).
    forager_recipes_enabled: bool = setting(True, form="optional")

    def forager_recipes_active(self) -> bool:
        """True when community recipes should appear: the source is enabled and
        this install is linked to a Forager account. Browsing keys off this so
        the community source is simply absent when unlinked or turned off."""
        return bool(self.forager_recipes_enabled and self.cloud_instance_token)

    # Community shelf life (FoodAssistant-ezkh). Two independent choices:
    #
    # share_expiry_learning: OPT-IN, off by default. When on, correcting or
    # setting an item's best-by date on the Pending review screen contributes
    # one anonymous data point (barcode when the product has one, normalized
    # product name, storage kind, the chosen shelf life in days, and what the
    # app would have suggested) to the community shelf-life dataset on Forager.
    # No account is needed, and nothing that identifies the user, the device,
    # or the time of day is ever sent (see services/expiry_learning.py and
    # docs/community-shelf-life.md). When off, nothing is captured at all, not
    # even locally.
    share_expiry_learning: bool = setting(False, form=True)
    # use_community_expiry: whether the community shelf-life overrides fetched
    # from Forager improve best-by suggestions for new items. Read-only
    # consumption, on by default: it downloads a small aggregated table, sends
    # nothing, and needs no account. The user's own expiry rules always win
    # over a community value (see services/community_expiry.py).
    use_community_expiry: bool = setting(True, form=True)
    # Community barcode fixes (FoodAssistant-mypf0). Two independent choices:
    #
    # share_barcode_corrections: OPT-IN, off by default, and only works with a
    # linked Forager kitchen. When on, fixing a scanned item's name, brand or
    # category on the Pending review screen sends that fix to Forager, where it
    # is published only once enough trusted kitchens agree (see
    # services/barcode_corrections.py and docs/community-barcodes.md). Unlike
    # shelf-life points these carry free text, so each one is tied to the
    # linked account: that is what lets Forager weigh and block contributors.
    share_barcode_corrections: bool = setting(False, form=True)
    # use_community_barcodes: name scanned products from the community feed
    # (and the copy bundled with each release) before Open Food Facts. Read
    # only, on by default, needs no account (services/community_barcodes.py).
    use_community_barcodes: bool = setting(True, form=True)
    # use_kitchen_history: learn from this kitchen's own Grocy journal
    # (FoodAssistant-i9flm). Products thrown out as spoiled again and again get
    # a shorter suggested best-by, and the Shopping page warns before an item
    # runs out. Local only, nothing leaves the install.
    use_kitchen_history: bool = setting(True, form=True)

    # How barcodes are scanned: "usb" = USB/BT HID keyboard-wedge, "camera" =
    # Pi camera / scan engine, "" = not set (user picks on Manage Pantry page).
    scanner_type: str = setting("", form=True)

    # UART barcode scanner (FoodAssistant-x61t): a scanner wired to the Pi's
    # serial pins and driven by the host reader (the gadgets agent). The app
    # owns none of the hardware: it only exposes the enable flag, port, and
    # baud through GET /gadgets/config, and the reader opens the port and reads
    # continuously while a scan page is open (scan_session), POSTing each decode
    # to /pending/scan. Off by default. /dev/serial0 is the Pi's primary UART.
    scanner_uart_enabled: bool = setting(False, form=True)
    scanner_uart_port: str = setting("/dev/serial0", form=True)
    scanner_uart_baud: int = setting(9600, form=True)

    # When True, a keyboard-wedge barcode scanned on ANY page is captured,
    # saved to the pending list, and the browser jumps to the Manage Pantry page.
    # When False, wedge capture only happens on the Manage Pantry page itself.
    barcode_global_capture: bool = setting(True, form=True)

    # Barcode-scan enrichment: "llm" cleans up name/category/storage/shelf-life
    # via the LLM; "off" uses Open Food Facts heuristics only.
    barcode_enrichment: str = setting("llm", form=True, pull=True)
    # When a barcode is not found in Open Food Facts, try the LLM to identify
    # the product by barcode/UPC number. Results are low-confidence guesses
    # for rare or regional products. Default off: enable when enrichment is on.
    barcode_llm_fallback: bool = setting(False, form=True, pull=True)
    # When an item is committed to Grocy, auto-check any matching unchecked
    # shopping-list items (token-matched by name) on the active list backend.
    # On by default: stocking something you had on the list should tick it
    # off without a second step. An install that saved an explicit choice
    # keeps it (settings.json wins over this default).
    barcode_autocheck_shopping: bool = setting(True, form=True, pull=True)
    # Which provider enriches scans: gemini | ollama | openai | anthropic, or
    # "" to follow vision_provider. Set to "ollama" (or VISION_PROVIDER=ollama)
    # for a fully local pipeline.
    enrich_provider: str = setting("", form=True, pull=True)
    # Model override for enrichment; "" uses the chosen provider's model above.
    enrich_model: str = setting("", form=True, pull=True)
    # When on, and an AI provider is already reading an item (a barcode scan, a
    # food photo, or a receipt), also ask it to estimate how long the item keeps
    # and where to store it (refrigerator, freezer, or pantry). The estimate
    # overrides the generic category default, so something like a refrigerated
    # cheesecake is not filed as a room-temperature pantry item. Tri-state:
    # None (never chosen) follows whether AI is set up, so connecting Forager
    # or adding a provider key turns the estimates on with no extra clicks; an
    # explicit True/False saved by the user always wins, so turning it off
    # sticks. Read through llm_expiry_effective(), never directly.
    llm_expiry_enabled: bool | None = setting(None, form=True, pull=True)

    grocy_base_url: str = setting(_DEFAULT_GROCY_URL, form=True, pull=True)
    # Never pulled and withheld from every satellite: a satellite reaches
    # Grocy (and Mealie, below) through the server's /api/proxy hop, which
    # adds the server's own key.
    grocy_api_key: str = setting("", form=True, withheld=True, secret=True)
    # Browser-facing Grocy URL (reverse-proxy / public address). Empty = use base URL.
    grocy_public_url: str = setting("", form=True, pull=True)

    # Admin sign-ins generated by first-run provisioning (services/first_run.py)
    # when Pantry Raider set the backend up itself. Kept so the user can still
    # sign in to Grocy (username admin) or Mealie (changeme@example.com)
    # directly; empty means provisioning never changed that backend's password.
    grocy_admin_password: str = setting("", secret=True)
    mealie_admin_password: str = setting("", secret=True)

    # Which of those generated sign-ins have already been shown while setup is
    # still unfinished, as "<service>:<fingerprint of the password>". Until setup
    # completes there is no login yet, so that reveal answers whoever asks on the
    # network; it therefore answers once per generated password. Provisioning a
    # backend again mints a new password and earns a new showing, and once setup
    # is finished the reveal sits behind the login like the rest of Settings.
    first_run_revealed: list = []

    # Optional override for the device's own hostname, used to build browser
    # links to locally-hosted backends (Grocy, Mealie) as <hostname>.local. Empty
    # means auto-detect (host bridge, then socket.gethostname()). Lets a user pin
    # a stable name when there are several appliances on one LAN, so the link
    # never depends on the device being named "foodassistant".
    device_hostname: str = setting("", form=True)

    # Which address the phone QR code encodes (the "Add items from your phone"
    # modal and the /ui/qr default). "auto" swaps a loopback request host (the
    # kiosk browser reaches the app at localhost) for this device's LAN IP so a
    # scanned code works from a phone on the same network. "public" encodes the
    # public URL below instead, for phones that reach the app from outside.
    qr_url_mode: str = setting("auto", form=True)
    # External address to encode when qr_url_mode is "public", e.g. a
    # reverse-proxied https URL. Empty falls back to the tunnel URL when one is
    # active, then to the auto behavior.
    qr_public_url: str = setting("", form=True)

    def _server_lan_host(self) -> str:
        """The main server's LAN host for building satellite browser links.

        On a satellite, Grocy and Mealie run on the main server, not on this
        device, so browser links point at the server's host on the backend's
        port. Prefers the configured remote_server_url hostname, then the LAN
        IP cached from the last sync, then the server's hostname as .local.
        Returns '' if the server host cannot be determined.
        """
        from urllib.parse import urlparse
        host = urlparse((self.remote_server_url or "").rstrip("/")).hostname or ""
        if host and host.lower() not in _LOCALHOST_HOSTS:
            return host
        ip = (self.remote_server_ip or "").strip()
        if ip:
            return ip
        name = (self.remote_server_host or "").strip()
        if name:
            return name if "." in name else f"{name}.local"
        return ""

    def grocy_link_url(self) -> str:
        """URL for browser-facing Grocy links.

        On a satellite the pulled config describes the main server's Grocy, so
        the link prefers a LAN address (the pulled base if LAN-reachable, else
        the server's LAN host on port 9383) and only falls back to the public
        URL, which usually routes through the server's auth proxy, when no LAN
        address is known (see _satellite_link_url). Otherwise the public URL
        wins when set; a localhost or compose-internal base is rewritten to the
        device hostname (<hostname>.local, or the LAN IP as a fallback) so
        links work from other devices on the LAN.
        """
        if self.is_satellite():
            return _satellite_link_url(
                self.grocy_base_url, self.grocy_public_url, self._server_lan_host(), 9383)
        if self.grocy_public_url:
            return self.grocy_public_url.rstrip("/")
        return _mdns_rewrite(self.grocy_base_url.rstrip("/"), 9383)

    # Mealie (optional connector): recipes, the meal plan, and the shopping
    # list are built in, but an install that already uses Mealie can keep it
    # as the recipe backend (services/recipe_source.py) until migrated.
    # base_url is for API calls (LAN/docker address); public_url is only used
    # for browser links and falls back to base_url.
    mealie_base_url: str = setting("", form=True, pull=True)
    mealie_api_key: str = setting("", form=True, withheld=True, secret=True)
    mealie_public_url: str = setting("", form=True, pull=True)

    def mealie_configured(self) -> bool:
        return bool(self.mealie_base_url and self.mealie_connected)

    # Whether Mealie is actually connected (an address AND a key). A satellite
    # reaches Mealie only through its main server's proxy and is no longer
    # handed the key, so it pulls this yes/no instead (a SATELLITE_PULL_FIELDS
    # entry). On a server it is always computed live. On a satellite it is the
    # pulled answer; until the first pull that carries it, a key pulled from an
    # older server still counts, so an upgraded satellite keeps its Mealie.
    @property
    def mealie_connected(self) -> bool:
        if self.is_satellite():
            pulled = self.__dict__.get("_mealie_connected_pulled")
            if pulled is not None:
                return bool(pulled)
            return bool(self.mealie_api_key)
        return bool(self.mealie_base_url and self.mealie_api_key)

    @mealie_connected.setter
    def mealie_connected(self, value) -> None:
        # Written by the satellite sync and the settings.json overlay; ignored
        # by the getter everywhere but on a satellite.
        self.__dict__["_mealie_connected_pulled"] = bool(value)

    def mealie_link_url(self) -> str:
        """URL for browser-facing Mealie links.

        On a satellite the pulled config describes the main server's Mealie, so
        the link prefers a LAN address (the pulled base if LAN-reachable, else
        the server's LAN host on port 9285) and only falls back to the public
        URL when no LAN address is known (see _satellite_link_url). Otherwise
        the public URL wins when set; a localhost or compose-internal base is
        rewritten to the mDNS hostname so links work from other devices on the
        LAN.
        """
        if self.is_satellite():
            return _satellite_link_url(
                self.mealie_base_url, self.mealie_public_url, self._server_lan_host(), 9285)
        if self.mealie_public_url:
            return self.mealie_public_url.rstrip("/")
        return _mdns_rewrite(self.mealie_base_url.rstrip("/"), 9285)

    # Where the recipe library lives (FoodAssistant-zwwe): "native" (Pantry
    # Raider's own store) or "mealie". Empty means auto: an install with Mealie
    # configured keeps it until the user migrates; everything else is native.
    # Read through services.recipe_source.active_backend(), never directly.
    # This and shopping_backend are pulled, so a satellite reads and forwards
    # against the same stores its server uses.
    recipes_backend: str = setting("", pull=True)

    # Where the shopping list lives: "grocy" (kept next to the inventory) or
    # "mealie". Empty means auto: the list follows Grocy, the inventory
    # backbone, except on an install that still runs its recipe library in
    # Mealie, which keeps the Mealie list it is already using. Read through
    # services.shopping_source.active_backend(), never directly.
    shopping_backend: str = setting("", form=True, pull=True)

    # External recipe suggestions: themealdb | spoonacular | off.
    # TheMealDB's public test key "1" is free; a premium (supporter) key or
    # a Spoonacular key unlocks bigger catalogs.
    recipe_source: str = setting("themealdb", form=True, pull=True)
    themealdb_api_key: str = setting("1", form=True, pull=True, withheld=True, secret=True)
    spoonacular_api_key: str = setting("", form=True, pull=True, withheld=True, secret=True)
    # Your own recipe databases (FoodAssistant-1sfs6): sites that serve the
    # Pantry Raider Recipe Catalog API (docs/recipe-catalogs.md), Deeserved
    # first. Each entry is {"id", "name", "url", "enabled"}; the optional
    # access keys live apart in recipe_catalog_keys ({id: key}) so a backup
    # can redact the keys and still keep the list. Managed on the server
    # through /setup/recipe-catalogs; a satellite forwards its recipe calls
    # there, so neither is pulled.
    recipe_catalogs: list = setting([])
    recipe_catalog_keys: dict = setting({}, secret=True)

    # Suggestion tuning. staple_items: comma-separated pantry items assumed
    # on hand (empty = built-in list). Thresholds in days.
    staple_items: str = setting("", form=True, pull=True)
    cook_ai_context: str = setting("", form=True, pull=True)
    # Kitchen appliances the user owns (list of stable ids from
    # KITCHEN_APPLIANCES). Steers the AI cook suggestions and the Shop page's
    # product picks. Defaults to the everyday items so a fresh install is
    # useful before the user edits anything; an explicit empty list (user
    # unchecked everything) is preserved distinctly from the unset default.
    kitchen_appliances: list = setting(DEFAULT_KITCHEN_APPLIANCES, form=True, pull=True)
    perishable_days: int = setting(14, form=True, pull=True, cosmetic=True)
    expiring_soon_days: int = setting(5, form=True, pull=True, cosmetic=True)
    suggest_per_tier: int = setting(8, form=True, pull=True, cosmetic=True)

    # Bandit Cub content policy (docs/design/bandit-cub.md). What a Cub (a
    # small ESP32 companion display) shows lives here on the server, never in
    # firmware: the device polls GET /cub/summary and renders what it is told.
    # cub_default_view is the idle view ("expiring", "rotation", or "clock");
    # the takeover toggles let running timers or an armed thermometer target
    # seize the display; cub_rotation lists the blocks the idle rotation
    # cycles through; the two second-counts set the rotation dwell and the
    # suggested device poll interval. The expiring window a Cub shows is the
    # existing expiring_soon_days above, shared with every other surface, so
    # there is deliberately no separate cub window setting. Per-Cub overrides
    # live on the device's registry row (models.CubDevice.overrides).
    cub_default_view: str = setting("expiring", form="optional")
    cub_timers_take_over: bool = setting(True, form="optional")
    cub_probes_take_over: bool = setting(True, form="optional")
    # An active fridge/freezer or door alarm outranks everything on a Cub
    # (FoodAssistant-5c61): the view goes to "alert" while an alarm is live.
    cub_alerts_take_over: bool = setting(True, form="optional")
    cub_rotation: list = setting(["expiring", "pending"], form=True)
    cub_rotate_seconds: int = setting(12, form="optional")
    cub_poll_seconds: int = setting(15, form="optional")
    # Automatic Cub firmware updates (FoodAssistant-abm5). On by default, the
    # same posture as the appliance's auto_update: a Cub checks its own
    # server for the firmware that matches this install and installs it on its
    # own, waiting for a quiet moment (no ringing timer, no alarm on screen,
    # no pairing code showing). Turn it off and a Cub only updates when
    # someone asks it to.
    cub_auto_update: bool = setting(True, form="optional")
    # BLE status broadcast (FoodAssistant-yl6u): when on, a Pi device running
    # the gadgets reader advertises a tiny Cub-summary packet over Bluetooth
    # (counts, soonest timer, one probe temperature; never names or tokens)
    # for battery e-ink displays and radio-only receivers. Off by default;
    # the reader daemon picks the flag up from GET /gadgets/config.
    cub_ble_advertise: bool = setting(False, form="optional")
    # BLE advertisement relay (FoodAssistant-nn3u): the other direction. When
    # on, a Cub with its radio up listens for the kitchen sensors it is told
    # to watch for and forwards their raw advertisements to POST /cub/ble-adv,
    # which decodes them with the same decoders the reader daemon uses. That
    # gives a server with no Bluetooth radio of its own (Docker on a NAS) the
    # fridge hygrometers, door sensors, and shelf buttons near any Cub. Off by
    # default: it costs the Cub radio time and the server a little CPU, and it
    # only does anything on a Cub running firmware that supports the relay.
    cub_ble_relay: bool = False

    # Navigation: comma-separated tab keys. nav_order sets display order
    # (unlisted tabs follow in default order); nav_hidden hides tabs.
    nav_order: str = setting("", form=True)
    nav_hidden: str = setting("", form=True)

    # Custom navigation tabs (FoodAssistant-9gdz). User-created top-level entries
    # or submenu children, each a dict {id, label, icon, url, parent}. "id" is a
    # stable key (auto-prefixed "custom_"), "url" is a root-relative href or a
    # full external link, "parent" is the key of the tab this nests under (empty
    # for a top-level tab). See navigation.py for validation and tree building.
    custom_nav_tabs: list = setting([], form=True)
    # Ids of custom tabs whose link was refused as unsafe and already reported
    # in the action inbox, so the same tab is not reported again on every load.
    nav_blocked_notified: list[str] = []

    # Parent assignments for nesting EXISTING (built-in) tabs under another tab,
    # as a child key -> parent key map. A built-in tab listed here renders inside
    # its parent's dropdown instead of as a top-level link. Custom tabs carry
    # their own "parent" field instead, so this map only covers built-ins.
    nav_parents: dict = setting({}, form="optional")

    # UI colour theme. One of the keys in THEMES (dark | light | bootswatch | custom).
    ui_theme: str = setting(_DEFAULT_THEME, form=True, pull=True, cosmetic=True)

    # Custom theme builder (FoodAssistant-hatd). When ui_theme == "custom" the
    # app emits an inline stylesheet from these swatches instead of loading a
    # vendored theme file. custom_theme_base picks the Bootstrap light/dark base
    # the overrides layer onto (so data-bs-theme matches). The five colours map
    # onto the most visible Bootstrap variables: primary (buttons/links/active),
    # accent (secondary accent), bg (page background), surface (cards/inputs/
    # tertiary chrome) and text (body text). A small curated set, not full
    # freeform, so any combination stays cohesive. Defaults are a tasteful slate
    # dark palette that mirrors the stock dark theme.
    custom_theme_base: str = setting("dark", form=True)
    custom_theme_primary: str = setting("#4f9dff", form=True)
    custom_theme_accent: str = setting("#34d399", form=True)
    custom_theme_bg: str = setting("#0d1117", form=True)
    custom_theme_surface: str = setting("#161b22", form=True)
    custom_theme_text: str = setting("#e6edf3", form=True)

    # Saved, named custom themes (FoodAssistant-nw49). Each entry is a dict:
    # {"id", "name", "base", "primary", "accent", "bg", "surface", "text"}. A
    # theme is selected by setting ui_theme to "custom:<id>"; the live swatches
    # above remain the working/editor buffer and back the legacy bare "custom"
    # theme. resolve_custom_colors() picks the right colour set for the active
    # ui_theme so templates do not need to branch.
    custom_themes: list = []

    # Background image (FoodAssistant-e2t6). An optional image painted behind the
    # whole UI on a fixed layer. background_image_url is either an external URL
    # or the internal serve route "setup/background/image?v=<hash>" set when a
    # file is uploaded (the file lives at data_dir/background.<ext>).
    # background_opacity (0-100) is the image layer's opacity; lower keeps text
    # readable. Empty url = no background image (the theme colour shows as before).
    background_image_url: str = setting("", form=True)
    background_opacity: int = setting(40, form=True)

    # UI scale. One of the keys in UI_SCALES; applied as a document zoom on the
    # kiosk display only, so the interface fits a small or large hardware panel
    # without changing what other browsers see.
    ui_scale: str = setting(_DEFAULT_UI_SCALE, form=True)

    # Rotation (degrees) of the attached hardware display. One of
    # DISPLAY_ROTATIONS; applied to the kiosk display only.
    display_rotation: int = setting(_DEFAULT_DISPLAY_ROTATION, form=True)

    # Type of the attached hardware display. One of DISPLAY_TYPES. The first-boot
    # provisioner reads this to install panel specific boot overlays and touch
    # udev rules (e.g. a Waveshare HDMI touchscreen HAT). "generic" applies none.
    display_type: str = setting(_DEFAULT_DISPLAY_TYPE, form=True)

    # Advanced display: per-edge safe-area inset (pixels) for the attached kiosk
    # panel. Nudges the interface in from an edge so nothing is clipped on a panel
    # whose visible area is smaller than the browser's viewport. Device-local (each
    # panel differs), so deliberately NOT satellite-pulled. 0 = no inset; the kiosk
    # also auto-corrects the common case where the CSS viewport is wider than the
    # screen, so these usually stay 0 and only get dialed in for a stubborn panel.
    display_margin_top: int = setting(0, form="optional")
    display_margin_right: int = setting(0, form="optional")
    display_margin_bottom: int = setting(0, form="optional")
    display_margin_left: int = setting(0, form="optional")

    # Hardware declared in the wizard (Pi modes only). has_streamdeck enables
    # the controller setup hints; streamdeck_key_count is 6, 15, or 32.
    # display_touch flags a touch-compatible kiosk screen for future UI hints.
    has_streamdeck: bool = setting(False, form=True)
    streamdeck_key_count: int = setting(0, form=True)
    display_touch: bool = setting(False, form=True)

    # Clockwise rotation (degrees) of the Stream Deck's rendered key faces, one
    # of DISPLAY_ROTATIONS. It mirrors the deck controller's config.toml
    # `rotation` and is stamped into the pushed deck config, so a deck mounted
    # sideways or in portrait is a saved setting a hardware preset can apply.
    # Default 0 leaves every existing deck exactly as it is.
    streamdeck_rotation: int = setting(0, form=True)

    # On-screen Start Page (Pantry Raider): an optional full-screen launcher that
    # works like an on-screen Stream Deck. start_page_enabled turns it on (off by
    # default); start_page_keys is the grid size (6, 15, or 32); start_page_layout
    # is an ordered list of slot tokens, each a built-in action key, a
    # "custom:<id>" reference into streamdeck_key_overrides (shared with the
    # physical deck), or "" for a blank key. The keys scale to fill the screen.
    # Glance is the home screen by default (FoodAssistant-gg33): start_page_enabled
    # defaults on so the Glance tab shows and floats to the top of the nav via
    # _start_first(). start_page_mode picks what /ui/start renders: "glance" is a
    # preset of the same launcher grid (keys auto-built from the top-level nav
    # pages, sized to fit them, plus a row of notification pills;
    # FoodAssistant-7598), "custom" is the arrange-your-own launcher built from
    # start_page_layout (seeded from the Glance arrangement until a layout is
    # saved). Existing installs keep whatever they saved; only the fresh-install
    # default changed.
    start_page_enabled: bool = setting(True, form=True)
    start_page_mode: str = setting("glance", form="optional")
    start_page_keys: int = setting(15, form=True)
    start_page_layout: list = setting([], form="optional")

    # Suggested Custom Buttons (FoodAssistant-1a8h): ids of suggestions the user
    # dismissed from the Start Page / Stream Deck editors' "Suggested" section
    # (see services/suggested_actions.py), so a dismissed suggestion stays
    # hidden even though the underlying purchase/cook signal that produced it
    # is still true. Shared between both editors since it is one suggestion
    # list either way.
    start_page_suggestions_dismissed: list = []

    # Idle timeouts (minutes). 0 = disabled. display_idle_timeout puts the
    # kiosk display to sleep after N minutes without user interaction.
    # streamdeck_idle_timeout blanks the Stream Deck after N minutes without
    # a key press.
    display_idle_timeout: int = setting(0, form=True)
    streamdeck_idle_timeout: int = setting(0, form=True)

    # Auto-return to the home page after inactivity on a kiosk (FoodAssistant-6e5m).
    # A walk-up kiosk left on a sub-page (someone checked a recipe, then walked
    # away) should drift back to the home screen so the next person starts fresh.
    # Off by default; when on, after `kiosk_auto_home_seconds` of no touch the
    # kiosk navigates to whatever leads the nav (the same home the brand logo
    # goes to). Pages in `kiosk_auto_home_exempt` are left alone: you do not want
    # the screen to jump away mid-cook, mid-forecast, or while watching a camera.
    # The exempt list is comma-separated nav tab keys. Kiosk-only (the browser
    # script no-ops off a kiosk); device-local, like the other display settings.
    kiosk_auto_home_enabled: bool = setting(False, form="optional")
    kiosk_auto_home_seconds: int = setting(120, form="optional")
    kiosk_auto_home_exempt: str = setting(
        "cook,current_recipe,weather,camera,timers", form="optional")

    # Two-pane split view for ultrawide or tall kiosk panels
    # (FoodAssistant-dqpq), e.g. a Waveshare 480x1920 bar display. When on, a
    # kiosk boot lands on /ui/split: two app pages share the display, side by
    # side on a wide panel and stacked on a tall one, each pane an iframe of
    # its own page. kiosk_split_primary / kiosk_split_secondary are nav page
    # keys (app/navigation.py NAV_TABS) picking what each pane starts on;
    # kiosk_split_lock_primary keeps the first pane on its page (Glance as an
    # always-on status panel is the headline pairing) while the second pane
    # browses the whole app normally. Device-local, like the rest of the
    # kiosk display settings: the split exists because of the panel's shape,
    # and every panel differs.
    kiosk_split_enabled: bool = setting(False, form="optional")
    kiosk_split_primary: str = setting("start", form="optional")
    kiosk_split_secondary: str = setting("add", form="optional")
    kiosk_split_lock_primary: bool = setting(True, form="optional")

    # Wake the sleeping display when the device is physically moved or bumped
    # (Pi appliance with an LSM6DSOX accelerometer fitted). "auto" turns it on
    # exactly when the sensor is present; "on" and "off" force it. Pushed to
    # the host bridge together with the display sleep timeout, and harmless on
    # hardware without the sensor.
    wake_on_motion: str = setting("auto", form=True)

    # Wake the sleeping display when an LD2410C mmWave presence sensor sees
    # someone walk up (Pi appliance, wired to GPIO17 / physical pin 11; see
    # docs/hardware/presence-sensor.md). Same "auto"/"on"/"off" semantics as
    # wake_on_motion: "auto" turns it on once the sensor has actually shown a
    # reading; pushed to the host bridge alongside the display sleep timeout
    # and wake_on_motion, and harmless on hardware without the sensor.
    wake_on_presence: str = setting("auto", form=True)

    # Show a small presence indicator on the kiosk display (FoodAssistant-99vy):
    # a ghosted icon in a corner that lights and gently pulses while the
    # LD2410C presence sensor reads someone, so a sensor install can be
    # verified standing at the glass, no SSH needed. Default True is harmless
    # everywhere: the kiosk script renders nothing unless the host bridge
    # reports the sensor as actually readable, so installs without the sensor
    # never see it.
    presence_indicator_enabled: bool = setting(True, form="optional")

    # On-screen kiosk screensaver (FoodAssistant-y65x), minutes idle before it
    # shows, 0 = off. Unlike display_idle_timeout (which powers the panel off
    # via the host bridge), the screensaver is a soft layer drawn by the kiosk
    # browser: the page dims to a floating clock and any touch dismisses it.
    # For panels where full blanking is unwanted (slow wake, backlight quirks).
    screensaver_minutes: int = setting(0, form=True)
    # How fast the screensaver logo glides: slow / normal / fast.
    screensaver_speed: str = setting("normal", form="optional")
    # What the screensaver shows (see SCREENSAVER_MODES): "bounce" (the gliding
    # logo and clock), "photos" (a slideshow from the attached USB drive's
    # photos folder, falling back to the logo when no drive or no photos are
    # present), "toasters" (the flying toasters homage), or "starfield" (stars
    # streaming from the centre). An unknown value falls back to "bounce".
    screensaver_mode: str = setting("bounce", form="optional")
    # Where the screensaver runs: off (the default) keeps the idle behaviour on
    # kiosk browsers only; on, ANY browser viewing this install (a desktop or a
    # phone included) dims to the screensaver after the same idle minutes. The
    # test button and dismissal work the same everywhere either way.
    screensaver_all_clients: bool = setting(False, form=True)
    # How big the floating timer pills render on the screensaver: normal /
    # large / xlarge. Small panels viewed from across the kitchen want large
    # (FoodAssistant, Dan's request: pills read small on certain displays).
    screensaver_pill_scale: str = setting("normal", form="optional")
    # Photo slideshow options. screensaver_photo_seconds: how long each photo
    # stays up (2 to 120). screensaver_ken_burns: the slow pan/zoom drift on
    # each photo (on by default; off holds each photo still).
    screensaver_photo_seconds: int = setting(25, form="optional")
    screensaver_ken_burns: bool = setting(True, form="optional")
    # How far the Ken Burns drift pans and zooms across each photo: slow,
    # normal, or fast. The earlier fixed drift barely moved on a small panel
    # viewed from across the kitchen, so this sets how much the frame travels
    # over the seconds a photo is up. normal is clearly visible, fast is a
    # bolder sweep, slow is a gentle glide.
    screensaver_ken_burns_speed: str = setting("normal", form="optional")
    # Where the photo slideshow gets its pictures (FoodAssistant-af1l).
    # Google Photos and iCloud do not offer reliable read access for
    # third-party apps (Google removed the Library API read scopes in March
    # 2025 and iCloud has no public API), so the sources here are ones that
    # actually keep working: "built-in" (the USB drive folder on a Pi
    # appliance, the original behaviour), "folder" (a photos folder under
    # data_dir or any mounted path), "immich" (an album on a self-hosted
    # Immich server, read via its API key), or "urls" (a plain list of
    # direct image links). Any failure or an empty source falls back to the
    # bouncing logo, so the setting is always safe.
    photo_source: str = setting("built-in", form="optional")
    # Folder for the "folder" source. Blank means data_dir/photos, so photos
    # dropped into the app's data directory (or a share mounted there) just
    # work with no path to type.
    photo_folder: str = setting("", form="optional")
    # Immich connection for the "immich" source: the server's base URL, an
    # API key (a secret; blank on save keeps the stored one), and the album
    # id to play (from the album page URL).
    immich_base_url: str = setting("", form="optional")
    immich_api_key: str = setting("", form=True, secret=True)
    immich_album_id: str = setting("", form="optional")
    # Direct image links for the "urls" source, one per line.
    photo_urls: str = setting("", form="optional")
    # Show the Pantry Raider mark across the Stream Deck keys while the kiosk
    # display sleeps (FoodAssistant-zttc). The deck follows the display: the
    # raccoon appears when the display blanks and the page returns when it
    # wakes. Device-local like streamdeck_key_style: it describes what this
    # device's deck does, so it is deliberately not synced from the server.
    streamdeck_logo_when_display_off: bool = setting(True, form=True)

    # On-screen keyboard for kiosk touchscreens (FoodAssistant-wo9j). A wall
    # panel has no physical keyboard, so in kiosk mode a bottom-docked keyboard
    # slides up whenever a text field gains focus. On by default; turn it off
    # per device when the kiosk has an attached keyboard. Device-local, like
    # the rest of the kiosk display settings.
    osk_enabled: bool = setting(True, form=True)

    # On-screen floating navigation menu (FoodAssistant-bzuu). position is the
    # server default ("off" hides it; otherwise a corner: top-left, top-right,
    # bottom-left, bottom-right). A drag on the device overrides it per-device
    # via localStorage. orientation is "vertical" (a column) or "horizontal" (a
    # row) and is also overridable per-device (FoodAssistant-76mw), since a tall
    # phone and a wide wall display want different shapes.
    # floating_nav_autohide_streamdeck hides it when a Stream Deck is connected,
    # since the deck already provides navigation. Default ON (FoodAssistant-yzjr
    # follow-up, Dan 2026-07-11): a device with a deck attached had the on-screen
    # nav showing on top of the deck's own navigation, which is redundant; it
    # only ever hides when a deck is actually present, so the default is harmless
    # on a deckless screen.
    floating_nav_position: str = setting("off", form=True)
    floating_nav_orientation: str = setting("vertical", form=True)
    floating_nav_autohide_streamdeck: bool = setting(True, form=True)

    # Whether the on-screen navigation chrome shows at all (see NAV_VISIBILITY /
    # nav_hidden). "auto" hides it on a Stream-Deck-driven large/xlarge kiosk.
    nav_visibility: str = setting(_DEFAULT_NAV_VISIBILITY, form=True)

    # Floating timer chips (see TIMER_CHIPS / timer_chips_hidden). "auto" shows
    # them except at large/xlarge interface scale.
    timer_chips: str = setting(_DEFAULT_TIMER_CHIPS, form=True)

    # Display timezone for timestamps shown in the UI. "" follows the system
    # clock (NTP-synced on a Pi); an IANA name (e.g. "America/New_York")
    # overrides it. Timestamps are stored as UTC epochs and rendered through
    # format_local(), so this only changes how they read. Fleet-wide: set once
    # on the main server, pulled by satellites (which apply it to their own
    # host clock on sync), so it is not a per-device option on a Pi Remote.
    timezone: str = setting("", form=True, pull=True)

    # 12/24-hour reading for times of day (see CLOCK_FORMATS). "auto" keeps
    # each surface's existing rendering; "12" and "24" force one reading on the
    # screensaver clock, the weather page, and server-rendered timestamps.
    # Pulled alongside the timezone so every surface in the kitchen agrees.
    clock_format: str = setting(_DEFAULT_CLOCK_FORMAT, form=True, pull=True, cosmetic=True)

    # "us" or "metric" (see UNIT_SYSTEMS): which units the Kitchen Guide and
    # the converter lead with, and the units AI-written recipes use. Pulled
    # with the clock format so every kitchen surface agrees.
    unit_system: str = setting(_DEFAULT_UNIT_SYSTEM, form=True, pull=True, cosmetic=True)

    # Update-check bookkeeping (FoodAssistant-lq01): when the app last checked
    # for a new version (UTC epoch), and what it found, so the UI can show a
    # "last checked" line without re-checking on every page load.
    update_last_checked: float = 0.0
    update_last_latest: str = ""
    update_last_available: bool = False

    # Optional scheduled reboot for a kiosk appliance (FoodAssistant-wvwm):
    # "HH:MM" 24h local time, or "" to disable. Applied on the host via the
    # bridge as a systemd timer. Frequency (FoodAssistant-8x4u) is "off",
    # "nightly", or "weekly"; "" keeps the pre-frequency behaviour, where a
    # set time alone means nightly, so existing installs keep rebooting as
    # they did. The day applies to weekly only: 0=Sunday .. 6=Saturday.
    scheduled_reboot_time: str = setting("", form=True)
    scheduled_reboot_frequency: str = setting("", form=True)
    scheduled_reboot_day: int = setting(0, form=True)

    # Stream Deck weather widget. Held at the app level (not just in the
    # controller's config.toml) so a satellite can pull them from the main
    # server via the satellite config sync (FoodAssistant-bra). location is a
    # city, zip, or "lat,lon" (empty = auto-detect from device IP); units is
    # "f" or "c". Mirrored into config.toml when the deck config is written.
    streamdeck_weather_location: str = setting("", form=True, pull=True, cosmetic=True)
    streamdeck_weather_units: str = setting("f", form=True, pull=True, cosmetic=True)
    # Weather data server (Pantry Raider). The base URL of an Open-Meteo API,
    # default the public instance. Advanced users can point this at a self-hosted
    # Open-Meteo. The "/v1/forecast" path is appended by the weather service.
    # Used by both the on-screen Weather page and the Stream Deck weather key.
    weather_api_base: str = setting("https://api.open-meteo.com", form=True)

    # Stream Deck key visual style, pushed into the deck's config.toml
    # (FoodAssistant-fygv). key_style: rich | minimal | glass | clean.
    # icon_color: full (accent-tinted glyphs) | mono (monochrome) | color
    # (bundled full-colour icons). Neither is pulled by a satellite: they are a
    # per-deck look owned by the device the deck is attached to, so a
    # satellite's own choice sticks (FoodAssistant-ys79).
    streamdeck_key_style: str = setting("rich", form=True)
    streamdeck_icon_color: str = setting("full", form=True)

    # Cameras shown on the kiosk camera page and pushed to the Stream Deck
    # (FoodAssistant-oewn). A list of dicts, each {name, stream_url,
    # snapshot_url}: stream_url is the live feed for the kiosk page (an .m3u8 HLS
    # stream or an MJPEG URL), snapshot_url is a still image the deck can show.
    # Held at the app level so a satellite mirrors the server's cameras via the
    # satellite config sync (see SATELLITE_PULL_FIELDS).
    streamdeck_cameras: list = setting([], form=True, pull=True)

    # Home Assistant connection, shared by the Stream Deck HA keys and the camera
    # discovery helper (FoodAssistant-cr50). Held at the app level (not just the
    # deck's config.toml) so it can be set from the server or a Pi, has one source
    # of truth, and is pulled by a satellite so a second Pi remote inherits the
    # credentials without re-entering them. ha_base_url is the HA instance URL;
    # ha_token is a long-lived access token (HA profile, Security). ha_slots maps
    # the five deck keys ha_1..ha_5 to entities (each {entity_id, service, label}).
    # ha_slots is LEGACY (FoodAssistant-yzjr): the slot editor is gone from
    # Settings in favour of custom ha_action keys built with the entity picker,
    # but the setting stays saveable and synced so devices that already have
    # slots configured (or ha_1..ha_5 on a saved deck layout) keep working.
    streamdeck_ha_base_url: str = setting("", form=True, pull=True)
    streamdeck_ha_token: str = setting("", form=True, pull=True, withheld=True, secret=True)
    streamdeck_ha_slots: list = setting([], form=True, pull=True)
    # Which Home Assistant key policy this install enforces (0 = the rules from
    # before 0.21). Device-local and never pulled; a satellite follows its
    # server through upstream_ha_policy_version instead.
    ha_key_policy_version: int = 0
    # Where the Home Assistant token above came from: "" for a token saved
    # before 0.21, "owner-legacy" when the integration handed over its owner's
    # token, "dedicated" for the integration's limited account, "manual" for
    # a token pasted in Settings. ha_token_admin records whether Home
    # Assistant reports the token's user as an administrator (None: not
    # checked yet) and ha_token_expires its expiry when known (ISO-8601 text).
    ha_token_kind: str = ""
    ha_token_admin: bool | None = None
    ha_token_expires: str = ""

    # On-screen Home Assistant event channel (FoodAssistant-*): when enabled, the
    # kiosk and web UI poll for events pushed from HA (a rest_command in an
    # automation) and show notification toasts and camera pop-ups on the display.
    # ha_camera_popup_seconds is the default time a popped-up camera stays up.
    # Both are pulled so a satellite kiosk behaves like its server (HA still
    # pushes the events to each instance itself).
    ha_events_enabled: bool = setting(False, form=True, pull=True)
    ha_camera_popup_seconds: int = setting(20, form=True, pull=True)

    # Status icons on kitchen displays: small see-through icons in a top
    # corner while a thermometer reports or a Home Assistant entity is in a
    # chosen state (the fridge door open, the oven on). status_icons is the
    # list of items, each {id, name, icon, source, entity_id, match, state,
    # above, device_id}, cleaned by services/status_icons.normalize_items.
    # Shared across the kitchen: a satellite pulls all three and shows the
    # main server's answer, since the server holds the Home Assistant
    # connection and the thermometer readings. Off and empty by default.
    status_icons_enabled: bool = setting(False, form=True, pull=True)
    status_icons: list = setting([], form=True, pull=True)
    status_icons_position: str = setting("top_right", form=True, pull=True)

    # Quiet mode (FoodAssistant-soj1): silence the audible timer chime so alerts
    # are visual only (the timer window still highlights a finished timer).
    # Device-local on purpose, so each kiosk decides its own noise.
    quiet_mode: bool = setting(False, form=True)

    # User-defined reference rows shown on the Conversions page, each a dict
    # {label, value} (for example {"label": "Stick of butter", "value": "113 g /
    # 8 tbsp"}). Pure reference text alongside the built-in cheat sheet.
    # Device-local on purpose: each kiosk keeps its own cheat sheet.
    convert_custom_rows: list = setting([], form=True)

    # Advanced Stream Deck per-key overrides set in the setup page. A JSON list
    # where each entry is a dict with "slot" (grid index), "type" (ha_action |
    # timer | weather | default) and type-specific fields (entity_id/service,
    # minutes, location, label, icon). Mirrored into the controller's config.toml
    # as "key_overrides" so the deck applies them on top of the default layout.
    # Pulled by satellites, so a custom key built on the main server appears on
    # every deck in the fleet (FoodAssistant-n0r1).
    streamdeck_key_overrides: list = setting([], form=True, pull=True)

    # Deployment mode chosen in the wizard (one of DEPLOYMENT_MODES). Empty
    # until the user picks one. "pi_remote" is a SATELLITE: it runs the full
    # app but installs no local Grocy/Mealie stack. It pulls all backend config
    # (Grocy/Mealie/AI keys and the expiry defaults) from a main server and then
    # talks to those backends directly. See SATELLITE_PULL_FIELDS.
    deployment_mode: str = setting("", form=True)
    # Satellite only: base URL of the main Pantry Raider server to pull config
    # from (e.g. http://192.168.1.50:9284), plus the API key used to authenticate
    # that pull. Unused in the other modes.
    remote_server_url: str = setting("", form=True)
    upstream_api_key: str = setting("", form=True, secret=True)
    # Satellite only, all three written only by services/satellite.py after a
    # verified pull and never pulled themselves. fleet_relay is the server's
    # relay block ({"v": 1, "caps": [...], "ai_available": ..., ...}): the
    # services the server runs on this satellite's behalf, so the satellite
    # needs no copy of those keys. upstream_credential_id names this device's
    # own credential on the server. upstream_ha_policy_version is the server's
    # Home Assistant key policy version (0 when the server sent none); both
    # deployment switches reset it to 0.
    fleet_relay: dict = {}
    upstream_credential_id: str = ""
    upstream_ha_policy_version: int = 0
    # Satellite only: last known-good LAN IP of the main server, cached on each
    # successful sync. Used as a fallback when the configured .local hostname
    # stops resolving (mDNS down on the network), so the satellite stays wired
    # to its server (FoodAssistant-xwn0). Written only when the IP changes.
    remote_server_ip: str = ""
    # Satellite only: the main server's hostname, learned from the sync response.
    # Lets a satellite configured with a bare IP fall back to <host>.local when
    # DHCP reassigns the server's IP, so it reconnects without a manual edit
    # (FoodAssistant-k9a8). Written only when it changes.
    remote_server_host: str = ""
    # Satellite only: an optional numeric PIN that gates the kiosk UI. A
    # satellite turns the UI password off by default (the main server owns
    # access control), so this is a lightweight, touchscreen-friendly lock for
    # the local screen. Empty means no PIN gate.
    kiosk_pin: str = setting("", form=True, secret=True)
    # When True and the kiosk is PIN-locked, allow unauthenticated users to
    # browse read-only (GET requests pass through without a PIN). POST/PUT/
    # PATCH/DELETE from unauthenticated users are rejected with 403.
    kiosk_readonly_when_locked: bool = setting(False, form="optional")

    def pin_lock_active(self) -> bool:
        """True when the numeric kiosk PIN should gate the UI (satellite only)."""
        return self.is_satellite() and bool(self.kiosk_pin)

    def pin_stamp(self) -> str:
        """A short mark of the PIN as it is stored now. A session that
        unlocked carries the mark, so changing the PIN locks every browser
        that unlocked with the old one."""
        import hashlib
        return hashlib.sha256(("pin-stamp:" + (self.kiosk_pin or "")).encode()).hexdigest()[:16]

    def pin_unlocked(self, session) -> bool:
        """True when this session unlocked with the PIN in force now. A
        session from before the mark existed (a bare True) is taken as
        unlocked once and given the mark, so an update does not ask every
        screen for its PIN again."""
        mark = session.get("pin_ok")
        if mark is True:
            session["pin_ok"] = self.pin_stamp()
            return True
        return bool(mark) and mark == self.pin_stamp()

    def pin_mark_unlocked(self, session) -> None:
        session["pin_ok"] = self.pin_stamp()

    def fleet_relay_active(self, cap: str) -> bool:
        """True when this satellite's server relays the given service for it.

        cap is one of the relay block's caps ("ai", "recipes_external", "ha",
        "camera"). Always False off a satellite, and False until a verified
        pull has stored a relay block."""
        relay = self.fleet_relay
        if not self.is_satellite() or not isinstance(relay, dict):
            return False
        caps = relay.get("caps") or []
        return isinstance(caps, (list, tuple)) and cap in caps

    def upstream_linked(self) -> bool:
        """True when a satellite has a server and a way to sign in to it.

        Either the shared upstream_api_key or this device's own credential
        counts, so every "is this satellite linked" test reads the same."""
        return bool(self.remote_server_url
                    and (self.upstream_api_key or self.upstream_credential_id))

    def ha_connected(self) -> bool:
        """True when Home Assistant is usable from this install.

        On a satellite whose server relays Home Assistant this is the server's
        answer; everywhere else it needs a local address and token."""
        if self.fleet_relay_active("ha"):
            return bool(self.fleet_relay.get("ha_available"))
        return bool(self.streamdeck_ha_base_url and self.streamdeck_ha_token)

    # Set when a pi_hosted appliance is switched to satellite duty in Settings
    # (FoodAssistant-dzx9): its local Grocy/Mealie containers are stopped (data
    # kept on disk) and the mode flips to pi_remote. The flag is what allows the
    # symmetric "return to full stack" control; a device flashed as a plain
    # satellite never has it. The snapshot holds the pre-switch values of the
    # backend fields the satellite sync overwrites (SATELLITE_PULL_FIELDS), so
    # switching back restores the local stack's config exactly.
    hosted_stack_parked: bool = False
    hosted_config_snapshot: dict = setting({}, secret=True)

    # Satellite only: how often to re-pull backend config from the main server,
    # in minutes. 0 disables the periodic refresh (boot + manual sync only).
    satellite_sync_minutes: int = 15

    # Satellite only: result of the most recent pull from the main server, used
    # to show sync health in the setup page. Keys: "at" (ISO-8601 UTC string),
    # "ok" (bool), "applied" (list of field names), "defaults" (int),
    # "error" (str or None). Empty dict means no sync has run yet.
    satellite_last_sync: dict = {}

    # Stable per-device identifier. Auto-generated on first run and persisted so
    # a satellite presents the same identity across reboots and IP changes, and
    # so the main server can track it as one device in its remotes list.
    device_id: str = ""

    def is_remote_mode(self) -> bool:
        return self.deployment_mode == "pi_remote"

    # Clearer name for the same thing: pi_remote == a satellite of a main server.
    def is_satellite(self) -> bool:
        return self.deployment_mode == "pi_remote"

    def is_pi_appliance(self) -> bool:
        """True for the Pi appliance modes (Pi Hosted or Pi Remote), which run
        the host bridge and so support the in-app OTA update. Mode based, not
        hardware detected, so it is stable in tests and headless contexts."""
        return self.deployment_mode in ("pi_hosted", "pi_remote")

    def manages_local_stack(self) -> bool:
        """True when this device runs/controls its own Grocy/Mealie Docker
        stack (server, pi_hosted). A satellite points at a remote stack."""
        return not self.is_satellite()

    def features(self) -> "dict[str, bool]":
        """Which capability groups are active for this deployment_mode.

        Templates and routers use these flags to show or hide sections.
        is_raspberry_pi() is lru_cached (one /proc read for the process life)
        and degrades to False off-Pi, so this stays a cheap dict build even on
        the per-render hot path.
        """
        is_pi = is_raspberry_pi()
        satellite = self.is_satellite()
        return {
            # manages_stack: this device runs local Grocy/Mealie Docker, so it
            # shows the "start/stop local stack" controls. A satellite does not.
            "manages_stack": not satellite,
            # satellite: pulls backend config from a main server; backend config
            # panes are shown read-only and the upstream link pane is shown.
            "satellite": satellite,
            # peripherals: kiosk display + Stream Deck panes (Pi only)
            "peripherals": is_pi,
            # streamdeck: Stream Deck pane visible (Pi + has a deck declared)
            "streamdeck": is_pi and bool(self.has_streamdeck),
            # ai: vision/LLM provider config (always available)
            "ai": True,
        }

    # User-defined storage categories beyond the four built-ins. Each is a
    # dict {key,label,icon,color,bg,location,match}. See storage_categories.py.
    custom_storage_categories: list = setting([], pull=True)
    # Inventory page: a product with more than one best-by date in one place
    # gets a row for each date, and that row's buttons act only on the stock
    # with that date. On by default. Off, each product gets one row per place,
    # with a short line under its name listing how many items have each date.
    # Pulled, so a Pi Remote's Inventory page lists stock like its server's.
    inventory_rows_per_best_by: bool = setting(True, form=True, pull=True)

    data_dir: str = setting("/app/data", save=False)
    secret_key: str = setting("", secret=True)

    # Secure by default: a standalone install must set a password before it is
    # usable (enforced via is_configured). Set AUTH_REQUIRED=false when an
    # outer layer already handles auth: e.g. the HA add-on (Ingress) or a
    # zero-trust proxy like Pangolin: to avoid a redundant second login.
    auth_required: bool = setting(True, form=True)
    auth_password: str = setting("", form=True, secret=True)
    # Optional second password that opens a viewer session: full use of the
    # kitchen pages (inventory, timers, scanning, cooking) but no access to
    # Settings, backups, or updates. Hashed at rest like auth_password. Empty
    # means the feature is off and only the main password logs in.
    viewer_password: str = setting("", form=True, secret=True)
    totp_secret: str = setting("", secret=True)   # legacy base32 secret; empty = TOTP disabled
    # Local two-factor authentication for the app's own login (FoodAssistant-x1ty).
    # local_totp_secret is the base32 authenticator secret (a bearer secret, so
    # it is presented verbatim and cannot be one-way hashed); local_totp_enabled
    # is the switch the login flow and the "expose to the internet" gate check.
    # local_totp_recovery holds the salted hashes of the one-time recovery codes
    # (the plaintext is shown once at enrollment). Existing installs default to
    # off; a legacy totp_secret still counts as active via local_2fa_active().
    local_totp_secret: str = setting("", secret=True)
    local_totp_enabled: bool = False
    local_totp_recovery: list = setting([], secret=True)
    # When the device's two-factor asks for a code (FoodAssistant-qtm5f):
    # "always" (every password sign-in, the behavior before this setting) or
    # "outside" (only when signing in from outside the home network).
    local_totp_scope: str = "always"
    # The sign-in page's one-time "Signing in has changed" note. Decided once,
    # on the first start of the release that brought it: an install that
    # already had a password then shows it until this date (ISO), a new
    # install never does (services/signin_news.py).
    signin_news_checked: bool = False
    signin_news_until: str = ""
    # Passkeys for the admin sign-in (FoodAssistant-kc2cy): one record per
    # enrolled passkey, holding its public key, signature counter and the site
    # name it belongs to (services/passkeys.py). Public keys are not secret, but
    # the list decides who may sign in, so it travels like the other secrets.
    local_passkeys: list = setting([], secret=True)
    # Sign in with your own identity provider over OpenID Connect
    # (services/oidc.py). Off until the issuer, client id and secret are set
    # and the admin links their account, which saves its subject (sub), the
    # one account that may sign in this way, and the address it was linked
    # on. oidc_only hides and refuses the other ways in for people, leaving
    # the device password from home as the way back in.
    oidc_issuer: str = ""
    oidc_client_id: str = ""
    oidc_client_secret: str = setting("", secret=True)
    oidc_name: str = ""
    oidc_subject: str = setting("", secret=True)
    oidc_account: str = ""
    oidc_host: str = ""
    oidc_only: bool = False
    api_key: str = setting("", form=True, secret=True)
    # Additional keys; each satellite can use its own.
    extra_api_keys: list[str] = setting([], form=True, secret=True)
    # What the satellite proxy (/api/proxy) does with a Grocy or Mealie request
    # outside its known list of client paths. "enforce" (the default) refuses
    # it. "report", saved in settings.json or set with PROXY_PATH_POLICY,
    # passes it along and records it for review, so a device that needs an
    # unlisted path keeps working without waiting for a release. Paths that reach admin, user or
    # key management are refused in both modes.
    proxy_path_policy: str = "enforce"
    # Optional human labels for the extra keys above, aligned by index (so
    # extra_api_key_names[2] names extra_api_keys[2]). Lets the admin tell keys
    # apart (e.g. "kitchen pi", "pantry scanner"). Missing/short = unnamed.
    extra_api_key_names: list[str] = []
    # Whether a new satellite on the LAN may ask this server for its own API
    # key with a short on-screen confirmation code (FoodAssistant-4box). The
    # request endpoints are unauthenticated by design (the device has no key
    # yet), so this switch exists to close them entirely; approval always needs
    # a logged-in user, and only private (LAN) addresses are accepted.
    local_device_pairing_enabled: bool = setting(True, form=True)
    # Access settings (0.21). All device-local: never pulled by a satellite,
    # never secret, and saved only through POST /setup/security/settings.
    # Whether the kitchen screen's own browser counts as a signed-in owner.
    kiosk_screen_is_admin: bool = True
    # Extra address ranges treated as this home's LAN (for example a VPN
    # subnet), comma or space separated CIDRs; env LAN_CIDRS. A plain string
    # read leniently by services/lan.py, because pydantic-settings parses a
    # list field from the environment as JSON and a typo would stop the app.
    lan_cidrs: str = ""
    # Host names an install with no password answers to, comma or space
    # separated; env HOME_HOST_NAMES. A plain string for the same reason.
    home_host_names: str = ""
    # Also write each newly minted key into extra_api_keys (named "(mirror)
    # <name>"), so going back to a release before 0.21 keeps every device
    # connected. Turning it off removes the mirrored copies.
    legacy_mirror: bool = True
    # Revoke a legacy key on its own 90 days after its last use once every
    # holder has moved to its own key (a key a satellite or a Cub still holds
    # raises an inbox item instead).
    legacy_key_auto_retire: bool = True
    # Whether older satellites still receive service credentials: "auto"
    # (until every satellite relays through this server), "allow" or "off".
    satellite_legacy_credentials: str = "auto"
    # Per-family "require keys" choices for an install with no password:
    # {"ha": bool, "events": bool, "reader": bool, "display": bool}. Only the
    # families an owner (or a fresh install) set are present.
    require_key_families: dict = {}
    rclone_remote: str = setting("", form=True)          # e.g. "s3:mybucket/foodassistant"
    rclone_schedule_hours: int = setting(0, form=True)   # 0 = disabled; 24 = daily

    # Automatic backups to an attached USB flash drive (FoodAssistant-ch6d).
    # The interval drives the background loop in main.py; 0 turns it off.
    # usb_backup_last records the last successful run (unix time) so the
    # schedule survives restarts instead of resetting its clock.
    usb_backup_interval_hours: int = setting(0, form=True)
    usb_backup_last: float = 0.0

    # Verbose logging to a rotating file under data_dir/logs for support bundles
    # (FoodAssistant-asra). Off by default; raises the app log level to DEBUG.
    debug_logging: bool = False

    # Fleet-wide automatic updates (FoodAssistant-k2kk). On by default. This is a
    # GLOBAL flag: it is pulled by satellites (see SATELLITE_PULL_FIELDS) so a
    # main server and its remotes share one setting and converge on the same
    # version. A Pi appliance auto-applies via the host-bridge OTA; a non-Pi
    # server applies via the Watchtower container in docker-compose.prod.yml.
    auto_update: bool = setting(True, form=True, pull=True)

    # Which updates a device follows (FoodAssistant-wkwx). "stable" installs
    # signed releases only and is the default; "main" follows every pushed
    # change and is meant for test devices. A saved value or UPDATE_CHANNEL
    # always wins over this default (see update_channel_is_explicit), so an
    # install that chose main keeps it. Fleet-wide like auto_update:
    # satellites pull it from their main server so one policy covers every
    # device.
    update_channel: str = setting("stable", form=True, pull=True)

    def update_channel_is_explicit(self) -> bool:
        """True when the channel was chosen, not inherited from the default.

        Chosen means UPDATE_CHANNEL set it (model_fields_set) or settings.json
        holds the key."""
        if "update_channel" in self.model_fields_set:
            return True
        return "update_channel" in self.saved_setting_keys()

    def saved_setting_keys(self) -> frozenset:
        """The keys settings.json holds, that is the settings saved on purpose.

        The file read is cached on (path, mtime) so callers on a hot path pay
        one stat; the inode and size are part of the key too, because save()
        replaces the file and two saves can land inside one tick of a coarse
        file clock. Never raises: an unreadable, non-JSON or non-object file
        counts as holding nothing."""
        sf = Path(self.data_dir) / "settings.json"
        try:
            st = sf.stat()
            key = (str(sf), st.st_mtime_ns, st.st_ino, st.st_size)
        except (OSError, ValueError):
            return frozenset()
        # One tuple, read and replaced whole, so a concurrent caller never
        # pairs one file's key with another file's answer.
        cached = _SAVED_KEYS_CACHE.get("entry")
        if cached is not None and cached[0] == key:
            return cached[1]
        try:
            data = json.loads(sf.read_text())
        except Exception:  # OSError, ValueError (bad JSON or encoding), ...
            data = None
        keys = frozenset(data) if isinstance(data, dict) else frozenset()
        _SAVED_KEYS_CACHE["entry"] = (key, keys)
        return keys

    # Whether this device ever contacts GitHub on its own to look for a newer
    # version (FoodAssistant-31v4). On by default. Device-local (not pulled by
    # satellites like auto_update/update_channel above): it only controls
    # whether THIS install's passive update-notice poller checks GitHub, not
    # whether an update gets applied. Turning it off never disables the
    # user-initiated "Check for updates" button, which stays a one-off,
    # explicitly requested check.
    check_for_updates: bool = setting(True, form=True)

    # Remembered LAN range for the satellite-discovery scan, so a containerized
    # server (which only sees its Docker subnet) does not have to be told the
    # range every time. Set automatically the first time a real LAN range is
    # scanned or a satellite checks in (Pantry Raider).
    lan_scan_cidr: str = ""

    # Label and document printing (FoodAssistant-23v6 / FoodAssistant-yg41).
    # printing_enabled is the master gate: the whole feature is OFF until a user
    # turns it on, so no install without a printer is affected. When on, the app
    # talks to a CUPS server (on the host or a sibling container, reached through
    # the CUPS_SERVER env) by shelling out to lp/lpstat, so no native print
    # library is bundled. label_printer_queue is the CUPS queue that food and
    # spice labels go to; document_printer_queue is the queue for full-page
    # recipe printouts. Both empty means nothing is chosen yet. label_width_in,
    # label_height_in, and label_dpi describe the label stock (default a 2x1 inch
    # label at 203 dpi, the common thermal size), and everything is parameterized
    # so custom sizes render correctly. printing_enabled, the two queues and the
    # stock size stay device-local: a device without a printer keeps printing
    # off whatever the server does, and a device's own queue always wins over
    # the fleet default below.
    printing_enabled: bool = setting(False, form=True)
    label_printer_queue: str = setting("", form=True)
    document_printer_queue: str = setting("", form=True)
    label_width_in: float = setting(2.0, form=True)
    label_height_in: float = setting(1.0, form=True)
    label_dpi: int = setting(203, form=True)
    # Label stock shape (FoodAssistant-bprm): "rectangle" (default), "square",
    # or "round". Square and round are die-cut 1:1 stock, so the designer keeps
    # width and height equal for them. Round stock renders differently: the
    # label's content is composed inside the cut circle (the largest inscribed
    # square, see services/label_render.py), with a thin ring marking the cut
    # line, so the name, dates, badge, and entry code all stay inside the
    # printable circle. The rendered raster stays rectangular either way
    # (thermal printers need that); the corners around a round label are left
    # blank. Device-local, like the stock size above: the shape describes the
    # stock loaded in this device's printer, so it is NOT satellite-pulled.
    label_shape: str = setting("rectangle", form="optional")

    # Pantry Raider logo on printed food labels (FoodAssistant-yglw). Off by
    # default: most label stock is small and every extra element competes for
    # space with the name and dates. Part of the fleet-synced label DESIGN
    # (FoodAssistant-t1tz), so it IS in SATELLITE_PULL_FIELDS alongside
    # label_layout_json: a satellite prints the same design the server shows.
    label_show_logo: bool = setting(False, form="optional", pull=True)

    # Advanced document print settings (FoodAssistant-7xo5): page size, color
    # mode, and duplex for the DOCUMENT printer (recipes and other full-page
    # printouts). Mapped to CUPS "lp -o" options by
    # services/print_document.document_print_options. Device-local, like the
    # label size settings above, so these are NOT in SATELLITE_PULL_FIELDS.
    document_page_size: str = setting("auto", form="optional")
    document_color_mode: str = setting("color", form="optional")
    document_duplex: str = setting("one-sided", form="optional")

    # Custom label layout (FoodAssistant-bwl1 / -or5e). A JSON blob holding a
    # user-designed LabelLayout (see services/label_render.py): the positioned
    # fields for a food label. Empty (the default) means no custom design, so the
    # label print/preview path uses the shipped default renderer unchanged. When
    # set, the food label renders through the layout engine instead. The layout
    # stores NORMALIZED 0..1 field positions and the print path re-fits them to
    # the local label size, so the DESIGN is fleet-synced (in SATELLITE_PULL_FIELDS,
    # FoodAssistant-t1tz) while the physical stock size stays device-local: a
    # satellite prints the server's design on its own stock instead of falling
    # back to the default renderer. Stored as a string so a malformed value can
    # never break settings loading; the renderer validates and falls back on parse.
    label_layout_json: str = setting("", pull=True)

    # Saved label layout presets (FoodAssistant-rhqa): a small named library of
    # label designs, distinct from label_layout_json above (the one design
    # currently in use). A JSON list of {name, layout} so the designer can
    # save the current design under a name and load or delete it later. Same
    # device-local reasoning as label_layout_json: a printer and its stock
    # live on one device, so this is NOT in SATELLITE_PULL_FIELDS. Stored as a
    # string so a malformed value can never break settings loading; callers
    # validate through services.label_render.validate_layout_presets.
    label_layout_presets: str = ""

    # Fleet printer defaults (FoodAssistant-gdwm / FoodAssistant-7u7z). Every
    # device on the LAN can see every other device's shared queue (CUPS sharing +
    # cups-browsed, set up by foodassistant-print-setup), so a printer attached to
    # any device is usable from all of them. The main server picks the fleet
    # default label and document queues here; a satellite pulls them (they are in
    # SATELLITE_PULL_FIELDS) and uses them as its INHERITED default. A device's own
    # label_printer_queue / document_printer_queue always wins when set, so the
    # fleet default never clobbers a local choice; see resolve_effective_queue in
    # services/printing.py. Empty means "no fleet default", and each device then
    # falls back to its own queue as before.
    fleet_label_printer_queue: str = setting("", form=True, pull=True)
    fleet_document_printer_queue: str = setting("", form=True, pull=True)

    # Bluetooth kitchen thermometers (FoodAssistant-6ivl). gadgets_enabled is
    # the master gate: OFF by default so no install without a thermometer is
    # affected; adding the first device from the Timers page turns it on.
    # gadget_devices holds the configured thermometers, each a dict with
    # "id" (MAC address, or serial for a Combustion probe), "name",
    # "protocol" (inkbird / thermopro / combustion / bluedot), and "targets"
    # ({probe index: {"temp_c": float, "direction": "above"|"below"}}). The
    # radio lives on the host, so a separate reader daemon
    # (gadgets/foodassistant_gadgets) polls GET /gadgets/config for this list
    # and posts readings back; see services/gadgets.py. Device-local on
    # purpose (a thermometer is near one device's radio), so neither field is
    # in SATELLITE_PULL_FIELDS.
    gadgets_enabled: bool = setting(False, form=True)
    gadget_devices: list = []
    # Optional Home Assistant source for the same thermometers
    # (FoodAssistant-mnks). When gadget_ha_enabled is on and entities are
    # listed, a background poller (services/gadgets_ha.py) reads each entity
    # from the Home Assistant connection already configured for the app
    # (streamdeck_ha_base_url / streamdeck_ha_token) and feeds the readings
    # through the same gadgets state as the host reader, so a server with no
    # Bluetooth radio still gets probes and target alerts. gadget_ha_entities
    # is a list of entity id strings (e.g. "sensor.grill_probe_1"); each shows
    # as one single-probe device. Device-local, like the reader fields.
    gadget_ha_enabled: bool = setting(False, form=True)
    gadget_ha_entities: list = []
    # Optional ESPHome source for WiFi temperature sensors (FoodAssistant-0oq3).
    # A DIY ESP32/ESP8266 flashed with ESPHome (a DS18B20, DHT, or any temp
    # sensor plus the web_server component) exposes each reading over a small
    # REST API at http://<device>/sensor/<id>. When gadget_esp_enabled is on and
    # devices are listed, a background poller (services/gadgets_esp.py) reads
    # each one and feeds it through the same gadgets state as the host reader, so
    # a WiFi fridge, freezer, or room probe shows up on the Timers page and can
    # raise target alerts, no Bluetooth radio needed. gadget_esp_devices is a
    # list of dicts, each {"host": "192.168.1.50", "sensor": "fridge_temp",
    # "name": "Fridge", "auth": "user:pass" (optional)}; each shows as one
    # single-probe device. Device-local, like the reader and HA fields.
    gadget_esp_enabled: bool = False
    gadget_esp_devices: list = []
    # BLE hygrometers (FoodAssistant-q97i): Govee H5075-class, Xiaomi
    # LYWSD03MMC on the community ATC firmware, SwitchBot Meter, Inkbird
    # IBS-TH. A separate device class from the cooking probes above: ambient
    # temperature + humidity for a fridge, freezer, pantry, or room, shown in
    # their own block on the Time & Temp page. hygrometers_enabled is the
    # class's own gate, off by default; adding the first hygrometer turns it
    # on. hygrometer_devices is a list of dicts, each {"id", "name",
    # "protocol", "location" (a label like Fridge), "thresholds"
    # ({"min_temp_c", "max_temp_c", "min_humidity", "max_humidity"}, stored
    # now, consumed by the alarms follow-up FoodAssistant-5c61)}. The same
    # host reader daemon decodes them passively from its scan; readings
    # arrive with kind="hygrometer" on POST /gadgets/readings.
    # gadget_ha_hygrometers lists Home Assistant sources, each a dict
    # {"temperature": entity id, "humidity": entity id (optional), "name"},
    # polled by services/gadgets_ha.py under the gadget_ha_enabled toggle.
    # Device-local, like the other gadget fields.
    hygrometers_enabled: bool = setting(False, form=True)
    hygrometer_devices: list = []
    gadget_ha_hygrometers: list = []
    # BLE shelf buttons (FoodAssistant-771d): stick-anywhere Bluetooth push
    # buttons (BTHome v2 devices like the Shelly BLU Button1, unencrypted
    # Xiaomi MiBeacon switches) whose presses the same host reader decodes
    # passively. buttons_enabled is the class's own gate, off by default;
    # adding the first button turns it on. button_devices is a list of dicts,
    # each {"id", "name", "protocol", "mappings"}, where mappings binds each
    # press type ("single"/"double"/"long") to an action: add a Grocy product
    # to the shopping list ({"action": "shopping_add", "product_id",
    # "product_name"}) or fire a Start Page action token ({"action":
    # "esp_action", "token"}). Press events arrive with kind="button" on
    # POST /gadgets/readings; see services/gadgets_buttons.py. Device-local,
    # like the other gadget fields.
    buttons_enabled: bool = setting(False, form="optional")
    button_devices: list = []
    # Door/window contact sensors (FoodAssistant-5c61): a magnet sensor on a
    # fridge or freezer door, read passively by the same host reader (BTHome
    # v2 devices like the Shelly BLU Door/Window, the SwitchBot Contact
    # Sensor, unencrypted Xiaomi MiBeacon door sensors). contacts_enabled is
    # the class's own gate, off by default; adding the first sensor turns it
    # on. contact_devices is a list of dicts, each {"id", "name", "protocol",
    # "location", "open_alarm_seconds"}: a door open longer than its
    # open_alarm_seconds raises an on-screen alarm that clears when it
    # closes (services/gadgets.py protection sweep). Readings arrive with
    # kind="contact" on POST /gadgets/readings. Device-local, like the other
    # gadget fields.
    contacts_enabled: bool = setting(False, form=True)
    contact_devices: list = []
    # Plug-in STEMMA QT / Qwiic accessories (FoodAssistant-etsc): 3.3V I2C
    # boards on the Pi's QT connector, read by the same host agent over
    # /dev/i2c-1. stemma_enabled is on by default so a plugged-in QT board is
    # swept for and offered without a settings trip; the host agent's I2C
    # module is silent on a host with no bus or no board, so this costs nothing
    # where there is no accessory. stemma_devices is a list of dicts,
    # each {"id", "kind", "name", "options"}, where id is the bus-plus-address
    # form "i2c:1:0x30" (stable, because QT addresses are strap-pinned), kind
    # names the device family ("neokey" today), and the per-kind options ride
    # inside options: a NeoKey carries {"keymap": [...4 scanner modes...],
    # "brightness": 40}. Heartbeats arrive with kind="stemma" on POST
    # /gadgets/readings; see services/stemma.py. Device-local and never
    # relayed: a QT board is plugged into one device, so its registry belongs
    # to that device even when BLE sensors are managed on the server.
    stemma_enabled: bool = setting(True, form=True)
    stemma_devices: list = setting([], form="optional")
    # What the keys wear, as "#rrggbb". The resting color is what the pad shows
    # away from the Manage screen, where the per-mode colors have no on-screen
    # tiles to match and four different hues are just noise on the counter;
    # brand pink says the pad is alive without saying anything else. The timer
    # color is its own choice because the bar and the finished-timer strobe are
    # an alarm, and red is what an alarm looks like. Both are device-local: the
    # pad is plugged into one device.
    neokey_rest_color: str = setting("#F2006E", form="optional")
    neokey_timer_color: str = setting("#FF0000", form="optional")
    # Satellite gadget relay (FoodAssistant-me3t). On a satellite (pi_remote)
    # the host reader feeds this device's own app; with this toggle on, the
    # app also forwards every gadget push (readings, discoveries, button
    # presses, door events) to the main server's POST /gadgets/readings,
    # authenticated with the existing upstream API key and tagged with this
    # device's hostname, so sensors near any satellite appear on the server
    # and are managed there. Forwarding is a fire-and-forget retry queue
    # (services/gadgets_relay.py) that never blocks local ingest. While the
    # relay is on the satellite also defers alarm evaluation and button
    # mapping execution to the server, so nothing fires twice. On by
    # default; does nothing outside pi_remote mode.
    relay_gadgets_upstream: bool = setting(True, form="optional")
    # The main server's configured gadget device lists (plus its Cub
    # broadcast flag and install id), mirrored on each satellite sync
    # (services/satellite.py) and merged into GET /gadgets/config so this
    # device's reader also watches devices that were added on the server.
    # Written by the sync, never edited directly.
    upstream_gadget_config: dict = {}

    # Optional Beszel monitoring hub (FoodAssistant-4kz2): a self-hosted
    # dashboard (https://github.com/henrygd/beszel) with history and graphs,
    # richer than the built-in live snapshot in the Resources pane. OFF by
    # default so no install is affected; turning it on and pointing
    # beszel_url at a running hub (see the with-beszel compose profile) adds
    # an "Open the Beszel dashboard" link above the built-in view, which
    # stays as the always-available fallback. One hub serves the whole
    # fleet, so both fields are in SATELLITE_PULL_FIELDS.
    beszel_enabled: bool = setting(False, form="optional", pull=True)
    beszel_url: str = setting("", form="optional", pull=True)

    # Read-only DEMO MODE (FoodAssistant-pxp0). When on, the app runs as a
    # public, fully-navigable demo that refuses every state-changing request:
    # no consuming, scanning, settings save, backup/restore, or Grocy/Mealie
    # write survives (see services/demo.py and the middleware in main.py). It is
    # OFF by default so no normal install is affected, and it is set ONLY by the
    # host environment (DEMO_MODE / FOODASSISTANT_DEMO_MODE): it is declared
    # save=False, which keeps it out of _SAVEABLE, so no settings-save request
    # can turn it on or off, and the settings-save path is blocked by the
    # middleware anyway. That makes
    # the demo impossible to unlock from inside the demo itself.
    demo_mode: bool = setting(
        False, save=False,
        validation_alias=AliasChoices("DEMO_MODE", "FOODASSISTANT_DEMO_MODE"),
    )

    # Remote access tunnel. tunnel_mode: "" | "cloudflare" | "forager"
    # (a legacy stored "subscription" reads as "forager" in the UI).
    tunnel_mode: str = setting("", form="optional")
    tunnel_token: str = setting("", secret=True)
    tunnel_url: str = ""
    # Forager remote access (FoodAssistant-uczr). True once the WireGuard hub
    # tunnel is enabled for this device. Device-local (each appliance runs its
    # own endpoint), never satellite-synced. No secret lives app-side: the
    # WireGuard private key stays on the Pi via the host bridge.
    tunnel_enabled: bool = False

    def provider_key(self, provider: str) -> str:
        """Primary API key for a cloud provider; '' for local/unknown providers."""
        return {
            "gemini": self.gemini_api_key,
            "openai": self.openai_api_key,
            "anthropic": self.anthropic_api_key,
            # The cloud "key" is the paired instance token, so ai_configured()
            # and the enrichment gate light up exactly when the install is
            # linked to Forager.
            "cloud": self.cloud_instance_token,
        }.get(provider, "ollama-no-key-needed" if provider == "ollama" else "")

    def provider_keys(self, provider: str) -> list[str]:
        """Ordered list of usable API keys for a provider: the primary key
        first, then any extras from ai_extra_keys. Blanks and duplicates are
        dropped. Returns [] for providers with no key (e.g. an unset cloud
        provider); ollama returns its sentinel so callers can treat it like
        any other provider.
        """
        keys: list[str] = []
        for k in [self.provider_key(provider), *self._extra_keys(provider)]:
            k = (k or "").strip()
            if k and k not in keys:
                keys.append(k)
        return keys

    def _extra_keys(self, provider: str) -> list[str]:
        raw = self.ai_extra_keys.get(provider, []) if isinstance(self.ai_extra_keys, dict) else []
        return [k for k in raw if isinstance(k, str)]

    def valid_api_keys(self) -> list[str]:
        """All currently accepted satellite/headless-client API keys.

        The primary api_key is listed first for backward compatibility.
        Extra keys let each satellite use its own key so one can be rotated
        or removed without touching the others.
        """
        keys: list[str] = []
        if self.api_key:
            keys.append(self.api_key)
        for k in (self.extra_api_keys if isinstance(self.extra_api_keys, list) else []):
            if k and k not in keys:
                keys.append(k)
        return keys

    def ai_configured(self) -> bool:
        """True when a vision provider key is present and usable.

        On a satellite whose server relays AI calls, the satellite holds no
        key and this is the server's answer instead."""
        if self.fleet_relay_active("ai"):
            return bool(self.fleet_relay.get("ai_available"))
        return bool(self.provider_key(self.vision_provider))

    def ai_writes_recipes(self, role: str = "enrich") -> bool:
        """Whether the AI provider for this role can write free text: recipes,
        recipe suggestions, nutrition estimates, recipe extraction and
        tidy-ups.

        Forager's AI proxy only reads grocery photos, receipts and barcodes
        (providers/cloud.py), so it answers False. role is "enrich" for the
        text calls and "vision" for a recipe photo. This says nothing about
        whether a provider is set up at all; pair it with ai_configured().
        On a relaying satellite it is the server's answer, and a server from
        before the field existed counts as able.
        """
        if self.fleet_relay_active("ai"):
            return bool(self.fleet_relay.get("writing_available", True))
        name = self.vision_provider
        if role != "vision":
            name = self.enrich_provider or self.vision_provider
        return name not in AI_PROVIDERS_WITHOUT_WRITING

    def llm_expiry_effective(self) -> bool:
        """Whether AI shelf-life and storage estimates are on.

        The stored llm_expiry_enabled is tri-state: an explicit True/False
        (the user touched the toggle) always wins, and None (never chosen)
        follows whether an AI provider is actually available, so a kitchen
        that connects Forager or adds a key during setup gets the estimates
        without hunting for a switch, while one with no AI is never promised
        them. Callers on paths that need a live provider still pair this with
        ai_configured(), exactly as they did with the raw flag.
        """
        if self.llm_expiry_enabled is None:
            if self.fleet_relay_active("ai"):
                return bool(self.fleet_relay.get("ai_available")
                            or self.fleet_relay.get("enrich_available"))
            return self.ai_configured() or bool(
                self.provider_key(self.enrich_provider))
        return bool(self.llm_expiry_enabled)

    def local_totp_effective_secret(self) -> str:
        """The base32 secret the local 2FA verifies against.

        Prefers the new local_totp_secret; falls back to a legacy totp_secret
        so installs that turned on 2FA before this feature keep working without
        a settings migration."""
        return self.local_totp_secret or self.totp_secret

    def local_2fa_active(self) -> bool:
        """True when the device's own login 2FA is turned on.

        Covers both the new switch (local_totp_enabled) and a legacy install
        that only has a stored totp_secret, so no existing 2FA is silently
        dropped."""
        return bool(self.local_totp_enabled) or bool(self.local_totp_effective_secret())

    def has_reliable_local_login(self) -> bool:
        """True when a sign-in works with no Forager (or internet) involvement.

        Either a device password is set, or a password is not required at all
        because an outer layer already gates access (auth_required off). Forager
        sign-in never counts here: it has to reach the Forager server, so it is
        a convenience, not a reliable local fallback. Pure, so the login flow and
        the settings panes can both ask the same question."""
        return (not self.auth_required) or bool(self.auth_password)

    def forager_only_login_risk(self) -> bool:
        """True in the risky state where the only working sign-in needs Forager.

        The install is linked to a Forager account and still requires a
        password, but no local device password is set. A Forager or internet
        outage would then lock the user out of their own kitchen. The fix is to
        set a device password, which always works offline."""
        return bool(self.cloud_linked() and self.auth_required
                    and not self.auth_password)

    def grocy_address_chosen(self) -> bool:
        """True when grocy_base_url names a Grocy this install should use.

        http://grocy:80 is both the shipped default and the address a Compose
        stack really reaches its own Grocy on, so on its own it says nothing.
        It counts as chosen once it was saved (first-run provisioning saves
        the address it connected on, and so does the wizard), set through the
        environment, or paired with an API key. Any other non-empty address
        was typed or seeded on purpose."""
        url = (self.grocy_base_url or "").rstrip("/")
        if not url:
            return False
        if url != _DEFAULT_GROCY_URL:
            return True
        if self.grocy_api_key or _os.environ.get("GROCY_BASE_URL", "").strip():
            return True
        return "grocy_base_url" in self.saved_setting_keys()

    def is_configured(self) -> bool:
        """True when the minimum required settings have been supplied."""
        # A satellite pulls its backend config from a main server, so the only
        # things it must be given are that server's URL and a credential to
        # authenticate the pull (the shared key or the device's own).
        # Grocy/Mealie/AI then arrive via that sync.
        if self.is_satellite():
            if not self.upstream_linked():
                return False
            if self.auth_required and not self.auth_password:
                return False
            return True
        # The Grocy API key is deliberately NOT required here: first-run
        # provisioning creates it automatically once the co-hosted Grocy
        # answers, which on a slow first boot can be after the user finishes
        # the wizard. Requiring it made finishing setup bounce the user back
        # to wizard page 1 in a loop (Dan's install, 2026-07-10). The address
        # is still required (auto-seeded on an appliance, typed on a server),
        # and the background first-run task keeps retrying until the key
        # exists, so the inventory connects on its own shortly after.
        if not self.grocy_address_chosen():
            return False
        # Secure by default: refuse to be usable without a password unless the
        # operator has explicitly delegated auth to an outer layer.
        if self.auth_required and not self.auth_password:
            return False
        return True

    def apply(self, data: dict) -> None:
        # A retired model id (from an old backup, a restore, or a satellite
        # pull from an older server) is swapped for its replacement here so it
        # never becomes the live value.
        data = {**data, **migrate_retired_ai_models(data)}
        for k, v in data.items():
            if k in _SAVEABLE and hasattr(self, k) and (v is not None or k in _NULLABLE_SAVEABLE):
                object.__setattr__(self, k, v)

    def reload(self) -> dict:
        """Re-read settings.json from disk and apply it to the live object.

        Lets the app pick up a settings.json changed out of band (a restore, a
        hand edit, or another process) without a restart (FoodAssistant-wvwm).
        Returns the applied dict, or {} on any read/parse error."""
        sf = Path(self.data_dir) / "settings.json"
        with _SETTINGS_LOCK:
            try:
                data = json.loads(sf.read_text())
            except (OSError, ValueError):
                return {}
            if isinstance(data, dict):
                self.apply(data)
                return data
            return {}

    def save(self, data: dict) -> None:
        """Merge data into settings.json and apply values to the live object.

        Serialized (FoodAssistant-pz2oh): a process-wide reentrant lock keeps
        two threads (threadpool routes, background tasks) from each reading the
        same snapshot and one silently dropping the other's keys. The app runs
        as one process (FoodAssistant-n6mta), so that lock is all it takes; no
        other process rewrites settings.json while the app is running.
        """
        with _SETTINGS_LOCK:
            self._save_locked(data)

    def _save_locked(self, data: dict) -> None:
        """The body of save(); callers hold _SETTINGS_LOCK.

        Hardened against data loss: the file is written durably (durable.py:
        flushed before the rename, with a last good copy beside it), and a
        file that will not parse is put back from that copy before anything
        merges into it. When neither the file nor a copy parses, the save is
        refused (SettingsLockedError) rather than writing the new fields over
        what is left: that would make a lost password and lost keys permanent.
        """
        sf = Path(self.data_dir) / "settings.json"
        loaded = load_settings_file(sf)
        if loaded.state == _durable.DAMAGED:
            raise SettingsLockedError(SETTINGS_LOCKED_MESSAGE)
        if loaded.state == _durable.UNREADABLE:
            raise OSError("settings.json could not be read; not saving over it")
        existing: dict = dict(loaded.doc) if isinstance(loaded.doc, dict) else {}
        # The last valid on-disk content, kept for a one-step rollback copy.
        good_raw = loaded.raw.decode("utf-8") if loaded.raw is not None else None
        # Clamp the advanced-display margins so a stray value can never push the
        # whole interface off-screen (each is a 0-200 px per-edge inset).
        for _mk in ("display_margin_top", "display_margin_right",
                    "display_margin_bottom", "display_margin_left"):
            if data.get(_mk) is not None:
                data[_mk] = clamp_display_margin(data[_mk])
        # Reject an unknown theme rather than persisting a broken value. A
        # "custom:<id>" value is valid when that named theme exists, either in
        # this same save (data["custom_themes"]) or already on disk.
        if data.get("ui_theme") is not None and data["ui_theme"] not in THEMES:
            ut = data["ui_theme"]
            ok = False
            if isinstance(ut, str) and ut.startswith("custom:"):
                tid = ut.split(":", 1)[1]
                pools = []
                if isinstance(data.get("custom_themes"), list):
                    pools.append(data["custom_themes"])
                if isinstance(existing.get("custom_themes"), list):
                    pools.append(existing["custom_themes"])
                ok = any(isinstance(t, dict) and t.get("id") == tid
                         for pool in pools for t in pool)
            if not ok:
                data["ui_theme"] = _DEFAULT_THEME
        # Hash the login password and kiosk PIN at rest (FoodAssistant-ufwz) so a
        # leaked settings.json or backup never exposes the secret. A value that
        # is already hashed (a re-save) is left alone to avoid double hashing.
        from .passwords import hash_secret, looks_hashed
        for _sk in ("auth_password", "viewer_password", "kiosk_pin"):
            if data.get(_sk) and not looks_hashed(data[_sk]):
                data[_sk] = hash_secret(data[_sk])
        existing.update({k: v for k, v in data.items()
                         if k in _SAVEABLE and (v is not None or k in _NULLABLE_SAVEABLE)})
        existing.update(migrate_retired_ai_models(existing))
        # Keep a one-step rollback copy of the last good settings, so even a logic
        # bug that blanks a field leaves yesterday's values recoverable from
        # settings.json.bak. Best effort: never let it block the save.
        if good_raw is not None:
            try:
                bak = sf.with_name("settings.json.bak")
                bak.write_text(good_raw)
                bak.chmod(0o600)
            except Exception:
                pass
        # Durable write: flushed temp file, rename, folder flush, then a
        # last good copy (settings.json holds API keys: owner-only, 0600).
        _durable.write_json(sf, existing, indent=2)
        self.apply(existing)


# Serializes Settings.save and reload within this process (FoodAssistant-pz2oh).
# Module level rather than on the instance: tests deepcopy settings.__dict__,
# and a lock cannot be copied. Reentrant so a save that ends up calling save
# again in the same thread cannot deadlock itself.
_SETTINGS_LOCK = threading.RLock()


def _settings_with(flag: str, default: bool = False) -> list[str]:
    """Names of the settings whose setting() ``flag`` is on, in field order,
    followed by any property-backed settings with it on."""
    names = [name for name, info in Settings.model_fields.items()
             if setting_meta(info).get(flag, default)]
    names += [name for name, meta in _PROPERTY_SETTINGS.items()
              if meta.get(flag, default)]
    return names


# Every setting that is persisted to settings.json and restored from it.
_SAVEABLE = _settings_with("save", default=True)

# Settings a satellite (pi_remote) pulls from its main server and mirrors
# locally. These are READ-ONLY on a satellite: edit them on the server.
# Device-local concerns (auth, UI theme, hardware, tunnel, the upstream link
# itself) are left out. A satellite reaches Grocy and Mealie only through the
# server's /api/proxy hop, which adds the server's own credentials, so the
# Grocy and Mealie API keys are never handed out.
SATELLITE_PULL_FIELDS = _settings_with("pull")

# Fields a satellite shows read-only and drops from a settings save: everything
# it pulls, plus the Grocy and Mealie keys, which stay on the main server and
# are never pulled (the proxy adds them), so a key typed on a satellite would
# do nothing.
SATELLITE_READONLY_FIELDS = SATELLITE_PULL_FIELDS + ["grocy_api_key", "mealie_api_key"]

# Credentials a server running in relay mode keeps to itself: a satellite that
# relays AI, recipe and Home Assistant calls through its server never needs a
# copy, and the Grocy and Mealie keys are never sent at all. The AI, recipe
# and Home Assistant fields stay pulled because the server decides per
# requester (a satellite from before 0.21 still gets them while the legacy
# policy allows it), so this list is what a relay or cut-off payload leaves
# out or blanks.
SATELLITE_WITHHELD_FIELDS = tuple(_settings_with("withheld"))

# The only pulled fields a satellite applies from a reply whose signature it
# cannot verify: look and feel and expiry tuning, nothing that moves data,
# credentials or where the satellite connects.
UNSIGNED_COSMETIC_FIELDS = tuple(_settings_with("cosmetic"))

# Settings that hold credentials. These are redacted from backups unless the
# user explicitly opts in, and never rendered back into the setup page.
SECRET_SETTING_KEYS = _settings_with("secret")


settings = Settings()

# Overlay: fill any empty fields from data/settings.json (env vars always win)
_sf = Path(settings.data_dir) / "settings.json"
_ai_persist: dict = {}
# Whether settings.json was already there when this process started, read
# before the overlay and the secret_key and device_id auto-saves below (the
# auto-save creates the file on the very first start). services/auth_state.py
# tells a new install from an upgraded one with it. When the check itself
# fails (a permission error, say), assume an upgrade: that keeps the gentler
# rules for existing installs. os.stat rather than Path.exists, which on newer
# Pythons answers False for every error.
try:
    _os.stat(_sf)
    SETTINGS_EXISTED_AT_START: bool = True
except (FileNotFoundError, NotADirectoryError):
    SETTINGS_EXISTED_AT_START = False
except (OSError, ValueError):
    SETTINGS_EXISTED_AT_START = True
_startup_load = load_settings_file(_sf) if SETTINGS_EXISTED_AT_START else None
if _startup_load is not None and _startup_load.state == _durable.DAMAGED:
    SETTINGS_DAMAGED = True
    if "auth_password" not in settings.model_fields_set:
        object.__setattr__(settings, "auth_password", SETTINGS_LOCKED_PASSWORD)
    import logging as _logging
    _logging.getLogger("foodassistant.config").error(SETTINGS_LOCKED_MESSAGE)
elif _startup_load is not None and _startup_load.state == _durable.UNREADABLE:
    SETTINGS_UNREADABLE = True
    if "auth_password" not in settings.model_fields_set:
        object.__setattr__(settings, "auth_password", SETTINGS_LOCKED_PASSWORD)
    import logging as _logging
    _logging.getLogger("foodassistant.config").error(SETTINGS_UNREADABLE_MESSAGE)
elif _startup_load is not None and isinstance(_startup_load.doc, dict):
    try:
        _saved = _startup_load.doc
        for _k, _v in _saved.items():
            if _k in _SAVEABLE and _k not in settings.model_fields_set:
                object.__setattr__(settings, _k, _v)
        # Self-heal the satellite link fields. env_ignore_empty=True in the
        # SettingsConfigDict above is what makes a blank env var harmless (e.g.
        # REMOTE_SERVER_URL= when the URL was entered later in the web wizard):
        # it never reaches model_fields_set, so the overlay already restores the
        # saved value. This loop is belt and braces for a device whose app
        # predates that setting. A non-empty env var still wins; only a blank
        # live value is filled in here.
        # Do NOT generalise this over _SAVEABLE: it is scoped to the two fields
        # a satellite cannot boot without.
        for _k in ("remote_server_url", "upstream_api_key"):
            if not getattr(settings, _k, "") and _saved.get(_k):
                object.__setattr__(settings, _k, _saved[_k])
        # Keep an existing install on the model it has been running when the
        # field default changed under it (see previous_default_ai_models).
        _ai_persist = {k: v for k, v in previous_default_ai_models(_saved).items()
                       if k not in settings.model_fields_set}
        for _k, _v in _ai_persist.items():
            object.__setattr__(settings, _k, _v)
    except Exception as _exc:
        import logging as _logging
        _logging.getLogger("foodassistant.config").error(
            "Could not apply settings.json at startup (%s)", _exc)

# Move retired cloud model ids (from settings.json or an env var) onto their
# replacements. A change that came from settings.json is written back so the
# setup page shows the model actually in use; an env var is only corrected in
# memory, since the file never held it. Only the model keys change.
for _k, _v in migrate_retired_ai_models(
        {k: getattr(settings, k, "") for k in _AI_MODEL_FIELDS}).items():
    object.__setattr__(settings, _k, _v)
    if _k not in settings.model_fields_set:
        _ai_persist[_k] = _v
if _ai_persist and _sf.exists():
    try:
        settings.save(_ai_persist)
    except Exception as _exc:
        import logging as _logging
        _logging.getLogger("foodassistant.config").warning(
            "Could not save the updated AI model choice (%s)", _exc)

# Auto-generate SECRET_KEY on first run so it stays stable across restarts.
# Persisting is best-effort: if data_dir is not writable (CI, tests, or an
# import before the volume is mounted) keep the in-memory key for this process
# rather than crashing on import.
if not settings.secret_key:
    object.__setattr__(settings, "secret_key", _secrets.token_hex(32))
    try:
        settings.save({"secret_key": settings.secret_key})
    except OSError:
        pass

# Auto-generate a stable device id on first run (used by satellite heartbeat and
# the server's remotes list). Short hex is plenty: it only needs to be unique
# among a household's devices, not unguessable.
if not settings.device_id:
    object.__setattr__(settings, "device_id", _secrets.token_hex(8))
    try:
        settings.save({"device_id": settings.device_id})
    except OSError:
        pass
