"""Agadir (GMAD) big-aircraft alerts from the AeroDataBox airport schedule.

Why: free ADS-B feeds have no ground coverage at Agadir, so this uses the airport
arrivals/departures schedule instead (includes aircraft model + registration).

GitHub runs scheduled workflows irregularly (sometimes only 2-4 times a day), so
every run alerts on ALL big jets in the next ~24 h ("early" alert), and sends a
second "soon" reminder if a run happens within LEAD_MIN of the flight.

Quota friendly: the schedule (two 12 h windows = 24 h) is fetched at most every
REFRESH_HOURS and never more than MAX_CALLS_MONTH API calls per month.
"""
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import requests

from monitor import load_env, notify

AIRPORT = "GMAD"
TZ = ZoneInfo("Africa/Casablanca")
HOST = "aerodatabox.p.rapidapi.com"
BIG_RE = re.compile(
    r"(boeing|b)[ -]?(747|757|767|777|787)|(airbus|a)[ -]?(300|310|330|340|350|380)"
    r"|a3(30|40|50|80)|ilyushin|il-?76|il-?96|antonov|an-?124|an-?225|md-?11|dc-?10"
    r"|c-?17|c-?5|a400|c-?130|globemaster|hercules",
    re.I,
)
# If the schedule has no aircraft model, a flight to/from these ICAO regions is
# long-haul from Agadir and almost always a wide-body (Middle East, East/South
# Africa, Asia, the Americas, Russia).
LONG_HAUL_PREFIXES = tuple("OHFVZRWYKCMTSUP")


def is_big(f):
    if BIG_RE.search(f.get("model") or ""):
        return True
    model_unknown = not (f.get("model") or "").strip()
    return model_unknown and (f.get("other_icao") or "").upper().startswith(LONG_HAUL_PREFIXES)


def parse_time(t):
    """AeroDataBox time block -> aware datetime (UTC) or None."""
    if not t:
        return None
    s = t.get("utc") if isinstance(t, dict) else None
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(timezone.utc)
    except ValueError:
        return None


def fetch_schedule(key, start):
    """One 12 h window (API maximum) starting at `start` (aware datetime)."""
    start = start.astimezone(TZ)
    end = start + timedelta(hours=11, minutes=59)
    fmt = "%Y-%m-%dT%H:%M"
    url = f"https://{HOST}/flights/airports/icao/{AIRPORT}/{start.strftime(fmt)}/{end.strftime(fmt)}"
    r = requests.get(
        url,
        headers={"X-RapidAPI-Key": key, "X-RapidAPI-Host": HOST},
        params={
            "direction": "Both", "withLeg": "false", "withCancelled": "false",
            "withCodeshared": "false", "withCargo": "true", "withPrivate": "true",
            "withLocation": "false",
        },
        timeout=30,
    )
    r.raise_for_status()
    return r.json()


def flatten(data):
    """-> list of dicts: id, kind, time(iso), model, reg, number, airline, other, status."""
    out = []
    for kind, label in (("arrivals", "LANDING"), ("departures", "TAKING OFF")):
        for f in data.get(kind) or []:
            mv = f.get("movement") or {}
            t = (parse_time(mv.get("runwayTime")) or parse_time(mv.get("revisedTime"))
                 or parse_time(mv.get("predictedTime")) or parse_time(mv.get("scheduledTime")))
            if not t:
                continue
            ac = f.get("aircraft") or {}
            number = (f.get("number") or f.get("callSign") or "?").strip()
            sched = parse_time(mv.get("scheduledTime")) or t
            local = ""
            for k in ("runwayTime", "revisedTime", "predictedTime", "scheduledTime"):
                loc = (mv.get(k) or {}).get("local") if isinstance(mv.get(k), dict) else None
                if loc:
                    local = loc[11:16]  # "2026-12-09 01:40+00:00" -> "01:40"
                    break
            out.append({
                "id": f"{number}|{label}|{sched.date()}",
                "label": label,
                "time": t.isoformat(),
                "local": local,
                "other_icao": (mv.get("airport") or {}).get("icao") or "",
                "model": ac.get("model") or "",
                "reg": ac.get("reg") or "?",
                "number": number,
                "airline": (f.get("airline") or {}).get("name") or "?",
                "other": (mv.get("airport") or {}).get("name") or "?",
                "status": f.get("status") or "?",
                "cargo": bool(f.get("isCargo")),
            })
    return out


def main():
    load_env()
    key = (os.getenv("RAPIDAPI_KEY") or "").strip()
    if not key:
        print("RAPIDAPI_KEY not set - nothing to do.")
        return 0
    state_file = os.getenv("STATE_FILE", "schedule_state.json")
    refresh_h = float(os.getenv("REFRESH_HOURS", "4"))
    windows = int(os.getenv("WINDOWS", "2"))              # 12 h windows per fetch
    max_calls = int(os.getenv("MAX_CALLS_MONTH", "150"))  # free plan: 400 units/month
    lead = timedelta(minutes=int(os.getenv("LEAD_MIN", "90")))
    past = timedelta(minutes=int(os.getenv("PAST_MIN", "30")))
    all_aircraft = os.getenv("ALL_AIRCRAFT") == "1"
    now = datetime.now(timezone.utc)
    month = now.strftime("%Y-%m")

    state = {"fetched_at": None, "flights": [], "alerted": [], "calls": {}}
    if os.path.exists(state_file):
        try:
            state.update(json.load(open(state_file)))
        except Exception:
            pass
    state.setdefault("calls", {})

    fetched = state["fetched_at"] and datetime.fromisoformat(state["fetched_at"])
    used = state["calls"].get(month, 0)
    state.setdefault("warned", {})

    def warn_once(kind, period, text):
        """Telegram warning at most once per `period` (e.g. the day or month)."""
        print(f"[warn] {text}")
        if state["warned"].get(kind) != period:
            state["warned"][kind] = period
            notify(f"⚠️ Agadir watcher problem\n{text}")

    last_fail = state.get("last_fail") and datetime.fromisoformat(state["last_fail"])
    backoff = last_fail and now - last_fail < timedelta(minutes=30)
    if (not fetched or now - fetched > timedelta(hours=refresh_h)) and not backoff:
        n = min(windows, max(0, max_calls - used))
        if n == 0:
            warn_once("budget", month,
                      f"Monthly API limit reached ({used}/{max_calls} calls). "
                      "Alerts use the last schedule until the 1st of next month.")
        flights, ok, errors = {}, False, []
        for i in range(n):
            try:
                state["calls"][month] = state["calls"].get(month, 0) + 1  # failed calls may cost too
                data = fetch_schedule(key, now - timedelta(hours=1) + timedelta(hours=12) * i)
                for f in flatten(data):
                    flights[f["id"]] = f
                ok = True
            except Exception as e:
                code = getattr(getattr(e, "response", None), "status_code", None)
                errors.append(f"HTTP {code}" if code else type(e).__name__)
                print(f"[warn] schedule fetch {i + 1} failed: {e}")
        if errors and not ok:
            state["last_fail"] = now.isoformat()  # retry in 30 min, not every run
            hint = (" - the free API limit is probably used up." if "HTTP 429" in errors
                    else " - check the RapidAPI key/subscription." if {"HTTP 401", "HTTP 403"} & set(errors)
                    else "")
            age = f"{int((now - fetched).total_seconds() // 3600)} h old" if fetched else "missing"
            warn_once("fetch", now.strftime("%Y-%m-%d"),
                      f"Couldn't fetch the Agadir schedule ({', '.join(errors)}){hint}\n"
                      f"Using old data ({age}). Retrying every 30 min.")
        elif state["calls"].get(month, 0) >= int(max_calls * 0.8):
            warn_once("budget80", month,
                      f"API calls this month: {state['calls'][month]}/{max_calls} (80% used).")
        if ok:
            state.pop("last_fail", None)
            state["flights"] = list(flights.values())
            state["fetched_at"] = now.isoformat()
            print(f"Fetched schedule: {len(flights)} flights in next {12 * n} h "
                  f"(API calls this month: {state['calls'][month]}/{max_calls})")
            for f in state["flights"]:
                if is_big(f):
                    print(f"  big: {f['label']} {f['local']} {f['number']} {f['model'] or '?'} {f['other']}")

    # Daily heartbeat so you can see the watcher is alive.
    hb_hour = int(os.getenv("HEARTBEAT_HOUR_UTC", "8"))
    today = now.strftime("%Y-%m-%d")
    if now.hour >= hb_hour and state.get("heartbeat") != today:
        state["heartbeat"] = today
        upcoming = [f for f in state["flights"]
                    if is_big(f) and datetime.fromisoformat(f["time"]) >= now]
        lines = [f"- {f['label'].lower()} {f['local']} {f['number']} {f['model'] or '?'}"
                 for f in sorted(upcoming, key=lambda x: x["time"])]
        fetched_at = state["fetched_at"] and datetime.fromisoformat(state["fetched_at"])
        age = f"{int((now - fetched_at).total_seconds() // 3600)} h ago" if fetched_at else "never"
        notify(
            "✅ Agadir watcher is running.\n"
            f"Schedule checked {age}: {len(state['flights'])} flights, "
            f"API calls this month: {state['calls'].get(month, 0)}\n"
            + ("Big jets coming:\n" + "\n".join(lines) if lines else "No big jets in the schedule right now.")
        )

    alerted = set(state["alerted"])
    for f in state["flights"]:
        if f["id"] in alerted:  # alerted by the old version of this script
            continue
        if not (all_aircraft or is_big(f)):
            continue
        t = datetime.fromisoformat(f["time"])
        delta = t - now
        if delta < -past:
            continue
        soon = delta <= lead
        early_key, soon_key = f["id"] + "|early", f["id"] + "|soon"
        if soon and soon_key in alerted:
            continue
        if not soon and early_key in alerted:
            continue
        reminder = "REMINDER: " if soon and early_key in alerted else ""
        # first alert (any time ahead) or the "soon" reminder
        state["alerted"] += [early_key, soon_key] if soon else [early_key]
        alerted.update([early_key, soon_key] if soon else [early_key])
        mins = int(delta.total_seconds() / 60)
        if mins < 0:
            when = f"{-mins} min ago"
        elif mins < 90:
            when = f"in ~{mins} min"
        else:
            when = f"in ~{mins // 60} h {mins % 60:02d} min"
        place = "From" if f["label"] == "LANDING" else "To"
        local = f.get("local") or f"{t.astimezone(TZ):%H:%M}"
        model = f["model"] or "unknown type (long-haul flight)"
        notify(
            f"{reminder}{'AIRCRAFT' if all_aircraft else 'BIG AIRCRAFT'} {f['label']} {when} "
            f"({local} local)\n"
            f"Aircraft: {model}  Reg: {f['reg']}\n"
            f"Flight: {f['number']} ({f['airline']}){' CARGO' if f['cargo'] else ''}\n"
            f"{place}: {f['other']}  Status: {f['status']}"
        )

    state["alerted"] = state["alerted"][-1000:]
    json.dump(state, open(state_file, "w"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
