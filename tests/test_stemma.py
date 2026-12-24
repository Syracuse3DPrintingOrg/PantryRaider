"""Plug-in STEMMA QT / Qwiic accessories (FoodAssistant-etsc, -kh1m).

The NeoKey 1x4 is the launch device: four keys that select the barcode
scanner's mode, with LEDs showing which mode is live. Covered here, all pure
(no bus, no hardware, no network): the discovery table and its collision
cases resolved from canned probe answers, the seesaw register decode and
hardware-id handshake, the GPIO bitmask to key-index decode with its edge and
repeat rules, the key-to-mode mapping, the LED derivation, the outputs
endpoint's shape, the registry CRUD and config plumbing, and the settings
pane render.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]
SERVICE = _ROOT / "service"
sys.path.insert(0, str(SERVICE))
sys.path.insert(0, str(_ROOT / "gadgets"))

from foodassistant_gadgets import config as gd_config  # noqa: E402
from foodassistant_gadgets.i2c import discovery, seesaw  # noqa: E402
from foodassistant_gadgets.i2c.drivers import neokey  # noqa: E402

from app.config import settings  # noqa: E402
from app.services import gadgets, stemma  # noqa: E402
from app.services import scanner_mode  # noqa: E402
from app.services.scanner_mode import SCANNER_MODES  # noqa: E402


@pytest.fixture(autouse=True)
def _reset():
    gadgets.reset()
    # The Manage heartbeat is module state, so a test that polls as Manage
    # would otherwise leave the keys colored for whichever test ran next.
    stemma._manage_seen["at"] = 0.0
    yield
    stemma._manage_seen["at"] = 0.0
    gadgets.reset()


# -- Discovery: the address table and its collisions ---------------------------

def test_address_table_covers_the_launch_devices():
    # Every NeoKey jumper setting is probed, not just the default 0x30.
    for address in neokey.ADDRESSES:
        assert "neokey" in discovery.candidates_for(address)
    # The documented phase-1 sensors are in the table even before their
    # drivers land, so a plugged-in board is never silently invisible.
    assert "aht20" in discovery.candidates_for(0x38)
    assert "sht4x" in discovery.candidates_for(0x44)
    assert "apds9960" in discovery.candidates_for(0x39)
    for address in range(0x18, 0x20):
        assert "mcp9808" in discovery.candidates_for(address)


def test_unprobed_address_has_no_candidates():
    # 0x50 (an EEPROM) is not on the list: the sweep touches known addresses
    # only, never a blind range scan.
    assert discovery.candidates_for(0x50) == ()


def test_choose_resolves_the_neokey_from_a_confirmed_probe():
    answer = discovery.choose(0x30, {"neokey": "neokey"})
    assert answer == {"model": "neokey", "supported": True,
                      "name": "NeoKey 1x4"}


def test_choose_reports_a_silent_part_at_a_shared_address_as_unsupported():
    # 0x60 is the NeoDriver, a PCA9685, and the DRV8830. Something ACKed but
    # failed the seesaw handshake, so it is not a NeoDriver: report it seen
    # but undriveable rather than claiming it.
    answer = discovery.choose(0x60, {"neodriver": None})
    assert answer["supported"] is False
    assert answer["model"] == "neodriver"  # the likeliest candidate, named


def test_choose_prefers_the_first_matching_candidate_at_a_collision():
    # 0x29 is both ToF sensors; the L1X is listed first and wins when both
    # somehow answer, and the L0X is reported (unsupported) when only it does.
    assert discovery.candidates_for(0x29) == ("vl53l1x", "vl53l0x")
    answer = discovery.choose(0x29, {"vl53l1x": "vl53l1x", "vl53l0x": "vl53l0x"})
    assert answer["model"] == "vl53l1x" and answer["supported"] is True


def test_choose_on_an_unknown_address_is_unsupported_and_unnamed():
    answer = discovery.choose(0x50, {})
    assert answer == {"model": "", "supported": False,
                      "name": "Unknown accessory"}


def test_device_id_is_bus_plus_address_and_round_trips():
    assert discovery.device_id(1, 0x30) == "i2c:1:0x30"
    assert stemma.parse_device_id("i2c:1:0x30") == (1, 0x30)
    assert stemma.device_id(1, 0x30) == "i2c:1:0x30"
    # The agent's id and the app's id are the same string, or the registry
    # would never match a discovered board to a configured one.
    assert discovery.device_id(1, 0x33) == stemma.device_id(1, 0x33)


def test_parse_device_id_rejects_junk():
    for bad in ("", None, "AA:BB:CC:DD:EE:FF", "i2c:1:0xZZ", "i2c:0x30",
                "spi:1:0x30"):
        assert stemma.parse_device_id(bad) is None


# -- A fake bus, so the sweep and the drivers run with no hardware -------------

class FakeBus:
    """Canned register answers keyed by (address, base, function)."""

    def __init__(self, devices: dict):
        self.devices = devices          # address -> {(base, function): bytes}
        self.available = True
        self.detail = ""
        self.writes: list = []
        self._pending: tuple | None = None

    def ping(self, address):
        return address in self.devices

    def write_bytes(self, address, data):
        self.writes.append((address, bytes(data)))
        if len(data) >= 2:
            # A seesaw read is a two-byte [base, function] write followed by a
            # plain read, so the last command written is what the next read
            # answers.
            self._pending = (data[0], data[1])

    def read_bytes(self, address, length):
        answer = self.devices.get(address, {}).get(self._pending, b"")
        return bytes(answer[:length]).ljust(length, b"\x00")


def _neokey_registers():
    """A seesaw board that answers like a NeoKey: an ATtiny817 hardware id,
    and a module inventory carrying GPIO and NeoPixel."""
    options = (1 << seesaw.GPIO_BASE) | (1 << seesaw.NEOPIXEL_BASE)
    return {
        (seesaw.STATUS_BASE, seesaw.STATUS_HW_ID): bytes([0x87]),
        (seesaw.STATUS_BASE, seesaw.STATUS_OPTIONS): options.to_bytes(4, "big"),
        # All four keys up (pins 4-7 pulled high).
        (seesaw.GPIO_BASE, seesaw.GPIO_BULK): (0xF0).to_bytes(4, "big"),
    }


def test_sweep_finds_a_neokey_and_reports_it_in_the_push_shape():
    bus = FakeBus({0x30: _neokey_registers()})
    found = discovery.sweep(bus, 1)
    assert len(found) == 1
    assert found[0] == {"id": "i2c:1:0x30", "kind": "stemma",
                        "model": "neokey", "name": "NeoKey 1x4",
                        "address": "0x30", "supported": True}


def test_sweep_reports_a_known_address_holding_something_undriveable():
    # An AHT20 answers at 0x38, and there is no driver for it yet. It must
    # still ride the discovered list, marked unsupported.
    bus = FakeBus({0x38: {}})
    found = discovery.sweep(bus, 1)
    assert len(found) == 1
    assert found[0]["model"] == "aht20" and found[0]["supported"] is False


def test_sweep_leaves_a_non_seesaw_part_at_a_neokey_address_unsupported():
    # Something answers at 0x31 but fails the hardware-id handshake (its id
    # byte is not a seesaw chip), so it must not be claimed as a NeoKey.
    bus = FakeBus({0x31: {
        (seesaw.STATUS_BASE, seesaw.STATUS_HW_ID): bytes([0x11]),
    }})
    found = discovery.sweep(bus, 1)
    assert found[0]["supported"] is False


def test_probe_rejects_a_seesaw_without_the_neopixel_module():
    # A seesaw build with GPIO but no LEDs is not a NeoKey. The module
    # inventory is the second half of the handshake for exactly this reason.
    registers = _neokey_registers()
    registers[(seesaw.STATUS_BASE, seesaw.STATUS_OPTIONS)] = \
        (1 << seesaw.GPIO_BASE).to_bytes(4, "big")
    bus = FakeBus({0x30: registers})
    assert neokey.probe(bus, 0x30) is None


def test_probe_accepts_a_neokey_on_either_chip_generation():
    # NeoKeys have shipped on the SAMD09 and on the ATtiny817; a probe that
    # only knew one would call half the boards in the wild unsupported.
    for hw_id in (0x55, 0x87):
        registers = _neokey_registers()
        registers[(seesaw.STATUS_BASE, seesaw.STATUS_HW_ID)] = bytes([hw_id])
        assert neokey.probe(FakeBus({0x30: registers}), 0x30) == "neokey"


# -- Seesaw: register and hardware-id decode -----------------------------------

def test_decode_hw_id_names_the_known_chips_and_rejects_the_rest():
    assert seesaw.decode_hw_id(0x55) == "samd09"
    assert seesaw.decode_hw_id(0x87) == "attiny817"
    assert seesaw.decode_hw_id(0x00) == ""
    assert seesaw.decode_hw_id(0xFF) == ""
    assert seesaw.decode_hw_id(None) == ""


def test_decode_options_reads_the_module_inventory_bitmask():
    mask = (1 << seesaw.GPIO_BASE) | (1 << seesaw.NEOPIXEL_BASE)
    modules = seesaw.decode_options(mask.to_bytes(4, "big"))
    assert seesaw.GPIO_BASE in modules and seesaw.NEOPIXEL_BASE in modules
    assert seesaw.ENCODER_BASE not in modules
    # A short or empty answer is no inventory, never a crash.
    assert seesaw.decode_options(b"") == set()
    assert seesaw.decode_options(b"\x01") == set()


def test_decode_bulk_is_big_endian_32_bit():
    assert seesaw.decode_bulk((0xF0).to_bytes(4, "big")) == 0xF0
    assert seesaw.decode_bulk(bytes([0x80, 0x00, 0x00, 0x01])) == 0x80000001
    assert seesaw.decode_bulk(b"") == 0


def test_pin_mask_sets_a_bit_per_pin():
    assert seesaw.pin_mask((4, 5, 6, 7)) == 0xF0
    assert seesaw.pin_mask(()) == 0


def test_encode_pixel_puts_green_first():
    # NeoPixels take GRB on the wire; sending RGB would make every mode color
    # the wrong one.
    assert seesaw.encode_pixel((255, 0, 0)) == bytes([0, 255, 0])
    assert seesaw.encode_pixel((0, 200, 83)) == bytes([200, 0, 83])
    assert seesaw.encode_pixel((300, -5, 10)) == bytes([0, 255, 10])  # clamped


def test_encode_pixel_buffer_concatenates_the_strip():
    buf = seesaw.encode_pixel_buffer([(255, 0, 0), (0, 0, 255)])
    assert buf == bytes([0, 255, 0, 0, 0, 255])


# -- NeoKey: bitmask to key index, edges, repeats -------------------------------

def test_pressed_keys_decodes_the_active_low_bitmask():
    # Pins 4-7 pulled up: a bit at 1 is a key UP, a bit at 0 is a key DOWN.
    assert neokey.pressed_keys(0xF0) == ()          # all up
    assert neokey.pressed_keys(0xE0) == (0,)        # pin 4 low: key 1
    assert neokey.pressed_keys(0x70) == (3,)        # pin 7 low: key 4
    assert neokey.pressed_keys(0xA0) == (0, 2)      # pins 4 and 6 low
    assert neokey.pressed_keys(0x00) == (0, 1, 2, 3)


def test_pressed_keys_ignores_pins_outside_the_keys():
    # Other GPIO pins on the seesaw are not keys and must not read as one.
    assert neokey.pressed_keys(0xF0 | 0x0F) == ()
    assert neokey.pressed_keys(0xFFFFFFF0 & ~(1 << 5)) == (1,)


def test_pressed_keys_survives_junk():
    assert neokey.pressed_keys(None) == ()
    assert neokey.pressed_keys("nonsense") == ()


def test_key_events_fire_on_the_down_edge_only():
    # Nothing held, key 1 goes down: one event.
    assert neokey.key_events((), (0,)) == (0,)
    # Still held on the next scan: no repeat.
    assert neokey.key_events((0,), (0,)) == ()
    # Released: no event on the way up.
    assert neokey.key_events((0,), ()) == ()
    # A second key joins while the first is held: only the new one fires.
    assert neokey.key_events((0,), (0, 2)) == (2,)


def test_swallow_repeats_drops_a_fast_second_press_and_allows_a_later_one():
    seen = {}
    assert neokey.swallow_repeats(seen, (0,), 100.0) == (0,)
    # A bounce or a double-tap inside the window is not a second mode change.
    assert neokey.swallow_repeats(seen, (0,), 100.1) == ()
    # Past the window, the same key is a real press again.
    assert neokey.swallow_repeats(seen, (0,), 100.5) == (0,)
    # A different key is never swallowed by its neighbor's timer.
    assert neokey.swallow_repeats(seen, (1,), 100.51) == (1,)


# -- The key-to-mode mapping ----------------------------------------------------

def test_default_keymap_is_the_scanner_mode_order():
    assert stemma.default_keymap() == list(SCANNER_MODES[:4])
    assert stemma.default_keymap() == ["inventory", "consume", "shopping", "audit"]


def test_normalize_keymap_fills_defaults_and_drops_unknown_modes():
    # Nothing stored: the default order, so a NeoKey works the moment it is added.
    assert stemma.normalize_keymap(None) == stemma.default_keymap()
    assert stemma.normalize_keymap("nonsense") == stemma.default_keymap()
    # A saved mapping is kept as saved.
    saved = ["consume", "consume", "", "shopping"]
    assert stemma.normalize_keymap(saved) == saved
    # An unknown mode becomes "nothing" rather than landing on a real mode:
    # a typo must never make a key consume stock.
    assert stemma.normalize_keymap(["inventory", "bogus", "shopping", "audit"]) \
        == ["inventory", "", "shopping", "audit"]
    # Always exactly four entries, short or long.
    assert len(stemma.normalize_keymap(["consume"])) == 4
    assert len(stemma.normalize_keymap(["consume"] * 9)) == 4


def test_agent_and_app_normalize_a_keymap_the_same_way():
    # The agent re-normalizes what it pulls, so the two must agree or a key
    # would do one thing and the settings card would claim another.
    for raw in (None, ["consume", "bogus", "", "audit"], ["shopping"],
                ["inventory", "consume", "shopping", "audit"],
                ["nav:guide", "timer:add5", "nav:bogus", "timer:pause"],
                ["NAV:COOK", " timer:dismiss ", "nav:", "timer:"]):
        assert neokey.normalize_keymap(raw) == stemma.normalize_keymap(raw)


def test_mode_for_key_reads_the_mapping_by_index():
    keymap = ["inventory", "consume", "", "audit"]
    assert stemma.mode_for_key(keymap, 0) == "inventory"
    assert stemma.mode_for_key(keymap, 2) == ""
    assert stemma.mode_for_key(keymap, 9) == ""


# -- Key actions: the nav:<page> and timer:<op> grammar (FoodAssistant-bo9v) ----

def test_normalize_key_action_truth_table():
    cases = [
        # The original vocabulary, byte for byte.
        ("inventory", "inventory"), ("audit", "audit"),
        (" Consume ", "consume"),
        # Navigate actions: known pages pass, case and padding normalize.
        ("nav:cook", "nav:cook"), ("NAV:GUIDE", "nav:guide"),
        (" nav:timers ", "nav:timers"),
        # Timer actions.
        ("timer:start5", "timer:start5"), ("timer:add5", "timer:add5"),
        ("timer:dismiss", "timer:dismiss"),
        # Junk becomes the do-nothing key, never a real action: a typo must
        # not make a key consume stock or jump the screen.
        ("", ""), (None, ""), ("bogus", ""), (42, ""),
        ("nav:", ""), ("nav:bogus", ""), ("nav:cook:extra", ""),
        ("timer:", ""), ("timer:pause", ""), ("timer:add99", ""),
        ("timernav:cook", ""),
    ]
    for raw, want in cases:
        assert stemma.normalize_key_action(raw) == want, raw
        # The agent applies the identical rule to what it pulls.
        assert neokey.normalize_key_action(raw) == want, raw


def test_saved_mode_keymaps_are_untouched_by_the_action_grammar():
    # Backward compatibility is the contract: every keymap saved before
    # actions existed is plain mode strings, and it must normalize, render,
    # and fire exactly as it always did.
    saved = ["consume", "consume", "", "shopping"]
    assert stemma.normalize_keymap(saved) == saved
    assert neokey.normalize_keymap(saved) == saved
    mixed = ["inventory", "nav:guide", "timer:add5", "junk"]
    assert stemma.normalize_keymap(mixed) == \
        ["inventory", "nav:guide", "timer:add5", ""]


def test_agent_mirrors_the_action_tables():
    # The agent validates the same grammar from its own copy of the key
    # sets; if these drift, a key works on one side and goes dark on the
    # other.
    assert neokey.NAV_PAGES == tuple(stemma.NAV_PAGES)
    assert neokey.TIMER_ACTIONS == tuple(stemma.TIMER_KEY_ACTIONS)
    assert neokey.NAV_PREFIX == stemma.NAV_ACTION_PREFIX
    assert neokey.TIMER_PREFIX == stemma.TIMER_ACTION_PREFIX
    assert neokey.ACTION_GLOW == stemma.ACTION_GLOW


def test_nav_pages_pin_to_the_navigation_registry():
    # Every page a key can open is a real navigation tab with the same label
    # and path, so a moved page breaks here instead of on a kitchen wall.
    from app import navigation
    tabs = {t["key"]: t for t in navigation.NAV_TABS}
    for key, page in stemma.NAV_PAGES.items():
        if key == "timers":
            # The Timers page sits under the Time & Temp heading with tt_*
            # keys; the action keeps the plain name and the heading's
            # landing page.
            assert page["path"] == tabs["tt_both"]["href"]
            continue
        assert key in tabs, f"nav page {key} is not a navigation tab"
        assert page["path"] == tabs[key]["href"]
        assert page["label"] == tabs[key]["label"]


def test_key_action_labels_read_like_the_settings_card():
    assert stemma.key_action_label("") == "Nothing"
    assert stemma.key_action_label("consume") == "Use"
    assert stemma.key_action_label("nav:guide") == "Kitchen Guide"
    assert stemma.key_action_label("timer:add5") == \
        "Add 5 minutes to the next timer"
    assert stemma.key_action_label("total junk") == "Nothing"


def test_nav_action_path_resolves_only_real_pages():
    assert stemma.nav_action_path("nav:guide") == "ui/kitchen-guide"
    assert stemma.nav_action_path("nav:cook") == "ui/cook"
    assert stemma.nav_action_path("nav:bogus") == ""
    assert stemma.nav_action_path("consume") == ""


def test_timer_key_plan_truth_table():
    rows = [
        {"id": 1, "label": "Pasta", "remaining_seconds": 500, "expired": False},
        {"id": 2, "label": "Eggs", "remaining_seconds": 90, "expired": False},
        {"id": 3, "label": "Rice", "remaining_seconds": 0, "expired": True},
    ]
    plan = stemma.timer_key_plan("timer:start5", [])
    assert plan["op"] == "create" and plan["seconds"] == 300
    assert plan["message"] == "Started a 5 minute timer."
    # add5 targets the timer that finishes next, by name.
    plan = stemma.timer_key_plan("timer:add5", rows)
    assert plan == {"op": "extend", "id": 2, "seconds": 300,
                    "message": "Added 5 minutes to Eggs."}
    assert stemma.timer_key_plan("timer:add5", []) == \
        {"op": "none", "message": "No timer is running."}
    # A ringing timer is not running: add5 must never quietly restart it.
    assert stemma.timer_key_plan("timer:add5", [rows[2]])["op"] == "none"
    # dismiss clears what is ringing and only what is ringing.
    plan = stemma.timer_key_plan("timer:dismiss", rows)
    assert plan["op"] == "cancel" and plan["ids"] == [3]
    assert plan["message"] == "Timer dismissed."
    plan = stemma.timer_key_plan("timer:dismiss",
                                 [rows[2], {"id": 9, "expired": True}])
    assert plan["ids"] == [3, 9]
    assert plan["message"] == "Dismissed 2 finished timers."
    assert stemma.timer_key_plan("timer:dismiss", rows[:2])["op"] == "none"
    # Junk plans nothing, in words rather than a stack trace.
    assert stemma.timer_key_plan("nav:cook", rows)["op"] == "none"
    assert stemma.timer_key_plan("", None)["op"] == "none"


def test_press_request_routes_each_action_to_its_endpoint():
    # The agent's whole wire decision, as a truth table: modes keep the
    # exact legacy post, everything else goes verbatim to one endpoint.
    from foodassistant_gadgets.i2c.module import press_request
    for mode in SCANNER_MODES:
        assert press_request(mode) == (
            "/pending/scanner-mode", {"mode": mode, "source": "neokey"})
    for action in ("nav:guide", "nav:cook", "timer:start5", "timer:add5",
                   "timer:dismiss"):
        assert press_request(action) == (
            "/gadgets/key-action", {"action": action, "source": "neokey"})


def test_a_press_dispatches_its_action_and_only_modes_move_the_leds():
    from foodassistant_gadgets.i2c.module import I2CModule
    mod = I2CModule(1)
    seen = []
    mod._dispatch = lambda fn, *args: seen.append(args)
    dev = {"kind": "neokey", "options": {
        "keymap": ["consume", "nav:guide", "timer:add5", ""]}}
    mod._mode = "inventory"
    mod._press("i2c:1:0x30", dev, 1, 100.0)      # a nav key
    assert seen[-1] == ("nav:guide",)
    assert mod._mode == "inventory"              # the lit key stays put
    mod._press("i2c:1:0x30", dev, 2, 100.3)      # a timer key
    assert seen[-1] == ("timer:add5",)
    assert mod._mode == "inventory"
    mod._press("i2c:1:0x30", dev, 0, 100.6)      # a mode key: optimistic
    assert seen[-1] == ("consume",)
    assert mod._mode == "consume"
    fired = len(seen)
    mod._press("i2c:1:0x30", dev, 3, 100.9)      # an unmapped key
    assert len(seen) == fired


def test_keymap_choices_lead_with_nothing_then_the_modes():
    # The original vocabulary keeps its shape and order at the head of the
    # list, so nothing about the mode dropdowns moved for existing users.
    values = [c["value"] for c in stemma.keymap_choices()]
    assert values[:5] == ["", "inventory", "consume", "shopping", "audit"]


def test_keymap_choices_cover_every_action_grouped():
    choices = stemma.keymap_choices()
    by_group: dict = {}
    for c in choices:
        by_group.setdefault(c["group"], []).append(c["value"])
    # The do-nothing choice stands alone (no optgroup), then one group each
    # for the modes, the pages, and the timer operations.
    assert by_group[""] == [""]
    assert by_group["Scanner modes"] == list(SCANNER_MODES)
    assert by_group["Open a page"] == ["nav:" + k for k in stemma.NAV_PAGES]
    assert by_group["Timers"] == ["timer:" + op
                                  for op in stemma.TIMER_KEY_ACTIONS]
    # Every offered value survives normalization unchanged: the editor can
    # never offer something the keymap would then throw away.
    for c in choices:
        assert stemma.normalize_key_action(c["value"]) == c["value"]
        assert c["label"]


# -- LED derivation ------------------------------------------------------------

def test_mode_colors_cover_every_scanner_mode():
    # A mode with no color would light nothing when selected.
    for mode in SCANNER_MODES:
        assert mode in stemma.MODE_COLORS


def test_agent_palette_matches_the_apps():
    # The app owns the palette and ships it in the outputs payload; the agent
    # keeps a fallback for when the app is briefly unreachable. If these ever
    # drift, a NeoKey shows one color at boot and another a poll later.
    assert neokey.MODE_COLORS == {k: tuple(v) for k, v in stemma.MODE_COLORS.items()}
    assert neokey.IDLE_LED_SCALE == stemma.IDLE_LED_SCALE
    assert neokey.KEY_COUNT == stemma.NEOKEY_KEYS


def test_led_colors_light_the_active_key_and_dim_the_rest():
    colors = stemma.led_colors(stemma.default_keymap(), "consume", 100)
    # Key 2 is consume: full amber.
    assert colors[1] == (255, 145, 0)
    # The others glow faintly in their own colors, not off and not full.
    assert colors[0] == stemma.scale_color((0, 200, 83), stemma.IDLE_LED_SCALE)
    assert colors[0] != (0, 0, 0) and colors[0] != (0, 200, 83)


def test_led_colors_leave_an_unmapped_key_dark():
    colors = stemma.led_colors(["inventory", "", "shopping", "audit"],
                               "inventory", 100)
    assert colors[1] == (0, 0, 0)


def test_led_colors_scale_with_brightness():
    full = stemma.led_colors(["consume"], "consume", 100)[0]
    half = stemma.led_colors(["consume"], "consume", 50)[0]
    off = stemma.led_colors(["consume"], "consume", 0)[0]
    assert full == (255, 145, 0)
    assert half == (128, 72, 0)
    # Brightness 0 is a real choice (a dark keypad), not a fallback to default.
    assert off == (0, 0, 0)


def test_led_colors_light_both_keys_when_two_share_a_mode():
    # The user mapped two keys to the same mode; showing only one would be a
    # lie about their own configuration.
    colors = stemma.led_colors(["consume", "consume", "", ""], "consume", 100)
    assert colors[0] == colors[1] == (255, 145, 0)


def test_led_colors_with_an_unknown_active_mode_leave_everything_dim():
    colors = stemma.led_colors(stemma.default_keymap(), "", 100)
    assert all(c != (0, 0, 0) for c in colors)   # still readable
    assert (0, 200, 83) not in colors            # nothing claims to be active


def test_agent_and_app_derive_the_same_leds():
    for mode in list(SCANNER_MODES) + [""]:
        for brightness in (0, 40, 100):
            want = stemma.led_colors(stemma.default_keymap(), mode, brightness)
            got = neokey.led_colors(stemma.default_keymap(), mode, brightness)
            assert got == want, (mode, brightness)


def test_agent_leds_prefer_the_palette_the_app_sent():
    # The outputs payload carries the app's colors so a palette change on the
    # server reaches the keys without redeploying the agent.
    palette = {"consume": (1, 2, 3)}
    colors = neokey.led_colors(["consume"], "consume", 100, palette)
    assert colors[0] == (1, 2, 3)


def test_action_keys_glow_dim_white_and_never_go_active():
    # A key mapped to a page or timer action is visibly mapped (the glow)
    # but has no active state: whatever mode is live, it stays at the idle
    # level in its own white, apart from the mode conversation.
    keymap = ["inventory", "nav:guide", "timer:add5", ""]
    glow = stemma.scale_color(stemma.ACTION_GLOW, stemma.IDLE_LED_SCALE)
    for mode in list(SCANNER_MODES) + [""]:
        colors = stemma.led_colors(keymap, mode, 100)
        assert colors[1] == colors[2] == glow, mode
        assert colors[3] == (0, 0, 0)
        # The agent derives the identical frame from the same inputs.
        assert neokey.led_colors(keymap, mode, 100) == colors, mode


def test_action_glow_scales_with_brightness():
    half = stemma.led_colors(["nav:cook"], "inventory", 50)[0]
    assert half == stemma.scale_color(stemma.ACTION_GLOW,
                                      0.5 * stemma.IDLE_LED_SCALE)
    assert stemma.led_colors(["nav:cook"], "inventory", 0)[0] == (0, 0, 0)


def test_agent_action_glow_prefers_the_palette_the_app_sent():
    # The glow rides the outputs payload under "action", so the app can
    # restyle action keys without redeploying the agent.
    palette = {"action": (10, 20, 30)}
    colors = neokey.led_colors(["nav:cook"], "", 100, palette)
    assert colors[0] == neokey.scale_color((10, 20, 30),
                                           neokey.IDLE_LED_SCALE)


def test_test_colors_light_one_key_white():
    frame = neokey.test_colors(2, 100)
    assert frame[2] == (255, 255, 255)
    assert frame[0] == frame[1] == frame[3] == (0, 0, 0)


# -- The outputs payload --------------------------------------------------------

def test_build_outputs_carries_the_mode_the_palette_and_the_timers():
    out = stemma.build_outputs(
        {"mode": "consume", "label": "Use"}, [],
        [{"remaining_seconds": 240, "expired": False},
         {"remaining_seconds": 900, "expired": False}])
    assert out["scanner_mode"] == "consume"
    assert out["scanner_label"] == "Use"
    # Resting away from Manage, so the palette is pink; the mode colors are
    # covered by the Manage-screen tests above.
    assert out["mode_colors"]["consume"] == [242, 0, 110]
    assert out["alarm_active"] is False
    assert out["timer"] == {"ringing": False, "running": 2,
                            "soonest_remaining": 240, "soonest_total": None,
                            "color": list(stemma.ALARM_RED)}


def test_build_outputs_flags_a_ringing_timer_and_a_live_alarm():
    out = stemma.build_outputs(
        {"mode": "inventory"}, [{"key": "hygro:x", "message": "Too warm"}],
        [{"remaining_seconds": 0, "expired": True}])
    assert out["alarm_active"] is True
    assert out["timer"]["ringing"] is True
    # A ringing timer has nothing left to count down, so there is no soonest.
    assert out["timer"]["soonest_remaining"] is None


def test_build_outputs_falls_back_to_the_default_mode_on_junk():
    out = stemma.build_outputs({"mode": "bogus"}, [], [])
    assert out["scanner_mode"] == SCANNER_MODES[0]
    out = stemma.build_outputs({}, [], None)
    assert out["scanner_mode"] == SCANNER_MODES[0]
    assert out["timer"] == {"ringing": False, "running": 0,
                            "soonest_remaining": None, "soonest_total": None,
                            "color": list(stemma.ALARM_RED)}


def test_build_outputs_includes_a_pending_key_test_only_when_there_is_one():
    assert "key_test" not in stemma.build_outputs({"mode": "audit"}, [], [])
    out = stemma.build_outputs({"mode": "audit"}, [], [],
                               key_test={"id": "i2c:1:0x30", "key": 2,
                                         "ts": 1000.0})
    assert out["key_test"] == {"id": "i2c:1:0x30", "key": 2, "ts": 1000.0}


# -- Options and registry normalization -----------------------------------------

def test_normalize_brightness_clamps_and_defaults():
    assert stemma.normalize_brightness(None) == stemma.NEOKEY_DEFAULT_BRIGHTNESS
    assert stemma.normalize_brightness("x") == stemma.NEOKEY_DEFAULT_BRIGHTNESS
    assert stemma.normalize_brightness(0) == 0
    assert stemma.normalize_brightness(250) == 100
    assert stemma.normalize_brightness(-5) == 0
    assert stemma.normalize_brightness(37.6) == 38


def test_normalize_device_rejects_bad_ids_and_unknown_kinds():
    assert stemma.normalize_device({"id": "i2c:1:0x30", "kind": "neokey"})
    assert stemma.normalize_device({"id": "nope", "kind": "neokey"}) is None
    assert stemma.normalize_device({"id": "i2c:1:0x30", "kind": "toaster"}) is None
    assert stemma.normalize_device("nonsense") is None


def test_normalize_device_fills_the_default_options():
    dev = stemma.normalize_device({"id": "i2c:1:0x30", "kind": "neokey"})
    assert dev["options"] == {"keymap": stemma.default_keymap(),
                              "brightness": stemma.NEOKEY_DEFAULT_BRIGHTNESS}


# -- Agent config plumbing ------------------------------------------------------

def test_agent_config_has_an_i2c_opt_out_and_a_bus_override(tmp_path):
    cfg = gd_config.Config().validated()
    assert cfg.i2c is True and cfg.i2c_bus == 1
    path = tmp_path / "gadgets.toml"
    path.write_text("i2c = false\ni2c_bus = 3\n")
    loaded = gd_config.load(path)
    assert loaded.i2c is False and loaded.i2c_bus == 3


def test_i2c_module_applies_a_pulled_config():
    from foodassistant_gadgets.i2c.module import I2CModule
    mod = I2CModule(1)
    mod.apply_config({"enabled": True, "devices": [
        {"id": "I2C:1:0X30", "kind": "neokey", "name": "Counter keys"},
        {"no": "id"},
    ]})
    assert mod.enabled is True
    # Ids normalize to lowercase, so a hand-edited config still matches.
    assert list(mod.devices) == ["i2c:1:0x30"]
    # A device removed in the app stops being polled without a restart.
    mod.apply_config({"enabled": False, "devices": []})
    assert mod.devices == {} and mod.enabled is False
    # A missing block is not a crash: the class is simply off.
    mod.apply_config(None)
    assert mod.enabled is False


def test_i2c_module_outputs_do_not_stomp_a_fresh_press():
    import time as _time
    from foodassistant_gadgets.i2c.module import I2CModule
    mod = I2CModule(1)
    mod.apply_outputs({"scanner_mode": "audit"})
    assert mod._mode == "audit"
    # A press just happened; an outputs answer that was already in flight
    # must not snap the LED back to the old mode. _press records what the keys
    # were showing so that echo can be recognised, so simulate that too.
    mod._mode_before_press = mod._mode
    mod._mode = "consume"
    mod._mode_from_press = _time.time()
    mod.apply_outputs({"scanner_mode": "audit"})
    assert mod._mode == "consume"
    # Once the press is old, the server is authoritative again.
    mod._mode_from_press = _time.time() - 10
    mod.apply_outputs({"scanner_mode": "audit"})
    assert mod._mode == "audit"


def test_a_mode_picked_elsewhere_shows_at_once_even_just_after_a_press():
    """The echo guard must swallow ONLY the pre-press mode.

    A different mode arriving moments after a press is someone picking it on
    the touchscreen or the deck, and the lit key has to follow immediately.
    Holding back every server answer for a few seconds after a press is what
    made the keys lag behind the screen, which is the one thing the pad is
    supposed to be good at.
    """
    import time as _time
    from foodassistant_gadgets.i2c.module import I2CModule
    mod = I2CModule(1)
    mod.apply_outputs({"scanner_mode": "audit"})
    mod._mode_before_press = "audit"
    mod._mode = "consume"
    mod._mode_from_press = _time.time()          # a key was pressed just now
    mod.apply_outputs({"scanner_mode": "shopping"})  # ...then picked on screen
    assert mod._mode == "shopping"


# -- The keys rest in brand pink and take the mode colors on Manage ------------

def test_keys_rest_in_brand_pink_away_from_the_manage_screen():
    """Off the Manage screen the per-mode colors have nothing to match.

    Manage paints its tiles to match the keys, and that pairing is the whole
    point of the colors. Anywhere else four differently colored keys are just
    noise on the counter, so the pad rests in the raccoon pink.
    """
    palette = stemma.led_palette(on_manage=False)
    assert set(palette) == set(SCANNER_MODES) | {"action"}
    assert {palette[m] for m in SCANNER_MODES} == {stemma.BRAND_PINK}
    assert stemma.BRAND_PINK == (242, 0, 110)   # #F2006E
    # Keys mapped to a page or timer action keep their own quiet glow: they
    # are not part of the mode conversation, so they never turn pink.
    assert palette["action"] == stemma.ACTION_GLOW


def test_the_mode_colors_come_in_on_the_manage_screen():
    palette = stemma.led_palette(on_manage=True)
    assert {m: palette[m] for m in SCANNER_MODES} == dict(stemma.MODE_COLORS)
    # The four modes stay visually distinct there, or the tiles cannot match.
    assert len({palette[m] for m in SCANNER_MODES}) == len(SCANNER_MODES)
    # The action glow is the same on Manage and off it: momentary keys have
    # no active state to advertise, so their look never changes.
    assert palette["action"] == stemma.ACTION_GLOW


def test_the_active_key_still_reads_brighter_while_resting_pink():
    # Pink everywhere must not cost the "which mode am I in" cue: the active
    # key stays at full level and its neighbours stay dimmed.
    from foodassistant_gadgets.i2c.drivers.neokey import led_colors
    keymap = list(SCANNER_MODES)
    palette = {m: list(c) for m, c in stemma.led_palette(False).items()}
    out = led_colors(keymap, SCANNER_MODES[1], brightness=100, palette=palette)
    assert out[1] == stemma.BRAND_PINK
    assert out[0] != out[1] and out[0] < out[1]      # dimmer, same hue family


def test_outputs_carry_the_resting_palette_until_manage_is_seen():
    resting = stemma.build_outputs({"mode": "inventory"}, [], [])
    assert {tuple(resting["mode_colors"][m])
            for m in SCANNER_MODES} == {stemma.BRAND_PINK}
    lit = stemma.build_outputs({"mode": "inventory"}, [], [], on_manage=True)
    assert tuple(lit["mode_colors"]["audit"]) == stemma.MODE_COLORS["audit"]
    # The action glow rides the same payload in both states, so the agent
    # renders the app's choice for action keys without keeping its own copy.
    assert tuple(resting["mode_colors"]["action"]) == stemma.ACTION_GLOW
    assert tuple(lit["mode_colors"]["action"]) == stemma.ACTION_GLOW


def test_the_manage_heartbeat_goes_stale_when_the_cook_walks_away():
    """The colors follow the person, not the last page they happened to open."""
    assert stemma.manage_is_fresh(0.0, 100.0) is False        # never seen
    assert stemma.manage_is_fresh(100.0, 104.0) is True       # beating
    assert stemma.manage_is_fresh(100.0, 100.0 + 60) is False  # long gone
    # A clock step must not strand the keys pink until time catches up.
    assert stemma.manage_is_fresh(200.0, 100.0) is True


# -- The keys as a timer progress bar -----------------------------------------

def test_the_timer_bar_drains_as_the_soonest_timer_comes_due():
    from foodassistant_gadgets.i2c.drivers.neokey import timer_bar_levels
    assert timer_bar_levels(600, 600) == [1.0, 1.0, 1.0, 1.0]   # just started
    # The pad is a column beside the screen, so it drains like a glass: from
    # the top down, with the LAST key still lit as the timer comes due.
    assert timer_bar_levels(300, 600) == [0.0, 0.0, 1.0, 1.0]   # halfway
    assert timer_bar_levels(0, 600) == [0.0, 0.0, 0.0, 0.0]     # come due
    # The head of the bar holds the remainder, so the last stretch still moves
    # instead of sitting on one key until it vanishes.
    assert timer_bar_levels(75, 600)[-1] == pytest.approx(0.5)


def test_a_timer_with_no_recorded_duration_holds_a_full_bar():
    """No duration means no proportion to draw, so it must not guess one."""
    from foodassistant_gadgets.i2c.drivers.neokey import timer_bar_levels
    assert timer_bar_levels(30, 0) == [1.0] * 4
    assert timer_bar_levels(30, None) == [1.0] * 4
    assert timer_bar_levels("bad", "worse") == [1.0] * 4


def test_only_the_head_of_the_bar_breathes():
    """Pulsing the whole row would read as an alarm and lose the live edge."""
    from foodassistant_gadgets.i2c.drivers.neokey import timer_colors
    trough = timer_colors(300, 600, brightness=100, phase=0.0)
    peak = timer_colors(300, 600, brightness=100, phase=0.5)
    assert trough[3] == peak[3]        # the settled part of the bar is steady
    assert trough[2] != peak[2]        # the head breathes
    assert trough[2] < peak[2]
    assert trough[1] == peak[1] == (0, 0, 0)    # spent keys stay dark


def test_the_timer_bar_defaults_to_brand_pink():
    from foodassistant_gadgets.i2c.drivers.neokey import timer_colors, TIMER_COLOR
    assert TIMER_COLOR == stemma.BRAND_PINK
    assert timer_colors(600, 600, brightness=100, phase=0.5)[0] == TIMER_COLOR
    assert timer_colors(300, 600, brightness=100, phase=0.5)[3] == TIMER_COLOR
    # A chosen color is honored, so the setting is not decorative.
    # phase 0.5 is the top of the breath, so the head key shows its full color.
    assert timer_colors(600, 600, color=(0, 255, 0), brightness=100,
                        phase=0.5)[0] == (0, 255, 0)


def test_the_pulse_is_a_gentle_breath_not_a_blink():
    from foodassistant_gadgets.i2c.drivers.neokey import pulse_scale, PULSE_FLOOR
    assert pulse_scale(0.0) == pytest.approx(PULSE_FLOOR)
    assert pulse_scale(0.5) == pytest.approx(1.0)
    assert PULSE_FLOOR >= 0.5            # never dips to a hard-off blink
    # It eases rather than snapping: the step near the top is smaller than the
    # step through the middle of the rise.
    near_top = pulse_scale(0.50) - pulse_scale(0.45)
    mid_rise = pulse_scale(0.30) - pulse_scale(0.25)
    assert near_top < mid_rise


def test_outputs_carry_the_soonest_timers_whole_duration():
    """A progress bar needs the duration, not just the seconds left."""
    out = stemma.build_outputs({"mode": "inventory"}, [], [
        {"remaining_seconds": 300, "total_seconds": 600, "expired": False},
        {"remaining_seconds": 900, "total_seconds": 1200, "expired": False},
    ])
    assert out["timer"]["soonest_remaining"] == 300
    assert out["timer"]["soonest_total"] == 600      # the SAME timer's total
    assert out["timer"]["running"] == 2


def test_a_timer_without_a_total_reports_none_rather_than_zero():
    out = stemma.build_outputs({"mode": "inventory"}, [], [
        {"remaining_seconds": 42, "expired": False}])
    assert out["timer"]["soonest_remaining"] == 42
    assert out["timer"]["soonest_total"] is None


def test_a_running_timer_takes_the_pad_over_and_keeps_draining():
    """The bar must move between polls, not step once per poll interval."""
    from foodassistant_gadgets.i2c.module import _timer_view
    outputs = {"timer": {"running": 1, "ringing": False,
                         "soonest_remaining": 300, "soonest_total": 600}}
    at_poll = _timer_view(outputs, 1000.0, 1000.0)
    assert at_poll["remaining"] == 300 and at_poll["total"] == 600
    # Two seconds later, with no new answer, it has counted down on its own.
    later = _timer_view(outputs, 1000.0, 1002.0)
    assert later["remaining"] == 298
    # The breath keeps moving too, or the "current key" cue would sit still.
    assert at_poll["phase"] != later["phase"]


def test_the_keys_go_back_to_the_modes_when_nothing_is_running():
    from foodassistant_gadgets.i2c.module import _timer_view
    assert _timer_view({}, 1000.0, 1000.0) is None
    assert _timer_view({"timer": {"running": 0}}, 1000.0, 1000.0) is None
    # A ringing timer does NOT fall back to the modes: it takes the whole pad.
    ring = _timer_view({"timer": {"running": 1, "ringing": True,
                                  "soonest_remaining": 0}}, 1000.0, 1000.0)
    assert ring is not None and ring["ringing"] is True


def test_a_timer_that_ran_out_between_polls_never_shows_a_negative_bar():
    from foodassistant_gadgets.i2c.module import _timer_view
    view = _timer_view({"timer": {"running": 1, "soonest_remaining": 3,
                                  "soonest_total": 600}}, 1000.0, 1010.0)
    assert view["remaining"] == 0.0


def test_a_satellite_answers_for_its_own_manage_screen(client):
    """The keys must follow the screen on THEIR device, not the server's.

    A satellite forwards the whole /gadgets/outputs request upstream, so the
    payload is built on the main server, which cannot know whether this
    particular Bandit is showing Manage. The device sends the answer with the
    request; without it the pad on a satellite would never leave pink.
    """
    lit = client.get("/gadgets/outputs?on_manage=1").json()
    assert tuple(lit["mode_colors"]["audit"]) == stemma.MODE_COLORS["audit"]
    rest = client.get("/gadgets/outputs?on_manage=0").json()
    assert tuple(rest["mode_colors"]["audit"]) == stemma.BRAND_PINK
    # A caller that says nothing still gets this device's own answer.
    stemma.note_manage_open()
    own = client.get("/gadgets/outputs").json()
    assert tuple(own["mode_colors"]["audit"]) == stemma.MODE_COLORS["audit"]


def test_a_finished_timer_strobes_the_whole_pad():
    """The countdown breathes; the alarm strobes. They must not be confusable.

    A gentle pulse is for the corner of your eye. A timer that has actually
    finished has to pull you back to the kitchen, so every key goes hard on and
    hard off together.
    """
    from foodassistant_gadgets.i2c.drivers.neokey import (
        alarm_strobe_colors, TIMER_COLOR)
    on = alarm_strobe_colors(brightness=100, phase=0.0)
    off = alarm_strobe_colors(brightness=100, phase=0.75)
    assert on == [TIMER_COLOR] * 4          # all four together, not a bar
    assert off == [(0, 0, 0)] * 4           # fully dark, not merely dimmer
    assert alarm_strobe_colors(color=(0, 255, 0), brightness=100)[0] == (0, 255, 0)


def test_the_strobe_runs_faster_than_the_countdown_breath():
    from foodassistant_gadgets.i2c.module import STROBE_PERIOD, PULSE_PERIOD
    assert STROBE_PERIOD < PULSE_PERIOD


def test_the_ringing_view_carries_a_strobe_phase_that_moves():
    from foodassistant_gadgets.i2c.module import _timer_view
    outputs = {"timer": {"running": 1, "ringing": True, "soonest_remaining": 0}}
    first = _timer_view(outputs, 1000.0, 1000.0)
    later = _timer_view(outputs, 1000.0, 1000.3)
    assert first["phase"] != later["phase"]


# -- The color settings --------------------------------------------------------

def test_the_defaults_are_brand_pink_at_rest_and_red_for_the_timer():
    """Red for the timer because the bar and its strobe are an alarm."""
    from app.config import settings
    assert settings.model_fields["neokey_rest_color"].default == "#F2006E"
    assert type(settings).model_fields["neokey_timer_color"].default == "#FF0000"
    assert stemma.parse_hex_color("#F2006E", (0, 0, 0)) == stemma.BRAND_PINK
    assert stemma.parse_hex_color("#FF0000", (0, 0, 0)) == stemma.ALARM_RED


def test_a_chosen_color_reaches_the_keys_and_the_timer(monkeypatch):
    from app.config import settings
    monkeypatch.setattr(settings, "neokey_rest_color", "#00FF88", raising=False)
    monkeypatch.setattr(settings, "neokey_timer_color", "#3300FF", raising=False)
    out = stemma.build_outputs({"mode": "inventory"}, [], [],
                               resting=stemma.rest_color(),
                               timer_rgb=stemma.timer_color())
    assert tuple(out["mode_colors"]["audit"]) == (0, 255, 136)
    assert tuple(out["timer"]["color"]) == (51, 0, 255)


def test_a_typo_in_a_color_box_leaves_the_keys_ordinary_not_dark(monkeypatch):
    """An unusable color must fall back, never raise and never render black.

    A settings typo that stopped the pad lighting at all would look exactly
    like a dead board, which is the worst way for a text field to fail.
    """
    for junk in ("", None, "not a color", "#12", "#GGGGGG", "#1234567"):
        assert stemma.parse_hex_color(junk, stemma.BRAND_PINK) == stemma.BRAND_PINK
    from app.config import settings
    monkeypatch.setattr(settings, "neokey_timer_color", "nonsense", raising=False)
    assert stemma.timer_color() == stemma.ALARM_RED


def test_the_short_hex_form_works_because_browsers_emit_it():
    assert stemma.parse_hex_color("#f0a", (0, 0, 0)) == (255, 0, 170)
    # A bare value with no hash is accepted too, so a pasted color still works.
    assert stemma.parse_hex_color("00ff00", (0, 0, 0)) == (0, 255, 0)


def test_the_colors_are_saveable_and_survive_a_partial_save():
    """Both must be persistable, or a choice is lost on the next restart."""
    from app.config import _SAVEABLE
    assert "neokey_rest_color" in _SAVEABLE
    assert "neokey_timer_color" in _SAVEABLE


def test_the_timer_color_rides_the_wire_so_the_agent_keeps_no_copy():
    out = stemma.build_outputs({"mode": "inventory"}, [], [
        {"remaining_seconds": 60, "total_seconds": 120, "expired": False}])
    assert tuple(out["timer"]["color"]) == stemma.ALARM_RED
    # ...and the agent reads exactly that field.
    from foodassistant_gadgets.i2c.module import _timer_view
    view = _timer_view(out, 1000.0, 1000.0)
    assert view["color"] == stemma.ALARM_RED


def test_a_satellite_sends_the_colors_chosen_on_its_own_device(client):
    """The pad is plugged into ONE device, so its look is chosen there.

    The payload is built on the main server, which has its own color settings.
    If the satellite did not send its own, the pickers on the device holding
    the pad would appear to do nothing at all.
    """
    r = client.get("/gadgets/outputs?rest_color=%2300FF88&timer_color=%233300FF").json()
    assert tuple(r["mode_colors"]["audit"]) == (0, 255, 136)
    assert tuple(r["timer"]["color"]) == (51, 0, 255)
    # Junk from the wire falls back instead of blacking the pad out.
    bad = client.get("/gadgets/outputs?rest_color=nope&timer_color=nope").json()
    assert tuple(bad["mode_colors"]["audit"]) == stemma.BRAND_PINK
    assert tuple(bad["timer"]["color"]) == stemma.ALARM_RED


def test_i2c_module_reports_bus_health_without_a_bus():
    from foodassistant_gadgets.i2c.module import I2CModule
    # Bus 99 does not exist anywhere, which is the point: the module must
    # degrade with a reason rather than raise.
    mod = I2CModule(99)
    assert mod.bus.open() is False
    health = mod.health()
    assert health["available"] is False and health["detail"]


# -- The app endpoints ----------------------------------------------------------

@pytest.fixture
def client(monkeypatch, tmp_path):
    cwd = os.getcwd(); os.chdir(SERVICE)
    monkeypatch.setattr(settings, "data_dir", str(tmp_path), raising=False)
    monkeypatch.setattr(settings, "auth_password", "", raising=False)
    monkeypatch.setattr(settings, "auth_required", False, raising=False)
    # The setup-redirect middleware answers every request with the wizard
    # until the install is configured, so these two make it a real install.
    monkeypatch.setattr(settings, "grocy_base_url", "http://g", raising=False)
    monkeypatch.setattr(settings, "grocy_api_key", "k", raising=False)
    monkeypatch.setattr(settings, "stemma_enabled", False, raising=False)
    monkeypatch.setattr(settings, "stemma_devices", [], raising=False)
    # Scanner mode is a module-global shared by every surface, so it survives
    # this fixture's fresh tmp_path: with no state file to read, a load keeps
    # whatever the last test left. Reset it here (the pattern test_audit,
    # test_grocycode, test_scanner_mode and test_uart_scanner all follow) so
    # the outputs poll below reports the default and not a neighbour's mode.
    scanner_mode.reset()
    from fastapi.testclient import TestClient
    from app.main import app
    try:
        yield TestClient(app)
    finally:
        scanner_mode.reset()
        os.chdir(cwd)


def test_add_accessory_enables_the_class_and_maps_the_default_keys(client):
    r = client.post("/gadgets/stemma", json={
        "id": "i2c:1:0x30", "kind": "neokey", "name": "Counter keys"}).json()
    assert r["ok"] is True
    cfg = client.get("/gadgets/config").json()
    assert cfg["stemma"]["enabled"] is True
    dev = cfg["stemma"]["devices"][0]
    assert dev["id"] == "i2c:1:0x30" and dev["name"] == "Counter keys"
    # Usable the moment it is added: the default order is already mapped.
    assert dev["options"]["keymap"] == ["inventory", "consume", "shopping", "audit"]
    # The Bluetooth classes are untouched.
    assert cfg["enabled"] is False and cfg["devices"] == []


def test_add_accessory_rejects_a_bad_id_or_an_unsupported_board(client):
    r = client.post("/gadgets/stemma", json={"id": "nope", "kind": "neokey"}).json()
    assert r["ok"] is False and "i2c:1:0x30" in r["error"]
    r = client.post("/gadgets/stemma",
                    json={"id": "i2c:1:0x38", "kind": "aht20"}).json()
    assert r["ok"] is False


def test_re_adding_an_accessory_updates_rather_than_duplicating(client):
    client.post("/gadgets/stemma", json={"id": "i2c:1:0x30", "kind": "neokey",
                                         "name": "Keys"})
    client.post("/gadgets/stemma/edit", json={"device_id": "i2c:1:0x30",
                                              "keymap": ["audit", "", "", ""]})
    client.post("/gadgets/stemma", json={"id": "i2c:1:0x30", "kind": "neokey",
                                         "name": "Counter keys"})
    devices = client.get("/gadgets/config").json()["stemma"]["devices"]
    assert len(devices) == 1 and devices[0]["name"] == "Counter keys"
    # Re-adding a board already there must not throw its mapping away.
    assert devices[0]["options"]["keymap"] == ["audit", "", "", ""]


def test_edit_accessory_applies_only_the_fields_sent(client):
    client.post("/gadgets/stemma", json={"id": "i2c:1:0x30", "kind": "neokey"})
    r = client.post("/gadgets/stemma/edit", json={
        "device_id": "i2c:1:0x30",
        "keymap": ["consume", "consume", "bogus", ""],
        "brightness": 80}).json()
    assert r["ok"] is True
    dev = client.get("/gadgets/config").json()["stemma"]["devices"][0]
    assert dev["options"]["keymap"] == ["consume", "consume", "", ""]
    assert dev["options"]["brightness"] == 80
    # A rename leaves the mapping and the brightness alone.
    client.post("/gadgets/stemma/edit", json={"device_id": "i2c:1:0x30",
                                              "name": "Counter keys"})
    dev = client.get("/gadgets/config").json()["stemma"]["devices"][0]
    assert dev["name"] == "Counter keys"
    assert dev["options"]["keymap"] == ["consume", "consume", "", ""]
    assert dev["options"]["brightness"] == 80
    # Unknown device reports, never raises.
    assert client.post("/gadgets/stemma/edit",
                       json={"device_id": "i2c:1:0x99", "name": "X"}
                       ).json()["ok"] is False


def test_remove_accessory(client):
    client.post("/gadgets/stemma", json={"id": "i2c:1:0x30", "kind": "neokey"})
    assert client.delete("/gadgets/stemma/i2c:1:0x30").json()["ok"] is True
    assert client.get("/gadgets/config").json()["stemma"]["devices"] == []


def test_readings_push_routes_a_heartbeat_and_a_discovery(client):
    client.post("/gadgets/stemma", json={"id": "i2c:1:0x30", "kind": "neokey",
                                         "name": "Counter keys"})
    client.post("/gadgets/readings", json={
        "devices": [{"id": "i2c:1:0x30", "kind": "stemma", "model": "neokey",
                     "name": "Counter keys"}],
        "discovered": [{"id": "i2c:1:0x38", "kind": "stemma", "model": "aht20",
                        "name": "AHT20 temperature and humidity",
                        "address": "0x38", "supported": False}],
        "i2c": {"available": True, "detail": ""},
    })
    state = client.get("/gadgets/state").json()
    assert state["stemma_enabled"] is True
    dev = state["stemma"][0]
    assert dev["name"] == "Counter keys" and dev["stale"] is False
    assert dev["address"] == "0x30"
    # The card carries the key layout with its colors, ready to render.
    assert [k["mode"] for k in dev["keys"]] == ["inventory", "consume",
                                                "shopping", "audit"]
    assert dev["keys"][0]["color"] == [0, 200, 83]
    # The unsupported board is listed, so a missing driver reads differently
    # from a bad cable.
    found = state["stemma_discovered"][0]
    assert found["model"] == "aht20" and found["supported"] is False
    # No cross-contamination into the Bluetooth classes.
    assert state["devices"] == [] and state["hygrometers"] == []


def test_state_reports_an_unusable_bus_so_the_pane_can_say_why(client):
    client.post("/gadgets/readings", json={
        "devices": [],
        "i2c": {"available": False,
                "detail": "/dev/i2c-1 is not there, so this device has no I2C bus turned on."},
    })
    state = client.get("/gadgets/state").json()
    assert state["i2c_available"] is False
    assert "/dev/i2c-1" in state["i2c_detail"]


def test_a_configured_accessory_leaves_the_discovered_list(client):
    client.post("/gadgets/readings", json={"discovered": [
        {"id": "i2c:1:0x30", "kind": "stemma", "model": "neokey",
         "name": "NeoKey 1x4", "address": "0x30", "supported": True}]})
    assert client.get("/gadgets/state").json()["stemma_discovered"]
    client.post("/gadgets/stemma", json={"id": "i2c:1:0x30", "kind": "neokey"})
    assert client.get("/gadgets/state").json()["stemma_discovered"] == []


def test_outputs_endpoint_answers_with_the_mode_and_the_palette(client):
    r = client.get("/gadgets/outputs").json()
    assert r["scanner_mode"] == "inventory"
    assert r["alarm_active"] is False
    # Nobody at the Manage screen, so the keys rest pink.
    assert r["mode_colors"]["audit"] == [242, 0, 110]
    # The kiosk poll that Manage runs is what brings the colors in, end to end.
    client.get("/kiosk/status?since=999999999&scanner=1")
    assert client.get("/gadgets/outputs").json()["mode_colors"]["audit"] == [170, 0, 255]
    # The mode a NeoKey sets is the mode the outputs poll reports back, which
    # is what keeps every other surface's LEDs in step.
    client.post("/pending/scanner-mode", json={"mode": "shopping",
                                               "source": "neokey"})
    assert client.get("/gadgets/outputs").json()["scanner_mode"] == "shopping"


def test_key_test_is_queued_for_the_agent_and_ages_out(client):
    client.post("/gadgets/stemma", json={"id": "i2c:1:0x30", "kind": "neokey"})
    r = client.post("/gadgets/stemma/test",
                    json={"device_id": "i2c:1:0x30", "key": 2}).json()
    assert r["ok"] is True
    out = client.get("/gadgets/outputs").json()
    assert out["key_test"]["id"] == "i2c:1:0x30" and out["key_test"]["key"] == 2
    # Stale requests are dropped, so a click never flashes a key a minute later.
    assert gadgets.stemma_key_test(now=out["key_test"]["ts"]
                                   + gadgets.STEMMA_TEST_TTL + 1) is None
    # Unknown device or key reports, never raises.
    assert client.post("/gadgets/stemma/test",
                       json={"device_id": "i2c:1:0x99"}).json()["ok"] is False
    assert client.post("/gadgets/stemma/test",
                       json={"device_id": "i2c:1:0x30", "key": 9}
                       ).json()["ok"] is False


def test_reset_keys_to_defaults_restores_keymap_brightness_and_colors(client, monkeypatch):
    # A well-customized pad (FoodAssistant-4pwh): remapped keys, brightness
    # turned up, both colors changed. One reset brings all of it back.
    monkeypatch.setattr(settings, "neokey_rest_color", "#00FF88", raising=False)
    monkeypatch.setattr(settings, "neokey_timer_color", "#3300FF", raising=False)
    client.post("/gadgets/stemma", json={"id": "i2c:1:0x30", "kind": "neokey",
                                         "name": "Counter keys"})
    client.post("/gadgets/stemma/edit", json={"device_id": "i2c:1:0x30",
                                              "keymap": ["audit", "", "consume", ""],
                                              "brightness": 85})
    r = client.post("/setup/neokey/reset").json()
    assert r["ok"] is True
    assert r["neokey_rest_color"] == "#F2006E"
    assert r["neokey_timer_color"] == "#FF0000"
    dev = client.get("/gadgets/config").json()["stemma"]["devices"][0]
    assert dev["options"]["keymap"] == stemma.default_keymap()
    assert dev["options"]["brightness"] == stemma.NEOKEY_DEFAULT_BRIGHTNESS
    # The accessory itself survives; only its options moved.
    assert dev["name"] == "Counter keys" and dev["id"] == "i2c:1:0x30"
    assert settings.neokey_rest_color == "#F2006E"
    assert settings.neokey_timer_color == "#FF0000"


def test_reset_keys_with_no_accessories_still_restores_the_colors(client, monkeypatch):
    # The colors are pad-wide settings, so the reset works before (or after)
    # any pad is registered, and an empty registry stays empty.
    monkeypatch.setattr(settings, "neokey_rest_color", "#123456", raising=False)
    r = client.post("/setup/neokey/reset").json()
    assert r["ok"] is True and r["stemma"] == []
    assert settings.neokey_rest_color == "#F2006E"
    assert settings.stemma_devices == []


# -- The key-action endpoint (FoodAssistant-bo9v) --------------------------------

def test_device_cards_label_and_color_action_keys(client):
    client.post("/gadgets/stemma", json={"id": "i2c:1:0x30", "kind": "neokey"})
    client.post("/gadgets/stemma/edit", json={
        "device_id": "i2c:1:0x30",
        "keymap": ["inventory", "nav:guide", "timer:add5", ""]})
    dev = client.get("/gadgets/state").json()["stemma"][0]
    assert [k["label"] for k in dev["keys"]] == [
        "Stock", "Kitchen Guide", "Add 5 minutes to the next timer",
        "Nothing"]
    # The editor keys off the raw value, which is the whole action string.
    assert dev["keys"][1]["mode"] == "nav:guide"
    assert dev["keys"][1]["color"] == list(stemma.ACTION_GLOW)
    assert dev["keys"][3]["color"] == [0, 0, 0]


def test_key_action_navigate_jumps_the_local_kiosk(client):
    from app.services import ha_events
    ha_events.reset()
    r = client.post("/gadgets/key-action",
                    json={"action": "nav:guide", "source": "neokey"}).json()
    assert r["ok"] is True
    events = ha_events.poll(0)["events"]
    # One navigate on THIS device's ring (a satellite's press must land on
    # its own kiosk, which is why the middleware exempts this path), honored
    # even where on-screen HA events are off, and no toast: arriving on the
    # page is its own feedback.
    assert len(events) == 1
    assert events[0]["type"] == "navigate"
    assert events[0]["path"] == "ui/kitchen-guide"
    assert events[0]["always"] is True


def test_key_action_timer_keys_run_the_shared_registry(client):
    from app.services import ha_events, timers
    ha_events.reset()
    timers.clear_all()
    r = client.post("/gadgets/key-action",
                    json={"action": "timer:start5", "source": "neokey"}).json()
    assert r["ok"] is True and r["message"] == "Started a 5 minute timer."
    rows = timers.list_timers()
    assert len(rows) == 1 and rows[0]["total_seconds"] == 300
    r = client.post("/gadgets/key-action",
                    json={"action": "timer:add5", "source": "neokey"}).json()
    assert r["message"] == "Added 5 minutes to Quick timer."
    assert timers.list_timers()[0]["total_seconds"] == 600
    # The pad has no screen, so each outcome toasts on the kiosk beside it.
    confirms = [e for e in ha_events.poll(0)["events"]
                if e["type"] == "confirm"]
    assert [e["message"] for e in confirms] == [
        "Started a 5 minute timer.", "Added 5 minutes to Quick timer."]
    timers.clear_all()


def test_key_action_dismiss_clears_ringing_timers_only(client):
    import time as _time
    from app.services import timers
    timers.clear_all()
    timers.create_timer("Toast", 0.01)
    keep = timers.create_timer("Stew", 600)
    _time.sleep(0.05)
    r = client.post("/gadgets/key-action",
                    json={"action": "timer:dismiss"}).json()
    assert r["ok"] is True and r["message"] == "Timer dismissed."
    assert [t["id"] for t in timers.list_timers()] == [keep["id"]]
    # Nothing ringing: a blind press stays polite instead of erroring.
    r = client.post("/gadgets/key-action",
                    json={"action": "timer:dismiss"}).json()
    assert r["ok"] is True and r["message"] == "No timer is finished."
    timers.clear_all()


def test_key_action_still_takes_a_plain_mode(client):
    # The endpoint accepts the whole grammar, modes included, and a mode
    # sent here rides the exact scanner-mode path: state set, kiosk jumped.
    from app.services import ha_events
    ha_events.reset()
    r = client.post("/gadgets/key-action",
                    json={"action": "consume", "source": "neokey"}).json()
    assert r["ok"] is True and r["mode"] == "consume"
    assert client.get("/pending/scanner-mode").json()["mode"] == "consume"
    nav = [e for e in ha_events.poll(0)["events"] if e["type"] == "navigate"]
    assert nav and nav[0]["path"] == "ui/add"


def test_key_action_refuses_junk_without_raising(client):
    r = client.post("/gadgets/key-action", json={"action": "nav:bogus"}).json()
    assert r["ok"] is False and "not set" in r["error"]
    assert client.post("/gadgets/key-action", json={}).json()["ok"] is False


def test_key_action_toasts_only_for_a_physical_press(client):
    # A caller with a screen of its own (a test, a script, a future page)
    # gets no toast; only the pad's presses earn on-screen feedback.
    from app.services import ha_events, timers
    ha_events.reset()
    timers.clear_all()
    client.post("/gadgets/key-action", json={"action": "timer:start5"})
    assert [e for e in ha_events.poll(0)["events"]
            if e["type"] == "confirm"] == []
    timers.clear_all()


# -- The scanner-mode toast -----------------------------------------------------

def test_a_physical_key_press_jumps_to_the_scan_screen(client):
    from app.services import ha_events
    ha_events.reset()
    client.post("/pending/scanner-mode", json={"mode": "consume",
                                               "source": "neokey"})
    events = ha_events.poll(0)["events"]
    # A press lands the kiosk on the screen the next scan flows through, and
    # nothing else: no toast, because the Manage mode tiles (which bounce on the
    # change) already show the active mode, so a pill over them would just fight
    # what it announced.
    assert len(events) == 1
    assert events[0]["type"] == "navigate"
    assert events[0]["path"] == "ui/add"
    # always=True so the jump works even where on-screen HA events are off.
    assert events[0]["always"] is True


def test_a_physical_audit_key_stays_on_the_manage_screen(client):
    # Audit switches mode in place on Manage (it does not send the kiosk off to
    # the audit page); the audit page is still there to pick a specific area.
    from app.services import ha_events
    ha_events.reset()
    client.post("/pending/scanner-mode", json={"mode": "audit",
                                               "source": "neokey"})
    events = ha_events.poll(0)["events"]
    nav = [e for e in events if e["type"] == "navigate"]
    assert nav and nav[0]["path"] == "ui/add"


def test_a_kiosk_mode_change_stays_quiet(client):
    # The kiosk and the deck already show the mode on screen, so a toast
    # would be noise. Only a control with no display of its own gets one.
    from app.services import ha_events
    ha_events.reset()
    client.post("/pending/scanner-mode", json={"mode": "consume"})
    assert ha_events.poll(0)["events"] == []
    client.post("/pending/scanner-mode/cycle")
    assert ha_events.poll(0)["events"] == []


# -- Settings plumbing and the pane render --------------------------------------

def test_stemma_settings_are_saveable_and_on_by_default():
    from app.config import Settings, _SAVEABLE
    from app.routers.setup import SetupPayload
    for key in ("stemma_enabled", "stemma_devices"):
        assert key in Settings.model_fields, f"{key} missing from Settings"
        assert key in _SAVEABLE, f"{key} missing from _SAVEABLE"
    # The toggle saves from the pane; the device list is managed by the
    # /gadgets endpoints day to day, and since FoodAssistant-t0vp5 a plain
    # settings save can carry it too (cleaned on save, never silently
    # dropped), so a device can register its own pad by that path.
    assert "stemma_enabled" in SetupPayload.model_fields
    assert "stemma_devices" in SetupPayload.model_fields
    assert SetupPayload.model_fields["stemma_devices"].default is None
    # On by default: a plugged-in STEMMA QT / Qwiic accessory just works, and
    # the host agent's I2C module stays silent on a host with no bus or board,
    # so it costs nothing where there is no accessory.
    assert Settings.model_fields["stemma_enabled"].default is True
    assert Settings.model_fields["stemma_devices"].default == []


def test_stemma_config_is_not_pulled_from_a_main_server():
    # A QT board is plugged into ONE device, so its registry is that device's
    # even on a satellite whose Bluetooth sensors are managed on the server.
    from app.config import SATELLITE_PULL_FIELDS
    assert "stemma_devices" not in SATELLITE_PULL_FIELDS
    assert "stemma_enabled" not in SATELLITE_PULL_FIELDS


def test_the_gadgets_pane_renders_the_accessories_section(client):
    from unittest.mock import patch
    with patch.object(type(settings), "is_configured", lambda self: True):
        html = client.get("/setup").text
    assert 'id="gadget-sec-stemma"' in html
    assert "gadgetsShowSection('stemma')" in html
    assert 'id="stemma_enabled"' in html
    assert 'id="stemma-devices"' in html
    assert 'id="stemma-discovered"' in html
    assert "Plug-in accessories (STEMMA QT / Qwiic)" in html
    # The reset control (FoodAssistant-4pwh) sits in the section, wired to its
    # handler, with a slot for the result message.
    assert "neokeyResetDefaults(" in html
    assert "Reset keys to defaults" in html
    assert 'id="neokey-reset-result"' in html


def test_the_pane_js_key_choices_match_the_server():
    # The pane renders the server's keymap_choices() from the /gadgets/state
    # payload, with a built-in fallback table for a poll that has not
    # answered yet. The fallback must carry the whole catalog (values,
    # labels, groups) or the editor silently loses choices exactly when the
    # server is slow.
    js = (SERVICE / "app" / "static" / "js" / "setup" / "panes.js").read_text()
    block = js.split("_STEMMA_KEY_CHOICES = [")[1].split("];")[0]
    for choice in stemma.keymap_choices():
        if choice["value"]:
            assert f"value: '{choice['value']}'" in block, \
                f"{choice['value']} missing from the editor fallback"
        assert f"label: '{choice['label']}'" in block, \
            f"label {choice['label']!r} missing from the editor fallback"
        if choice["group"]:
            assert f"group: '{choice['group']}'" in block


def test_the_state_payload_carries_the_key_choices(client):
    # The Accessories pane gets the catalog from the same poll that feeds its
    # cards, so a new action reaches the dropdowns without a JS change.
    state = client.get("/gadgets/state").json()
    assert state["stemma_choices"] == stemma.keymap_choices()


def _scripted_neokey(reads):
    """A NeoKey whose GPIO reads come from a list, with no bus behind it."""
    pad = neokey.NeoKey(bus=None, address=0x30)
    pad._ready = True
    feed = iter(reads)
    pad.seesaw.digital_read_bulk = lambda: next(feed)
    return pad


def test_a_single_all_keys_down_read_presses_nothing():
    """A failed or short read comes back as zeros, which reads as every key
    down. One such read between normal ones must not fire four actions."""
    pad = _scripted_neokey([0xF0, 0x00, 0xF0, 0xE0])
    fired, now = {}, 100.0
    assert pad.scan(now, fired) == ()
    assert pad.scan(now + 0.025, fired) == ()      # the bad read
    assert pad.scan(now + 0.05, fired) == ()
    assert pad.scan(now + 0.075, fired) == (0,)    # a real press still works


def test_all_four_keys_held_for_two_scans_is_believed():
    pad = _scripted_neokey([0xF0, 0x00, 0x00])
    fired = {}
    assert pad.scan(100.0, fired) == ()
    assert pad.scan(100.025, fired) == ()
    assert pad.scan(100.05, fired) == (0, 1, 2, 3)


def test_a_fourth_key_added_to_three_is_not_doubted():
    assert neokey.doubtful_read((), (0, 1, 2, 3))
    assert neokey.doubtful_read((1,), (0, 1, 2, 3))
    assert not neokey.doubtful_read((0, 1, 2), (0, 1, 2, 3))
    assert not neokey.doubtful_read((), (0, 1, 2))


def test_the_deck_preview_picks_text_the_way_the_deck_does():
    """The editor's preview and the device must agree on dark or light text:
    same luminance rule, same threshold, same two colours."""
    js = (Path(__file__).parent.parent / "service/app/static/js/setup/deck-editor.js").read_text()
    theme = (Path(__file__).parent.parent / "streamdeck/foodassistant_streamdeck/theme.py").read_text()
    assert "function _sdInkFor(hex)" in js
    for shared in ("0.2126", "0.7152", "0.0722", "0.03928", "#1a1a1a", "#ebebeb"):
        assert shared in js and shared in theme, shared
    assert "lum > 0.5 ? '#1a1a1a' : '#ebebeb'" in js
    assert "relative_luminance(bg_hex) > 0.5" in theme
