#!/usr/bin/env python3
"""Watch Lime Booking for free slots and send a phone push via ntfy.

Looks only, never books. Uses only the Python standard library.
"""
import json
import os
import random
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

# ---- What to watch (Luka's Den Ljubljana Bežigrad, Ana Selan, haircut) ----
CLIENT = "lukasden"
LOCATION_ID = 2449  # Ljubljana Bežigrad
USER_ID = 3470      # Ana Selan
SERVICE_ID = 24487  # Striženje in urejanje pričeske
TARGET_DATES = [d.strip() for d in os.environ.get("TARGET_DATES", "2026-12-24").split(",") if d.strip()]
TIME_FROM = os.environ.get("TIME_FROM", "00:00")  # e.g. "16:00" to ignore earlier slots
TIME_TO = os.environ.get("TIME_TO", "23:59")
BOOKING_LINK = (f"https://form.lime-booking.com/sl/{CLIENT}/datetime"
                f"?l={LOCATION_ID}&u={USER_ID}&s={SERVICE_ID}")

NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "")
STATE_FILE = os.environ.get("STATE_FILE", "state.json")
FAIL_ALERT_AFTER = 3
DAYS_SL = ["pon", "tor", "sre", "čet", "pet", "sob", "ned"]


def local_now():
    # Slovenia: CET (UTC+1) in winter, CEST (UTC+2) late Mar - late Oct.
    now = datetime.now(timezone.utc)
    offset = 2 if 4 <= now.month <= 10 else 1
    return now + timedelta(hours=offset)


def fetch_slots(date):
    params = {
        "type": "schedule",
        "serviceIds": SERVICE_ID,
        "locationId": LOCATION_ID,
        "userId": USER_ID,
        "serviceUserMap": json.dumps({str(SERVICE_ID): [USER_ID]}, separators=(",", ":")),
        "dateFrom": f"{date} 00:00",
        "dateTo": f"{date} 23:59",
        "serviceAddonsMap": "{}",
    }
    url = (f"https://api.lime-booking.com/public/form/{CLIENT}/time-slots?"
           + urllib.parse.urlencode(params))
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (personal slot checker, 1 request per 5 min)",
        "Accept": "application/json",
        "Origin": "https://form.lime-booking.com",
    })
    with urllib.request.urlopen(req, timeout=30) as r:
        data = json.load(r)
    if "slots" not in data or not isinstance(data["slots"], list):
        raise ValueError("unexpected response shape (no 'slots' list)")
    return sorted(
        s["slot"][11:16] for s in data["slots"]
        if s.get("isAvailable") and s.get("date") == date
        and TIME_FROM <= s["slot"][11:16] <= TIME_TO
    )


def notify(title, message, priority="default", tags="", click=BOOKING_LINK):
    print(f"NOTIFY [{priority}] {title}: {message}")
    if not NTFY_TOPIC:
        print("  (NTFY_TOPIC not set, not sending)")
        return
    headers = {"Title": title.encode("utf-8"), "Priority": priority, "Click": click}
    if tags:
        headers["Tags"] = tags
    req = urllib.request.Request(f"https://ntfy.sh/{NTFY_TOPIC}",
                                 data=message.encode("utf-8"), headers=headers)
    urllib.request.urlopen(req, timeout=30).read()


def fmt_date(date):
    d = datetime.strptime(date, "%Y-%m-%d")
    return f"{DAYS_SL[d.weekday()]} {d.day}.{d.month}."


def save_state(state):
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=2, sort_keys=True)
    if os.environ.get("COMMIT_STATE") == "1":
        # Save to GitHub right away, so a restarted run remembers what was announced.
        cmds = [["git", "add", STATE_FILE],
                ["git", "-c", "user.name=slot-checker",
                 "-c", "user.email=slot-checker@users.noreply.github.com",
                 "commit", "-qm", "Update slot state"],
                ["git", "push", "-q"]]
        for c in cmds:
            if subprocess.run(c).returncode != 0:
                print("  (could not save state to GitHub, will retry on the next change)")
                break


def check_once(state):
    """One check. Returns False once all target dates have passed."""
    now = local_now()
    today = now.strftime("%Y-%m-%d")
    dates = [d for d in TARGET_DATES if d >= today]
    if not dates:
        print("All target dates have passed. Nothing to do.")
        if not state.get("finished"):
            state["finished"] = True
            notify("Checker finished", "Target date passed, the checker has stopped.", tags="checkered_flag")
        return False
    try:
        for date in dates:
            slots = fetch_slots(date)
            old = set(state["slots"].get(date, []))
            new = [s for s in slots if s not in old]
            print(f"{now:%H:%M} {date}: free {slots or 'none'}; new {new or 'none'}", flush=True)
            if new:
                notify(f"✂️ Ana Selan: prost termin {fmt_date(date)}",
                       f"Novo: {', '.join(new)}\nVse prosto: {', '.join(slots)}\nTapni za rezervacijo.",
                       priority="urgent", tags="scissors,rotating_light")
            state["slots"][date] = slots
        if state["failures"] >= FAIL_ALERT_AFTER:
            notify("Checker working again", "The booking site is responding again.", tags="white_check_mark")
        state["failures"] = 0
    except Exception as e:  # network error, site changed, blocked...
        state["failures"] += 1
        print(f"ERROR ({state['failures']} in a row): {e!r}", flush=True)
        if state["failures"] == FAIL_ALERT_AFTER:
            notify("⚠️ Checker is broken",
                   f"{FAIL_ALERT_AFTER} failed checks in a row: {e!r}. Check manually until fixed.",
                   priority="high", tags="warning")

    # Daily "still alive" message after 9:00 local time.
    if now.hour >= 9 and state.get("heartbeat") != today:
        state["heartbeat"] = today
        summary = "; ".join(f"{fmt_date(d)}: {', '.join(state['slots'].get(d, [])) or 'nič prostega'}"
                            for d in dates)
        notify("Checker alive", f"Still watching. {summary}", priority="default", tags="eyes")
    return True


def main():
    state = {}
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE) as f:
            state = json.load(f)
    state.setdefault("slots", {})
    state.setdefault("failures", 0)

    if os.environ.get("TEST_NOTIFY") == "true":
        notify("✂️ TEST: Ana Selan prost termin",
               "To je test. Pravi alarm bo izgledal tako. (This is a test of a real slot alert.)",
               priority="urgent", tags="scissors,rotating_light")

    # LOOP_MINUTES=0: check once. Otherwise keep checking every ~5 min for that long.
    loop_minutes = float(os.environ.get("LOOP_MINUTES", "0"))
    deadline = time.time() + loop_minutes * 60
    active = True
    while True:
        before = json.dumps(state, sort_keys=True)
        active = check_once(state)
        if json.dumps(state, sort_keys=True) != before:
            save_state(state)
        if not active or time.time() + 300 > deadline:
            break
        time.sleep(random.uniform(270, 330))  # ~5 min, never at the same second

    # Tell the workflow whether to start the next run.
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a") as f:
            f.write(f"active={'true' if active else 'false'}\n")


if __name__ == "__main__":
    main()
