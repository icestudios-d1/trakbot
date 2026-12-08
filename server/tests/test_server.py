import json
import base64
import os
import tempfile
import time
from unittest import mock

os.environ["CYRIL_ADMIN_TOKEN"] = "admin"
os.environ["CYRIL_AGENT_KEY"] = "agent"
os.environ["CYRIL_DB"] = os.path.join(tempfile.mkdtemp(), "t.db")
os.environ["CYRIL_DIST_DIR"] = tempfile.mkdtemp()
os.environ["CYRIL_CACHE_TTL"] = "0"   # tests must see their own writes at once

from cyril_server.objstore import ObjectStoreError  # noqa: E402


class FakeStore:
    """In-memory stand-in for the real S3Store (SeaweedFS client) -- keeps
    these tests from needing a running SeaweedFS container."""

    def __init__(self, *a, **kw):
        self.objects: dict[str, bytes] = {}

    def ensure_bucket(self):
        pass

    def put(self, key, data, content_type="image/jpeg"):
        self.objects[key] = data

    def get(self, key):
        if key not in self.objects:
            raise ObjectStoreError("not found")
        return self.objects[key]

    def delete(self, key):
        self.objects.pop(key, None)


with mock.patch("cyril_server.objstore.S3Store", FakeStore):
    from fastapi.testclient import TestClient  # noqa: E402

    from cyril_server.app import app  # noqa: E402

c = TestClient(app)
A = {"Authorization": "Bearer admin"}
K = {"X-Api-Key": "agent"}


def test_auth():
    assert c.get("/api/summary").status_code == 401
    assert c.post("/api/ingest", json={"user": "a", "device": "d", "events": []}).status_code == 401


def test_flow():
    now = time.time()
    ev = [
        {"ts": now, "dur": 600, "app": "code", "title": "x"},
        {"ts": now + 600, "dur": 300, "app": "chrome", "title": "FB", "url": "https://www.facebook.com/feed"},
        {"ts": now + 900, "dur": 200, "app": "chrome", "title": "t", "url": "https://thepiratebay.org/"},
        {"ts": now + 1100, "dur": 100, "idle": True},
    ]
    r = c.post("/api/ingest", headers=K, json={"user": "bob", "device": "pc1", "events": ev})
    assert r.json() == {"stored": 4, "alerts": 1}
    s = c.get("/api/summary", headers=A, params={"user": "bob"}).json()
    assert s["seconds"]["productive"] == 600
    assert s["seconds"]["unproductive"] == 500
    assert s["seconds"]["idle"] == 100
    assert s["productivity_pct"] == 54.5
    assert s["sites"][0]["name"] == "facebook.com"
    assert c.get("/api/alerts", headers=A).json()[0]["category"] == "Piracy"
    # reclassification: make facebook productive, history updates
    c.post("/api/rules", headers=A, json={"kind": "domain", "pattern": "facebook.com", "category": "Training", "label": "productive", "priority": 100})
    s = c.get("/api/summary", headers=A, params={"user": "bob"}).json()
    assert s["seconds"]["productive"] == 900


def test_validation():
    r = c.post("/api/ingest", headers=K, json={"user": "a", "device": "d", "events": [{"ts": 1, "dur": 99999}]})
    assert r.status_code == 422


def test_private_browsing_flagged():
    now = time.time()
    ev = [{"ts": now, "dur": 60, "app": "chrome", "title": "(private/incognito browsing)"}]
    c.post("/api/ingest", headers=K, json={"user": "priv", "device": "pc1", "events": ev})
    alerts = c.get("/api/alerts", headers=A).json()
    assert any(a["category"] == "Private/Incognito Browsing" and a["user"] == "priv" for a in alerts)


def test_trend():
    now = time.time()
    c.post("/api/ingest", headers=K, json={"user": "trendy", "device": "d", "events": [
        {"ts": now, "dur": 300, "app": "code", "title": "x"}]})
    rows = c.get("/api/trend", headers=A, params={"user": "trendy", "days": 3}).json()
    assert len(rows) == 3
    assert sum(r["productive"] for r in rows) == 300


def test_screenshot_upload_list_image_delete():
    """Screenshots round-trip through the (faked) SeaweedFS S3 store, not local disk."""
    jpeg_b64 = base64.b64encode(b"\xff\xd8\xff\xe0fakejpegbytes").decode()
    now = time.time()
    r = c.post("/api/screenshot", headers=K, json={
        "user": "shotty", "device": "pc1", "ts": now, "app": "chrome", "title": "t", "image_b64": jpeg_b64})
    sid = r.json()["id"]
    rows = c.get("/api/screenshots", headers=A, params={"user": "shotty", "start": now - 5, "end": now + 5}).json()
    assert len(rows) == 1 and rows[0]["id"] == sid
    img = c.get(f"/api/screenshots/{sid}/image", headers=A)
    assert img.status_code == 200 and img.content == base64.b64decode(jpeg_b64)
    # no auth -> 401; path traversal in user is sanitized before becoming an object key
    assert c.get(f"/api/screenshots/{sid}/image").status_code == 401
    d = c.post("/api/screenshots/delete", headers=A, json={"ids": [sid]})
    assert d.json() == {"deleted": 1}
    assert c.get(f"/api/screenshots/{sid}/image", headers=A).status_code == 404


def test_install_scripts_served():
    assert "ScheduledTask" in c.get("/install.ps1").text
    assert "Unregister-ScheduledTask" in c.get("/uninstall.ps1").text
    assert "netmon.exe" in c.get("/install.ps1").text


def test_agent_version_manifest():
    # no manifest dropped yet -> version: None, no update
    assert c.get("/api/agent/version").json() == {"version": None}
    dist_dir = os.environ["CYRIL_DIST_DIR"]
    with open(os.path.join(dist_dir, "manifest.json"), "w") as f:
        f.write('{"version": "0.2.0", "windows_exe": {"url": "/dist/netmon.exe", "sha256": "abc123"}}')
    assert c.get("/api/agent/version").json()["version"] == "0.2.0"


def test_update_log_written_by_agent_and_readable_by_admin():
    assert c.get("/api/agent/update-log", headers=A).json() == []
    r = c.post("/api/agent/update-log", headers=K, json={
        "user": "bob", "device": "pc1", "from_version": "0.1.0", "to_version": "0.2.0",
        "ok": True, "detail": "applied"})
    assert r.json() == {"ok": True}
    rows = c.get("/api/agent/update-log", headers=A).json()
    assert len(rows) == 1 and rows[0]["to_version"] == "0.2.0" and rows[0]["ok"] == 1
    # agent key doesn't grant admin reads, and vice versa
    assert c.get("/api/agent/update-log").status_code == 401
    assert c.post("/api/agent/update-log", headers=A, json={
        "user": "x", "device": "y", "from_version": "a", "to_version": "b", "ok": True}).status_code == 401


def _day():
    return time.strftime("%Y-%m-%d")


def test_pages_and_me():
    assert c.get("/api/me").status_code == 401
    assert c.get("/api/me", headers=A).json() == {"ok": True, "superadmin": False}
    page = TestClient(app)
    page.post("/api/session", headers=A, json={})        # signs this browser in (sets the cookie)
    for path in ("/employees", "/employee", "/day", "/web", "/screenshots"):   # Admin mode: no employee drill-downs
        r = page.get(path, follow_redirects=False)
        assert r.status_code == 302 and r.headers["location"] == "/", path
    for path in ("/alerts", "/rules", "/install"):                                   # ...but Alerts, Rules and Install are Admin pages
        assert page.get(path, follow_redirects=False).status_code == 200, path
    assert 'content="admin"' in page.get("/").text
    r = page.get("/superadmin", follow_redirects=False)                               # same token unlocks SuperAdmin
    assert r.status_code == 302 and r.headers["location"] == "/"
    assert 'content="super"' in page.get("/").text and page.get("/api/me").json()["superadmin"] is True
    anon = TestClient(app)
    assert anon.get("/superadmin", follow_redirects=False).headers["location"] == "/login?next=%2Fsuperadmin"
    for path in ("/", "/login", "/employees", "/employee", "/day", "/web", "/install", "/alerts", "/screenshots", "/rules"):
        r = page.get(path, follow_redirects=False)
        assert (r.status_code == 302 if path == "/login" else r.status_code == 200 and "text/html" in r.headers["content-type"]), path
    assert c.get("/static/app.js").status_code == 200
    assert c.get("/api/overview").status_code == 401


def test_studio_rules_classify_creative_apps():
    for name, cat in (("Photoshop.exe", "Design - Photoshop"), ("Illustrator.exe", "Design - Illustrator"),
                      ("AfterFX.exe", "Motion - After Effects"), ("SketchUp.exe", "3D"),
                      ("Adobe Premiere Pro.exe", "Video Editing"), ("Spotify.exe", "Music")):
        r = c.post("/api/rules/test", headers=A, json={"app": name}).json()["rule"]
        assert r and r["category"] == cat, name
    assert c.post("/api/rules/test", headers=A, json={"domain": "https://www.youtube.com/x"}).json()["rule"]["label"] == "neutral"
    # "community.exe" must not be mistaken for Unity
    assert c.post("/api/rules/test", headers=A, json={"app": "community.exe"}).json()["rule"] is None


def test_rule_edit_and_seed():
    rid = c.post("/api/rules", headers=A, json={"kind": "app", "pattern": "zzz*", "category": "X", "label": "neutral"}).json()["id"]
    assert c.put(f"/api/rules/{rid}", headers=A, json={"kind": "app", "pattern": "zzz*", "category": "Y", "label": "productive"}).status_code == 200
    assert [r for r in c.get("/api/rules", headers=A).json() if r["id"] == rid][0]["category"] == "Y"
    assert c.put("/api/rules/999999", headers=A, json={"kind": "app", "pattern": "a", "category": "Y", "label": "neutral"}).status_code == 404
    assert c.post("/api/rules/seed-studio", headers=A).json() == {"added": 0}  # fresh DB already has them
    c.delete(f"/api/rules/{rid}", headers=A)


def test_overview_and_employee_reports():
    now = time.time()
    ev = [
        {"ts": now - 4000, "dur": 1800, "app": "Photoshop.exe", "title": "poster.psd"},
        {"ts": now - 2200, "dur": 600, "app": "chrome", "title": "mix", "url": "https://www.youtube.com/watch"},
        {"ts": now - 1600, "dur": 300, "idle": True},
    ]
    assert c.post("/api/ingest", headers=K, json={"user": "dana", "device": "d1", "events": ev}).json()["stored"] == 3
    q = {"start": _day(), "end": _day(), "tz": 0}
    e = c.get("/api/employee", headers=A, params={"user": "dana", **q}).json()
    assert e["seconds"]["productive"] == 1800 and e["creative_seconds"] == 1800
    assert e["creative_apps"][0]["name"] == "Photoshop"
    assert len(e["daily"]) == 1 and len(e["hourly"]) == 24 and len(e["heatmap"]) == 7
    ov = c.get("/api/overview", headers=A, params=q).json()
    assert ov["creative_seconds"] >= 1800 and "dana" in ov["by_user"] and "previous" in ov
    tl = c.get("/api/timeline", headers=A, params={"user": "dana", "day": _day(), "tz": 0}).json()
    assert [t["name"] for t in tl][:2] == ["Photoshop", "YouTube"] and tl[2]["idle"] and tl[0]["label"] == "productive"


def test_rename_user():
    c.post("/api/ingest", headers=K, json={"user": "pc-front-desk", "device": "d", "events": [{"ts": time.time(), "dur": 30, "app": "code"}]})
    row = lambda: [u for u in c.get("/api/users", headers=A).json() if u["user"] == "pc-front-desk"][0]
    assert row()["name"] is None
    assert c.post("/api/users/rename", json={"user": "pc-front-desk", "name": "Ana"}).status_code == 401
    r = c.post("/api/users/rename", headers=A, json={"user": "pc-front-desk", "name": "  Ana   Lopez "})
    assert r.json() == {"user": "pc-front-desk", "name": "Ana Lopez"} and row()["name"] == "Ana Lopez"
    # data stays keyed on the login, so history is untouched and renaming again just replaces the tag
    assert c.get("/api/employee", headers=A, params={"user": "pc-front-desk", "start": _day(), "end": _day()}).json()["seconds"]["productive"] == 30
    c.post("/api/users/rename", headers=A, json={"user": "pc-front-desk", "name": "Ben"})
    assert row()["name"] == "Ben"
    c.post("/api/users/rename", headers=A, json={"user": "pc-front-desk", "name": "  "})
    assert row()["name"] is None


def test_range_validation_and_timezone():
    assert c.get("/api/overview", headers=A, params={"start": "2020-01-01", "end": "2022-01-01"}).status_code == 400
    # an event at 23:30 UTC lands in the *next* local day for UTC+2
    ts = time.mktime(time.strptime("2031-03-04 23:30", "%Y-%m-%d %H:%M")) - time.timezone  # 23:30 UTC
    c.post("/api/ingest", headers=K, json={"user": "tzu", "device": "d", "events": [{"ts": ts, "dur": 60, "app": "code"}]})
    r = c.get("/api/employee", headers=A, params={"user": "tzu", "start": "2031-03-05", "end": "2031-03-05", "tz": 120}).json()
    assert r["seconds"]["productive"] == 60 and r["hourly"][1]["productive"] == 60
    r = c.get("/api/employee", headers=A, params={"user": "tzu", "start": "2031-03-05", "end": "2031-03-05", "tz": 0}).json()
    assert r["seconds"]["productive"] == 0


def test_uncategorized_and_alert_filters():
    now = time.time()
    c.post("/api/ingest", headers=K, json={"user": "unc", "device": "d", "events": [
        {"ts": now, "dur": 90, "app": "mystery.exe"}, {"ts": now + 90, "dur": 40, "app": "chrome", "url": "https://weird.example/x"}]})
    u = c.get("/api/uncategorized", headers=A).json()
    assert any(a["name"] == "mystery.exe" for a in u["apps"]) and any(x["name"] == "weird.example" for x in u["sites"])
    assert all(a["user"] == "priv" for a in c.get("/api/alerts", headers=A, params={"user": "priv"}).json())


def test_install_script_is_personalised_per_request():
    plain = c.get("/install.ps1").text
    assert "{{" not in plain
    assert "[string]$ServerUrl = 'http://testserver'" in plain and "[string]$AgentKey = ''" in plain
    keyed = c.get("/install.ps1", params={"key": "agent"}, headers={"Host": "cyril.icestudios.in", "X-Forwarded-Proto": "https"}).text
    assert "[string]$ServerUrl = 'https://cyril.icestudios.in'" in keyed and "[string]$AgentKey = 'agent'" in keyed
    assert c.get("/install.ps1", params={"key": "nope"}).status_code == 401
    assert c.get("/install.ps1", headers={"Host": "evil host;x"}).status_code == 400
    assert c.get("/install.ps1", params={"key": "agent"}).headers["cache-control"] == "no-store"
    from cyril_server.app import _ps_quote
    assert _ps_quote("a'b") == "a''b"


def test_windows_scripts_are_ascii_only():
    # Windows PowerShell 5.1 mis-decodes non-ASCII served as text/plain without a BOM
    for f in ("install.ps1", "uninstall.ps1"):
        text = c.get("/" + f).text
        assert text.isascii(), f


def test_install_info_and_devices():
    assert c.get("/api/install-info").status_code == 401 and c.get("/api/devices").status_code == 401
    i = c.get("/api/install-info", headers=A).json()
    assert i["install"] == "& ([scriptblock]::Create((irm 'http://testserver/install.ps1?key=agent')))"
    assert i["uninstall"].endswith("/uninstall.ps1')))") and i["exe_published"] is False
    c.post("/api/ingest", headers=K, json={"user": "devy", "device": "PC-DEVY", "events": [{"ts": time.time(), "dur": 5, "app": "code"}]})
    d = [x for x in c.get("/api/devices", headers=A).json() if x["device"] == "PC-DEVY"]
    assert len(d) == 1 and d[0]["user"] == "devy" and d[0]["events"] == 1


def test_static_files_always_revalidate_and_health_reports_build():
    r = c.get("/static/app.js")
    assert r.status_code == 200 and r.headers["cache-control"] == "no-cache"
    assert c.get("/login").headers["cache-control"] == "no-store"
    h = c.get("/api/health").json()
    assert h["ok"] and len(h["build"]) == 8


def test_agent_seen_for_installer_verification():
    now = time.time()
    q = {"device": "PC-SEEN", "since": now - 60}
    assert c.get("/api/agent/seen", params=q).status_code == 401           # needs the agent key
    assert c.get("/api/agent/seen", params=q, headers=A).status_code == 401  # admin token is not enough
    assert c.get("/api/agent/seen", params=q, headers=K).json()["seen"] is False
    c.post("/api/ingest", headers=K, json={"user": "u", "device": "PC-SEEN", "events": [
        {"ts": now - 20, "dur": 10, "app": "", "title": "", "idle": False},   # blind sample (no window)
        {"ts": now - 10, "dur": 10, "app": "Photoshop.exe", "title": "x"}]})
    r = c.get("/api/agent/seen", params=q, headers=K).json()
    assert r["seen"] and r["events"] == 2 and r["with_app"] == 1
    assert c.get("/api/agent/seen", params={"device": "PC-SEEN", "since": now + 600}, headers=K).json()["seen"] is False


def test_dist_files_are_never_cached():
    d = os.environ["CYRIL_DIST_DIR"]
    with open(os.path.join(d, "probe.bin"), "wb") as f:
        f.write(b"x")
    r = c.get("/dist/probe.bin")
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    assert c.get("/static/app.css").headers["cache-control"] == "no-cache"


def test_manifest_with_utf8_bom_is_readable():
    # Windows PowerShell 5.1 writes a BOM; this used to 500 and the installer then saw "no checksum"
    d = os.environ["CYRIL_DIST_DIR"]
    with open(os.path.join(d, "manifest.json"), "wb") as f:
        f.write(b"\xef\xbb\xbf" + b'{"version": "0.3.0", "build": "abc", "windows_exe": {"url": "/dist/netmon.exe", "sha256": "ff"}}')
    r = c.get("/api/agent/version")
    assert r.status_code == 200 and r.json()["windows_exe"]["sha256"] == "ff"
    assert c.get("/api/install-info", headers=A).json()["version"] == "0.3.0"
    with open(os.path.join(d, "manifest.json"), "w") as f:
        f.write("{not json")
    assert c.get("/api/agent/version").status_code == 500  # clear error rather than a crash trace
    os.remove(os.path.join(d, "manifest.json"))


def test_reporting_interval_setting_and_its_effect():
    assert c.get("/api/settings").status_code == 401
    st0 = c.get("/api/settings", headers=A).json()
    assert st0["report_interval"] == 0 and st0["report_interval_choices"] == [0, 1, 5, 10, 15, 30]
    assert st0["screenshot_every"] == 60 and st0["screenshot_stable_every"] == 180
    assert c.put("/api/settings", headers=A, json={"report_interval": 7}).status_code == 400
    # two apps inside one 15-minute block: Photoshop 6 min, reddit 8 min -> the block counts as reddit (unproductive)
    base = time.mktime(time.strptime("2031-06-02 10:00", "%Y-%m-%d %H:%M")) - time.timezone  # 10:00 UTC
    c.post("/api/ingest", headers=K, json={"user": "slotty", "device": "d", "events": [
        {"ts": base, "dur": 360, "app": "Photoshop.exe", "title": "p.psd"},
        {"ts": base + 360, "dur": 480, "app": "chrome", "title": "m", "url": "https://www.reddit.com/x"}]})
    q = {"user": "slotty", "start": "2031-06-02", "end": "2031-06-02", "tz": 0}
    exact = c.get("/api/employee", headers=A, params=q).json()
    assert exact["slot"] == 0 and exact["seconds"]["productive"] == 360 and exact["seconds"]["unproductive"] == 480
    macro = c.get("/api/employee", headers=A, params={**q, "slot": 15}).json()
    assert macro["slot"] == 15 and macro["seconds"]["unproductive"] == 840 and macro["seconds"]["productive"] == 0
    assert macro["apps"][0]["name"] == "Reddit"
    assert c.get("/api/employee", headers=A, params={**q, "slot": 3}).status_code == 400
    # the saved setting is the default for every report, and ?slot= still overrides it
    assert c.put("/api/settings", headers=A, json={"report_interval": 15}).json()["report_interval"] == 15
    assert c.get("/api/employee", headers=A, params=q).json()["seconds"]["unproductive"] == 840
    assert c.get("/api/employee", headers=A, params={**q, "slot": 0}).json()["seconds"]["productive"] == 360
    ov = c.get("/api/overview", headers=A, params={"start": "2031-06-02", "end": "2031-06-02", "tz": 0}).json()
    assert ov["slot"] == 15
    tl = c.get("/api/timeline", headers=A, params={"user": "slotty", "day": "2031-06-02", "tz": 0}).json()
    assert len(tl) == 1 and tl[0]["slot"] is True and tl[0]["domain"] == "reddit.com" and tl[0]["dur"] == 840
    assert tl[0]["breakdown"][0] == {"name": "Reddit", "seconds": 480} and tl[0]["name"] == "Reddit"
    rows = c.get("/api/slots", headers=A, params={"user": "slotty", "start": "2031-06-02", "end": "2031-06-02", "tz": 0}).json()
    assert rows["slot"] == 15 and len(rows["rows"]) == 1 and rows["rows"][0]["label"] == "unproductive"
    assert c.get("/api/slots", headers=A, params={"user": "slotty", "start": "2031-01-01", "end": "2031-03-01"}).status_code == 400
    c.put("/api/settings", headers=A, json={"report_interval": 0})


def test_web_report_has_full_urls_and_friendly_site_names():
    assert c.get("/api/web").status_code == 401
    base = time.mktime(time.strptime("2031-07-01 09:00", "%Y-%m-%d %H:%M")) - time.timezone
    u1, u2 = "https://www.freepik.com/search?format=search&query=poster+mockup", "https://claude.ai/chat/abc-123"
    c.post("/api/ingest", headers=K, json={"user": "webby", "device": "d", "events": [
        {"ts": base, "dur": 120, "app": "msedge.exe", "title": "poster mockup | Freepik", "url": u1},
        {"ts": base + 120, "dur": 60, "app": "msedge.exe", "title": "poster mockup | Freepik", "url": u1},   # same page, back to back
        {"ts": base + 180, "dur": 300, "app": "msedge.exe", "title": "Claude", "url": u2},
        {"ts": base + 480, "dur": 100, "app": "Photoshop.exe", "title": "x.psd"},                            # not web
        {"ts": base + 580, "dur": 50, "idle": True}]})
    r = c.get("/api/web", headers=A, params={"user": "webby", "start": "2031-07-01", "end": "2031-07-01", "tz": 0}).json()
    assert [p["url"] for p in r["pages"]] == [u2, u1]                       # newest first, FULL urls kept
    assert [p for p in r["pages"] if p["url"] == u1][0]["dur"] == 180       # merged
    assert [(x["name"], x["seconds"], x["visits"]) for x in r["sites"]] == [("Claude", 300, 1), ("Freepik", 180, 1)]
    # main reports use the friendly names and never show the browser for that time
    e = c.get("/api/employee", headers=A, params={"user": "webby", "start": "2031-07-01", "end": "2031-07-01", "tz": 0}).json()
    names = [a["name"] for a in e["apps"]]
    assert names[:3] == ["Claude", "Freepik", "Photoshop"] and "Edge" not in names
    assert [s_["name"] for s_ in e["sites"]] == ["Claude", "Freepik"]
    assert c.get("/api/web", headers=A, params={"start": "2031-01-01", "end": "2031-06-01"}).status_code == 400


def test_agent_status_shows_up_on_devices():
    assert c.post("/api/agent/status", json={"user": "u", "device": "PC-ST", "info": {}}).status_code == 401
    c.post("/api/ingest", headers=K, json={"user": "stu", "device": "PC-ST", "events": [{"ts": time.time(), "dur": 5, "app": "code"}]})
    info = {"version": "0.2.0", "session": 1, "browser_samples": 12, "url_uia": 0, "uia_not_found": 12, "shots_ok": 0,
            "shots_failed": 2, "last_error": "/api/screenshot: HTTPError 502"}
    assert c.post("/api/agent/status", headers=K, json={"user": "stu", "device": "PC-ST", "info": info}).json() == {"ok": True}
    d = [x for x in c.get("/api/devices", headers=A).json() if x["device"] == "PC-ST"][0]
    assert d["status"]["shots_failed"] == 2 and d["status"]["uia_not_found"] == 12
    info["shots_failed"] = 0
    c.post("/api/agent/status", headers=K, json={"user": "stu", "device": "PC-ST", "info": info})   # upsert, not append
    assert [x for x in c.get("/api/devices", headers=A).json() if x["device"] == "PC-ST"][0]["status"]["shots_failed"] == 0


def test_published_build_id_falls_back_to_the_exe_checksum():
    d = os.environ["CYRIL_DIST_DIR"]
    path = os.path.join(d, "manifest.json")
    with open(path, "w") as f:
        f.write('{"version": "0.3.0", "windows_exe": {"url": "/dist/netmon.exe", "sha256": "0123456789abcdef0123"}}')
    assert c.get("/api/install-info", headers=A).json()["build"] == "0123456789ab"      # first 12 of the hash
    with open(path, "w") as f:
        f.write('{"version": "0.3.0", "build": "7feedf0", "windows_exe": {"sha256": "ff"}}')
    assert c.get("/api/install-info", headers=A).json()["build"] == "7feedf0"
    os.remove(path)
    assert c.get("/api/install-info", headers=A).json()["build"] is None


def test_screenshot_intervals_are_a_server_setting_agents_pick_up():
    r = c.put("/api/settings", headers=A, json={"screenshot_every": 30, "screenshot_stable_every": 300}).json()
    assert r["screenshot_every"] == 30 and r["screenshot_stable_every"] == 300
    assert r["report_interval"] == 0                                     # untouched settings stay put
    assert c.put("/api/settings", headers=A, json={"screenshot_every": 7}).status_code == 400
    assert c.get("/api/agent/poll", params={"device": "PC-X"}).status_code == 401
    assert c.get("/api/agent/poll", params={"device": "PC-X"}, headers=K).json()["config"] == {"screenshot_every": 30, "screenshot_stable_every": 300, "oms_origins": ["https://office.icestudios.in"]}
    c.put("/api/settings", headers=A, json={"screenshot_every": 60, "screenshot_stable_every": 180})


def test_screenshot_now_round_trip():
    now = time.time()
    c.post("/api/ingest", headers=K, json={"user": "live", "device": "PC-LIVE", "events": [{"ts": now, "dur": 5, "app": "code"}]})
    assert c.post("/api/screenshot-now", json={"device": "PC-LIVE"}).status_code == 401
    assert c.post("/api/screenshot-now", headers=A, json={"device": "NOPE"}).status_code == 404
    cid = c.post("/api/screenshot-now", headers=A, json={"device": "PC-LIVE"}).json()["id"]
    assert c.get(f"/api/screenshot-now/{cid}", headers=A).json()["status"] == "pending"
    # another PC's poll sees nothing; this PC's poll gets the command once, then it is "delivered"
    assert c.get("/api/agent/poll", params={"device": "PC-OTHER"}, headers=K).json()["commands"] == []
    assert c.get("/api/agent/poll", params={"device": "PC-LIVE"}, headers=K).json()["commands"] == [{"id": cid, "kind": "screenshot"}]
    assert c.get("/api/agent/poll", params={"device": "PC-LIVE"}, headers=K).json()["commands"] == []
    assert c.get(f"/api/screenshot-now/{cid}", headers=A).json()["status"] == "delivered"
    # the agent answers by uploading a screenshot that names the command
    jpeg = base64.b64encode(b"\xff\xd8\xff\xe0fake").decode()
    sid = c.post("/api/screenshot", headers=K, json={"user": "live", "device": "PC-LIVE", "ts": now, "app": "code",
                                                    "title": "t", "image_b64": jpeg, "command_id": cid}).json()["id"]
    done = c.get(f"/api/screenshot-now/{cid}", headers=A).json()
    assert done["status"] == "done" and done["screenshot_id"] == sid
    # a failed capture is reported back with its reason
    cid2 = c.post("/api/screenshot-now", headers=A, json={"device": "PC-LIVE"}).json()["id"]
    c.get("/api/agent/poll", params={"device": "PC-LIVE"}, headers=K)
    c.post("/api/agent/command-result", headers=K, json={"device": "PC-LIVE", "id": cid2, "ok": False, "error": "screen locked"})
    assert c.get(f"/api/screenshot-now/{cid2}", headers=A).json() == {**c.get(f"/api/screenshot-now/{cid2}", headers=A).json(), "status": "failed", "error": "screen locked"}
    # a PC that never answers expires instead of hanging forever
    cid3 = c.post("/api/screenshot-now", headers=A, json={"device": "PC-LIVE"}).json()["id"]
    with mock.patch("cyril_server.app.time.time", return_value=time.time() + 200):
        assert c.get(f"/api/screenshot-now/{cid3}", headers=A).json()["status"] == "expired"
        assert c.get("/api/agent/poll", params={"device": "PC-LIVE"}, headers=K).json()["commands"] == []   # stale ones are not delivered


def test_delete_employee_removes_everything_about_them_and_only_them():
    now = time.time()
    for u, d in (("gone", "PC-RENTAL"), ("stays", "PC-OWN"), ("gone", "PC-SHARED"), ("stays", "PC-SHARED")):
        c.post("/api/ingest", headers=K, json={"user": u, "device": d, "events": [
            {"ts": now - 700, "dur": 20, "app": "qbittorrent.exe", "title": "t"},      # also raises an alert
            {"ts": now - 600, "dur": 30, "app": "code"}]})
    jpeg = base64.b64encode(b"\xff\xd8\xff\xe0fake").decode()
    ids = [c.post("/api/screenshot", headers=K, json={"user": u, "device": d, "ts": now - 650 + i, "app": "code", "title": "t",
                                                      "image_b64": jpeg}).json()["id"] for i, (u, d) in enumerate(
        (("gone", "PC-RENTAL"), ("gone", "PC-RENTAL"), ("stays", "PC-OWN")))]
    c.post("/api/users/rename", headers=A, json={"user": "gone", "name": "Returned Renter"})
    for dev, u in (("PC-RENTAL", "gone"), ("PC-SHARED", "gone"), ("PC-OWN", "stays")):
        c.post("/api/agent/status", headers=K, json={"user": u, "device": dev, "info": {"v": 1}})

    assert c.get("/api/users/delete-preview", params={"user": "gone"}).status_code == 401
    assert c.post("/api/users/delete", json={"user": "gone"}).status_code == 401
    pv = c.get("/api/users/delete-preview", headers=A, params={"user": "gone"}).json()
    assert pv["events"] == 4 and pv["screenshots"] == 2 and pv["alerts"] == 2 and sorted(pv["devices"]) == ["PC-RENTAL", "PC-SHARED"]
    assert pv["still_reporting"] is True        # their PC reported minutes ago: warn to uninstall the agent first

    r = c.post("/api/users/delete", headers=A, json={"user": "gone"}).json()
    assert r == {"deleted": {"events": 4, "screenshots": 2, "alerts": 2}, "failed_screenshots": 0}
    # gone: rows, image files, name; the other employee is untouched
    assert "gone" not in [u["user"] for u in c.get("/api/users", headers=A).json()]
    assert c.get(f"/api/screenshots/{ids[0]}/image", headers=A).status_code == 404
    assert c.get(f"/api/screenshots/{ids[2]}/image", headers=A).status_code == 200
    assert not [a for a in c.get("/api/alerts", headers=A, params={"user": "gone"}).json()]
    assert [a for a in c.get("/api/alerts", headers=A, params={"user": "stays"}).json()]
    devs = {d["device"] for d in c.get("/api/devices", headers=A).json()}
    assert "PC-RENTAL" not in devs and {"PC-OWN", "PC-SHARED"} <= devs        # a shared PC stays (the other login uses it)
    st = {d["device"]: d["status"] for d in c.get("/api/devices", headers=A).json()}
    assert st["PC-OWN"] == {"v": 1} and st["PC-SHARED"] == {"v": 1}
    assert c.post("/api/users/delete", headers=A, json={"user": "gone"}).status_code == 404     # nothing left
    assert c.get("/api/users/delete-preview", headers=A, params={"user": "gone"}).status_code == 404


def test_storage_health_and_the_502_explains_itself():
    assert c.get("/api/storage-health").status_code == 401
    assert c.get("/api/storage-health", headers=A).json() == {"ok": True, "error": "", "hint": ""}
    jpeg = base64.b64encode(b"\xff\xd8\xff\xe0fake").decode()
    body = {"user": "u", "device": "d", "ts": time.time(), "app": "a", "title": "t", "image_b64": jpeg}
    from cyril_server import app as appmod
    boom = ObjectStoreError("PUT u/1.jpg -> 500: no free volumes")
    with mock.patch.object(appmod.store, "put", side_effect=boom):
        r = c.post("/api/screenshot", headers=K, json=body)
        assert r.status_code == 502 and "no free volumes" in r.json()["detail"]          # the reason is in the response
        h = c.get("/api/storage-health", headers=A).json()
        assert h["ok"] is False and "no free volumes" in h["error"]


def test_storage_health_explains_a_bad_access_key_and_other_common_failures():
    from cyril_server import app as appmod
    # the exact failure seen in production: an access key containing "/" makes the credential malformed
    with mock.patch.object(appmod.store, "access_key", "ab/cd+ef", create=True):
        h = c.get("/api/storage-health", headers=A).json()
    assert h["ok"] is False and "'/'" in h["hint"] and "letters and digits" in h["hint"]
    with mock.patch.object(appmod.store, "access_key", "", create=True):
        assert "empty" in c.get("/api/storage-health", headers=A).json()["hint"]
    malformed = ObjectStoreError("PUT x -> 400: <Error><Code>AuthorizationQueryParametersError</Code><Message>the Credential is mal-formed")
    for err, word in ((malformed, "malformed"), (ObjectStoreError("PUT x -> 403: SignatureDoesNotMatch"), "secret key"),
                      (ObjectStoreError("PUT x -> 403: InvalidAccessKeyId"), "does not know"),
                      (ObjectStoreError("PUT x -> unreachable: [Errno -2] Name or service not known"), "docker compose ps"),
                      (ObjectStoreError("PUT x -> 500: no free volumes"), "disk space")):
        with mock.patch.object(appmod.store, "access_key", "goodkey", create=True), mock.patch.object(appmod.store, "put", side_effect=err):
            assert word in c.get("/api/storage-health", headers=A).json()["hint"], err


def test_devices_show_whether_an_agent_checks_in_for_requests():
    c.post("/api/ingest", headers=K, json={"user": "polly", "device": "PC-POLL", "events": [{"ts": time.time(), "dur": 5, "app": "code"}]})
    dev = lambda: [d for d in c.get("/api/devices", headers=A).json() if d["device"] == "PC-POLL"][0]
    assert dev()["last_poll"] is None          # an old agent never polls: the dashboard can say so immediately
    c.get("/api/agent/poll", params={"device": "PC-POLL"}, headers=K)
    assert time.time() - dev()["last_poll"] < 5


def test_browser_rule_does_not_flatten_every_website():
    rid = c.post("/api/rules", headers=A, json={"kind": "app", "pattern": "msedge*", "category": "Browsing", "label": "neutral",
                                                 "priority": 100}).json()["id"]          # the user's own rule, outranks the built-ins
    now = time.time()
    c.post("/api/ingest", headers=K, json={"user": "edgy", "device": "d", "events": [
        {"ts": now - 900, "dur": 300, "app": "msedge.exe", "title": "poster | Freepik", "url": "https://www.freepik.com/x"},
        {"ts": now - 600, "dur": 200, "app": "msedge.exe", "title": "feed", "url": "https://www.reddit.com/r/x"},
        {"ts": now - 400, "dur": 100, "app": "msedge.exe", "title": "some page", "url": ""}]})     # address unreadable
    q = {"user": "edgy", "start": _day(), "end": _day(), "tz": 0}
    e = c.get("/api/employee", headers=A, params=q).json()
    assert e["seconds"]["productive"] == 300 and e["seconds"]["unproductive"] == 200 and e["seconds"]["neutral"] == 100
    assert {a["name"]: a["label"] for a in e["sites"]} == {"Freepik": "productive", "Reddit": "unproductive"}
    # tester on the Rules page agrees: site first, browser rule only without an address
    t = lambda **kw: c.post("/api/rules/test", headers=A, json=kw).json()["rule"]
    assert t(app="msedge.exe", domain="reddit.com")["label"] == "unproductive"
    assert t(app="msedge.exe")["label"] == "neutral"
    c.delete(f"/api/rules/{rid}", headers=A)


def test_mac_installer_and_manifest_routes():
    # the installer is personalised like the Windows one
    plain = c.get("/install.sh").text
    assert "{{" not in plain and "SERVER_URL='http://testserver'" in plain and "AGENT_KEY=''" in plain
    keyed = c.get("/install.sh", params={"key": "agent"}, headers={"Host": "cyril.icestudios.in", "X-Forwarded-Proto": "https"}).text
    assert "SERVER_URL='https://cyril.icestudios.in'" in keyed and "AGENT_KEY='agent'" in keyed
    assert c.get("/install.sh", params={"key": "nope"}).status_code == 401
    assert c.get("/install.sh").headers["cache-control"] == "no-store" and plain.isascii()
    assert "launchctl" in plain
    assert "Nothing is left running" in c.get("/uninstall.sh").text
    # the agent runs as the logged-in user: the installer must never take its data folder (log, upload queue) away
    assert "chown -R" not in plain and '-user 0 ! -name updater.log -exec chown "$OWNER_UID"' in plain
    # install-info carries the Mac commands and which CPU builds are published
    i = c.get("/api/install-info", headers=A).json()
    assert i["mac_install"] == "curl -fsSL 'http://testserver/install.sh?key=agent' | sudo bash"
    assert i["mac_uninstall"] == "curl -fsSL 'http://testserver/uninstall.sh' | sudo bash"
    assert i["mac_published"] == {"arm64": False, "x86_64": False} and i["mac_builds"] == []
    # plain key=value manifest for the shell installer (no JSON parser on a fresh Mac)
    assert c.get("/api/agent/mac-manifest", params={"arch": "arm64"}).status_code == 404
    assert c.get("/api/agent/mac-manifest", params={"arch": "ppc"}).status_code == 400
    d = os.environ["CYRIL_DIST_DIR"]
    with open(os.path.join(d, "manifest-mac-arm64.json"), "wb") as f:
        f.write(b'\xef\xbb\xbf{"version": "0.3.0", "build": "abc1234", "url": "/dist/netmon-mac-arm64", "sha256": "ff00", "selftest": true}')
    open(os.path.join(d, "netmon-mac-arm64"), "wb").write(b"x")
    m = c.get("/api/agent/mac-manifest", params={"arch": "arm64"})
    assert m.text == "version=0.3.0\nbuild=abc1234\nurl=/dist/netmon-mac-arm64\nsha256=ff00\nselftest=1\n"
    i = c.get("/api/install-info", headers=A).json()
    assert i["mac_published"] == {"arm64": True, "x86_64": False}
    assert i["mac_builds"] == ["abc1234"]   # Macs are compared with this, not with the Windows build
    assert i["mac_build_by_arch"] == {"arm64": "abc1234", "x86_64": None}   # lets the page flag a build that lags
    os.remove(os.path.join(d, "manifest-mac-arm64.json")); os.remove(os.path.join(d, "netmon-mac-arm64"))


def test_ingest_keeps_the_batch_when_one_event_is_odd():
    """A NUL character, a lone surrogate or a non-finite time in one event must not cost a PC the whole batch."""
    now = time.time()
    ev = [{"ts": now, "dur": 10, "app": "code", "title": "ok"},
          {"ts": now + 10, "dur": 10, "app": "co\x00de", "title": "bad \ud83d title", "url": "https://x.example/\x00p"},
          {"ts": float("nan"), "dur": 10, "app": "code"},
          {"ts": now + 20, "dur": 10, "app": "code", "title": "after"}]
    body = json.dumps({"user": "odd", "device": "d", "events": ev}, allow_nan=True)
    r = c.post("/api/ingest", headers={**K, "Content-Type": "application/json"}, content=body)
    assert r.status_code == 200 and r.json()["stored"] == 3 and r.json()["skipped"] == 1
    titles = [e["title"] for e in c.get("/api/timeline", headers=A, params={"user": "odd"}).json()]
    assert "ok" in titles and "after" in titles and all("\x00" not in t for t in titles)


def test_installer_registers_the_recovery_check_and_uninstaller_removes_it():
    """A PC whose uploads fail for an hour fetches the newest agent without waiting for 03:00. The check runs as SYSTEM
    from the read-only config folder and reads the agent's health.json only as data."""
    ins, un = c.get("/install.ps1").text, c.get("/uninstall.ps1").text
    assert "NetMon Recovery Check" in ins and "recovery-check.ps1" in ins and "failing_since" in ins and "3600" in ins
    assert "NetMon Recovery Check" in un and "Cyril Recovery Check" in un      # a PC that was never moved over is cleaned too


# ------------------------------------------------------------------ sign-in gate
def test_pages_are_not_sent_to_anyone_signed_out():
    anon = TestClient(app)
    for path in ("/", "/employees", "/employee", "/day", "/web", "/alerts", "/install", "/screenshots", "/rules"):
        r = anon.get(path, follow_redirects=False)
        assert r.status_code == 302 and r.headers["location"].startswith("/login?next="), path
        assert "<html" not in r.text.lower()                           # not one byte of the interface
    r = anon.get("/day?user=a%20b&day=2025-01-02", follow_redirects=False)
    assert r.headers["location"] == "/login?next=%2Fday%3Fuser%3Da%2520b%26day%3D2025-01-02"
    assert "Sign in" in anon.get("/login").text
    assert anon.get("/static/index.html").status_code == 404           # page files are not in the public static folder
    assert anon.get("/static/day.html").status_code == 404


def test_session_cookie_signs_in_pages_and_images_but_never_writes():
    b = TestClient(app)
    assert b.post("/api/session", json={}).status_code == 401                       # needs the admin token
    assert b.post("/api/session", headers={"Authorization": "Bearer nope"}, json={}).status_code == 401
    r = b.post("/api/session", headers=A, json={"remember": True})
    ck = r.headers["set-cookie"].lower()
    assert "httponly" in ck and "samesite=lax" in ck and "max-age" in ck and "admin" not in ck   # token never in the cookie
    assert b.get("/", follow_redirects=False).status_code == 200
    assert b.get("/api/me").json() == {"ok": True, "superadmin": False}                                   # cookie is fine for GET
    assert b.post("/api/groups", json={"name": "x"}).status_code == 401              # ...but cannot change anything
    assert b.get("/login?next=/day", follow_redirects=False).headers["location"] == "/day"
    assert b.get("/login?next=//evil.example", follow_redirects=False).headers["location"] == "/"
    b.post("/api/logout")
    assert b.get("/", follow_redirects=False).status_code == 302


# ------------------------------------------------------------------ groups
def _post_events(user, device, ts, app="Photoshop.exe", dur=600):
    c.post("/api/ingest", headers=K, json={"user": user, "device": device, "events": [{"ts": ts, "dur": dur, "app": app}]})


def _local_ts(day, hh, mm=0):
    return time.mktime(time.strptime(f"{day} {hh:02d}:{mm:02d}", "%Y-%m-%d %H:%M"))


def test_groups_filter_reports_and_excluded_groups_drop_out_of_regular_reports():
    day = "2031-03-04"
    t = _local_ts(day, 11)
    for u in ("g_ann", "g_bob", "g_cat"):
        _post_events(u, "PC-" + u, t)
    bu = c.post("/api/groups", headers=A, json={"name": "Business Unit B"}).json()
    spare = c.post("/api/groups", headers=A, json={"name": "Not allocated", "excluded": True}).json()
    assert c.post("/api/groups", headers=A, json={"name": "business unit b"}).status_code == 409     # names are unique
    c.post("/api/users/group", headers=A, json={"users": ["g_bob"], "group_id": bu["id"]})
    c.post("/api/users/group", headers=A, json={"users": ["g_cat"], "group_id": spare["id"]})
    q = {"start": day, "end": day, "tz": 0}
    users = lambda **kw: set(c.get("/api/overview", headers=A, params={**q, **kw}).json()["by_user"])   # noqa: E731
    assert {"g_ann", "g_bob"} <= users() and "g_cat" not in users()                   # default view skips the excluded group
    assert "g_cat" in users(group="all")                                              # ...unless asked for everyone
    assert users(group=str(bu["id"])) == {"g_bob"}
    assert users(group=str(spare["id"])) == {"g_cat"}                                 # an excluded group can still be opened
    assert "g_ann" in users(group="none") and not {"g_bob", "g_cat"} & users(group="none")
    lst = {u["user"]: u for u in c.get("/api/users", headers=A).json()}
    assert lst["g_bob"]["group"] == "Business Unit B" and lst["g_cat"]["group_excluded"] == 1 and lst["g_ann"]["group"] is None
    gs = c.get("/api/groups", headers=A).json()
    assert {g["name"]: g["members"] for g in gs["groups"]}["Business Unit B"] == 1
    # deleting a group keeps the people, who simply become ungrouped (and visible in the normal view again)
    c.delete(f"/api/groups/{spare['id']}", headers=A)
    assert "g_cat" in users()
    c.post("/api/users/group", headers=A, json={"users": ["g_bob"], "group_id": None})
    assert "g_bob" in users(group="none")
    assert c.post("/api/users/group", headers=A, json={"users": ["g_bob"], "group_id": 9999}).status_code == 404


# ------------------------------------------------------------------ Work (9:30-20:30) vs All
def test_work_scope_trims_everything_to_the_working_window():
    day = "2031-04-05"
    # 09:00-10:00 (only 30 min counts), 12:00-12:10, 20:20-20:50 (only 10 min counts), 21:00-21:30 (outside)
    for hh, mm, dur in ((9, 0, 3600), (12, 0, 600), (20, 20, 1800), (21, 0, 1800)):
        _post_events("w_user", "PC-W", _local_ts(day, hh, mm), dur=dur)
    q = {"user": "w_user", "start": day, "end": day, "tz": 0}
    import cyril_server.app as srv
    off = -time.timezone + (3600 if time.localtime().tm_isdst > 0 else 0)            # this machine's UTC offset
    q["tz"] = off // 60
    allv = c.get("/api/employee", headers=A, params=q).json()
    work = c.get("/api/employee", headers=A, params={**q, "scope": "work"}).json()
    assert allv["seconds"]["productive"] == 3600 + 600 + 1800 + 1800
    assert work["seconds"]["productive"] == 1800 + 600 + 600 and work["scope"] == "work"
    hours = [sum(h.values()) for h in work["hourly"]]
    assert sum(hours[:9]) == 0 and sum(hours[21:]) == 0 and hours[9] == 1800 and hours[20] == 600
    rows = c.get("/api/slots", headers=A, params={**q, "slot": 0, "scope": "work"}).json()["rows"]
    assert sum(r["dur"] for r in rows) == 3000
    assert srv.WORK_START == 9.5 and srv.WORK_END == 20.5


# ------------------------------------------------------------------ thumbnails
def _jpeg(w=1600, h=1000):
    import io as _io
    from PIL import Image
    buf = _io.BytesIO()
    Image.new("RGB", (w, h), (30, 90, 160)).save(buf, "JPEG", quality=90)
    return buf.getvalue()


def test_thumbnails_are_built_on_the_server_and_cleaned_up():
    from PIL import Image
    import io as _io
    raw = _jpeg()
    r = c.post("/api/screenshot", headers=K, json={"user": "th_user", "device": "PC-T", "ts": 1_900_000_000.0, "app": "Photoshop.exe",
                                                  "title": "x", "image_b64": base64.b64encode(raw).decode()})
    sid = r.json()["id"]
    full = c.get(f"/api/screenshots/{sid}/image", headers=A)
    thumb = c.get(f"/api/screenshots/{sid}/thumb", headers=A)
    assert full.content == raw and "max-age" in full.headers["cache-control"]
    im = Image.open(_io.BytesIO(thumb.content))
    assert im.format == "JPEG" and im.width <= 360 and im.height <= 225 and len(thumb.content) < len(raw) / 5
    assert c.get(f"/api/screenshots/{sid}/thumb").status_code == 401
    # a screenshot stored before thumbnails existed gets one the first time it is asked for
    import cyril_server.app as srv
    path = srv._screenshot_path(sid)
    srv.store.objects.pop(srv._thumb_key(path))
    assert Image.open(_io.BytesIO(c.get(f"/api/screenshots/{sid}/thumb", headers=A).content)).width <= 360
    assert srv._thumb_key(path) in srv.store.objects
    c.post("/api/screenshots/delete", headers=A, json={"ids": [sid]})
    assert srv._thumb_key(path) not in srv.store.objects and path not in srv.store.objects
    assert c.get(f"/api/screenshots/{sid}/thumb", headers=A).status_code == 404


# ------------------------------------------------------------------ sealed uploads
def _agent_seal():
    import sys as _s
    _s.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "agent"))
    from cyril_agent.seal import make_sealer
    import cyril_server.app as srv
    return make_sealer(srv.opener.public_b64), srv


def test_sealed_events_and_screenshots_are_accepted_and_plain_ones_can_be_refused():
    seal, srv = _agent_seal()
    now = time.time()
    ev = {"ts": now, "dur": 30, "app": "Photoshop.exe", "title": "sealed-title"}
    r = c.post("/api/ingest", headers=K, json={"user": "sealu", "device": "PC-SEAL", "events": [seal(ev), seal({**ev, "ts": now + 40})]})
    assert r.status_code == 200 and r.json()["stored"] == 2
    assert "enc" in seal(ev) and "sealed-title" not in json.dumps(seal(ev))
    rows = c.get("/api/timeline", headers=A, params={"user": "sealu", "day": time.strftime("%Y-%m-%d")}).json()
    assert any(x["title"] == "sealed-title" for x in rows)
    # a damaged / foreign envelope is 400 (the agent then discards just that item); a bad event is still 422
    assert c.post("/api/ingest", headers=K, json={"user": "u", "device": "d", "events": [{"enc": {"v": 1, "k": "AAAA", "n": "AAAA", "c": "AAAA"}}]}).status_code == 400
    assert c.post("/api/ingest", headers=K, json={"user": "u", "device": "d", "events": [seal({"ts": 1, "dur": 99999})]}).status_code == 422
    # screenshots: who/when in the clear, the image/title/app inside the seal
    raw = _jpeg(800, 500)
    body = {"user": "sealu", "device": "PC-SEAL", "ts": now, **seal({"app": "Figma.exe", "title": "sealed-shot", "image_b64": base64.b64encode(raw).decode()})}
    assert "image_b64" not in body and "sealed-shot" not in json.dumps(body)
    sid = c.post("/api/screenshot", headers=K, json=body).json()["id"]
    assert c.get(f"/api/screenshots/{sid}/image", headers=A).content == raw
    shot = [x for x in c.get("/api/screenshots", headers=A, params={"user": "sealu", "start": now - 5, "end": now + 5}).json() if x["id"] == sid][0]
    assert shot["title"] == "sealed-shot" and shot["app"] == "Figma.exe"
    # old agents (plain) still work until the admin sets CYRIL_REQUIRE_SEALED
    assert c.post("/api/ingest", headers=K, json={"user": "u", "device": "d", "events": [ev]}).status_code == 200
    srv.REQUIRE_SEALED = True
    try:
        assert c.post("/api/ingest", headers=K, json={"user": "u", "device": "d", "events": [ev]}).status_code == 403
        assert c.post("/api/ingest", headers=K, json={"user": "u", "device": "d", "events": [seal(ev)]}).status_code == 200
    finally:
        srv.REQUIRE_SEALED = False


def test_installers_carry_only_the_public_key_and_poll_lists_oms_origins():
    import cyril_server.app as srv
    ps = c.get("/install.ps1", params={"key": "agent"}).text
    sh = c.get("/install.sh", params={"key": "agent"}).text
    assert srv.opener.public_b64 in ps and srv.opener.public_b64 in sh and "{{" not in ps + sh
    key_file = open(os.path.join(os.path.dirname(os.environ["CYRIL_DB"]), "payload.key")).read().strip()
    assert key_file not in ps + sh                                    # the private key never leaves the server
    assert srv.OMS_ORIGINS == ["https://office.icestudios.in"]         # the company OMS is allowed with no setting
    saved = srv.OMS_ORIGINS[:]
    srv.OMS_ORIGINS[:] = ["https://oms.example.com"]
    try:
        assert c.get("/api/agent/poll", params={"device": "PC-OMS"}, headers=K).json()["config"]["oms_origins"] == ["https://oms.example.com"]
    finally:
        srv.OMS_ORIGINS[:] = saved


def test_remote_uninstall_round_trip():
    # A device must exist (have reported) before it can be ordered removed.
    c.post("/api/ingest", headers=K, json={"user": "rmuser", "device": "PC-RM",
            "events": [{"ts": time.time(), "dur": 60, "app": "code", "title": "x"}]})
    assert c.post("/api/devices/remove", json={"device": "PC-RM"}).status_code == 401      # needs admin
    assert c.post("/api/devices/remove", headers=A, json={"device": "NOPE"}).status_code == 404
    assert c.get("/api/devices/remove/PC-RM", headers=A).json()["status"] == "none"

    # Order it. The agent is given a durable uninstall command on EVERY poll (unlike the TTL'd screenshot command),
    # so a machine that was offline still picks it up when it comes back.
    assert c.post("/api/devices/remove", headers=A, json={"device": "PC-RM"}).json()["status"] == "pending"
    assert c.get("/api/devices/remove/PC-RM", headers=A).json()["status"] == "pending"
    assert c.get("/api/agent/poll", params={"device": "PC-OTHER2"}, headers=K).json()["commands"] == []
    for _ in range(2):   # appears again and again, not consumed-once
        assert {"id": 0, "kind": "uninstall"} in c.get("/api/agent/poll", params={"device": "PC-RM"}, headers=K).json()["commands"]
    # Plaintext endpoint the privileged (SYSTEM / root) teardown task reads.
    assert c.get("/api/agent/removal", params={"device": "PC-RM"}, headers=K).status_code == 200
    assert "remove=1" in c.get("/api/agent/removal", params={"device": "PC-RM"}, headers=K).text
    assert c.get("/api/agent/removal", params={"device": "PC-RM"}).status_code == 401       # agent key required

    # The Install page surfaces the order per machine.
    dev = [x for x in c.get("/api/devices", headers=A).json() if x["device"] == "PC-RM"][0]
    assert dev["removal"]["status"] == "pending"

    # Agent reports it flushed and went quiet -> removing; privileged task reports teardown done -> removed.
    assert c.post("/api/agent/removal-state", headers=K, json={"device": "PC-RM", "state": "removing"}).json()["status"] == "removing"
    assert c.get("/api/devices/remove/PC-RM", headers=A).json()["status"] == "removing"
    assert "remove=1" in c.get("/api/agent/removal", params={"device": "PC-RM"}, headers=K).text   # still removing
    assert c.post("/api/agent/removal-state", headers=K, json={"device": "PC-RM", "state": "removed"}).json()["status"] == "removed"
    done = c.get("/api/devices/remove/PC-RM", headers=A).json()
    assert done["status"] == "removed" and done["removed"]

    # Once removed: no more uninstall command, plaintext says remove=0, and it cannot be canceled.
    assert {"id": 0, "kind": "uninstall"} not in c.get("/api/agent/poll", params={"device": "PC-RM"}, headers=K).json()["commands"]
    assert "remove=0" in c.get("/api/agent/removal", params={"device": "PC-RM"}, headers=K).text
    assert c.post("/api/devices/remove/cancel", headers=A, json={"device": "PC-RM"}).status_code == 409
    # Ordering again is a no-op (already gone); history (the event) was never touched.
    assert c.post("/api/devices/remove", headers=A, json={"device": "PC-RM"}).json()["status"] == "removed"
    assert c.get("/api/summary", headers=A, params={"user": "rmuser", "days": 1}).status_code == 200


def test_remote_uninstall_cancel_and_cleanup():
    c.post("/api/ingest", headers=K, json={"user": "rmuser2", "device": "PC-RM2",
            "events": [{"ts": time.time(), "dur": 60, "app": "code", "title": "x"}]})
    assert c.post("/api/devices/remove", headers=A, json={"device": "PC-RM2"}).json()["status"] == "pending"
    assert {"id": 0, "kind": "uninstall"} in c.get("/api/agent/poll", params={"device": "PC-RM2"}, headers=K).json()["commands"]
    # Cancel while pending -> the order is called off and the agent stops being told to uninstall.
    assert c.post("/api/devices/remove/cancel", headers=A, json={"device": "PC-RM2"}).json()["status"] == "canceled"
    assert {"id": 0, "kind": "uninstall"} not in c.get("/api/agent/poll", params={"device": "PC-RM2"}, headers=K).json()["commands"]
    assert "remove=0" in c.get("/api/agent/removal", params={"device": "PC-RM2"}, headers=K).text
    # A late "removed" report on a canceled order must not resurrect it.
    c.post("/api/agent/removal-state", headers=K, json={"device": "PC-RM2", "state": "removed"})
    assert c.get("/api/devices/remove/PC-RM2", headers=A).json()["status"] == "canceled"
    # Cancelling when nothing is ordered is a 404.
    assert c.post("/api/devices/remove/cancel", headers=A, json={"device": "PC-NEVER"}).status_code == 404

    # Deleting the employee clears the removal record along with the device's other state.
    c.post("/api/users/delete", headers=A, json={"user": "rmuser2"})
    assert c.get("/api/devices/remove/PC-RM2", headers=A).json()["status"] == "none"


def test_served_scripts_carry_remote_uninstall_logic():
    # The privileged teardown rides on scripts the server fills in and serves. Guard that the removal check and the
    # completion report survive edits to the installers.
    ps = c.get("/install.ps1", params={"key": "agent"}).text
    assert "/api/agent/removal" in ps and "/api/agent/removal-state" in ps and "/uninstall.ps1" in ps
    sh = c.get("/install.sh", params={"key": "agent"}).text
    assert "/api/agent/removal" in sh and "/api/agent/removal-state" in sh and "/uninstall.sh" in sh


def test_backup_signin_for_the_oms():
    """An employee clicked "Sign in" on the agent's local page while the OMS was down. The OMS back end reads it."""
    import time as _t
    from cyril_server import app as appmod
    appmod.OMS_TOKEN = "omstok"
    O = {"Authorization": "Bearer omstok"}
    now = _t.time()
    body = {"user": "signer", "device": "PC-S1", "date": "2026-12-08", "ts": now - 600, "tz": "+05:30", "sent_at": now - 30}
    assert c.post("/api/agent/signin", json=body).status_code == 401                   # agents only
    assert c.post("/api/agent/signin", headers=K, json=body).status_code == 200
    assert c.post("/api/agent/signin", headers=K, json={**body, "date": "8/12/2026"}).status_code == 422
    # a later click (another PC, a resend) never moves the earliest one; an earlier one does
    c.post("/api/agent/signin", headers=K, json={**body, "device": "PC-S2", "ts": now - 60})
    r = c.get("/api/oms/signin", headers=O, params={"user": "signer", "date": "2026-12-08"}).json()
    assert r["found"] and r["device"] == "PC-S1" and abs(r["time"] - (now - 600)) < 0.01 and r["tz"] == "+05:30"
    assert 25 <= r["clock_skew_seconds"] <= 40 and r["iso"].endswith("+05:30")
    c.post("/api/agent/signin", headers=K, json={**body, "device": "PC-S3", "ts": now - 900})
    assert c.get("/api/oms/signin", headers=O, params={"user": "signer", "date": "2026-12-08"}).json()["device"] == "PC-S3"
    # none that day / the whole day / who may ask
    assert c.get("/api/oms/signin", headers=O, params={"user": "signer", "date": "2026-12-09"}).json() == \
        {"found": False, "user": "signer", "date": "2026-12-09"}
    assert [s["user"] for s in c.get("/api/oms/signin", headers=O, params={"date": "2026-12-08"}).json()["signins"]] == ["signer"]
    assert c.get("/api/oms/signin", headers=A, params={"date": "2026-12-08"}).status_code == 200
    assert c.get("/api/oms/signin", headers=K, params={"date": "2026-12-08"}).status_code == 401
    assert c.get("/api/oms/signin", params={"date": "2026-12-08"}).status_code == 401
    appmod.OMS_TOKEN = ""
    assert c.get("/api/oms/signin", headers=O, params={"date": "2026-12-08"}).status_code == 401  # unset = closed
