"""In-app updates from GitHub releases and keeping settings across updates (all fast, no network)."""
import hashlib
import io
import json
import sys
import zipfile
from pathlib import Path

import pytest

import app_update
import user_data
from version import __version__

PRESETS = Path(__file__).parent / "presets"


def _bump(v: str, i: int = 1) -> str:
    a, b, c = app_update.parse_version(v)
    return f"{a}.{b + i}.{c}"


NEW = _bump(__version__)
DATA = b"installer bytes " * 1000
SHA = hashlib.sha256(DATA).hexdigest()


def _release(version=NEW, digest=True, assets=None, **kw):
    exe = {"name": f"CaseCraftStudio-Setup-{version}.exe", "size": len(DATA),
           "browser_download_url": f"https://github.com/{app_update.REPO}/releases/download/v{version}/x.exe"}
    if digest:
        exe["digest"] = f"sha256:{SHA}"
    return {"tag_name": f"v{version}", "draft": False, "prerelease": False, "body": "notes",
            "html_url": f"{app_update.RELEASES_PAGE}/tag/v{version}", "assets": [exe] if assets is None else assets, **kw}


@pytest.fixture()
def data_dir(tmp_path, monkeypatch):
    d = tmp_path / "userdata"
    monkeypatch.setenv("CASECRAFT_DATA_DIR", str(d))
    return d


# ------------------------------------------------------------------ release selection
def test_versions():
    assert app_update.parse_version("v1.2.3") == (1, 2, 3)
    assert app_update.parse_version("1.2.3-beta") is None
    assert app_update.is_newer("1.10.0", "1.9.9") and not app_update.is_newer("1.2.0", "1.2.0")
    assert not app_update.is_newer("garbage", "1.0.0")


def test_newer_release_with_digest_is_offered():
    info = app_update.release_info(_release())
    assert info["available"] and info["version"] == NEW
    assert info["asset"]["sha256"] == SHA and info["asset"]["size"] == len(DATA)


def test_sha256_sidecar_file_is_used_when_there_is_no_digest():
    exe = _release(digest=False)["assets"][0]
    side = {"name": exe["name"] + ".sha256", "browser_download_url": "https://github.com/x.sha256"}
    info = app_update.release_info(_release(digest=False, assets=[exe, side]),
                                   fetch_text=lambda url: f"{SHA}  {exe['name']}\n")
    assert info["available"] and info["asset"]["sha256"] == SHA


@pytest.mark.parametrize("release,why", [
    (_release(version=__version__), "newest"),
    (_release(version="0.0.1"), "newest"),
    (_release(draft=True), "draft"),
    (_release(prerelease=True), "pre-release"),
    (_release(assets=[]), "no Windows installer"),
    (_release(digest=False), "checksum"),
    ({**_release(), "tag_name": "nightly"}, "not a version"),
])
def test_releases_not_offered(release, why):
    info = app_update.release_info(release)
    assert not info["available"] and why in info["reason"]


def test_installer_for_a_different_version_is_ignored():
    rel = _release()
    rel["assets"][0]["name"] = f"CaseCraftStudio-Setup-{_bump(NEW)}.exe"
    assert not app_update.release_info(rel)["available"]


def test_only_github_https_urls():
    app_update._check_url("https://github.com/a/b")
    app_update._check_url("https://objects.githubusercontent.com/x")
    for bad in ("http://github.com/a", "https://evil.example/x.exe", "https://github.com.evil.io/x", "file:///c:/x"):
        with pytest.raises(app_update.UpdateError):
            app_update._check_url(bad)


def test_check_never_raises(monkeypatch):
    def boom(*a, **k):
        raise OSError("HTTP Error 404: Not Found")
    monkeypatch.setattr(app_update, "_get_json", boom)
    r = app_update.check()
    assert r == {"ok": False, "error": "no releases have been published yet"}


# ------------------------------------------------------------------ download + install helper
class _Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


def _asset(**kw):
    return {"name": f"CaseCraftStudio-Setup-{NEW}.exe", "url": "https://github.com/x.exe", "size": len(DATA),
            "sha256": SHA, **kw}


def test_download_verifies_checksum(tmp_path, monkeypatch):
    monkeypatch.setattr(app_update, "_open", lambda url, timeout, accept=None: _Resp(DATA))
    seen = []
    path = app_update.download(_asset(), tmp_path, progress=lambda d, t: seen.append(d))
    assert path.read_bytes() == DATA and seen[-1] == len(DATA)
    assert app_update.verify_file(path, SHA)


@pytest.mark.parametrize("asset,word", [
    (_asset(sha256="0" * 64), "checksum"),
    (_asset(size=len(DATA) + 5), "stopped early"),
    (_asset(size=10), "larger"),
    (_asset(name="evil.exe"), "name"),
])
def test_bad_downloads_are_deleted(tmp_path, monkeypatch, asset, word):
    monkeypatch.setattr(app_update, "_open", lambda url, timeout, accept=None: _Resp(DATA))
    with pytest.raises(app_update.UpdateError, match=word):
        app_update.download(asset, tmp_path)
    assert not list(tmp_path.iterdir())


def test_helper_waits_for_the_app_then_runs_the_installer_silently():
    cmd = app_update.helper_command(Path(r"C:\Temp\it's\CaseCraftStudio-Setup-9.9.9.exe"), 1234)
    script = cmd[-1]
    assert cmd[0] == "powershell.exe" and "Hidden" in cmd
    assert script.index("Wait-Process -Id 1234") < script.index("Start-Process")
    assert "it''s" in script and "'/SILENT'" in script and "'/SUPPRESSMSGBOXES'" in script


def test_installer_relaunches_after_a_silent_update():
    iss = (Path(__file__).parent / "desktop" / "installer.iss").read_text(encoding="utf-8")
    assert "skipifnotsilent" in iss and "AppId={{6E2B4A3C" in iss    # same AppId: upgrades in place


def test_automatic_check_interval():
    assert app_update.due(None) and app_update.due(0, now=app_update.CHECK_INTERVAL_S)
    assert not app_update.due(100.0, now=101.0)


# ------------------------------------------------------------------ settings across versions
def test_old_settings_file_is_upgraded(data_dir):
    data_dir.mkdir(parents=True)
    (data_dir / "settings.json").write_text(json.dumps({"recent": "oops", "last_dir": "C:/x",
                                                        "window": {"width": 1200}}), encoding="utf-8")
    res = user_data.startup()
    s = json.loads((data_dir / "settings.json").read_text(encoding="utf-8"))
    assert res["upgraded"] is False and res["previous_version"] is None     # pre-2 files had no version
    assert s["settings_version"] == user_data.SETTINGS_VERSION and s["app_version"] == __version__
    assert s["auto_update"] is True and "recent" not in s
    assert s["last_dir"] == "C:/x" and s["window"] == {"width": 1200}
    assert res["backup"] and Path(res["backup"]).is_file()                 # first start of this version
    assert user_data.startup()["backup"] is None                           # ... only once


def test_first_start_of_a_new_version_backs_up(data_dir):
    data_dir.mkdir(parents=True)
    (data_dir / "settings.json").write_text(json.dumps({"app_version": "0.9.0", "settings_version": 2,
                                                        "auto_update": False}), encoding="utf-8")
    res = user_data.startup()
    assert res["upgraded"] and res["previous_version"] == "0.9.0"
    with zipfile.ZipFile(res["backup"]) as z:
        assert "settings.json" in z.namelist()
    s = json.loads((data_dir / "settings.json").read_text(encoding="utf-8"))
    assert s["auto_update"] is False                                       # user's choice kept


def test_fresh_install_has_nothing_to_back_up(data_dir):
    assert user_data.startup() == {"previous_version": None, "upgraded": False, "backup": None}


def test_backups_are_rotated(data_dir, monkeypatch):
    data_dir.mkdir(parents=True)
    (data_dir / "settings.json").write_text("{}", encoding="utf-8")
    import datetime as dt
    for i in range(user_data.KEEP_BACKUPS + 3):
        monkeypatch.setattr(user_data, "_dt", type("D", (), {"datetime": type("X", (), {
            "now": staticmethod(lambda i=i: dt.datetime(2026, 1, 1, 0, 0, i))})}))
        user_data.backup("test")
    assert len(list(user_data.backup_dir().glob("settings-*.zip"))) == user_data.KEEP_BACKUPS


def test_export_import_round_trip(data_dir, tmp_path):
    (data_dir / "presets").mkdir(parents=True)
    dev = json.loads((PRESETS / "iphone_15_pro.json").read_text(encoding="utf-8"))
    dev["id"], dev["name"] = "my_phone", "My phone"
    (data_dir / "presets" / "my_phone.json").write_text(json.dumps(dev), encoding="utf-8")
    (data_dir / "settings.json").write_text(json.dumps({"recent": ["a.casecraft"]}), encoding="utf-8")
    bundle = user_data.export_bundle(tmp_path / "out.zip")
    (data_dir / "presets" / "my_phone.json").unlink()
    (data_dir / "settings.json").write_text("{}", encoding="utf-8")
    res = user_data.import_bundle(bundle)
    assert set(res["restored"]) == {"settings.json", "presets/my_phone.json"} and not res["skipped"]
    assert res["backup"]
    assert json.loads((data_dir / "settings.json").read_text(encoding="utf-8"))["recent"] == ["a.casecraft"]
    assert (data_dir / "presets" / "my_phone.json").is_file()


def test_import_ignores_unsafe_and_invalid_entries(data_dir, tmp_path):
    data_dir.mkdir(parents=True)
    bundle = tmp_path / "evil.zip"
    with zipfile.ZipFile(bundle, "w") as z:
        z.writestr("casecraft-settings.json", "{}")
        z.writestr("presets/../../escape.json", "{}")
        z.writestr("presets/x.json:stream.json", "{}")
        z.writestr("startup/run.bat", "echo hi")
        z.writestr("presets/bad.json", json.dumps({"body": {"length": -5}}))
        z.writestr("settings.json", "not json")
    res = user_data.import_bundle(bundle)
    assert res["restored"] == [] and set(res["skipped"]) == {"presets/bad.json", "settings.json"}
    assert not (tmp_path / "escape.json").exists() and not (data_dir / "startup").exists()
    with pytest.raises(user_data.BundleError):
        user_data.import_bundle(tmp_path / "missing.zip")
    plain = tmp_path / "plain.zip"
    with zipfile.ZipFile(plain, "w") as z:
        z.writestr("settings.json", "{}")
    with pytest.raises(user_data.BundleError, match="not a CaseCraft settings bundle"):
        user_data.import_bundle(plain)


# ------------------------------------------------------------------ desktop bridge
@pytest.fixture()
def bridge(data_dir):
    sys.path.insert(0, str(Path(__file__).parent / "desktop"))
    import desktop_bridge
    return desktop_bridge.DesktopBridge()


def test_bridge_offers_update_and_respects_skip(bridge, monkeypatch):
    calls = []

    def fake_check():
        calls.append(1)
        return {"ok": True, **app_update.release_info(_release())}
    monkeypatch.setattr(app_update, "check", fake_check)
    r = bridge.check_for_updates(False)
    assert r["state"] == "available" and r["info"]["version"] == NEW
    assert bridge.check_for_updates(False)["state"] == "available" and len(calls) == 1   # not due again
    bridge.skip_update(NEW)
    assert bridge.check_for_updates(True)["state"] == "available"        # a manual check still shows it
    bridge._settings["last_update_check"] = None
    assert bridge.check_for_updates(False)["state"] == "none"            # automatic check skips it
    bridge.set_auto_update(False)
    bridge._settings["last_update_check"] = None
    n = len(calls)
    bridge.check_for_updates(False)
    assert len(calls) == n                                              # automatic checks are off


def test_bridge_refuses_install_from_source_checkout(bridge, monkeypatch):
    monkeypatch.setattr(app_update, "check", lambda: {"ok": True, **app_update.release_info(_release())})
    bridge.check_for_updates(True)
    r = bridge.install_update()
    assert not r["ok"] and "installed app" in r["error"]


def test_bridge_open_url_is_limited_to_release_pages(bridge):
    assert not bridge.open_url("https://evil.example/")["ok"]
