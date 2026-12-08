"""Backup sign-in: the book on disk, and the local page that writes it."""
import http.client
import json
import threading
from datetime import datetime
from http.server import HTTPServer

import pytest

from cyril_agent import main as m
from cyril_agent.signin import SigninBook, local_day


def test_first_click_of_the_day_counts(tmp_path):
    b = SigninBook(str(tmp_path / "signin.json"))
    t = datetime(2026, 12, 8, 9, 31, 5).timestamp()
    e, new = b.record(t)
    assert new and e["date"] == "2026-12-08" and e["local"] == "09:31:05" and not e["synced"]
    e2, new2 = b.record(t + 3600)
    assert not new2 and e2["time"] == e["time"]
    assert b.get("2026-12-08")["time"] == e["time"] and b.get("2026-12-09") is None
    # survives a restart, and is sent once
    b = SigninBook(str(tmp_path / "signin.json"))
    assert [u["date"] for u in b.unsent()] == ["2026-12-08"]
    b.mark_sent("2026-12-08")
    assert b.unsent() == [] and b.get("2026-12-08")["synced"]
    assert b.record(datetime(2026, 12, 9, 9, 0).timestamp())[1]


def test_old_days_are_trimmed_but_never_unsent_ones(tmp_path):
    b = SigninBook(str(tmp_path / "signin.json"))
    first = datetime(2026, 1, 1, 9).timestamp()
    b.record(first)                                   # never sent: must survive
    for d in range(1, 60):
        b.record(first + d * 86400)
        b.mark_sent(local_day(first + d * 86400))
    days = json.load(open(tmp_path / "signin.json"))["days"]
    assert "2026-01-01" in days and len(days) <= 46


def test_a_corrupt_file_does_not_break_sign_in(tmp_path):
    p = tmp_path / "signin.json"
    p.write_text("{not json")
    assert SigninBook(str(p)).record()[1]


@pytest.fixture
def door(tmp_path):
    srv = HTTPServer(("127.0.0.1", 0), m.LocalDoor)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    m.OMS_ORIGINS.clear()
    m.OMS_ORIGINS.add("https://oms.example.com")
    m.IDENT.update(user="priya", device="DEV-1")
    m.SIGNINS = SigninBook(str(tmp_path / "signin.json"))
    yield srv.server_address[1]
    srv.shutdown()
    m.SIGNINS = None


def call(port, method, path, headers=None, body=None):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    c.request(method, path, body=body, headers=headers or {})
    r = c.getresponse()
    return r.status, {k.lower(): v for k, v in r.getheaders()}, r.read()


def test_page_click_and_ping(door):
    own = f"http://127.0.0.1:{door}"
    st, h, page = call(door, "GET", "/signin")
    assert st == 200 and b"<button" in page and b"priya" in page and h["x-frame-options"] == "DENY"
    # the ping says no sign-in yet
    body = json.loads(call(door, "GET", "/oms/ping", {"Origin": "https://oms.example.com"})[2])
    assert body["signin"] is None
    form = {"Content-Type": "application/x-www-form-urlencoded"}
    st, h, _ = call(door, "POST", "/signin", {**form, "Origin": own}, "")
    assert st == 303 and h["location"] == "/signin"
    st, _, page = call(door, "GET", "/signin")
    assert b"Signed in today at" in page and b"<button" not in page
    s = json.loads(call(door, "GET", "/oms/ping", {"Origin": "https://oms.example.com"})[2])["signin"]
    assert s["date"] == local_day(s["time"]) and s["synced"] is False
    # the same for a named date; another date has none; other websites still learn nothing
    assert json.loads(call(door, "GET", f"/oms/ping?date={s['date']}")[2])["signin"]["time"] == s["time"]
    assert json.loads(call(door, "GET", "/oms/ping?date=2001-01-01")[2])["signin"] is None
    assert json.loads(call(door, "GET", "/oms/ping", {"Origin": "https://evil.example"})[2]) == {"ok": True, "app": "NetMon"}


def test_no_website_can_sign_anyone_in(door):
    form = {"Content-Type": "application/x-www-form-urlencoded"}
    for h in ({**form, "Origin": "https://evil.example"}, {**form, "Origin": "https://oms.example.com"}, form,
              {**form, "Origin": "null"}):
        assert call(door, "POST", "/signin", h, "")[0] == 403
    assert call(door, "POST", "/signin", {**form, "Origin": f"http://127.0.0.1:{door}", "Host": "evil.example"}, "")[0] == 403
    assert m.SIGNINS.get() is None


def test_send_signins_marks_only_what_the_server_took(door, monkeypatch):
    m.SIGNINS.record()
    sent = []
    monkeypatch.setattr(m, "_post", lambda server, path, key, pl: sent.append((path, pl)) or False)
    assert m.send_signins("http://s", "k", "priya", "DEV-1") == 0 and len(m.SIGNINS.unsent()) == 1
    monkeypatch.setattr(m, "_post", lambda server, path, key, pl: sent.append((path, pl)) or True)
    assert m.send_signins("http://s", "k", "priya", "DEV-1") == 1 and m.SIGNINS.unsent() == []
    path, pl = sent[-1]
    assert path == "/api/agent/signin" and pl["user"] == "priya" and pl["device"] == "DEV-1" and pl["ts"] and pl["sent_at"]
