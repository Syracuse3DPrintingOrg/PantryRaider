"""Admin utilities: backup download/restore, rclone remote push, system status."""
import asyncio
import io
import json
import logging
import os
import shutil
import sqlite3
import tempfile
import threading
import zipfile
from datetime import date, datetime, timezone
from pathlib import Path

from fastapi import APIRouter, HTTPException, UploadFile, File, Form, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from ..config import settings, SECRET_SETTING_KEYS, APP_VERSION, GITHUB_REPO
from ..database import SNAPSHOT_DIR as DB_SNAPSHOT_DIR
from ..durable import is_side_copy, last_good_path, write_json
from ..passwords import verify_secret

router = APIRouter(prefix="/admin", tags=["admin"])
logger = logging.getLogger(__name__)


from ..version_compare import (  # noqa: E402
    normalize as _normalize, is_version_tag as _is_version_tag, is_newer as _is_newer,
)


@router.get("/version")
async def version():
    """Current running version (no network call)."""
    return {"version": APP_VERSION}


class _LoggingReq(BaseModel):
    enabled: bool


@router.get("/logging")
async def logging_status():
    """Whether debug logging is on and the size of the captured log."""
    from ..services import diagnostics
    path = diagnostics.log_path(settings.data_dir)
    size = path.stat().st_size if path.exists() else 0
    return {"enabled": bool(settings.debug_logging), "bytes": size}


@router.post("/logging")
async def set_logging(req: _LoggingReq):
    """Turn debug logging on or off, persist it, and apply it immediately."""
    from ..services import diagnostics
    settings.save({"debug_logging": req.enabled})  # persists and applies to the live object
    diagnostics.configure_file_logging(settings.data_dir, req.enabled)
    logger.info("Debug logging %s via Settings.", "enabled" if req.enabled else "disabled")
    return {"ok": True, "enabled": req.enabled}


@router.get("/logs/download")
async def download_logs():
    """Stream the captured log (current plus rollovers) as a text download, with
    any configured secret values redacted so the bundle is safe to share."""
    from ..services import diagnostics
    text = await run_in_threadpool(
        diagnostics.read_log_text, settings.data_dir, _secret_values())
    if not text:
        text = ("No log has been captured yet. Enable debug logging in Settings, "
                "reproduce the problem, then download again.\n")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    return StreamingResponse(
        io.BytesIO(text.encode("utf-8")),
        media_type="text/plain",
        headers={"Content-Disposition": f'attachment; filename="foodassistant-logs-{stamp}.txt"'},
    )


@router.get("/support-bundle")
async def support_bundle():
    """Stream a one-click support bundle zip (FoodAssistant-w7mb).

    App side: version manifest, redacted settings, the diagnostics log, state
    files, the last update-check result, and Python/package versions. On a Pi
    appliance the host bridge contributes a root-level report (unit states,
    journal tail, display and input probes); the bridge being down just leaves
    a note in the zip, it never fails the download. Everything in the zip is
    scrubbed of the configured secret values.
    """
    from ..hardware import is_raspberry_pi
    from ..services import support_bundle as sb

    host_sections = None
    if is_raspberry_pi():
        from ..services.bridge import bridge_client
        try:
            # The bridge shells out to systemctl and journalctl; give it time.
            # bridge_client carries the X-Bridge-Token so this keeps working once
            # the bridge stops accepting tokenless requests (FoodAssistant-ow4f).
            async with bridge_client(timeout=20.0) as c:
                r = await c.get("http://127.0.0.1:9299/support-bundle")
            if r.status_code == 200:
                data = r.json()
                sections = data.get("sections")
                if isinstance(sections, dict):
                    host_sections = {str(k): str(v) for k, v in sections.items()}
        except Exception as e:
            logger.info("Support bundle: host bridge unavailable (%s)", e)
        if host_sections is not None:
            # How each recent run of the device ended (a power cut or a
            # freeze leaves no journal behind). An older bridge answers 404
            # and the bundle simply has no boot history.
            try:
                async with bridge_client(timeout=6.0) as c:
                    r = await c.get("http://127.0.0.1:9299/system/boot-history")
                if r.status_code == 200:
                    text = sb.boot_history_text(r.json())
                    if text:
                        host_sections["boot-history"] = text
            except Exception as e:
                logger.info("Support bundle: no boot history (%s)", e)

    files = sb.build_bundle_files(settings, host_sections)
    zip_bytes = sb.build_zip_bytes(files)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    return StreamingResponse(
        io.BytesIO(zip_bytes),
        media_type="application/zip",
        headers={"Content-Disposition":
                 f'attachment; filename="foodassistant-support-{stamp}.zip"'},
    )


@router.get("/check-update")
async def check_update():
    """Compare the running version with the latest on the configured channel.

    On the "main" channel: APP_VERSION is bumped on every commit but tagged only
    for minor/major releases, so the old tag-based check could
    never see a patch update and always reported "latest" (FoodAssistant-jhug).
    We instead read APP_VERSION straight from service/app/config.py on the main
    branch, which reflects every pushed patch.

    On the "stable" channel (FoodAssistant-wkwx): the newest published release
    is what the device would install, so the check asks the releases API for the
    latest release tag instead of reading main.

    Either primary falls back to the highest version tag if unavailable
    (offline, private repo, layout change, no releases yet). One or two outbound
    calls; returns gracefully on any error. The repo must be public for the
    unauthenticated calls to succeed.
    """
    import re
    import time
    import httpx

    def _record(latest: str, available: bool) -> None:
        # Remember when we last checked and what we found, so the UI can show a
        # "last checked" line without re-checking on every load (FoodAssistant-lq01).
        try:
            settings.save({"update_last_checked": time.time(),
                           "update_last_latest": latest,
                           "update_last_available": bool(available)})
        except Exception:
            pass
    # raw.githubusercontent.com is served through a CDN that caches each file for
    # a few minutes, so just after a push it can still return the previous
    # APP_VERSION and the check wrongly reports "up to date". A unique query
    # string busts that cache, and we also send no-cache headers, so a Check for
    # updates right after a release sees the new version (Pantry Raider).
    raw_url = (f"https://raw.githubusercontent.com/{GITHUB_REPO}/main/service/app/config.py"
               f"?cb={int(time.time())}")
    _no_cache = {"Cache-Control": "no-cache", "Pragma": "no-cache"}
    stable = settings.update_channel == "stable"
    try:
        async with httpx.AsyncClient(timeout=8.0, follow_redirects=True) as client:
            if stable:
                # Primary on the stable channel: the latest published release,
                # which is exactly what a stable-channel device would install.
                try:
                    rr = await client.get(
                        f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest",
                        headers={"Accept": "application/vnd.github+json"})
                    if rr.status_code == 200:
                        tag = str(rr.json().get("tag_name", "") or "")
                        if _is_version_tag(tag):
                            avail = _is_newer(tag, APP_VERSION)
                            _record(tag, avail)
                            return {"ok": True, "current": APP_VERSION, "latest": tag,
                                    "update_available": avail, "checked_at": time.time(),
                                    "release_url": f"https://github.com/{GITHUB_REPO}/releases/tag/{tag}"}
                except Exception:
                    pass  # fall through to the tag check
            else:
                # Primary on main: the version on the branch tip (every patch
                # bump lands here).
                try:
                    rr = await client.get(raw_url, headers=_no_cache)
                    if rr.status_code == 200:
                        m = re.search(r'APP_VERSION\s*=\s*["\']([0-9][0-9.]*)["\']', rr.text)
                        if m:
                            latest = m.group(1)
                            avail = _is_newer(latest, APP_VERSION)
                            _record(latest, avail)
                            return {"ok": True, "current": APP_VERSION, "latest": latest,
                                    "update_available": avail, "checked_at": time.time(),
                                    "release_url": f"https://github.com/{GITHUB_REPO}"}
                except Exception:
                    pass  # fall through to the tag check
            # Fallback: the highest version tag (covers tagged releases).
            r = await client.get(
                f"https://api.github.com/repos/{GITHUB_REPO}/tags",
                headers={"Accept": "application/vnd.github+json"},
                params={"per_page": 100},
            )
        if r.status_code != 200:
            hint = " (private repo or no tags yet)" if r.status_code == 404 else ""
            return {"ok": False, "current": APP_VERSION,
                    "error": f"GitHub returned HTTP {r.status_code}{hint}."}
        tags = [t.get("name", "") for t in r.json() if _is_version_tag(t.get("name", ""))]
        if not tags:
            return {"ok": False, "current": APP_VERSION, "error": "No version tags found yet."}
        latest = max(tags, key=_normalize)  # tags API isn't semver-sorted; pick the highest
        avail = _is_newer(latest, APP_VERSION)
        _record(latest, avail)
        return {"ok": True, "current": APP_VERSION, "latest": latest,
                "update_available": avail, "checked_at": time.time(),
                "release_url": f"https://github.com/{GITHUB_REPO}/releases/tag/{latest}"}
    except Exception as e:
        return {"ok": False, "current": APP_VERSION,
                "error": f"Could not reach GitHub ({e.__class__.__name__})."}


# How long a recorded update-check result is reused before the passive popup
# poller asks GitHub again. The Settings "Check for updates" button always does
# a live check; only the on-screen popup poller prefers this cache, so a fleet
# of open browsers (and the kiosk's frequent reloads) never hammer the API.
UPDATE_CACHE_TTL_SECONDS = 3 * 3600


def _release_url_for(latest: str) -> str:
    """The page the Update action opens on a device without in-app OTA.

    On the stable channel the newest published release is the target; on main
    the repo landing page is, since main installs track the branch rather than a
    tagged release. Mirrors the URLs check_update returns on its live paths.
    """
    if settings.update_channel == "stable":
        return f"https://github.com/{GITHUB_REPO}/releases/tag/{latest}"
    return f"https://github.com/{GITHUB_REPO}"


def should_notify_update(update_available: bool, latest: str, dismissed: str) -> bool:
    """Whether the on-screen "update available" popup should show (FoodAssistant-5wtc).

    True only when an update is available and this browser has not already
    dismissed that exact version, so the prompt pops once per version and a
    later, newer version pops again. Pure and side-effect free so it is unit
    tested on its own.
    """
    if not update_available or not latest:
        return False
    return _normalize(latest) != _normalize(dismissed or "")


async def _can_update_in_app() -> bool:
    """Whether the Update button can install from inside the app.

    True on a Pi appliance and on a server whose update helper answers as
    ours, verified or an older bridge (update_path.usable, cached). Older update-notice.js copies only read
    is_pi_appliance, which every answer still carries. Any trouble working it
    out falls back to that same Pi check, so no install loses the button it
    had before.
    """
    try:
        from ..services import update_path
        return bool(update_path.usable(await update_path.resolve()))
    except Exception:  # noqa: BLE001
        logger.debug("update path unavailable for the update notice", exc_info=True)
        return bool(settings.is_pi_appliance())


def _caller_can_start_update(request) -> bool:
    """Whether whoever asked may start an update (POST /setup/update): the
    owner can, a kitchen screen that cannot open Settings and a Bandit's
    visitors without a password cannot. Without a request (a direct call),
    or when unsure, True: the update route makes its own decision anyway."""
    if request is None:
        return True
    try:
        from ..services import access
        from ..main import _gate_applies
        path = "/setup/update"
        p = access.principal(request)
        snap = access.snapshot(request)
        decision = access.decide(p, "POST", path, access.route_family("POST", path), snap,
                                 gated=_gate_applies(path, "POST", snap))
        return decision.action in ("serve", "serve_grace")
    except Exception:  # noqa: BLE001
        logger.debug("could not tell whether this caller may update", exc_info=True)
        return True


@router.get("/update-notice")
async def update_notice(dismissed: str = "", prefer_cache: bool = True,
                        request: Request = None):
    """Passive update check that backs the on-screen popup (FoodAssistant-5wtc).

    Reuses check_update but prefers the last recorded result while it is recent
    (UPDATE_CACHE_TTL_SECONDS), so a normal page load, and especially the
    kiosk's frequent reloads, do not hit GitHub on every view. Returns whether
    the popup should show for this browser given the version it last dismissed,
    plus whether this device can apply an in-app update (can_update_in_app: a Pi
    appliance, or a server with a verified update helper) or should open the
    release page instead, and whether this caller may start it (can_apply: a
    kitchen screen that cannot open Settings may not, so it is shown the
    release instead of an Update now that could only fail). Any check failure
    is a quiet show=False, so the popup simply does not appear.

    Gated on settings.check_for_updates (FoodAssistant-31v4): when off, this
    device never reaches out to GitHub on its own, and returns quietly
    without even reading the cached result. The manual "Check for updates"
    button (check_update, above) is a separate, user-initiated request and is
    never gated by this setting.
    """
    import time

    can_apply = _caller_can_start_update(request)
    if not settings.check_for_updates:
        return {"ok": False, "show": False, "current": APP_VERSION,
                "is_pi_appliance": settings.is_pi_appliance(),
                "can_update_in_app": await _can_update_in_app(),
                "can_apply": can_apply}

    cached = None
    if prefer_cache and settings.update_last_checked:
        age = time.time() - float(settings.update_last_checked or 0)
        if 0 <= age < UPDATE_CACHE_TTL_SECONDS and settings.update_last_latest:
            cached = {
                "ok": True,
                "current": APP_VERSION,
                "latest": settings.update_last_latest,
                # Recompute against the CURRENT APP_VERSION rather than trusting
                # the bool recorded at check time: after an update the app now
                # runs the version the cache had flagged as "available", so the
                # stale True otherwise kept popping "update available" with the
                # current and available versions identical (FoodAssistant-hc7q).
                "update_available": _is_newer(settings.update_last_latest, APP_VERSION),
                "checked_at": float(settings.update_last_checked),
                "release_url": _release_url_for(settings.update_last_latest),
            }

    result = cached if cached is not None else await check_update()
    is_pi = settings.is_pi_appliance()
    in_app = await _can_update_in_app()
    if not result.get("ok"):
        return {"ok": False, "show": False,
                "current": result.get("current", APP_VERSION),
                "is_pi_appliance": is_pi,
                "can_update_in_app": in_app,
                "can_apply": can_apply}
    latest = str(result.get("latest", ""))
    return {
        "ok": True,
        "show": should_notify_update(
            bool(result.get("update_available")), latest, dismissed),
        "current": result.get("current", APP_VERSION),
        "latest": latest,
        "update_available": bool(result.get("update_available")),
        "release_url": result.get("release_url", f"https://github.com/{GITHUB_REPO}"),
        "is_pi_appliance": is_pi,
        "can_update_in_app": in_app,
        "can_apply": can_apply,
        "checked_at": result.get("checked_at"),
    }


def _require_current_password(password: str, message: str) -> None:
    """Gate a sensitive admin action on a fresh re-entry of the app password.

    Shared by the backup download (FoodAssistant-16cj) and the restore, both of
    which a walk-up at an already-open Settings page could otherwise trigger. An
    open install (no auth_password configured) has nothing to verify against, so
    the action proceeds as before rather than locking anyone out. The compare is
    constant-time via verify_secret and the entered password is never logged.
    """
    if not settings.auth_password:
        return
    if not verify_secret(password, settings.auth_password):
        raise HTTPException(403, message)


def _require_backup_password(password: str) -> None:
    """Gate the settings backup on a fresh re-entry of the app password
    (FoodAssistant-16cj).

    The backup carries the SQLite database and, with include_secrets, the raw
    API keys and passwords, so a walk-up at an already-open Settings page could
    otherwise download every secret. We re-confirm the current password before
    streaming. A redacted backup is gated too, on purpose: it still holds the
    whole database, and the Backups pane says every download asks.
    """
    _require_current_password(
        password, "Enter your current password to download the backup.")


@router.post("/backup")
async def download_backup(backup_password: str = Form(""),
                          include_secrets: bool = Form(False)):
    """Stream a zip of all Pantry Raider app data as a browser download.

    Includes settings.json, the SQLite database, and any user-edited data
    files. By default API keys, passwords and the TOTP/session secrets are
    redacted from settings.json and rclone.conf is omitted, so the file is
    safe to store off-box. Pass include_secrets=true for a restore-complete
    backup (store it somewhere trusted). Grocy and Mealie data live in separate
    containers: use scripts/backup.sh on the host to capture everything.

    Because the download can carry secrets, the current app password must be
    re-entered (posted as backup_password); a wrong or missing password returns
    403 and streams nothing.
    """
    await run_in_threadpool(_require_backup_password, backup_password)
    zip_bytes, filename = await run_in_threadpool(
        _build_zip, include_secrets=include_secrets)
    return StreamingResponse(
        io.BytesIO(zip_bytes),
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# rclone.conf holds cloud-storage credentials, so it is treated like a secret,
# and so are credentials.json and identity.key. Left out of a redacted backup,
# included when secrets are asked for, restored only from an archive that has
# them.
_SECRET_FILES = {"rclone.conf", "credentials.json", "identity.key"}

# Files that belong to this one device and its running host helper, never to
# the user's data: the host bridge's token and its handshake markers, login
# lockout state, single-use kiosk tickets, the setup code, the device key. They
# are never archived and never restored, whatever include_secrets says. An old
# archive carrying bridge-token used to overwrite the device's own, and every
# call to the bridge then failed until the bridge restarted. deck-push.json
# records what was pushed to this device's own Stream Deck, so another device's
# copy must never land here. pairing.json holds the five-minute pairing
# requests, with a newly approved key until its device collects it. Matched at
# the top of the data dir, which is where each of them lives.
# restore-note-pending is the device restore helper's note to the next start
# (auth_state.RESTORE_MARKER). scripts/backup.sh, scripts/restore.sh, the
# device's foodassistant-restore and the host bridge's USB backup carry their
# own copy of this list; tests/test_backup_device_local.py keeps them equal.
DEVICE_LOCAL_FILES = frozenset({
    "bridge-token", "bridge-token-enforced", "bridge-token-grace-started",
    "bridge-identity-verified", "auth-state.json", "kiosk-launch-nonces.json",
    "setup-code", "device.key", "deck-push.json", "pairing.json",
    "restore-note-pending",
    # Who is signed in and who was signed out. An older copy would let a
    # browser that was signed out since then back in.
    "sessions.json",
})


def _is_device_local(name: str) -> bool:
    """True for a DEVICE_LOCAL_FILES name in any letter case. On a
    case-insensitive file system "Bridge-Token" is the device's own
    bridge-token, so a restore must hold it back too."""
    return name.casefold() in DEVICE_LOCAL_FILES

# Where a restore parks its copy of the current data, relative to the data dir.
# Skipped by the backup and by the restore extractor: it is a full copy of
# everything beside it, so including it would make each backup swallow the last
# snapshot and double in size every cycle.
_SNAPSHOT_DIR = ".pre-restore"


def _is_settings_sibling(name: str) -> bool:
    """True for the copies settings.json spawns: .bak, .tmp, .lock, .corrupt.N.

    Each one is a whole copy of settings.json, credentials included, so a
    redacted backup that skipped only the canonical name shipped the raw keys
    anyway. Redacting them by prefix does not work either: _redact_settings
    hands back the bytes untouched when the JSON will not parse, which is
    exactly what a .corrupt copy is.
    """
    return name.startswith("settings.json.")


def _redact_settings(raw: bytes) -> bytes:
    """Blank out credential fields in a settings.json byte blob."""
    try:
        data = json.loads(raw)
    except Exception:
        return raw  # not parseable: leave as-is rather than risk corrupting
    if not isinstance(data, dict):
        return raw
    for k in SECRET_SETTING_KEYS:
        if k in data and data[k]:
            data[k] = ""
    # Camera logins sit inside the camera list. A restore puts this device's
    # own back (restore_camera_credentials), as it does for the keys above.
    if "streamdeck_cameras" in data:
        from ..services.cameras import redact_camera_list
        data["streamdeck_cameras"] = redact_camera_list(data["streamdeck_cameras"], "")
    return json.dumps(data, indent=2).encode()


def _secret_values() -> list[str]:
    """Every configured secret value, for scrubbing free-form text. Shares
    the support bundle's list, which also reaches the individual keys inside
    list and dict settings (spare AI keys, extra satellite keys)."""
    from ..services.support_bundle import secret_values
    return secret_values(settings)


def _redact_log_file(path: Path, secrets: list[str]) -> bytes:
    """A log file with every configured secret replaced by [redacted].

    The captured log records outbound requests and settings saves, so it holds
    the same keys settings.json does. This is the scrub the log download already
    applies; the redacted backup goes through it too.
    """
    from ..services import diagnostics
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return b""
    return diagnostics.redact_text(text, secrets).encode("utf-8")


# The app database, and the working files that are only meaningful next to a
# database mid-write or next to a half-finished copy. A journal or WAL captured
# out of step with the database it belongs to can roll a restored database
# back, so none of them are ever archived or restored.
_DB_NAME = "foodassistant.db"
_VOLATILE_SUFFIXES = ("-journal", "-wal", "-shm", ".part", ".tmp")


def _is_volatile(name: str) -> bool:
    # The last good copies and damaged files durable.py keeps beside a file
    # are this device's own history: a last good copy of credentials.json
    # holds the keys, and one carried to another device would be put back
    # there the first time a file is damaged.
    return name.endswith(_VOLATILE_SUFFIXES) or is_side_copy(name)


def _add_db_snapshot(zf: zipfile.ZipFile, db: Path) -> None:
    """Add the app database to the archive as a consistent snapshot.

    Requests keep writing while a backup runs, so a byte-for-byte copy of the
    live file can catch a half-written page and produce an archive that will
    not open. SQLite's own backup API takes a consistent copy of a database
    that is in use. The temp copy lives outside data_dir, which is being walked
    for the rest of the archive. A raw copy is the fallback: a database that
    refuses to open for backup must not cost the user the whole backup.
    """
    arc = f"{_BACKUP_PREFIX}/{_DB_NAME}"
    tmp_dir = tempfile.mkdtemp(prefix="pantryraider-backup-")
    try:
        tmp = Path(tmp_dir) / _DB_NAME
        try:
            src = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            try:
                dest = sqlite3.connect(str(tmp))
                try:
                    src.backup(dest)
                finally:
                    dest.close()
            finally:
                src.close()
        except Exception as exc:  # noqa: BLE001
            logger.warning("backup: live database snapshot failed (%s); "
                           "copying the file as-is", exc)
            zf.write(db, arc)
            return
        zf.write(tmp, arc)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _build_zip(include_secrets: bool = False) -> tuple[bytes, str]:
    """Create the backup zip in memory, return (bytes, filename).

    When include_secrets is False (default), settings.json is redacted, its
    sibling copies and files holding raw credentials (_SECRET_FILES) are
    skipped, and the captured log is scrubbed, so the archive is safe to store
    off-box. DEVICE_LOCAL_FILES are skipped either way.
    """
    data_dir = Path(settings.data_dir)
    secrets = [] if include_secrets else _secret_values()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        if data_dir.exists():
            for f in sorted(data_dir.rglob("*")):
                if not f.is_file():
                    continue
                rel = f.relative_to(data_dir)
                if rel.parts[0] in (_SNAPSHOT_DIR, DB_SNAPSHOT_DIR):
                    continue  # a previous restore's copy or a database snapshot, not live data
                if _is_volatile(f.name):
                    continue  # journal/WAL/partial: never archived
                if rel.as_posix() == _DB_NAME:
                    continue  # added below through SQLite's own backup API
                if _is_device_local(rel.as_posix()):
                    continue  # this device's own, never archived
                arc_name = Path("foodassistant-data") / rel
                if include_secrets:
                    zf.write(f, arc_name)
                elif f.name in _SECRET_FILES or _is_settings_sibling(f.name):
                    continue
                elif f.name == "settings.json":
                    zf.writestr(str(arc_name), _redact_settings(f.read_bytes()))
                elif rel.parts[0] == "logs":
                    zf.writestr(str(arc_name), _redact_log_file(f, secrets))
                else:
                    zf.write(f, arc_name)
            db = data_dir / _DB_NAME
            if db.is_file():
                _add_db_snapshot(zf, db)
    suffix = "" if include_secrets else "-redacted"
    return buf.getvalue(), f"foodassistant-backup-{date.today()}{suffix}.zip"


# The top-level directory the backup zip nests everything under (see _build_zip).
_BACKUP_PREFIX = "foodassistant-data"


def _safe_members(zf: zipfile.ZipFile, data_dir: Path) -> list[tuple[str, Path]]:
    """Resolve archive members to their destinations under data_dir, safely.

    Returns (arcname, dest_path) pairs for the regular files that live under the
    expected "foodassistant-data/" prefix and stay inside data_dir once resolved.
    Anything else (directories, absolute paths, or "../" escapes that would write
    outside data_dir) is skipped, so a tampered archive cannot drop files
    elsewhere on the host (zip-slip).
    """
    base = data_dir.resolve()
    out: list[tuple[str, Path]] = []
    for info in zf.infolist():
        if info.is_dir():
            continue
        name = info.filename.replace("\\", "/")
        parts = name.split("/")
        if not parts or parts[0] != _BACKUP_PREFIX:
            continue
        rel = "/".join(parts[1:])
        if not rel:
            continue
        if parts[1] in (_SNAPSHOT_DIR, DB_SNAPSHOT_DIR):
            continue  # never write into the folders holding the safety copies
        if _is_volatile(parts[-1]):
            continue  # an older archive's journal/WAL would roll the DB back
        dest = (base / rel).resolve()
        if dest != base and base not in dest.parents:
            continue  # path escapes data_dir; refuse it
        if dest.parent == base and _is_device_local(dest.name):
            continue  # the running device keeps its own, whatever the archive holds
        out.append((info.filename, dest))
    return out


# How many safety copies are kept under data_dir/.pre-restore. Each one is a
# full copy of the data dir, so keeping every restore's copy would fill a small
# SD card; the newest two cover undoing the last restore.
_SNAPSHOT_KEEP = 2

# Two restores running at once would interleave their writes and leave a data
# dir half from each archive, so the second one is turned away while the first
# runs. A password-gated admin action does not need more machinery than this.
_RESTORE_LOCK = threading.Lock()

# Settings that describe THIS device rather than the user's data. A backup can
# come from another device (that is the point of restoring onto a replacement),
# so these are always kept from the running install: taking them from the
# archive would hand this device a second device's identity, or point it at a
# server that is not its own. A satellite's link to its server (the relay
# block, its credential there and the server's Home Assistant key policy) comes
# only from a verified pull, so an older or another device's copy in an archive
# never replaces the one it has.
# The settings a person signs in with. When a restore changes any of them,
# browsers signed in under the old ones are signed out.
_SIGN_IN_KEYS = (
    "auth_password", "viewer_password", "local_totp_enabled", "local_totp_secret",
    "local_passkeys", "oidc_issuer", "oidc_client_id", "oidc_subject", "oidc_only",
)


def _sign_in_settings() -> str:
    return json.dumps({k: getattr(settings, k, None) for k in _SIGN_IN_KEYS},
                      sort_keys=True, default=str)


_DEVICE_IDENTITY_KEYS = [
    "deployment_mode", "device_id",
    "remote_server_url", "remote_server_ip", "remote_server_host",
    "upstream_api_key", "hosted_stack_parked", "hosted_config_snapshot",
    "fleet_relay", "upstream_credential_id", "upstream_ha_policy_version",
]


def _dir_size(path: Path, skip: str = "") -> int:
    """Bytes held under path, ignoring one top-level folder. Best effort."""
    total = 0
    for f in path.rglob("*"):
        try:
            if f.is_dir() or f.relative_to(path).parts[0] == skip:
                continue
            total += f.stat().st_size
        except OSError:
            continue
    return total


def _prune_snapshots(root: Path, keep: int) -> None:
    """Delete all but the newest ``keep`` safety copies. Best effort."""
    try:
        snaps = sorted((p for p in root.iterdir() if p.is_dir()), key=lambda p: p.name)
    except OSError:
        return
    for old in snaps[:max(0, len(snaps) - keep)]:
        shutil.rmtree(old, ignore_errors=True)


def _take_snapshot(data_dir: Path) -> Path | None:
    """Copy the current data aside so a bad restore can be undone.

    The copy lives inside the data dir (.pre-restore/<stamp>) because that is
    the volume the user actually keeps: a sibling of the data dir is thrown away
    with the container on a Pi or an Unraid box. Older copies are pruned first,
    and the copy is skipped when the disk is too full to hold it, so a restore on
    a nearly full card still runs instead of failing halfway through the copy.
    Returns the copy's path, or None when none was made.
    """
    if not data_dir.exists():
        return None
    root = data_dir / _SNAPSHOT_DIR
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None
    _prune_snapshots(root, max(0, _SNAPSHOT_KEEP - 1))  # room for the new one
    needed = _dir_size(data_dir, skip=_SNAPSHOT_DIR)
    try:
        free = shutil.disk_usage(data_dir).free
    except OSError:
        free = 0
    if free and needed and free < needed * 2:
        logger.warning("Skipping the pre-restore copy: %d bytes free, %d needed.",
                       free, needed)
        return None
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    snapshot = root / stamp
    try:
        shutil.copytree(data_dir, snapshot, dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns(_SNAPSHOT_DIR, DB_SNAPSHOT_DIR))
    except OSError:
        logger.warning("Could not copy the current data aside before restoring",
                       exc_info=True)
        return None
    return snapshot


_DB_NAME = "foodassistant.db"


def _drop_wal_files(db_path: Path) -> None:
    for suffix in ("-wal", "-shm"):
        try:
            db_path.with_name(db_path.name + suffix).unlink(missing_ok=True)
        except OSError:
            logger.warning("Could not remove %s%s", db_path.name, suffix,
                           exc_info=True)


def _release_live_database(data_dir: Path) -> None:
    """Fold the live write-ahead log into the database and let go of the file.

    The database runs in WAL mode, so recent writes sit in foodassistant.db-wal
    until a checkpoint copies them into the main file. If the restored file were
    written while that log was still around, closing the pool would checkpoint
    the old pages straight back over the restored ones. Closing the pool and
    truncating the log first leaves nothing behind to replay, and also makes the
    safety copy taken next a complete one.
    """
    try:
        from ..database import engine
        engine.dispose()
    except Exception:
        logger.warning("Could not close the database pool before restoring",
                       exc_info=True)
    db_path = data_dir / _DB_NAME
    if not db_path.exists():
        return
    try:
        con = sqlite3.connect(str(db_path))
        try:
            con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            con.close()
    except sqlite3.Error:
        logger.warning("Could not checkpoint the database before restoring",
                       exc_info=True)


def _upgrade_restored_database() -> None:
    """Bring the archive's database up to the schema this build expects.

    A backup carries the database as it was the day it was made, which can be
    several releases behind: create_all adds any table that shipped since,
    ensure_schema adds any column, and seed_defaults tops up missing seed rules
    without touching rules the user edited. Best effort, since the next startup
    runs the same three steps anyway.
    """
    try:
        from ..database import Base, SessionLocal, engine, ensure_schema
        from ..models import db_models  # noqa: F401 - registers models with Base
        engine.dispose()  # drop handles to the old file before touching the new one
        Base.metadata.create_all(bind=engine)
        ensure_schema(engine)
        db = SessionLocal()
        try:
            from ..services.defaults import seed_defaults
            seed_defaults(db)
        finally:
            db.close()
    except Exception:
        logger.warning("Could not bring the restored database up to date",
                       exc_info=True)


def _note_restore() -> None:
    """Tell the access state that a backup's settings were restored.

    The install then counts as an upgraded one with a fresh 14-day grace, so a
    backup restored onto a freshly flashed device keeps the access it had (with
    the on-screen warning) instead of refusing it at once. It only ever
    relaxes: trust that was retired stays retired, and auth-state.json itself
    never comes from the archive. Best effort, so it can never fail a restore.
    """
    try:
        from ..services import auth_state
        auth_state.note_restore()
    except Exception:  # noqa: BLE001
        logger.warning("Could not record the restore in the access state",
                       exc_info=True)


def _restore_zip(zip_bytes: bytes) -> dict:
    """Restore app data from a backup zip produced by _build_zip.

    Serialized on a module-level lock so a second restore cannot interleave with
    one already running; the second caller is turned away with a 409 rather than
    queued behind a job that rewrites the same files.
    """
    if not _RESTORE_LOCK.acquire(blocking=False):
        raise HTTPException(
            409, "A restore is already running. Wait for it to finish, then try again.")
    try:
        return _apply_restore(zip_bytes)
    finally:
        _RESTORE_LOCK.release()


def _apply_restore(zip_bytes: bytes) -> dict:
    """Validate and unpack a backup zip over the data dir.

    Validates the archive, copies the current data dir aside (so a bad restore
    is recoverable), extracts the members, then keeps any currently-stored secret
    that the backup left blank (a redacted backup blanks secrets, and we never
    want a restore to wipe a working credential) along with everything that
    identifies this device. Finally it reloads the live settings and brings the
    restored database up to the running schema. Returns a summary dict.
    """
    try:
        zf = zipfile.ZipFile(io.BytesIO(zip_bytes))
    except zipfile.BadZipFile:
        raise HTTPException(400, "That file is not a valid zip backup.")

    data_dir = Path(settings.data_dir)
    members = _safe_members(zf, data_dir)
    if not members:
        raise HTTPException(
            400,
            "This zip does not look like a Pantry Raider backup "
            "(no 'foodassistant-data/' contents).",
        )

    # Let go of the live database (and fold its WAL in) before copying it
    # aside or writing the archive's copy over it.
    _release_live_database(data_dir)

    # Copy the current data aside before overwriting anything.
    snapshot = _take_snapshot(data_dir)

    # Remember the secrets we currently hold so a redacted backup cannot blank them.
    current_secrets = {k: getattr(settings, k, "") for k in SECRET_SETTING_KEYS}
    current_cameras = list(getattr(settings, "streamdeck_cameras", []) or [])
    # ... and what this device is, which never comes from an archive.
    current_identity = {k: getattr(settings, k, None) for k in _DEVICE_IDENTITY_KEYS}

    sign_in_before = _sign_in_settings()

    restored = 0
    settings_dest = (data_dir / "settings.json").resolve()
    db_dest = (data_dir / _DB_NAME).resolve()
    brought_settings = False
    for arcname, dest in members:
        dest.parent.mkdir(parents=True, exist_ok=True)
        # Write beside the target and swap it in, so a handle still open on the
        # old file keeps the old inode instead of writing into the new one.
        tmp = dest.with_name(dest.name + ".part")
        with zf.open(arcname) as src, open(tmp, "wb") as out:
            shutil.copyfileobj(src, out)
        if dest == db_dest:
            _drop_wal_files(dest)
        os.replace(tmp, dest)
        # A last good copy of the file just replaced describes what was here
        # before the restore; drop it so damage later cannot bring that back.
        try:
            last_good_path(dest).unlink()
        except OSError:
            pass
        restored += 1
        if dest == settings_dest:
            brought_settings = True

    # Merge restored settings with the secret-preserve-on-blank rule, then apply.
    secrets_preserved = 0
    identity_kept = 0
    sf = data_dir / "settings.json"
    if sf.exists():
        try:
            loaded = json.loads(sf.read_text())
        except Exception:
            loaded = {}
        for k in SECRET_SETTING_KEYS:
            if not loaded.get(k) and current_secrets.get(k):
                loaded[k] = current_secrets[k]
                secrets_preserved += 1
        if isinstance(loaded.get("streamdeck_cameras"), list) and current_cameras:
            from ..services.cameras import restore_camera_credentials
            loaded["streamdeck_cameras"] = restore_camera_credentials(
                loaded["streamdeck_cameras"], current_cameras)
        # The device keeps its own identity, whatever the archive says. Skipped
        # when this install has no value of its own yet (a fresh box being set
        # up from a backup), so restoring onto a replacement still works.
        for k, value in current_identity.items():
            if not value:
                continue
            if loaded.get(k) != value:
                identity_kept += 1
            loaded[k] = value
        write_json(sf, loaded, indent=2)
        settings.apply(loaded)
        if brought_settings:
            if "ha_key_policy_version" not in loaded:
                # A backup from before 0.21: its Home Assistant keys carry no
                # owner OKs yet, so they get the upgrade review on the next
                # start instead of being refused until then.
                object.__setattr__(settings, "ha_key_policy_version", 0)
            _note_restore()

    # Drop any open handle to the old database, then bring the restored one up
    # to the schema this build expects.
    _upgrade_restored_database()

    # Re-cache providers and Mealie data against the restored settings.
    try:
        from ..dependencies import reset_providers
        reset_providers()
    except Exception:
        pass
    try:
        from ..services.recipe_match import reset_staple_cache
        from ..services.recipe_source import reset_mealie_cache
        reset_mealie_cache()
        reset_staple_cache()
    except Exception:
        pass

    return {
        "ok": True,
        "restored_files": restored,
        "secrets_preserved": secrets_preserved,
        "identity_kept": identity_kept,
        "snapshot": str(snapshot) if snapshot else "",
        "sign_in_changed": _sign_in_settings() != sign_in_before,
    }


@router.post("/restore")
async def restore_backup(request: Request, file: UploadFile = File(...),
                         restore_password: str = Form("")):
    """Restore Pantry Raider app data from an uploaded backup zip.

    The counterpart to POST /admin/backup: it rewrites this app's data directory
    (settings.json, the defaults database, staples) from the archive. Grocy and
    Mealie data live in separate containers and are not touched here; use
    scripts/restore.sh on the host for a full snapshot. The current data dir is
    copied aside first, and a redacted backup keeps the secrets already stored.

    Because a restore overwrites settings and the database, the current app
    password must be re-entered (posted as restore_password), the same gate the
    backup download uses; a wrong or missing password returns 403 and changes
    nothing. Verified before the upload is read so a failed check does no work.
    """
    await asyncio.to_thread(
        _require_current_password,
        restore_password, "Enter your current password to restore a backup.")
    zip_bytes = await file.read()
    if not zip_bytes:
        raise HTTPException(400, "No file was uploaded.")
    # The restore copies and rewrites files on disk; keep it off the event loop.
    result = await run_in_threadpool(_restore_zip, zip_bytes)
    if result.pop("sign_in_changed", False):
        # The backup brought another password, passkey list or linked
        # account: browsers signed in under the old ones stop here. The one
        # that ran the restore stays in.
        from ..services import auth_state
        await run_in_threadpool(auth_state.sign_out_others, request.session)
    return result


@router.post("/backup/remote")
async def push_to_remote(include_secrets: bool = False):
    """Write the backup zip to disk and push it to the configured rclone remote.

    Requires rclone to be installed in the container and a remote configured
    at the path set in RCLONE_REMOTE (Settings, Backups & Updates). Secrets
    are redacted by default since the destination is third-party cloud storage.
    """
    if not settings.rclone_remote:
        raise HTTPException(400, "No rclone remote configured: set one in Settings, Backups & Updates.")
    import shutil
    if not shutil.which("rclone"):
        raise HTTPException(500, "rclone is not installed in this container. Rebuild the image after adding it to the Dockerfile.")

    # Defense in depth (the save path already validates): never let a stored
    # remote reach the command line unless it has the safe remote:path shape,
    # and terminate flag parsing with "--" (rclone uses spf13/pflag, which
    # honours it) so a positional argument can never be read as a flag.
    from ..services.backup_remote import valid_remote
    if not valid_remote(settings.rclone_remote):
        raise HTTPException(400, "The backup remote must look like remote:path "
                                 "(or an absolute path). Fix it in Settings, Backups & Updates.")

    zip_bytes, filename = await run_in_threadpool(
        _build_zip, include_secrets=include_secrets)
    tmp = Path("/tmp") / filename
    await run_in_threadpool(tmp.write_bytes, zip_bytes)
    try:
        dest = settings.rclone_remote.strip().rstrip("/") + "/" + filename
        env = {"RCLONE_CONFIG": str(Path(settings.data_dir) / "rclone.conf")}
        proc = await asyncio.create_subprocess_exec(
            "rclone", "copyto", "--", str(tmp), dest,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            env={**__import__('os').environ, **env},
        )
        _, stderr = await asyncio.wait_for(proc.communicate(), timeout=120)
        if proc.returncode != 0:
            raise HTTPException(502, f"rclone failed: {stderr.decode()[:400]}")
    finally:
        tmp.unlink(missing_ok=True)
    return {"ok": True, "message": f"Backup pushed to {settings.rclone_remote}", "filename": filename}


@router.get("/backup/usb/status")
async def usb_backup_status():
    """Attached USB drive status for the Backup pane: whether a drive is
    mounted, its free space, and when the last backup was written. On a Pi
    appliance this asks the host bridge; on a server the app looks itself."""
    from ..services import usb_backup
    st = await usb_backup.status()
    st["interval_hours"] = settings.usb_backup_interval_hours
    st["last_run"] = settings.usb_backup_last
    return st


@router.post("/backup/usb")
async def usb_backup_now():
    """Write a backup to the attached USB drive now.

    On a Pi Hosted box this snapshots the whole stack (app data, Grocy, and
    Mealie when present); on a Pi Remote it saves the device config; on a
    server it writes the app-data zip. Backups land in a pantryraider-backups
    folder on the drive and the newest 14 are kept.
    """
    from ..services import usb_backup
    result = await usb_backup.run_backup()
    if not result.get("ok"):
        raise HTTPException(400, result.get("error", "USB backup failed."))
    return result


@router.post("/backup/test-remote")
async def test_remote():
    """Test whether rclone can reach the configured remote."""
    if not settings.rclone_remote:
        return {"ok": False, "error": "No rclone remote configured."}
    import shutil
    if not shutil.which("rclone"):
        return {"ok": False, "error": "rclone not found in container. Rebuild image with rclone installed."}
    # Same boundary as push_to_remote: only a safe remote:path shape reaches
    # the command line, and "--" stops rclone from reading it as a flag.
    from ..services.backup_remote import valid_remote
    if not valid_remote(settings.rclone_remote):
        return {"ok": False, "error": "The backup remote must look like remote:path "
                                      "(or an absolute path)."}
    env = {"RCLONE_CONFIG": str(Path(settings.data_dir) / "rclone.conf")}
    try:
        proc = await asyncio.create_subprocess_exec(
            "rclone", "lsd", "--", settings.rclone_remote.strip(),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            env={**__import__('os').environ, **env},
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=30)
        if proc.returncode == 0:
            return {"ok": True, "message": f"Remote reachable: {settings.rclone_remote}"}
        return {"ok": False, "error": stderr.decode()[:300] or "Remote unreachable."}
    except asyncio.TimeoutError:
        return {"ok": False, "error": "Timed out connecting to remote."}
    except Exception as e:
        return {"ok": False, "error": str(e)}
