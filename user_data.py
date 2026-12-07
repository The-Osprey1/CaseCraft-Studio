"""Keeping the user's settings across updates, reinstalls and computers.

Everything personal lives outside the install folder, in appdirs.user_data_dir()
(%APPDATA%\\CaseCraft Studio): settings.json, presets/ (My devices) and autosave.json. The
installer replaces only the program folder, so updates and reinstalls keep it. On top of that:

* migrate_settings(): settings files from older versions are upgraded in place on start-up
  (missing keys get defaults, unusable values are dropped), and the app version is recorded.
* backup(): a zip of those files in user_data_dir()/backups, made automatically before an update
  is installed and on the first start of a new version; the newest KEEP_BACKUPS are kept.
* export_bundle() / import_bundle(): the same zip, written to or read from a place the user picks,
  to move settings and saved devices to another computer. Import makes a backup first and only
  accepts settings.json, autosave.json and presets/*.json (each validated) from the archive.
"""
from __future__ import annotations

import datetime as _dt
import io
import json
import zipfile
from pathlib import Path

import appdirs
from version import __version__

SETTINGS_VERSION = 2
KEEP_BACKUPS = 5
MAX_BUNDLE_BYTES = 20 * 1024 * 1024
DEFAULTS = {"auto_update": True, "skipped_version": None, "last_update_check": None}


def settings_path() -> Path:
    return appdirs.user_data_dir() / "settings.json"


def migrate_settings(data) -> tuple[dict, bool]:
    """(upgraded settings, changed). Version 1 = Milestone E-H files (no settings_version)."""
    s = dict(data) if isinstance(data, dict) else {}
    before = json.dumps(s, sort_keys=True, default=str)
    v = s.get("settings_version") if isinstance(s.get("settings_version"), int) else 1
    if v < 2:
        for k in ("recent",):
            if k in s and not isinstance(s[k], list):
                del s[k]
        for k in ("last_dir",):
            if k in s and not isinstance(s[k], str):
                del s[k]
        if "window" in s and not isinstance(s["window"], dict):
            del s["window"]
    for k, default in DEFAULTS.items():
        s.setdefault(k, default)
    if not isinstance(s["auto_update"], bool):
        s["auto_update"] = True
    s["settings_version"] = max(v, SETTINGS_VERSION)
    s["app_version"] = __version__
    return s, json.dumps(s, sort_keys=True, default=str) != before


def _members() -> list[tuple[str, Path]]:
    root = appdirs.user_data_dir()
    files = [("settings.json", root / "settings.json"), ("autosave.json", root / "autosave.json")]
    pdir = root / "presets"
    if pdir.is_dir():
        files += [(f"presets/{p.name}", p) for p in sorted(pdir.glob("*.json"))]
    return [(n, p) for n, p in files if p.is_file()]


def _zip_bytes(reason: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("casecraft-settings.json", json.dumps({
            "format": 1, "app_version": __version__, "reason": reason,
            "created": _dt.datetime.now().isoformat(timespec="seconds")}, indent=2))
        for name, path in _members():
            z.write(path, name)
    return buf.getvalue()


def backup_dir() -> Path:
    d = appdirs.user_data_dir() / "backups"
    d.mkdir(parents=True, exist_ok=True)
    return d


def backup(reason: str) -> Path | None:
    """Zip the user's settings and devices into backups/, keeping the newest KEEP_BACKUPS.
    Returns None when there is nothing to back up."""
    if not _members():
        return None
    stamp = _dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    path = backup_dir() / f"settings-{__version__}-{stamp}-{reason}.zip"
    appdirs.atomic_write_bytes(path, _zip_bytes(reason))
    old = sorted(backup_dir().glob("settings-*.zip"), key=lambda p: p.stat().st_mtime, reverse=True)
    for p in old[KEEP_BACKUPS:]:
        p.unlink(missing_ok=True)
    return path


def startup() -> dict:
    """Run once when the desktop app starts: upgrade settings.json, and back up on the first start
    of a new version (covers manual reinstalls as well as in-app updates)."""
    raw = appdirs.read_json(settings_path(), None)
    previous = raw.get("app_version") if isinstance(raw, dict) else None
    made = None
    if raw is not None and previous != __version__:
        made = backup(f"before-{__version__}")
    settings, changed = migrate_settings(raw)
    if changed:
        appdirs.atomic_write_text(settings_path(), json.dumps(settings, indent=2))
    return {"previous_version": previous, "upgraded": previous not in (None, __version__),
            "backup": str(made) if made else None}


def export_bundle(path: Path) -> Path:
    appdirs.atomic_write_bytes(Path(path), _zip_bytes("export"))
    return Path(path)


class BundleError(ValueError):
    pass


def import_bundle(path: Path) -> dict:
    """Restore settings and devices from an exported bundle. Unknown or unsafe entries are
    skipped; device presets are validated before they are written."""
    from params import ParamError, Preset
    p = Path(path)
    if not p.is_file() or p.stat().st_size > MAX_BUNDLE_BYTES:
        raise BundleError("That file is not a CaseCraft settings bundle (missing or too large)")
    try:
        z = zipfile.ZipFile(p)
    except zipfile.BadZipFile as exc:
        raise BundleError("That file is not a CaseCraft settings bundle (not a zip archive)") from exc
    with z:
        names = set(z.namelist())
        if "casecraft-settings.json" not in names:
            raise BundleError("That zip file is not a CaseCraft settings bundle")
        if sum(i.file_size for i in z.infolist()) > MAX_BUNDLE_BYTES:
            raise BundleError("The settings bundle is too large")
        incoming = {}
        for n in names:
            if n in ("settings.json", "autosave.json") or (
                    n.startswith("presets/") and n.count("/") == 1 and n.endswith(".json") and len(n) > 13
                    and not any(ch in n for ch in ("..", "\\", ":"))):
                incoming[n] = z.read(n)
    made = backup("before-import")
    root = appdirs.user_data_dir()
    restored, skipped = [], []
    for n, data in sorted(incoming.items()):
        try:
            obj = json.loads(data.decode("utf-8"))
        except ValueError:
            skipped.append(n)
            continue
        if n == "settings.json":
            obj, _ = migrate_settings(obj)
            data = json.dumps(obj, indent=2).encode("utf-8")
        elif n.startswith("presets/"):
            try:
                Preset.from_dict(obj)
            except (ParamError, TypeError, ValueError):
                skipped.append(n)
                continue
        appdirs.atomic_write_bytes(root / n, data)
        restored.append(n)
    return {"restored": restored, "skipped": skipped, "backup": str(made) if made else None}
