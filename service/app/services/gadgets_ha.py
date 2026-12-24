"""Home Assistant as a thermometer source (FoodAssistant-mnks).

Home Assistant already integrates many Bluetooth thermometers and sensors
(directly or through ESPHome Bluetooth proxies) and exposes them as
temperature entities. This module polls those entities over the HA REST API
using the Home Assistant connection the app already stores
(streamdeck_ha_base_url / streamdeck_ha_token) and feeds the readings through
the same gadgets ingest path the host BLE reader uses, so a server with no
Bluetooth radio still gets live probes on the Timers page and the same
target-temperature alerts (alerts evaluate on ingest, so they apply to these
readings automatically).

Each configured entity becomes one virtual single-probe device:

  id        "HA:<ENTITY_ID>" (ingest uppercases ids, so this is stable)
  protocol  "home_assistant"
  probe 1   the entity state, converted to Celsius when HA reports Fahrenheit
  battery   attributes.battery_level when present

The poll loop runs as a background task from app startup (main.py) and is a
no-op until the source is enabled, at least one entity is configured, and the
Home Assistant connection is set. It never raises: an unreachable HA or a bad
entity is skipped quietly and retried on the next pass.

The parsing helpers are pure so they test without a network.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from datetime import datetime

import httpx

from . import gadgets, tls

log = logging.getLogger(__name__)

POLL_SECONDS = 10
# An entity whose last_updated is older than this is treated as gone (the
# thermometer was switched off); skipping it lets the normal stale/prune
# handling in the gadgets state age it out instead of showing a frozen value.
ENTITY_STALE_SECONDS = 15 * 60

_ENTITY_RE = re.compile(r"^[a-z0-9_]+\.[a-z0-9_]+$")


# --------------------------------------------------------------------------
# Pure helpers
# --------------------------------------------------------------------------

def valid_entity_id(entity_id: str) -> bool:
    """True for a well-formed HA entity id like "sensor.grill_probe_1"."""
    return bool(_ENTITY_RE.match(str(entity_id or "").strip().lower()))


def device_id_for(entity_id: str) -> str:
    """The gadgets device id an entity maps to (ids are kept uppercase)."""
    return f"HA:{str(entity_id or '').strip().upper()}"


def _parse_ha_ts(value) -> float | None:
    """Epoch seconds from an HA ISO timestamp, or None when unparseable."""
    try:
        return datetime.fromisoformat(
            str(value).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return None


def entity_reading(entity_id: str, data: dict, now: float,
                   stale_after: float = ENTITY_STALE_SECONDS) -> dict | None:
    """Turn one GET /api/states/<entity> body into a gadgets device entry.

    Pure. Returns None for anything not usable as a probe reading: a
    non-numeric or unavailable/unknown state, or an entity whose last_updated
    is older than stale_after (the sensor is gone, not at that temperature).
    Fahrenheit states are converted; everything downstream is Celsius.
    """
    if not isinstance(data, dict):
        return None
    state = data.get("state")
    if state in (None, "", "unavailable", "unknown"):
        return None
    try:
        temp = float(state)
    except (TypeError, ValueError):
        return None
    attrs = data.get("attributes") if isinstance(data.get("attributes"), dict) else {}
    unit = str(attrs.get("unit_of_measurement") or "")
    if "F" in unit.upper():
        temp = (temp - 32.0) * 5.0 / 9.0
    updated = _parse_ha_ts(data.get("last_updated"))
    if updated is not None and now - updated > stale_after:
        return None
    battery = attrs.get("battery_level")
    if battery is not None:
        try:
            battery = max(0, min(100, int(battery)))
        except (TypeError, ValueError):
            battery = None
    return {
        "id": device_id_for(entity_id),
        "name": str(attrs.get("friendly_name") or entity_id)[:60],
        "protocol": "home_assistant",
        "probes": [{"index": 1, "temp_c": round(temp, 2)}],
        "battery": battery,
    }


def has_current_value(state) -> bool:
    """True when a raw HA state represents a real reading right now: a
    finite number, not "unavailable"/"unknown"/""/None. Pure; used both to
    flag rows for the Settings entity picker and, indirectly, by
    entity_reading above."""
    if state in (None, "", "unavailable", "unknown"):
        return False
    try:
        float(state)
    except (TypeError, ValueError):
        return False
    return True


# A trailing "Probe 1" / "_probe_2" / plain " 3" suffix on a name or entity
# id is what most multi-probe grills use to tell their leads apart; strip it
# to get the shared device name.
_PROBE_SUFFIX_RE = re.compile(r"[\s_-]*probe[\s_-]*\d*$|[\s_-]+\d+$",
                              re.IGNORECASE)


def _device_name_prefix(entity_id: str, name: str) -> str:
    """The common device name a probe entity belongs to, e.g. "Grill Probe 1"
    and "sensor.grill_probe_2" both reduce to "Grill". Falls back to the full
    name (or entity id) when there is nothing to strip."""
    base = str(name or entity_id or "").strip()
    stripped = _PROBE_SUFFIX_RE.sub("", base).strip(" _-")
    return stripped or base


def group_entities_into_devices(entities: list[dict]) -> list[dict]:
    """Cluster HA temperature entities (as returned by
    list_temperature_entities) into suggested physical devices, for the
    Settings "Discover grills" action. Many multi-probe grills and smokers
    expose one HA entity per probe; this groups the ones that belong
    together so the user can add a whole grill instead of hunting probes
    one at a time.

    Entities that carry a "device_id" (HA's device registry id) group by
    that; note the Settings entity picker's /api/states data does not
    currently include one, so in practice every group here comes from the
    name/entity-id prefix fallback below, stripping a trailing "Probe N",
    "_probe_N", or plain number suffix (e.g. "Grill Probe 1" and
    "Grill Probe 2" both fall under "Grill").

    Only groups of 2 or more entities are returned. Singletons already have
    an obvious one-at-a-time add path and would just be noise here. Pure;
    returns [] for no groups, sorted by device_name."""
    groups: dict[str, dict] = {}
    order: list[str] = []
    for entity in entities:
        if not isinstance(entity, dict):
            continue
        entity_id = str(entity.get("entity_id") or "").strip()
        if not entity_id:
            continue
        name = str(entity.get("name") or entity_id)
        device_id = str(entity.get("device_id") or "").strip()
        prefix = _device_name_prefix(entity_id, name)
        key = f"device:{device_id}" if device_id else f"prefix:{prefix.lower()}"
        if key not in groups:
            groups[key] = {"device_name": prefix, "entity_ids": []}
            order.append(key)
        groups[key]["entity_ids"].append(entity_id)
    result = [groups[k] for k in order if len(groups[k]["entity_ids"]) >= 2]
    result.sort(key=lambda g: str(g["device_name"]).lower())
    return result


def hygro_device_id_for(temp_entity: str) -> str:
    """The gadgets hygrometer device id an HA pair maps to, keyed by its
    temperature entity. The HAH: prefix keeps it apart from a thermometer
    reading the same entity (ids are kept uppercase)."""
    return f"HAH:{str(temp_entity or '').strip().upper()}"


def configured_hygro_pairs() -> list[dict]:
    """The sanitized gadget_ha_hygrometers list from settings: each a dict
    with a valid temperature entity, an optional humidity companion, and a
    name. Malformed rows are dropped."""
    from ..config import settings
    out: list[dict] = []
    seen: set[str] = set()
    for pair in settings.gadget_ha_hygrometers or []:
        if not isinstance(pair, dict):
            continue
        temp_entity = str(pair.get("temperature") or "").strip().lower()
        if not valid_entity_id(temp_entity) or temp_entity in seen:
            continue
        seen.add(temp_entity)
        hum_entity = str(pair.get("humidity") or "").strip().lower()
        out.append({
            "temperature": temp_entity,
            "humidity": hum_entity if valid_entity_id(hum_entity) else "",
            "name": str(pair.get("name") or temp_entity)[:60],
        })
    return out


def hygro_reading(pair: dict, temp_data: dict, humidity_data: dict | None,
                  now: float, stale_after: float = ENTITY_STALE_SECONDS) -> dict | None:
    """Turn an HA temperature + humidity entity pair into a gadgets
    hygrometer entry (kind="hygrometer"). Pure. The temperature entity
    drives it: no usable temperature, no reading. A missing or unusable
    humidity companion just yields humidity None; battery comes from either
    entity's battery_level attribute. Fahrenheit is converted; downstream is
    always Celsius."""
    base = entity_reading(pair.get("temperature"), temp_data, now,
                          stale_after=stale_after)
    if base is None:
        return None
    humidity = None
    battery = base.get("battery")
    if isinstance(humidity_data, dict):
        state = humidity_data.get("state")
        if state not in (None, "", "unavailable", "unknown"):
            try:
                humidity = round(float(state), 1)
            except (TypeError, ValueError):
                humidity = None
            if humidity is not None and not (0.0 <= humidity <= 100.0):
                humidity = None
        if battery is None:
            attrs = humidity_data.get("attributes")
            if isinstance(attrs, dict) and attrs.get("battery_level") is not None:
                try:
                    battery = max(0, min(100, int(attrs["battery_level"])))
                except (TypeError, ValueError):
                    battery = None
    return {
        "id": hygro_device_id_for(pair.get("temperature")),
        "kind": "hygrometer",
        "name": str(pair.get("name") or pair.get("temperature") or "")[:60],
        "protocol": "home_assistant",
        "temp_c": base["probes"][0]["temp_c"],
        "humidity": humidity,
        "battery": battery,
    }


def is_humidity_entity(entity: dict) -> bool:
    """Whether a GET /api/states row looks like a humidity sensor, for the
    hygrometer pair picker. Pure: device_class humidity, or a sensor with a
    percent unit whose id or name mentions humidity."""
    if not isinstance(entity, dict):
        return False
    entity_id = str(entity.get("entity_id") or "")
    if not entity_id.startswith("sensor."):
        return False
    attrs = entity.get("attributes") if isinstance(entity.get("attributes"), dict) else {}
    if attrs.get("device_class") == "humidity":
        return True
    unit = str(attrs.get("unit_of_measurement") or "")
    name = str(attrs.get("friendly_name") or "")
    return unit == "%" and ("humid" in entity_id.lower() or "humid" in name.lower())


def is_temperature_entity(entity: dict) -> bool:
    """Whether a GET /api/states row looks like a temperature sensor, for the
    Settings entity picker. Pure: device_class temperature, or a sensor with a
    degree unit."""
    if not isinstance(entity, dict):
        return False
    entity_id = str(entity.get("entity_id") or "")
    if not entity_id.startswith("sensor."):
        return False
    attrs = entity.get("attributes") if isinstance(entity.get("attributes"), dict) else {}
    if attrs.get("device_class") == "temperature":
        return True
    unit = str(attrs.get("unit_of_measurement") or "").upper()
    return unit in ("°F", "°C", "F", "C")


# --------------------------------------------------------------------------
# Outbound target alerts to Home Assistant (FoodAssistant-42ja)
# --------------------------------------------------------------------------

# The event type Pantry Raider fires on the HA event bus when a probe reaches
# its target, so a Home Assistant automation can react (a light, a speaker, a
# push notification). Kept stable: it is a public contract for the user's
# automations.
HA_ALERT_EVENT = "pantry_raider_probe_alert"


def probe_alert_payload(alert: dict, device_name: str, unit: str) -> dict:
    """Build the Home Assistant event payload for one fired probe target.

    ``alert`` is an evaluate_alerts()/gadgets fired entry ({"key", "temp_c",
    "target_c", "direction"}); ``device_name`` is the friendly thermometer
    name; ``unit`` is the display unit ("c"/"f"). Returns a flat JSON-friendly
    dict an HA automation can template on: device, probe, the Celsius numbers,
    a formatted display string, and a ready-made message. Pure: no clocks, no
    network, so it tests without Home Assistant."""
    from . import gadgets
    key = str(alert.get("key") or "")
    dev_id, _, probe = key.rpartition(":")
    direction = "below" if alert.get("direction") == "below" else "above"
    temp_c = alert.get("temp_c")
    target_c = alert.get("target_c")
    verb = "reached" if direction == "above" else "dropped to"
    name = device_name or dev_id
    temp_disp = gadgets.format_temp(temp_c, unit) if temp_c is not None else ""
    target_disp = gadgets.format_temp(target_c, unit) if target_c is not None else ""
    return {
        "device_id": dev_id,
        "device_name": name,
        "probe": probe,
        "temp_c": temp_c,
        "target_c": target_c,
        "direction": direction,
        "unit": unit,
        "temp_display": temp_disp,
        "target_display": target_disp,
        "message": (f"{name} probe {probe} is at {temp_disp} and {verb} its "
                    f"{target_disp} target."),
    }


# The integration's own service for probe alerts. It fires the same
# pantry_raider_probe_alert event on the Home Assistant side, so it works with
# the integration's limited account (posting an event straight to the REST API
# needs an administrator's token).
HA_ALERT_SERVICE_PATH = "/api/services/pantry_raider/probe_alert"
HA_ALERT_EVENT_PATH = f"/api/events/{HA_ALERT_EVENT}"
_FAILURE_LOG_SECONDS = 3600
_last_failure_log = {"at": 0.0}


def probe_alert_outcome(service_status: int, event_status: int | None) -> tuple[bool, str]:
    """(ok, detail) for one probe alert. Pure.

    service_status is the answer to the integration's service (0 when Home
    Assistant could not be reached); event_status is the answer to the
    older event route, or None when it was not tried (it is tried only after
    a 400, which is how Home Assistant answers a service that does not exist
    because the integration is older)."""
    from .ha_client import PROBE_ALERT_UPDATE_MSG, UNREACHABLE_MSG
    if 200 <= int(service_status or 0) < 300:
        return True, ""
    if event_status is not None:
        if 200 <= int(event_status or 0) < 300:
            return True, ""
        return False, PROBE_ALERT_UPDATE_MSG
    if not service_status:
        return False, UNREACHABLE_MSG
    return False, f"Home Assistant answered {int(service_status)}."


def _post_status(client, url: str, headers: dict, payload: dict) -> int:
    try:
        return int(client.post(url, headers=headers, json=payload).status_code)
    except Exception:  # noqa: BLE001 - an unreachable HA counts as status 0
        return 0


def _event_route_usable() -> bool:
    """Whether the older event route can work with this install's token.

    It is admin-only. A limited account's 401 there counts as a failed
    sign-in in Home Assistant (a 'Login attempt failed' notification, and a
    ban where a sign-in limit is set), so it is not tried for one."""
    from ..config import settings
    return (str(settings.ha_token_kind or "") != "dedicated"
            and settings.ha_token_admin is not False)


def deliver_probe_alerts(base: str, token: str, payloads: list[dict],
                         client=None) -> tuple[bool, str]:
    """Send each alert to the integration's service, falling back to the
    event route on a 400 when the token can use it, and record how it went.
    Returns the overall (ok, detail): ok only when every alert got through,
    else the first failure. Never raises."""
    from . import ha_client
    headers = {"Authorization": f"Bearer {token}"}
    ok, detail = True, ""
    try:
        fallback = _event_route_usable()
    except Exception:  # noqa: BLE001 - unknown settings keep today's fallback
        fallback = True
    own = client is None
    try:
        if own:
            from . import egress
            client = egress.guarded_client(allow_private=True, timeout=6.0)
        for payload in payloads:
            service_status = _post_status(client, f"{base}{HA_ALERT_SERVICE_PATH}",
                                          headers, payload)
            event_status = None
            if service_status == 400:
                event_status = (_post_status(client, f"{base}{HA_ALERT_EVENT_PATH}",
                                             headers, payload)
                                if fallback else 401)
            one_ok, one_detail = probe_alert_outcome(service_status, event_status)
            if ok and not one_ok:
                ok, detail = False, one_detail
    except Exception:  # noqa: BLE001 - never let a notify crash a thread
        ok, detail = False, ha_client.UNREACHABLE_MSG
    finally:
        if own and client is not None:
            try:
                client.close()
            except Exception:  # noqa: BLE001
                pass
    ha_client.record_probe_alert(ok, detail)
    if not ok:
        now = time.time()
        if now - _last_failure_log["at"] >= _FAILURE_LOG_SECONDS:
            _last_failure_log["at"] = now
            log.warning("A probe alert did not reach Home Assistant: %s", detail)
    return ok, detail


def notify_probe_alerts(fired: list, configured: list[dict], unit: str) -> None:
    """Send each probe target alert to Home Assistant so it can react
    (FoodAssistant-42ja). No-op when the HA connection is not set. Runs on a
    daemon thread so a slow or unreachable HA never blocks the readings-ingest
    path, and never raises."""
    base, token = ha_connection()
    if not (base and token and fired):
        return
    names = {str(d.get("id") or "").strip().upper(): (d.get("name") or "")
             for d in configured}
    payloads = []
    for alert in fired:
        key = str(alert.get("key") or "")
        dev_id, _, _ = key.rpartition(":")
        payloads.append(probe_alert_payload(alert, names.get(dev_id, ""), unit))

    import threading
    threading.Thread(target=deliver_probe_alerts, args=(base, token, payloads),
                     daemon=True).start()


# --------------------------------------------------------------------------
# Settings glue
# --------------------------------------------------------------------------

def ha_connection() -> tuple[str, str]:
    """(base_url, token) of the app's Home Assistant connection, "" when unset."""
    from ..config import settings
    base = str(settings.streamdeck_ha_base_url or "").rstrip("/")
    token = str(settings.streamdeck_ha_token or "")
    return base, token


def configured_entities() -> list[str]:
    """The sanitized gadget_ha_entities list from settings."""
    from ..config import settings
    out: list[str] = []
    for entity in settings.gadget_ha_entities or []:
        entity = str(entity or "").strip().lower()
        if valid_entity_id(entity) and entity not in out:
            out.append(entity)
    return out


def source_active() -> bool:
    """Whether the HA source has everything it needs to poll: the connection,
    the toggle, and at least one thermometer entity or hygrometer pair."""
    from ..config import settings
    base, token = ha_connection()
    return bool(settings.gadget_ha_enabled and base and token
                and (configured_entities() or configured_hygro_pairs()))


# --------------------------------------------------------------------------
# Polling
# --------------------------------------------------------------------------

async def poll_once(client: httpx.AsyncClient | None = None,
                    now: float | None = None) -> int:
    """Read every configured entity once and ingest what parsed. Returns the
    number of readings ingested. Never raises past a single entity: one bad
    entity cannot starve the rest."""
    now = time.time() if now is None else now
    base, token = ha_connection()
    entities = configured_entities()
    pairs = configured_hygro_pairs()
    if not (base and token and (entities or pairs)):
        return 0
    headers = {"Authorization": f"Bearer {token}"}
    own_client = client is None
    if own_client:
        client = httpx.AsyncClient(timeout=8.0, verify=tls.default_context())

    async def _get_state(entity_id: str) -> dict | None:
        try:
            r = await client.get(f"{base}/api/states/{entity_id}",
                                 headers=headers)
            if r.status_code != 200:
                return None
            body = r.json()
            return body if isinstance(body, dict) else None
        except Exception:  # noqa: BLE001
            return None

    readings = []
    try:
        for entity_id in entities:
            data = await _get_state(entity_id)
            if data is None:
                continue
            reading = entity_reading(entity_id, data, now)
            if reading:
                readings.append(reading)
        # Hygrometer pairs (FoodAssistant-q97i): the temperature entity
        # drives the reading, the humidity companion rides along.
        for pair in pairs:
            temp_data = await _get_state(pair["temperature"])
            if temp_data is None:
                continue
            hum_data = (await _get_state(pair["humidity"])
                        if pair.get("humidity") else None)
            reading = hygro_reading(pair, temp_data, hum_data, now)
            if reading:
                readings.append(reading)
    finally:
        if own_client:
            await client.aclose()
    if readings:
        # mark_reader=False: these are Home Assistant readings, not proof the
        # host Bluetooth reader is running.
        gadgets.ingest({"devices": readings}, now, mark_reader=False)
    return len(readings)


async def list_temperature_entities(client: httpx.AsyncClient | None = None) -> list[dict]:
    """Temperature-looking sensors from HA, for the Settings entity picker.
    Returns [] when HA is unconfigured or unreachable (the picker degrades to
    a plain text field)."""
    base, token = ha_connection()
    if not (base and token):
        return []
    own_client = client is None
    if own_client:
        client = httpx.AsyncClient(timeout=8.0, verify=tls.default_context())
    try:
        r = await client.get(f"{base}/api/states",
                             headers={"Authorization": f"Bearer {token}"})
        if r.status_code != 200:
            return []
        rows = r.json()
    except Exception:  # noqa: BLE001
        return []
    finally:
        if own_client:
            await client.aclose()
    out = []
    for row in rows if isinstance(rows, list) else []:
        if not is_temperature_entity(row):
            continue
        attrs = row.get("attributes") if isinstance(row.get("attributes"), dict) else {}
        out.append({
            "entity_id": row.get("entity_id"),
            "name": str(attrs.get("friendly_name") or row.get("entity_id"))[:60],
            "state": row.get("state"),
            "unit": attrs.get("unit_of_measurement") or "",
            "has_value": has_current_value(row.get("state")),
        })
    out.sort(key=lambda e: str(e.get("name") or "").lower())
    return out


async def list_hygro_entities(client: httpx.AsyncClient | None = None
                              ) -> tuple[list[dict], list[dict]]:
    """(temperature entities, humidity entities) from HA for the hygrometer
    pair picker, from one /api/states pull. Both lists are [] when HA is
    unconfigured or unreachable (the picker degrades to plain text fields)."""
    base, token = ha_connection()
    if not (base and token):
        return [], []
    own_client = client is None
    if own_client:
        client = httpx.AsyncClient(timeout=8.0, verify=tls.default_context())
    try:
        r = await client.get(f"{base}/api/states",
                             headers={"Authorization": f"Bearer {token}"})
        if r.status_code != 200:
            return [], []
        rows = r.json()
    except Exception:  # noqa: BLE001
        return [], []
    finally:
        if own_client:
            await client.aclose()

    def _row(entity: dict) -> dict:
        attrs = entity.get("attributes") if isinstance(entity.get("attributes"), dict) else {}
        return {
            "entity_id": entity.get("entity_id"),
            "name": str(attrs.get("friendly_name") or entity.get("entity_id"))[:60],
            "state": entity.get("state"),
            "unit": attrs.get("unit_of_measurement") or "",
            "has_value": has_current_value(entity.get("state")),
        }

    temps, hums = [], []
    for row in rows if isinstance(rows, list) else []:
        if is_temperature_entity(row):
            temps.append(_row(row))
        elif is_humidity_entity(row):
            hums.append(_row(row))
    temps.sort(key=lambda e: str(e.get("name") or "").lower())
    hums.sort(key=lambda e: str(e.get("name") or "").lower())
    return temps, hums


async def poll_loop() -> None:
    """Background task: poll HA every POLL_SECONDS while the source is
    configured, sit quietly otherwise, and run the daily token checks.
    Cancellable; never crashes."""
    while True:
        try:
            if source_active():
                await poll_once()
            # The once-a-day Home Assistant token checks ride this loop; the
            # call is a cheap time check on every other pass.
            from . import ha_client
            await ha_client.maybe_run_daily_checks()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            log.debug("Home Assistant thermometer poll failed: %s", exc)
        await asyncio.sleep(POLL_SECONDS)
