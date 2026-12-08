"""Backup sign-in: when the OMS (or Cloudflare, or the Cyril server) is down, an employee opens
http://127.0.0.1:7077/signin on their own PC and clicks "Sign in". Only the time of that click is kept.

The first click of each local day counts; later clicks change nothing. The day is kept on disk next to the event queue
(so it survives a restart or reboot) until the Cyril server has it, then for a few weeks more so the OMS can still read
it through the OMS Ping. The OMS checks it when it next checks for NetMon and, if one exists for that date, uses this
time instead of the time of its own sign-in."""
import json
import os
import threading
import time
from datetime import datetime

KEEP_DAYS = 45


def local_day(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d")


def tz_offset(ts: float) -> str:
    """"+05:30" for that moment on this PC."""
    off = datetime.fromtimestamp(ts).astimezone().utcoffset()
    mins = int(off.total_seconds() // 60) if off is not None else 0
    sign = "+" if mins >= 0 else "-"
    return f"{sign}{abs(mins) // 60:02d}:{abs(mins) % 60:02d}"


def public(day: str, e: dict | None) -> dict | None:
    """What the OMS Ping and the page show for one day."""
    if not e:
        return None
    return {"date": day, "time": e["ts"], "local": datetime.fromtimestamp(e["ts"]).strftime("%H:%M:%S"),
            "tz": e.get("tz", ""), "synced": bool(e.get("sent"))}


class SigninBook:
    """signin.json: {"days": {"2026-12-08": {"ts": 1765170000.0, "tz": "+05:30", "sent": false}}}"""

    def __init__(self, path: str):
        self.path = path
        self._lock = threading.Lock()

    def _load(self) -> dict:
        try:
            with open(self.path, encoding="utf-8") as f:
                d = json.load(f)
            days = d.get("days") if isinstance(d, dict) else None
            return {k: v for k, v in (days or {}).items() if isinstance(v, dict) and isinstance(v.get("ts"), (int, float))}
        except (OSError, ValueError):
            return {}

    def _save(self, days: dict) -> None:
        keep = sorted(days)[-KEEP_DAYS:]
        # an unsent day is never dropped, however old: it is the only copy until the server has it
        days = {k: v for k, v in days.items() if k in keep or not v.get("sent")}
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"days": days}, f)
        os.replace(tmp, self.path)

    def record(self, now: float | None = None) -> tuple[dict, bool]:
        """Sign in now. Returns (that day's sign-in, True if this click created it)."""
        now = time.time() if now is None else now
        day = local_day(now)
        with self._lock:
            days = self._load()
            if day in days:
                return public(day, days[day]), False
            days[day] = {"ts": round(now, 3), "tz": tz_offset(now), "sent": False}
            self._save(days)
            return public(day, days[day]), True

    def get(self, day: str | None = None) -> dict | None:
        day = day or local_day(time.time())
        with self._lock:
            return public(day, self._load().get(day))

    def unsent(self) -> list[dict]:
        with self._lock:
            return [{"date": k, "ts": v["ts"], "tz": v.get("tz", "")} for k, v in sorted(self._load().items())
                    if not v.get("sent")]

    def mark_sent(self, day: str) -> None:
        with self._lock:
            days = self._load()
            if day in days:
                days[day]["sent"] = True
                self._save(days)
