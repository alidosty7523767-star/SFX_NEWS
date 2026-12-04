#!/usr/bin/env python3
"""
Posts the ACTUAL result of USD high/medium news to Telegram right after release.

Triggered ~1 minute after each release time (jobs are created by scheduler.py).
Data source 1 (free): the forexfactory.com calendar page itself (it contains the actual values).
Data source 2 (optional fallback): Apify actor "xtracto/forexfactory-calendar" if APIFY_TOKEN is set.

Env: BOT_TOKEN, CHAT_ID, TZ_NAME (default Asia/Tehran), APIFY_TOKEN (optional)
Test without sending:  python results.py --dry
"""
import html
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import requests

import bot  # reuses BOT_TOKEN, CHAT_ID, TZ_NAME and meaning_for()

APIFY_TOKEN = os.getenv("APIFY_TOKEN", "")
WINDOW_MIN = int(os.getenv("WINDOW_MIN", "20"))       # only events released in the last N minutes
MAX_WAIT_MIN = int(os.getenv("MAX_WAIT_MIN", "6"))    # keep retrying this long if the number is not published yet
POLL_SEC = int(os.getenv("POLL_SEC", "90"))
STATE = os.path.join(bot.HERE, "posted.json")
DRY = "--dry" in sys.argv
INVERSE = ("unemployment", "claims")  # for these, a HIGHER number is bad for USD


MONTHS = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]


def _norm_event(x, tz):
    """Turn one raw Forex Factory event into the dict used by the rest of the script."""
    imp = (x.get("impactName") or x.get("impact") or "").lower()
    if not imp:
        t = (x.get("impactTitle") or "").lower()
        imp = "high" if "high" in t else "medium" if "medium" in t else ""
    ts = x.get("dateline")
    if x.get("currency", "USD") != "USD" or imp not in ("high", "medium") or not ts:
        return None
    return {
        "dt": datetime.fromtimestamp(int(ts), tz),
        "title": x.get("name") or x.get("title") or "",
        "impact": imp.capitalize(),
        "forecast": x.get("forecast") or "",
        "previous": x.get("previous") or "",
        "actual": (x.get("actual") or "").strip(),
    }


def fetch_day_site(day):
    """Read the forexfactory.com calendar page (free). The page embeds all events as JSON."""
    tz = ZoneInfo(bot.TZ_NAME)
    url = f"https://www.forexfactory.com/calendar?day={MONTHS[day.month - 1]}{day.day}.{day.year}"
    try:
        from curl_cffi import requests as cr  # looks like a real Chrome, gets past Cloudflare more often
        resp = cr.get(url, impersonate="chrome", timeout=40)
    except ImportError:
        resp = requests.get(url, timeout=40, headers={"User-Agent": "Mozilla/5.0"})
    if resp.status_code != 200:
        raise RuntimeError(f"forexfactory.com answered {resp.status_code} (blocked?)")
    m = re.search(r"calendarComponentStates\[\d+\]\s*=\s*", resp.text)
    if not m:
        raise RuntimeError("calendar data not found in page (blocked or page changed)")
    data, _ = json.JSONDecoder().raw_decode(resp.text, resp.text.index("{", m.end()))
    out = []
    for d in data.get("days", []):
        for x in d.get("events", []):
            e = _norm_event(x, tz)
            if e:
                out.append(e)
    return out


def fetch_day_apify(day):
    """Paid-per-use fallback (tiny cost): Apify actor that reads Forex Factory for us."""
    tz = ZoneInfo(bot.TZ_NAME)
    r = requests.post(
        "https://api.apify.com/v2/acts/xtracto~forexfactory-calendar/run-sync-get-dataset-items",
        params={"token": APIFY_TOKEN},
        json={"dateRange": "day", "day": day.isoformat(), "currencies": ["USD"],
              "minImpact": "medium", "maxItems": 50},
        timeout=280,
    )
    r.raise_for_status()
    out = []
    for x in r.json():
        x = dict(x, dateline=x.get("dateline"), impactName=x.get("impact"))
        e = _norm_event(x, tz)
        if e:
            out.append(e)
    return out


def fetch_day(day):
    try:
        events = fetch_day_site(day)
        if events:
            return events
        print("site returned no events")
    except Exception as ex:
        print("site failed:", ex)
    if APIFY_TOKEN:
        print("trying Apify fallback")
        return fetch_day_apify(day)
    return []


def to_num(s):
    m = re.fullmatch(r"\s*(-?\d+(?:\.\d+)?)\s*[KMBT%]?\s*", str(s or ""))
    return float(m.group(1)) if m else None


def verdict(e):
    a, f = to_num(e["actual"]), to_num(e["forecast"])
    if a is None or f is None:
        return ""
    if a == f:
        return "⚪ مطابق پیش‌بینی"
    higher = a > f
    inverse = any(k in e["title"].lower() for k in INVERSE)
    return f"{'🟢' if higher != inverse else '🔴'} {'بالاتر' if higher else 'پایین‌تر'} از پیش‌بینی"


def build(e):
    esc = html.escape
    icon = "🔴" if e["impact"] == "High" else "🟠"
    lines = [f"{icon} <b>{esc(e['title'])}</b>"]
    mean = bot.meaning_for(e["title"])
    if mean:
        lines.append(esc(mean))
    lines += ["",
              f"✅ Actual: <b>{esc(e['actual'])}</b>",
              f"🎯 Forecast: {esc(e['forecast'] or '-')}",
              f"⏮ Previous: {esc(e['previous'] or '-')}"]
    v = verdict(e)
    if v:
        lines += ["", v]
    lines.append(f"🕒 {e['dt']:%H:%M} ({bot.TZ_NAME})")
    return "\n".join(lines)


def send(text):
    r = requests.post(f"https://api.telegram.org/bot{bot.BOT_TOKEN}/sendMessage",
                      data={"chat_id": bot.CHAT_ID, "text": text, "parse_mode": "HTML"}, timeout=30)
    r.raise_for_status()


def load_state():
    try:
        with open(STATE, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, ValueError):
        return {}


def save_state(state):
    if not DRY:
        with open(STATE, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=1)


def main():
    tz = ZoneInfo(bot.TZ_NAME)
    state = load_state()
    cutoff = (datetime.now(tz) - timedelta(days=3)).isoformat()
    state = {k: v for k, v in state.items() if v >= cutoff}  # forget old entries
    key = lambda e: f"{e['dt'].isoformat()}|{e['title']}"
    deadline = time.time() + (0 if DRY else MAX_WAIT_MIN * 60)

    while True:
        now = datetime.now(tz)
        try:
            events = fetch_day(datetime.now(timezone.utc).date())
        except Exception as ex:
            print("fetch failed:", ex)
            events = []
        due = [e for e in events
               if timedelta(0) <= now - e["dt"] <= timedelta(minutes=WINDOW_MIN) and key(e) not in state]
        if not due and events:
            print("nothing (left) to post")
            break
        for e in due:
            if not e["actual"]:
                print(f"not published yet: {e['dt']:%H:%M} {e['title']}")
                continue
            text = build(e)
            print(text, "\n---")
            if not DRY:
                send(text)
            state[key(e)] = now.isoformat()
            save_state(state)
        if time.time() >= deadline or (due and all(key(e) in state for e in due)):
            break
        time.sleep(POLL_SEC)

    save_state(state)


if __name__ == "__main__":
    main()
