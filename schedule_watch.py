"""Agadir (GMAD) big-aircraft alerts from the AeroDataBox airport schedule.

Why: free ADS-B feeds have no ground coverage at Agadir, so this uses the airport
arrivals/departures schedule instead (includes aircraft model + registration).

Quota friendly: the schedule is fetched only every REFRESH_HOURS (default 6) and
cached in STATE_FILE; the script itself can run every few minutes at no API cost.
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


def fetch_schedule(key, now):
    start = now.astimezone(TZ) - timedelta(hours=1)
    end = start + timedelta(hours=11, minutes=59)  # API max window is 12 h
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
            out.append({
                "id": f"{number}|{label}|{t.date()}",
                "label": label,
                "time": t.isoformat(),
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
    refresh_h = float(os.getenv("REFRESH_HOURS", "6"))
    lead = timedelta(minutes=int(os.getenv("LEAD_MIN", "90")))
    past_min = int(os.getenv("PAST_MIN", "20"))  # also report flights that already landed/left
    all_aircraft = os.getenv("ALL_AIRCRAFT") == "1"
    now = datetime.now(timezone.utc)

    state = {"fetched_at": None, "flights": [], "alerted": []}
    if os.path.exists(state_file):
        try:
            state.update(json.load(open(state_file)))
        except Exception:
            pass

    fetched = state["fetched_at"] and datetime.fromisoformat(state["fetched_at"])
    if not fetched or now - fetched > timedelta(hours=refresh_h):
        try:
            state["flights"] = flatten(fetch_schedule(key, now))
            state["fetched_at"] = now.isoformat()
            print(f"Fetched schedule: {len(state['flights'])} flights")
        except Exception as e:
            print(f"[warn] schedule fetch failed: {e}")  # keep old data, retry next run

    for f in state["flights"]:
        if f["id"] in state["alerted"]:
            continue
        if not (all_aircraft or BIG_RE.search(f["model"])):
            continue
        t = datetime.fromisoformat(f["time"])
        if not (-timedelta(minutes=past_min) <= t - now <= lead):
            continue
        state["alerted"].append(f["id"])
        mins = int((t - now).total_seconds() / 60)
        when = f"in ~{mins} min" if mins >= 0 else f"{-mins} min ago"
        place = "from" if f["label"] == "LANDING" else "to"
        notify(
            f"{'AIRCRAFT' if all_aircraft else 'BIG AIRCRAFT'} {f['label']} {when} ({t.astimezone(TZ):%H:%M} local)\n"
            f"Aircraft: {f['model'] or '?'}  Reg: {f['reg']}\n"
            f"Flight: {f['number']} ({f['airline']}){' CARGO' if f['cargo'] else ''}\n"
            f"{place.capitalize()}: {f['other']}  Status: {f['status']}"
        )

    state["alerted"] = state["alerted"][-500:]
    json.dump(state, open(state_file, "w"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
