"""Agadir (AGA / GMAD) big-aircraft watcher.

Polls two free, unfiltered ADS-B APIs (adsb.lol + airplanes.live), detects big
aircraft landing / taking off near the airport, and notifies via Telegram
(and the console). No API key needed for the data.
"""
import json
import os
import sys
import time

import requests

# ---- config (override in .env) -------------------------------------------
LAT, LON = 30.3250, -9.4131          # Agadir Al Massira
RADIUS_NM = float(os.getenv("RADIUS_NM", "12"))
POLL_SECONDS = int(os.getenv("POLL_SECONDS", "8"))
LOW_ALT_FT = 5000                    # only care about aircraft below this
COOLDOWN_S = 30 * 60                 # don't re-alert same aircraft within 30 min

BIG_TYPES = {
    # Boeing
    "B741", "B742", "B743", "B744", "B748", "B752", "B753", "B762", "B763", "B764",
    "B772", "B773", "B77L", "B77W", "B778", "B779", "B788", "B789", "B78X",
    # Airbus
    "A306", "A310", "A332", "A333", "A337", "A338", "A339", "A342", "A343", "A345",
    "A346", "A359", "A35K", "A388", "A3ST", "A124", "A225",
    # Others / cargo / military
    "DC10", "MD11", "IL76", "IL96", "C17", "C5M", "A400", "C130", "C30J", "K35R",
    "KC10", "E3TF", "B703", "B462",
}
SOURCES = [
    "https://api.adsb.lol/v2/point/{lat}/{lon}/{r}",
    "https://opendata.adsb.fi/api/v3/lat/{lat}/lon/{lon}/dist/{r}",
]


def load_env(path=".env"):
    if not os.path.exists(path):
        return
    for line in open(path, encoding="utf-8"):
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip())


def fetch():
    """Merge aircraft from all sources, keyed by ICAO hex."""
    merged = {}
    for url in SOURCES:
        try:
            r = requests.get(url.format(lat=LAT, lon=LON, r=RADIUS_NM), timeout=10)
            r.raise_for_status()
            j = r.json()
            for ac in j.get("ac") or j.get("aircraft") or []:
                merged.setdefault(ac["hex"].lower(), ac)
        except Exception as e:
            print(f"[warn] {url.split('/')[2]}: {e}")
    return merged.values()


def is_big(ac):
    if os.getenv("ALL_AIRCRAFT") == "1":  # test mode: alert on every aircraft
        return True
    return ac.get("t") in BIG_TYPES or ac.get("category") == "A5"


def classify(ac):
    alt = ac.get("alt_baro")
    gs = ac.get("gs") or 0
    rate = ac.get("baro_rate")
    if alt == "ground":
        return "ON GROUND (landed / about to depart)" if gs < 5 else "ON RUNWAY / MOVING ON GROUND"
    if not isinstance(alt, (int, float)) or alt > LOW_ALT_FT:
        return None
    if rate is not None and rate < -200:
        return "LANDING"
    if rate is not None and rate > 200:
        return "TAKING OFF"
    return "NEAR AIRPORT (low altitude)"


def notify(text):
    print(text, flush=True)
    token = (os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()
    chat = (os.getenv("TELEGRAM_CHAT_ID") or "").strip()
    if token and chat:
        try:
            r = requests.post(
                f"https://api.telegram.org/bot{token}/sendMessage",
                data={"chat_id": chat, "text": text, "disable_web_page_preview": "true"},
                timeout=10,
            )
            if r.status_code != 200:
                print(f"[warn] telegram HTTP {r.status_code}: {r.text[:200]}")
        except Exception as e:
            print(f"[warn] telegram: {type(e).__name__}")
    else:
        print("[warn] telegram not configured (missing token or chat id)")
    try:
        import winsound
        winsound.Beep(1000, 400)
    except Exception:
        pass


def main():
    load_env()
    run_seconds = int(os.getenv("RUN_SECONDS", "0"))  # 0 = run forever (PC mode)
    state_file = os.getenv("STATE_FILE", "")
    last_alert = {}
    if state_file and os.path.exists(state_file):
        try:
            last_alert = json.load(open(state_file))
        except Exception:
            pass
    if not run_seconds:
        notify("Agadir plane watcher started.")
    deadline = time.time() + run_seconds
    while True:
        now = time.time()
        if run_seconds and now >= deadline:
            break
        for ac in fetch():
            if not is_big(ac):
                continue
            status = classify(ac)
            if not status:
                continue
            hx = ac["hex"].lower()
            if now - last_alert.get(hx, 0) < COOLDOWN_S:
                continue
            last_alert[hx] = now
            alt = ac.get("alt_baro")
            mil = " (MILITARY)" if (ac.get("dbFlags") or 0) & 1 else ""
            notify(
                f"AIRCRAFT {status}{mil}\n"
                f"Type: {ac.get('t', '?')} {ac.get('desc', '')}\n"
                f"Callsign: {(ac.get('flight') or '').strip() or '?'}  Reg: {ac.get('r', '?')}\n"
                f"Alt: {alt} ft  Speed: {ac.get('gs', '?')} kt  V/S: {ac.get('baro_rate', '?')}\n"
                f"https://globe.adsbexchange.com/?icao={hx}"
            )
            if state_file:
                json.dump(last_alert, open(state_file, "w"))
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(0)

