"""The Bandit Cub firmware's security posture and licensing, pinned.

Two launch blockers live here (FoodAssistant-ympla, FoodAssistant-yhids) and
both are the kind that come back quietly:

* A shared factory image cannot hold a per-device secret, so the published
  firmware closes the push-OTA path entirely rather than shipping a password
  that is printed in a public repository. Someone adding ``platform: esphome``
  back to the base package for convenience would reopen arbitrary code
  execution on every Cub on the network.
* The firmware is compiled against ESPHome's GPL-3.0 C++ runtime, so it cannot
  travel under the repository's PolyForm Noncommercial license. GPL-3.0
  forbids adding restrictions like that, and the source has to be reachable.

None of this needs a device or a build; it is all readable from the tree.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

_ROOT = Path(__file__).resolve().parents[1]
_ESPHOME = _ROOT / "esphome"
_BASE = _ESPHOME / "packages" / "cub-base.yaml"
_COMPONENT = _ESPHOME / "components" / "pantry_raider"


def _base_config() -> dict:
    """cub-base.yaml as data. ESPHome tags (!secret, !lambda) are not YAML, so
    they are ignored rather than resolved: this reads structure, not values."""
    class _Loader(yaml.SafeLoader):
        pass

    _Loader.add_multi_constructor(
        "!", lambda loader, suffix, node: None)
    return yaml.load(_BASE.read_text(), Loader=_Loader)


def test_no_network_path_can_put_firmware_on_a_cub():
    """Neither half of the OTA story may ship (FoodAssistant-11smp).

    Push (platform: esphome) went first: a shared factory image cannot carry a
    password, so it would let anyone on the network run code on every Cub.
    Pull (platform: http_request plus its update entity) went second, because
    it reached the same place by a longer road. The Cub found its server over
    unauthenticated mDNS, took that server's word that pairing was approved,
    and then installed whatever firmware the server offered, unattended. Half
    a fix read like a settled question, which was worse than none.

    Firmware changes by flashing over USB from /ui/cubs, and no other way.
    """
    config = _base_config()
    assert "ota" not in config, (
        "cub-base.yaml declares an ota platform again. Neither push nor pull "
        "may ship while a Cub will install unsigned firmware from whatever "
        "server it happens to be talking to.")
    assert "update" not in config, (
        "the http_request update entity is back; it is the half that pulled "
        "and installed firmware on a six-hour timer with no user action")
    assert "update.perform" not in _BASE.read_text(), (
        "something automates an unattended firmware install again")
    # The captive portal is the third door. ESPHome builds it on
    # web_server_base and switches on the web OTA upload with it
    # (USE_WEBSERVER_OTA), which takes a firmware image from anyone who joins
    # the open setup network, no password asked. A Cub with no Wi-Fi kept
    # that network up forever; one that lost Wi-Fi raised it after 90 s.
    for key in ("captive_portal", "web_server"):
        assert key not in config, (
            f"cub-base.yaml declares {key} again. It brings ESPHome's "
            "unauthenticated web firmware upload with it, so anyone in Wi-Fi "
            "range of a Cub without a network could flash it.")
    assert "ap" not in (config.get("wifi") or {}), (
        "cub-base.yaml raises a fallback access point again. Wi-Fi is set "
        "over USB (Improv serial) or from a phone (Improv BLE); an open AP "
        "is where the captive portal and its upload used to live.")


# Top-level keys that put a firmware path on the network. The shipped build
# files and packages may not carry any of them. The custom example is a build
# of your own and may push with a password (ota), but never the portal.
_NETWORK_FIRMWARE_KEYS = re.compile(r"^(captive_portal|web_server|ota)\s*:", re.M)
_PORTAL_KEYS = re.compile(r"^(captive_portal|web_server)\s*:", re.M)


def test_no_shipped_yaml_declares_a_network_firmware_path():
    """Checked across every file a shipped Cub is built from, not just the base
    package: a profile package or build file adding captive_portal: would
    reopen the upload just the same, because ESPHome merges them."""
    shipped = [p for p in sorted(_ESPHOME.glob("cub-*.yaml"))
               if not p.name.endswith(".example.yaml")]
    shipped += sorted((_ESPHOME / "packages").glob("*.yaml"))
    assert len(shipped) >= 8, "the Cub build files and packages moved; update this test"
    offenders = [f"{p.relative_to(_ROOT)}: {m.group(1)}"
                 for p in shipped
                 for m in _NETWORK_FIRMWARE_KEYS.finditer(p.read_text())]
    assert not offenders, (
        "a shipped Cub YAML declares a network firmware path:\n"
        + "\n".join(offenders))
    for example in sorted(_ESPHOME.glob("cub-*.example.yaml")):
        found = _PORTAL_KEYS.findall(example.read_text())
        assert not found, (
            f"{example.name} teaches {found}, the unauthenticated web "
            "firmware upload, to people building their own Cub")


def test_the_shipped_cub_is_receive_only():
    """The transport that ships must be the one that cannot be talked into
    anything: no pairing, no key, no polling, nothing sent back."""
    config = _base_config()
    assert config["substitutions"]["pr_transport"] == "ble", (
        "the shipped transport must be ble (receive-only). lan and auto both "
        "pair, hold a key, and let the firmware check follow a discovered "
        "server, which is the chain in FoodAssistant-11smp.")
    hub = config["pantry_raider"]
    for key in ("server", "api_key", "ota_manifest_url"):
        assert key not in hub, (
            f"the hub block sets {key!r}; a receive-only Cub has no server, "
            "no key and no firmware URL")


def test_receive_only_mode_clears_a_previous_life():
    """Setting the transport is not enough on its own. load_key_() and
    load_server_() run before the transport is examined, so a Cub reflashed
    from an older LAN build still held a key and a remembered address, still
    counted as paired() (which is only "we hold some key"), and would still
    have let the firmware check follow that address. The component has to
    clear both, or the guarantee only holds for devices with no past."""
    src = (_ESPHOME / "components" / "pantry_raider" / "pantry_raider.cpp").read_text()
    block = src[src.index("if (this->transport_ == CUB_TRANSPORT_BLE) {"):]
    block = block[:block.index("#endif")]
    assert "api_key_.clear()" in block, "receive-only must drop any stored key"
    assert "server_.clear()" in block, "receive-only must drop any remembered server"


def test_wifi_loss_never_reboots_a_broadcast_cub():
    """A receive-only Cub takes its state off the air and may have no Wi-Fi
    credentials at all. ESPHome's default reboots a device that has not
    connected in fifteen minutes, which would be a permanent reboot loop."""
    assert _base_config()["wifi"].get("reboot_timeout") == "0s", (
        "cub-base.yaml must keep wifi reboot_timeout: 0s, or a Cub with no "
        "Wi-Fi reboots itself every fifteen minutes forever")


def test_the_custom_example_shows_how_to_secure_a_build_of_your_own():
    text = (_ESPHOME / "cub-custom.example.yaml").read_text()
    assert "encryption:" in text and "password:" in text, (
        "the custom example is where a builder learns to set the secrets a "
        "shared image cannot hold")


def test_the_cub_exposes_nothing_writable():
    """The unencrypted API is only defensible while it is read only. A switch,
    button, light or similar would turn LAN visibility into LAN control."""
    config = _base_config()
    writable = [k for k in ("switch", "button", "light", "fan", "number",
                            "select", "lock", "valve", "cover")
                if k in config]
    assert not writable, (
        f"the Cub gained writable entities {writable}; either encrypt the API "
        "or keep the firmware read only")


_WRITABLE_KINDS = ("switch", "button", "light", "fan", "number", "select",
                   "lock", "valve", "cover", "text", "datetime", "siren",
                   "media_player", "climate", "alarm_control_panel")


@pytest.mark.parametrize("package", sorted(
    p.name for p in (_BASE.parent).glob("*.yaml")))
def test_no_board_package_exposes_anything_writable(package):
    """The same rule for every package a shipped image is built from, not
    only the base: a writable entity is fine on the board (the backlight is
    one) as long as it is internal, so it never appears on the API."""
    class _Loader(yaml.SafeLoader):
        pass

    _Loader.add_multi_constructor("!", lambda loader, suffix, node: None)
    config = yaml.load((_BASE.parent / package).read_text(), Loader=_Loader) or {}
    exposed = []
    for kind in _WRITABLE_KINDS:
        entries = config.get(kind) or []
        if isinstance(entries, dict):
            entries = [entries]
        for entry in entries:
            if isinstance(entry, dict) and not entry.get("internal"):
                exposed.append(f"{kind}: {entry.get('name') or entry.get('id')}")
    assert not exposed, (
        f"{package} puts writable entities on the unencrypted API: {exposed}")


@pytest.mark.parametrize("name", [
    "pantry_raider.cpp", "pantry_raider.h", "automation.h", "cub_ble_parse.h",
    "__init__.py", "sensor.py", "text_sensor.py", "check_vectors.py",
])
def test_every_component_source_declares_gpl(name):
    head = (_COMPONENT / name).read_text()[:600]
    assert "SPDX-License-Identifier: GPL-3.0-or-later" in head, (
        f"{name} is compiled into a GPL-3.0 firmware image and must say so")


def test_the_gpl_text_and_notice_ship_with_the_source():
    copying = _COMPONENT / "COPYING"
    assert copying.is_file() and "GNU GENERAL PUBLIC LICENSE" in copying.read_text()[:400]
    notice = (_ESPHOME / "NOTICE.md").read_text()
    for needed in ("GPL-3.0", "github.com/Syracuse3DPrintingOrg/PantryRaider"):
        assert needed in notice, f"esphome/NOTICE.md must carry {needed}"


def test_the_repository_license_carves_the_firmware_out():
    """PolyForm forbids commercial use; GPL-3.0 forbids adding that kind of
    restriction. The root license has to say the firmware is not covered."""
    text = (_ROOT / "LICENSE").read_text()
    assert "esphome/NOTICE.md" in text and "GPL-3.0-or-later" in text


def test_the_notices_file_states_the_esphome_split_the_right_way_round():
    """It once said the opposite (GPL for the tooling, MIT for device code),
    which would tell a reader the firmware is permissively licensed."""
    text = (_ROOT / "THIRD_PARTY_NOTICES.md").read_text()
    line = next(ln for ln in text.splitlines() if "esphome.io" in ln)
    assert "GPL-3.0" in line and ".cpp" in line
    assert "MIT for the generated device code" not in line


def test_the_firmware_source_is_not_stripped_from_the_public_repository():
    """GPL-3.0 requires the corresponding source to be available, and the
    public repository is where NOTICE.md points.

    The public snapshot does not carry scripts/public-strip.txt itself (it is
    stripped along with the rest of the dev tooling), so there the check is
    made on the result instead: the component source has to be present."""
    strip_file = _ROOT / "scripts" / "public-strip.txt"
    if not strip_file.exists():
        for name in ("pantry_raider.cpp", "__init__.py"):
            assert (_COMPONENT / name).is_file(), (
                f"esphome/components/pantry_raider/{name} is missing from "
                "this tree; the GPL source has to ship with the firmware")
        return
    strip = strip_file.read_text().splitlines()
    assert not any(ln.strip().startswith("esphome") for ln in strip if not ln.strip().startswith("#"))


# --------------------------------------------------------------------------- #
# every id(...) a lambda reaches for must actually exist in that build
# --------------------------------------------------------------------------- #

def _compose(profile: Path) -> str:
    """The text of a build file plus every package it includes.

    Crude on purpose: ESPHome merges packages at load time, and reproducing
    that faithfully means running ESPHome. Concatenating the text is enough to
    answer the one question here, which is whether an id is defined anywhere in
    the build at all.
    """
    import re as _re
    text = profile.read_text()
    for m in _re.finditer(r"!include\s+(\S+)", text):
        inc = (_ESPHOME / m.group(1)).resolve()
        if inc.exists():
            text += "\n" + inc.read_text()
    return text


def test_no_lambda_reaches_for_an_id_the_build_does_not_define():
    """Removing a component means removing what points at it, too.

    This exact break shipped: the update entity came out of cub-base.yaml for
    FoodAssistant-11smp, but the on_boot lambda that handed the hub a callback
    still said id(cub_firmware). Every profile failed ESPHome validation with
    "Couldn't find ID 'cub_firmware'", and nothing here noticed, because the
    other checks read structure rather than whether the pieces still line up.
    """
    import re as _re
    offenders = []
    for profile in sorted(_ESPHOME.glob("cub-*.yaml")):
        if profile.name.endswith(".example.yaml"):
            continue
        text = _compose(profile)
        # Both the mapping form ("  id: name") and the list-item form that
        # globals and platform entries use ("  - id: name").
        defined = set(_re.findall(r"^\s*-?\s*id:\s*([A-Za-z_][A-Za-z0-9_]*)\s*$", text, _re.M))
        # ESPHome also accepts the inline "id: !extend name" and generated ids;
        # only bare definitions matter for what a lambda can reach.
        for ref in set(_re.findall(r"\bid\(\s*([A-Za-z_][A-Za-z0-9_]*)\s*\)", text)):
            if ref not in defined:
                offenders.append(f"{profile.name}: id({ref}) is used but never defined")
    assert not offenders, "\n".join(offenders)
