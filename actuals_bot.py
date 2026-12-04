#!/usr/bin/env python3
"""
Posts the ACTUAL value of red/orange USD events to the channel as soon as it is
published (same look as the nightly table).

Modes:
  --watch   (main mode) read today's schedule, sleep until each release, then poll every ~30 s and post
  --probe   show what the source returns (nothing sent, no state)
  --check   find newly released events, write pending_actuals.json, set GITHUB_OUTPUT new=true/false
  --post    render + send pending events, then remember them
  --test    render a sample image from fake data (no network) -> actuals_preview.png

Environment:
  BOT_TOKEN, CHAT_ID    Telegram (same as the other bots)
  ACTUAL_SOURCE         auto (default) | page | fmp | feed
  FMP_API_KEY           Financial Modeling Prep key (used for actual values)
  TEST_LATEST=true      --check: treat the latest released event as new (test)
  TEST_DAY=YYYY-MM-DD   --check: which day to look at when testing (default: today)
  WATCH_MAX_MINUTES     --watch: how long one run may last (default 335)
  WATCH_POLL_SECONDS    --watch: polling interval around a release (default 30)
"""
import io
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from zoneinfo import ZoneInfo

import requests
from PIL import Image, ImageDraw

import bot
from news_bot import HEADERS, classify, fetch_html, set_output

HERE = bot.HERE
STATE_PATH = os.path.join(HERE, "released.json")
PENDING_PATH = os.path.join(HERE, "pending_actuals.json")
SOURCE = os.getenv("ACTUAL_SOURCE", "auto")
FMP_KEY = os.getenv("FMP_API_KEY", "")
WANTED = ("High", "Medium")
ROWS_PER_IMAGE = 5


def fetch_page(url):
    """Fetch with a Chrome-like TLS fingerprint (plain requests gets 403 from Cloudflare)."""
    from curl_cffi import requests as cr
    proxy = os.getenv("PROXY_URL", "")
    r = cr.get(url, impersonate="chrome", timeout=30,
               proxies={"http": proxy, "https": proxy} if proxy else None)
    head = r.text[:5000]
    if r.status_code in (403, 429, 503) or "Just a moment" in head or "cf-chl" in head:
        raise RuntimeError(f"Blocked by the site (HTTP {r.status_code}) when fetching {url}")
    r.raise_for_status()
    return r.text

ALIASES = {  # ForexFactory title -> likely names in FMP
    "non-farm employment change": ["non farm payrolls", "nonfarm payrolls"],
    "unemployment claims": ["initial jobless claims"],
    "cpi m/m": ["inflation rate mom"],
    "cpi y/y": ["inflation rate yoy"],
    "core cpi m/m": ["core inflation rate mom"],
    "ppi m/m": ["producer price index mom", "ppi mom"],
    "average hourly earnings m/m": ["average hourly earnings mom"],
    "ism services pmi": ["ism services pmi", "ism non manufacturing pmi"],
    "federal funds rate": ["fed interest rate decision"],
    "adp non-farm employment change": ["adp employment change"],
}
_feed_cache = {"t": 0, "data": None}


# ------------------------------------------------------------ data sources
def day_url(day):
    return f"https://www.forexfactory.com/calendar?day={day.strftime('%b').lower()}{day.day}.{day.year}"


def _txt(el):
    return el.get_text(" ", strip=True) if el is not None else ""


def parse_calendar_page(html, day):
    """Rows of the Forex Factory calendar page for one day."""
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(html, "html.parser")
    events, counts = [], {}
    for tr in soup.select("tr.calendar__row"):
        title = _txt(tr.select_one(".calendar__event-title")) or _txt(tr.select_one(".calendar__event"))
        cur = _txt(tr.select_one(".calendar__currency"))
        if not title or not cur:
            continue
        counts[title] = counts.get(title, 0) + 1
        imp_cell = tr.select_one(".calendar__impact")
        act_cell = tr.select_one(".calendar__actual")
        tokens = []
        if act_cell is not None:
            for el in [act_cell] + act_cell.find_all(True):
                tokens += [c.lower() for c in (el.get("class") or [])]
        trend = "better" if "better" in tokens else "worse" if "worse" in tokens else None
        events.append({
            "key": f"{day.isoformat()}|{cur}|{title}|{counts[title]}",
            "currency": cur,
            "title": title,
            "impact": classify(str(imp_cell if imp_cell is not None else tr)),
            "actual": _txt(act_cell),
            "forecast": _txt(tr.select_one(".calendar__forecast")),
            "previous": _txt(tr.select_one(".calendar__previous")),
            "trend": trend,
        })
    return events


def fetch_feed_events(days):
    r = requests.get(bot.FEED_URL, headers=HEADERS, timeout=30)
    if r.status_code != 200:
        raise RuntimeError(f"Feed returned HTTP {r.status_code}")
    data = r.json()
    if not any("actual" in e for e in data):
        raise RuntimeError("The feed has no 'actual' field")
    tz = ZoneInfo(bot.TZ_NAME)
    events, counts = [], {}
    for e in data:
        d = datetime.fromisoformat(e["date"]).astimezone(tz).date()
        if d not in days:
            continue
        counts[e["title"]] = counts.get(e["title"], 0) + 1
        events.append({
            "key": f"{d.isoformat()}|{e['country']}|{e['title']}|{counts[e['title']]}",
            "currency": e["country"],
            "title": e["title"],
            "impact": {"High": "High", "Medium": "Medium", "Low": "Low"}.get(e.get("impact")),
            "actual": (e.get("actual") or "").strip(),
            "forecast": (e.get("forecast") or "").strip(),
            "previous": (e.get("previous") or "").strip(),
            "trend": None,
        })
    return events


# ---- FMP: schedule/names/forecast from the FF feed + actual values from FMP
def feed_json():
    """Weekly feed, cached 10 min (avoids 429 when polling every 30 s)."""
    if _feed_cache["data"] is None or time.time() - _feed_cache["t"] > 600:
        r = requests.get(bot.FEED_URL, headers=HEADERS, timeout=30)
        if r.status_code != 200:
            raise RuntimeError(f"Feed returned HTTP {r.status_code}")
        _feed_cache.update(t=time.time(), data=r.json())
    return _feed_cache["data"]


def _norm(s):
    s = s.lower().replace("m/m", " mom").replace("y/y", " yoy").replace("q/q", " qoq")
    return " ".join(re.sub(r"[^a-z0-9 ]", " ", s).split())


def _score(ff_title, fmp_title):
    b = _norm(fmp_title)
    best = SequenceMatcher(None, _norm(ff_title), b).ratio()
    for al in ALIASES.get(ff_title.lower(), []):
        best = max(best, SequenceMatcher(None, _norm(al), b).ratio())
    return best


def fmt_like(v, tpl):
    """FMP gives raw numbers (119000); format them like FF's forecast ('92K', '4.1%')."""
    if v is None or v == "":
        return ""
    try:
        v = float(v)
    except (TypeError, ValueError):
        return str(v)
    t = (tpl or "").strip().upper()
    if t.endswith("%"):
        return f"{round(v, 2):g}%"
    for suf, div in (("K", 1e3), ("M", 1e6), ("B", 1e9), ("T", 1e12)):
        if t.endswith(suf):
            return f"{round(v / div, 2):g}{suf}"
    return f"{round(v, 2):g}"


def fetch_fmp_events(days):
    tz = ZoneInfo(bot.TZ_NAME)
    r = requests.get("https://financialmodelingprep.com/stable/economic-calendar",
                     params={"from": (min(days) - timedelta(days=1)).isoformat(),
                             "to": (max(days) + timedelta(days=1)).isoformat(),
                             "apikey": FMP_KEY}, timeout=30)
    if r.status_code != 200:
        raise RuntimeError(f"FMP returned HTTP {r.status_code}")
    rows = []
    for x in r.json():
        if x.get("country") in ("US", "USD") or x.get("currency") == "USD":
            x["_dt"] = datetime.strptime(x["date"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
            rows.append(x)

    events, counts, used = [], {}, set()
    for e in feed_json():
        dt = datetime.fromisoformat(e["date"]).astimezone(tz)
        if dt.date() not in days:
            continue
        counts[e["title"]] = counts.get(e["title"], 0) + 1
        fc, prev = (e.get("forecast") or "").strip(), (e.get("previous") or "").strip()
        actual = ""
        if e["country"] == bot.CURRENCY and e.get("impact") in WANTED:
            best = None
            for i, x in enumerate(rows):
                if i in used or abs((x["_dt"] - dt).total_seconds()) > 600:
                    continue
                sc = _score(e["title"], x.get("event", ""))
                if sc >= 0.6 and (best is None or sc > best[0]):
                    best = (sc, i)
            if best:
                used.add(best[1])
                actual = fmt_like(rows[best[1]].get("actual"), fc or prev)
        events.append({
            "key": f"{dt.date().isoformat()}|{e['country']}|{e['title']}|{counts[e['title']]}",
            "currency": e["country"], "title": e["title"],
            "impact": e.get("impact"), "actual": actual,
            "forecast": fc, "previous": prev, "trend": None,
        })
    return events


def days_to_check():
    test_day = os.getenv("TEST_DAY", "").strip()
    if test_day:
        y, m, d = map(int, test_day.split("-"))
        return [datetime(y, m, d).date()]
    now = datetime.now(timezone.utc)
    days = [now.date()]
    if now.hour < 6:  # events just after midnight may still be listed under yesterday
        days.append(now.date() - timedelta(days=1))
    return days


def get_events():
    days = days_to_check()
    if SOURCE in ("auto", "page"):
        try:
            events = []
            for d in days:
                events += parse_calendar_page(fetch_page(day_url(d)), d)
            if events:
                return events, "page"
            print("Calendar page parsed but 0 events found.")
        except Exception as e:
            print("Calendar page failed:", e)
        if SOURCE == "page":
            raise RuntimeError("Calendar page unavailable")
    if SOURCE in ("auto", "fmp") and FMP_KEY:
        try:
            return fetch_fmp_events(days), "fmp"
        except Exception as e:
            print("FMP failed:", e)
        if SOURCE == "fmp":
            raise RuntimeError("FMP unavailable")
    return fetch_feed_events(days), "feed"


# ------------------------------------------------------------ state
def load_state():
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            return json.load(f).get("keys", [])
    except (FileNotFoundError, ValueError):
        return []


def save_state(keys):
    with open(STATE_PATH, "w", encoding="utf-8") as f:
        json.dump({"keys": keys[-800:]}, f)


# ------------------------------------------------------------ helpers
def to_num(s):
    m = re.search(r"-?\d+(?:\.\d+)?", s.replace(",", ""))
    if not m:
        return None
    val = float(m.group())
    suffix = s[m.end():m.end() + 1].upper()
    return val * {"K": 1e3, "M": 1e6, "B": 1e9, "T": 1e12}.get(suffix, 1)


def compare_text(ev):
    a, f = to_num(ev["actual"]), to_num(ev["forecast"]) if ev["forecast"] else None
    if a is None or f is None:
        return ""
    if abs(a - f) < 1e-9:
        return "مطابق پیش‌بینی"
    return "بالاتر از پیش‌بینی ▲" if a > f else "پایین‌تر از پیش‌بینی ▼"


def build_caption(events):
    lines = ["✅ نتیجه‌ی واقعی منتشر شد"]
    for ev in events:
        mean = bot.meaning_for(ev["title"])
        head = f"• {ev['title']}" + (f" ({mean})" if mean else "")
        detail = (f"واقعی: {ev['actual']}  |  پیش‌بینی: {ev['forecast'] or '—'}  |  قبلی: {ev['previous'] or '—'}")
        cmp = compare_text(ev)
        lines.append("\n".join([head, detail] + ([cmp] if cmp else [])))
    return "\n\n".join(lines)[:1000]


# ------------------------------------------------------------ render
def render_actuals(events):
    W = H = 1080
    pad = 40
    left, right = pad, W - pad
    head_h, row_h = 50, 86
    n = max(len(events), 1)
    block_h = 56 + head_h + row_h * n

    bg = Image.open(bot.BG_PATH).convert("RGB")
    s = max(W / bg.width, H / bg.height)
    bg = bg.resize((int(bg.width * s) + 1, int(bg.height * s) + 1), Image.LANCZOS)
    bg = bg.crop(((bg.width - W) // 2, (bg.height - H) // 2,
                  (bg.width - W) // 2 + W, (bg.height - H) // 2 + H))
    img = bg.convert("RGBA")

    top = 40
    scrim = Image.new("RGBA", img.size, (0, 0, 0, 0))
    sd = ImageDraw.Draw(scrim)
    fade_end = min(H, top + block_h + 90)
    for yy in range(fade_end):
        sd.line((0, yy, W, yy), fill=(0, 0, 0, int(160 * (1 - yy / fade_end) ** 1.25)))
    img = Image.alpha_composite(img, scrim)
    d = ImageDraw.Draw(img)

    f_title = bot.load_font(bot.BOLD_CANDIDATES, 30)
    f_head = bot.load_font(bot.FONT_CANDIDATES, 20)
    f_row = bot.load_font(bot.FONT_CANDIDATES, 24)
    f_act = bot.load_font(bot.BOLD_CANDIDATES, 30)

    def T(xy, text, font, fill="white", anchor="lm", **kw):
        d.text(xy, text, font=font, fill=fill, anchor=anchor,
               stroke_width=2, stroke_fill=(0, 0, 0, 255), **kw)

    now = datetime.now(ZoneInfo(bot.TZ_NAME))
    T((left, top + 24), f"{now.strftime('%a')}: {now.strftime('%b')} {now.day}  •  ACTUAL RESULTS", f_title)
    T((right, top + 24), f"{now.strftime('%H:%M')}  •  {bot.TZ_NAME}", f_head, (225, 232, 245), "rm")

    cx = {"cur": left, "imp": left + 105, "event": left + 200}
    col_act, col_fc, col_prev = right - 285, right - 150, right - 20
    hy = top + 56 + head_h // 2
    d.line((left, top + 56, right, top + 56), fill=(255, 255, 255, 170), width=2)
    for x, label, anc in [(cx["cur"], "Currency", "lm"), (cx["imp"], "Impact", "lm"), (cx["event"], "Event", "lm"),
                          (col_act, "Actual", "rm"), (col_fc, "Forecast", "rm"), (col_prev, "Previous", "rm")]:
        T((x, hy), label, f_head, (200, 212, 235), anc)
    y0 = top + 56 + head_h
    d.line((left, y0, right, y0), fill=(255, 255, 255, 170), width=2)

    for i, ev in enumerate(events):
        y = y0 + i * row_h
        cy = y + row_h // 2
        if i:
            d.line((left, y, right, y), fill=(255, 255, 255, 70), width=1)
        T((cx["cur"], cy), ev["currency"], f_row)
        bot.rounded_icon(d, cx["imp"] + 6, cy - 12, bot.IMPACTS.get(ev["impact"], bot.IMPACTS["Medium"]))

        max_w = (col_act - 105) - cx["event"]
        fs = 22
        f_ev = bot.load_font(bot.BOLD_CANDIDATES, fs)
        while d.textlength(ev["title"], font=f_ev) > max_w and fs > 15:
            fs -= 1
            f_ev = bot.load_font(bot.BOLD_CANDIDATES, fs)
        mean = bot.meaning_for(ev["title"])
        if mean:
            T((cx["event"], cy - 14), ev["title"], f_ev)
            ms = 20
            f_m = bot.load_font(bot.FONT_CANDIDATES, ms)
            while d.textlength(mean, font=f_m, direction="rtl", language="fa") > max_w and ms > 13:
                ms -= 1
                f_m = bot.load_font(bot.FONT_CANDIDATES, ms)
            d.text((cx["event"], cy + 18), mean, font=f_m, fill=(255, 224, 130), anchor="lm",
                   direction="rtl", language="fa", stroke_width=2, stroke_fill=(0, 0, 0, 255))
        else:
            T((cx["event"], cy), ev["title"], f_ev)

        color = {"better": (110, 235, 140), "worse": (255, 110, 110)}.get(ev.get("trend"), (255, 224, 130))
        T((col_act, cy), ev["actual"], f_act, color, "rm")
        T((col_fc, cy), ev["forecast"], f_row, "white", "rm")
        T((col_prev, cy), ev["previous"], f_row, "white", "rm")

    out = io.BytesIO()
    img.convert("RGB").save(out, "PNG", optimize=True)
    return out.getvalue()


# ------------------------------------------------------------ modes
def run_probe():
    events, src = get_events()
    wanted = [e for e in events if e["currency"] == bot.CURRENCY and e["impact"] in WANTED]
    print(f"Source used: {src}   events parsed: {len(events)}   {bot.CURRENCY} red/orange: {len(wanted)}")
    for e in wanted[:12]:
        print(f"  [{e['impact']:6}] {e['title'][:40]:40} actual={e['actual'] or '-':8} "
              f"forecast={e['forecast'] or '-':8} previous={e['previous'] or '-'} trend={e['trend']}")
    if src == "page":
        try:
            from bs4 import BeautifulSoup
            html = fetch_page(day_url(days_to_check()[0]))
            rows = BeautifulSoup(html, "html.parser").select("tr.calendar__row")[:2]
            print("\n--- raw HTML of the first 2 calendar rows (for debugging) ---")
            for r in rows:
                print(str(r)[:1500], "\n")
        except Exception as e:
            print("raw dump failed:", e)
    return 0 if events else 1


def run_check():
    events, src = get_events()
    wanted = [e for e in events if e["currency"] == bot.CURRENCY and e["impact"] in WANTED]
    released = [e for e in wanted if e["actual"]]
    print(f"[{src}] {len(events)} events, {len(wanted)} red/orange {bot.CURRENCY}, {len(released)} with actual.")
    test_latest = os.getenv("TEST_LATEST", "").lower() == "true"

    if not os.path.exists(STATE_PATH):
        save_state([e["key"] for e in released])
        print("First run: already-released events recorded (nothing posted).")
        pending = released[-1:] if test_latest else []
    else:
        done = set(load_state())
        pending = [e for e in released if e["key"] not in done]
        if test_latest and not pending:
            pending = released[-1:]

    with open(PENDING_PATH, "w", encoding="utf-8") as f:
        json.dump(pending, f, ensure_ascii=False)
    for e in pending:
        print(f"NEW [{e['impact']}] {e['title']}  actual={e['actual']}")
    set_output("new", "true" if pending else "false")
    return 0


def post_events(events, keys):
    """Render + send events (in chunks); returns the updated list of posted keys."""
    for i in range(0, len(events), ROWS_PER_IMAGE):
        chunk = events[i:i + ROWS_PER_IMAGE]
        bot.send_photo(render_actuals(chunk), build_caption(chunk))
        keys = keys + [e["key"] for e in chunk]
        save_state(keys)
        print("Posted:", ", ".join(e["title"] for e in chunk))
    return keys


def run_post():
    with open(PENDING_PATH, encoding="utf-8") as f:
        pending = json.load(f)
    post_events(pending, load_state())
    return 0


def fetch_schedule():
    """[{'title','dt'}] of USD red/orange events from the calendar feed, or None if unavailable."""
    try:
        out = []
        for e in feed_json():
            if e.get("country") != bot.CURRENCY or e.get("impact") not in WANTED:
                continue
            out.append({"title": e["title"], "dt": datetime.fromisoformat(e["date"])})
        out.sort(key=lambda x: x["dt"])
        return out
    except Exception as ex:
        print("Schedule unavailable:", ex)
        return None


def run_watch(now_fn=None, sleep_fn=None):
    """Sleep until each scheduled release, poll around it, post new results, exit when done."""
    now_fn = now_fn or (lambda: datetime.now(timezone.utc))
    sleep_fn = sleep_fn or time.sleep
    tz = ZoneInfo(bot.TZ_NAME)
    limit = timedelta(minutes=float(os.getenv("WATCH_MAX_MINUTES", "335")))
    poll = int(os.getenv("WATCH_POLL_SECONDS", "30"))
    before, after = timedelta(seconds=45), timedelta(minutes=20)
    deadline = now_fn() + limit

    sched = fetch_schedule()
    if sched is not None:
        t0 = now_fn()
        sched = [s for s in sched if s["dt"] >= t0 - after]
        ordinals = {}
        for s in sched:  # n-th occurrence of the same title among the remaining events
            s["ordinal"] = ordinals.get(s["title"], 0)
            ordinals[s["title"]] = s["ordinal"] + 1
        print(f"Schedule: {len(sched)} upcoming red/orange {bot.CURRENCY} events.")
        for s in sched[:10]:
            print(f"  {s['dt'].astimezone(tz):%a %H:%M}  {s['title']}")

    # baseline: results already out when we start are NOT re-posted (except ones released in the last 20 min)
    keys = load_state()
    done = set(keys)
    recent = set()
    if sched is not None:
        t0 = now_fn()
        recent = {s["title"] for s in sched if t0 - after <= s["dt"] <= t0}
    try:
        events, _ = get_events()
    except Exception as ex:
        print("Baseline unavailable:", ex)
        events = []
    baseline = [e["key"] for e in events
                if e["currency"] == bot.CURRENCY and e["impact"] in WANTED and e["actual"]
                and e["title"] not in recent and e["key"] not in done]
    if baseline:
        keys += baseline
        done.update(baseline)
        save_state(keys)
        print(f"Baseline: {len(baseline)} already-released events recorded (not posted).")

    posted_counts = {}
    while now_fn() < deadline:
        t = now_fn()
        if sched is not None:
            remaining = [s for s in sched
                         if t <= s["dt"] + after and posted_counts.get(s["title"], 0) <= s["ordinal"]]
            if not remaining:
                print("No more events to wait for. Done.")
                break
            if not any(s["dt"] - before <= t for s in remaining):
                nxt = min(s["dt"] for s in remaining)
                wait = (nxt - t - before).total_seconds()
                if t + timedelta(seconds=wait) >= deadline:
                    print(f"Next event ({nxt.astimezone(tz):%H:%M}) is beyond this run's limit. Exiting.")
                    break
                print(f"Sleeping {wait / 60:.1f} min until {nxt.astimezone(tz):%H:%M} ({tz.key}).")
                sleep_fn(max(wait, 1))
                continue
            interval = poll
        else:
            interval = 60  # no schedule available: just poll steadily

        try:
            events, _ = get_events()
        except Exception as ex:
            print("Poll failed:", ex)
            sleep_fn(interval)
            continue
        new = [e for e in events if e["currency"] == bot.CURRENCY and e["impact"] in WANTED
               and e["actual"] and e["key"] not in done]
        if new:
            keys = post_events(new, keys)
            done.update(e["key"] for e in new)
            for e in new:
                posted_counts[e["title"]] = posted_counts.get(e["title"], 0) + 1
        sleep_fn(interval)
    return 0


def run_test():
    sample = [
        {"currency": "USD", "title": "Non-Farm Employment Change", "impact": "High",
         "actual": "119K", "forecast": "92K", "previous": "165K", "trend": "better"},
        {"currency": "USD", "title": "Unemployment Rate", "impact": "High",
         "actual": "4.2%", "forecast": "4.1%", "previous": "4.1%", "trend": "worse"},
        {"currency": "USD", "title": "Average Hourly Earnings m/m", "impact": "High",
         "actual": "0.3%", "forecast": "0.3%", "previous": "0.4%", "trend": None},
    ]
    with open(os.path.join(HERE, "actuals_preview.png"), "wb") as f:
        f.write(render_actuals(sample))
    print(build_caption(sample))
    print("Saved actuals_preview.png")
    return 0


if __name__ == "__main__":
    modes = {"--watch": run_watch, "--probe": run_probe, "--check": run_check, "--post": run_post, "--test": run_test}
    for flag, fn in modes.items():
        if flag in sys.argv:
            sys.exit(fn())
    print(__doc__)
