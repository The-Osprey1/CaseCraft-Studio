"""Self-update from GitHub releases (desktop app only).

Flow: `check()` asks the GitHub API for the newest published (non-draft, non-prerelease) release
of REPO. If its version is newer than ours and it carries a Windows installer
(`CaseCraftStudio-Setup-<version>.exe`) with a SHA-256 checksum, the update is offered. Nothing is
downloaded or installed without the user clicking Install. `download()` streams the installer to
a private temp folder and verifies its size and SHA-256 (GitHub's own asset digest, or a
`<installer>.sha256` file attached to the release); a mismatch deletes the file. `install()`
backs up the user's settings, then starts a tiny hidden helper that waits for this app to exit,
runs the installer silently over the existing per-user install (same AppId, so settings, devices
and file associations stay), and the installer restarts the app.

Only HTTPS URLs on github.com / api.github.com / objects.githubusercontent.com are followed.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import subprocess
import tempfile
import time
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

from version import __version__

log = logging.getLogger("casecraft.update")

REPO = "The-Osprey1/CaseCraft-Studio"
LATEST_URL = f"https://api.github.com/repos/{REPO}/releases/latest"
RELEASES_PAGE = f"https://github.com/{REPO}/releases"
ASSET_RE = re.compile(r"^CaseCraftStudio-Setup-(\d+\.\d+\.\d+)\.exe$")
ALLOWED_HOSTS = {"github.com", "api.github.com", "objects.githubusercontent.com",
                 "release-assets.githubusercontent.com"}
USER_AGENT = f"CaseCraft-Studio-Updater/{__version__}"
CHECK_INTERVAL_S = 6 * 3600          # automatic checks at most this often
MAX_INSTALLER_BYTES = 600 * 1024 * 1024
SILENT_ARGS = ["/SILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/CLOSEAPPLICATIONS"]


class UpdateError(Exception):
    pass


def parse_version(text: str) -> tuple[int, int, int] | None:
    """'v1.2.3' / '1.2.3' -> (1, 2, 3); anything else (including pre-release suffixes) -> None."""
    m = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)", str(text or "").strip())
    return tuple(int(x) for x in m.groups()) if m else None   # type: ignore[return-value]


def is_newer(candidate: str, current: str = __version__) -> bool:
    a, b = parse_version(candidate), parse_version(current)
    return a is not None and b is not None and a > b


def _check_url(url: str) -> str:
    u = urlparse(url)
    if u.scheme != "https" or (u.hostname or "") not in ALLOWED_HOSTS:
        raise UpdateError(f"Refusing to download from an unexpected address: {u.hostname or url}")
    return url


def _open(url: str, timeout: float, accept: str = "application/octet-stream"):
    req = urllib.request.Request(_check_url(url), headers={"User-Agent": USER_AGENT, "Accept": accept})
    resp = urllib.request.urlopen(req, timeout=timeout)   # noqa: S310 -- https + host allow-list above
    _check_url(resp.geturl())                              # redirects must stay on GitHub too
    return resp


def _get_json(url: str, timeout: float = 10.0) -> dict:
    with _open(url, timeout, "application/vnd.github+json") as resp:
        return json.loads(resp.read(2_000_000).decode("utf-8"))


def _get_text(url: str, timeout: float = 10.0) -> str:
    with _open(url, timeout) as resp:
        return resp.read(4096).decode("utf-8", "replace")


def release_info(release: dict, fetch_text=_get_text) -> dict:
    """What a GitHub release offers us: {available, version, notes, page, asset} where asset =
    {name, url, size, sha256}. `available` is False (with `reason`) when the release is not newer,
    is a draft/prerelease, has no installer, or has no checksum."""
    tag = str(release.get("tag_name") or "")
    out = {"available": False, "version": tag.lstrip("v"), "current": __version__,
           "notes": str(release.get("body") or "")[:4000], "page": release.get("html_url") or RELEASES_PAGE}
    if release.get("draft") or release.get("prerelease"):
        return {**out, "reason": "the newest release is a draft or pre-release"}
    if parse_version(tag) is None:
        return {**out, "reason": f"release tag {tag!r} is not a version number"}
    if not is_newer(tag):
        return {**out, "reason": "you have the newest version"}
    assets = release.get("assets") or []
    exe = next((a for a in assets if ASSET_RE.match(str(a.get("name", "")))
                and ASSET_RE.match(a["name"]).group(1) == out["version"]), None)
    if exe is None:
        return {**out, "reason": "the release has no Windows installer attached"}
    sha = None
    digest = str(exe.get("digest") or "")
    if digest.startswith("sha256:"):
        sha = digest.split(":", 1)[1].lower()
    else:
        side = next((a for a in assets if a.get("name") == exe["name"] + ".sha256"), None)
        if side is not None:
            m = re.search(r"\b([0-9a-fA-F]{64})\b", fetch_text(side["browser_download_url"]))
            sha = m.group(1).lower() if m else None
    if not sha or not re.fullmatch(r"[0-9a-f]{64}", sha):
        return {**out, "reason": "the release installer has no SHA-256 checksum, so it is not installed automatically"}
    size = int(exe.get("size") or 0)
    if not 0 < size <= MAX_INSTALLER_BYTES:
        return {**out, "reason": "the release installer has an unexpected size"}
    return {**out, "available": True,
            "asset": {"name": exe["name"], "url": exe["browser_download_url"], "size": size, "sha256": sha}}


def check(timeout: float = 10.0) -> dict:
    """Ask GitHub for the newest release. Never raises: network trouble is {ok: False, error}."""
    try:
        return {"ok": True, **release_info(_get_json(LATEST_URL, timeout))}
    except UpdateError as exc:
        return {"ok": False, "error": str(exc)}
    except Exception as exc:  # noqa: BLE001 -- offline, rate-limited, no releases yet (404), ...
        log.info("Update check failed: %s", exc)
        msg = "no releases have been published yet" if "404" in str(exc) else f"could not reach GitHub ({exc})"
        return {"ok": False, "error": msg}


def download_dir() -> Path:
    d = Path(tempfile.gettempdir()) / "CaseCraftStudio-update"
    d.mkdir(parents=True, exist_ok=True)
    return d


def download(asset: dict, dest_dir: Path | None = None, progress=None, timeout: float = 30.0) -> Path:
    """Stream the installer, verifying size and SHA-256. Returns the verified file path."""
    if not ASSET_RE.match(str(asset.get("name", ""))):
        raise UpdateError("Unexpected installer name")
    dest_dir = Path(dest_dir) if dest_dir else download_dir()
    final = dest_dir / asset["name"]
    part = final.with_suffix(".part")
    h, done, total = hashlib.sha256(), 0, int(asset["size"])
    try:
        with _open(asset["url"], timeout) as resp, open(part, "wb") as fh:
            while True:
                chunk = resp.read(1 << 20)
                if not chunk:
                    break
                done += len(chunk)
                if done > total:
                    raise UpdateError("The download is larger than the release says")
                h.update(chunk)
                fh.write(chunk)
                if progress:
                    progress(done, total)
        if done != total:
            raise UpdateError(f"The download stopped early ({done} of {total} bytes)")
        if h.hexdigest() != asset["sha256"]:
            raise UpdateError("The downloaded installer does not match its published checksum; it was deleted")
        os.replace(part, final)
        return final
    except BaseException:
        part.unlink(missing_ok=True)
        raise


def verify_file(path: Path, sha256: str) -> bool:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest() == sha256


def helper_command(installer: Path, pid: int) -> list[str]:
    """Hidden PowerShell one-liner: wait for this app (pid) to exit, then run the installer
    silently. The installer holds a 'not while the app runs' mutex, so it must start after we quit."""
    exe = str(installer).replace("'", "''")
    args = ",".join(f"'{a}'" for a in SILENT_ARGS)
    script = (f"Wait-Process -Id {int(pid)} -Timeout 120 -ErrorAction SilentlyContinue; "
              f"Start-Process -FilePath '{exe}' -ArgumentList {args}")
    return ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
            "-WindowStyle", "Hidden", "-Command", script]


def launch_installer_after_exit(installer: Path, sha256: str) -> None:
    """Re-verify the file (it sat in a temp folder), then start the helper detached."""
    installer = Path(installer)
    if not installer.is_file() or not verify_file(installer, sha256):
        raise UpdateError("The downloaded installer changed on disk; download it again")
    flags = 0x00000008 | 0x00000200 | 0x08000000   # DETACHED_PROCESS | NEW_PROCESS_GROUP | NO_WINDOW
    subprocess.Popen(helper_command(installer, os.getpid()), creationflags=flags, close_fds=True)  # noqa: S603
    log.info("Update helper started for %s", installer.name)


def due(last_check: float | None, now: float | None = None) -> bool:
    now = time.time() if now is None else now
    return not isinstance(last_check, (int, float)) or now - last_check >= CHECK_INTERVAL_S
