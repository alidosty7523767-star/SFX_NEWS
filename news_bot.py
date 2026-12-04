#!/usr/bin/env python3
"""
Forex Factory news watcher: new red/orange stories -> Persian translation ->
image in the SFX theme -> Telegram channel.

Modes:
  --probe   fetch the page and print what was parsed (no state, nothing sent)
  --check   find NEW red/orange stories, write pending.json, set GITHUB_OUTPUT new=true/false
  --post    translate + render + send everything in pending.json
  --test    render a sample image from fake data (no network) -> news_preview.png

Environment:
  BOT_TOKEN, CHAT_ID      Telegram (same as the calendar bot)
  ANTHROPIC_API_KEY       optional: better translation with Claude (otherwise free Google Translate)
  TEST_LATEST=true        --check: treat the latest red/orange story as new (for testing)
  MAX_PER_RUN             max stories posted per run (default 5)
"""
import io
import json
import os
import re
import sys
from datetime import datetime
from urllib.parse import urljoin, urldefrag
from zoneinfo import ZoneInfo

import requests
from PIL import Image, ImageDraw

import bot  # reuses fonts, background path, impact colors and the Telegram sender

HERE = bot.HERE
SEEN_PATH = os.path.join(HERE, "seen.json")
PENDING_PATH = os.path.join(HERE, "pending.json")
PAGES = [u.strip() for u in os.getenv("NEWS_PAGES", "https://www.forexfactory.com/").split(",") if u.strip()]
MAX_PER_RUN = int(os.getenv("MAX_PER_RUN", "5"))
WANTED = ("High", "Medium")
STORY_RE = re.compile(r"/news/(\d+)")
HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"),
    "Accept": "text/html,application/xhtml+xml",
    "Accept-Language": "en-US,en;q=0.9",
}
FA_LABEL = {"High": "اهمیت بالا", "Medium": "اهمیت متوسط"}
EMOJI = {"High": "🔴", "Medium": "🟠"}


# ------------------------------------------------------------ fetch + parse
def fetch_html(url):
    r = requests.get(url, headers=HEADERS, timeout=30)
    head = r.text[:5000]
    if r.status_code in (403, 429, 503) or "Just a moment" in head or "cf-chl" in head:
        raise RuntimeError(f"Blocked by the site (HTTP {r.status_code}) when fetching {url}")
    r.raise_for_status()
    return r.text


_IMPACT_PATTERNS = {
    "High": [r"(?:impact|icon|flag)[a-z0-9_-]*?[-_](?:red|high)(?![a-z0-9])",
             r"impact\W{1,3}(?:red|high)(?![a-z0-9])", r"high impact"],
    "Medium": [r"(?:impact|icon|flag)[a-z0-9_-]*?[-_](?:orange|ora|medium)(?![a-z0-9])",
               r"impact\W{1,3}(?:orange|medium)(?![a-z0-9])", r"medium impact"],
    "Low": [r"(?:impact|icon|flag)[a-z0-9_-]*?[-_](?:yellow|yel|low)(?![a-z0-9])",
            r"impact\W{1,3}(?:yellow|low)(?![a-z0-9])", r"low impact"],
}


def classify(html):
    h = html.lower()
    for level in ("High", "Medium", "Low"):
        if any(re.search(p, h) for p in _IMPACT_PATTERNS[level]):
            return level
    return None


def parse_news(html, base="https://www.forexfactory.com/"):
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(html, "html.parser")
    best = {}
    for a in soup.find_all("a", href=True):
        m = STORY_RE.search(a["href"])
        if not m:
            continue
        text = a.get_text(" ", strip=True)
        sid = m.group(1)
        if sid not in best or len(text) > len(best[sid][1]):
            best[sid] = (a, text)

    items = []
    for sid, (a, title) in best.items():
        if len(title) < 12:  # skip "5 comments"-style links
            continue
        box = a
        while box.parent is not None and box.parent.name not in ("body", "html", "[document]"):
            ids = {STORY_RE.search(x["href"]).group(1)
                   for x in box.parent.find_all("a", href=True) if STORY_RE.search(x["href"])}
            if len(ids) > 1:
                break
            box = box.parent
        src = re.search(r"From\s+([^\s|]+)", box.get_text(" ", strip=True))
        items.append({
            "id": sid,
            "title": title,
            "url": urldefrag(urljoin(base, a["href"]))[0],
            "source": src.group(1) if src else "",
            "impact": classify(str(box)),
            "_box": str(box)[:1200],
        })
    return items


def fetch_items():
    items, seen_ids = [], set()
    for url in PAGES:
        for it in parse_news(fetch_html(url), base=url):
            if it["id"] not in seen_ids:
                seen_ids.add(it["id"])
                items.append(it)
    return items


# ------------------------------------------------------------ state
def load_seen():
    try:
        with open(SEEN_PATH, encoding="utf-8") as f:
            return json.load(f).get("ids", [])
    except (FileNotFoundError, ValueError):
        return []


def save_seen(ids):
    with open(SEEN_PATH, "w", encoding="utf-8") as f:
        json.dump({"ids": ids[-500:]}, f)


def set_output(key, value):
    path = os.getenv("GITHUB_OUTPUT")
    if path:
        with open(path, "a") as f:
            f.write(f"{key}={value}\n")
    print(f"[output] {key}={value}")


# ------------------------------------------------------------ translate
def translate(text):
    key = os.getenv("ANTHROPIC_API_KEY")
    if key:
        try:
            r = requests.post(
                "https://api.anthropic.com/v1/messages",
                headers={"x-api-key": key, "anthropic-version": "2023-06-01",
                         "content-type": "application/json"},
                json={"model": os.getenv("ANTHROPIC_MODEL", "claude-haiku-5-5"),
                      "max_tokens": 400,
                      "messages": [{"role": "user", "content":
                                    "Translate this forex/financial news headline into natural, accurate "
                                    "Persian (Farsi) as used by Iranian traders. Keep currency pairs, tickers, "
                                    "names and numbers exactly. Output only the translation.\n\n" + text}]},
                timeout=60)
            r.raise_for_status()
            return r.json()["content"][0]["text"].strip().strip('"')
        except Exception as e:  # fall back to the free translator
            print("Claude translation failed, using Google Translate:", e)
    try:
        from deep_translator import GoogleTranslator
        return GoogleTranslator(source="en", target="fa").translate(text).strip()
    except Exception as e:
        print("Translation failed:", e)
        return ""


# ------------------------------------------------------------ render
def wrap(d, text, font, max_w, rtl=False):
    kw = {"direction": "rtl", "language": "fa"} if rtl else {}
    lines, cur = [], ""
    for w in text.split():
        t = (cur + " " + w).strip()
        if d.textlength(t, font=font, **kw) <= max_w:
            cur = t
        else:
            if cur:
                lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    return lines


def render_news(item, trans):
    W = H = 1080
    pad = 48
    maxw = W - 2 * pad
    tmp = ImageDraw.Draw(Image.new("RGBA", (10, 10)))

    f_en = bot.load_font(bot.BOLD_CANDIDATES, 40)
    f_head = bot.load_font(bot.BOLD_CANDIDATES, 26)
    f_small = bot.load_font(bot.FONT_CANDIDATES, 24)
    en_lines = wrap(tmp, item["title"], f_en, maxw)[:4]
    fs = 46
    while True:
        f_fa = bot.load_font(bot.FONT_CANDIDATES, fs)
        fa_lines = wrap(tmp, trans, f_fa, maxw, rtl=True) if trans else []
        if len(fa_lines) <= 6 or fs <= 28:
            break
        fs -= 2
    fa_lines = fa_lines[:7]
    lh_en, lh_fa = 54, int(fs * 1.5)

    # layout (top block)
    top = 44
    y_head = top
    y_line1 = y_head + 60
    y_en = y_line1 + 26
    y_line2 = y_en + len(en_lines) * lh_en + 14
    y_fa = y_line2 + 26
    y_src = y_fa + len(fa_lines) * lh_fa + 10
    block_end = y_src + 40

    bg = Image.open(bot.BG_PATH).convert("RGB")
    s = max(W / bg.width, H / bg.height)
    bg = bg.resize((int(bg.width * s) + 1, int(bg.height * s) + 1), Image.LANCZOS)
    bg = bg.crop(((bg.width - W) // 2, (bg.height - H) // 2,
                  (bg.width - W) // 2 + W, (bg.height - H) // 2 + H))
    img = bg.convert("RGBA")

    scrim = Image.new("RGBA", img.size, (0, 0, 0, 0))
    sd = ImageDraw.Draw(scrim)
    fade_end = min(H, block_end + 110)
    for yy in range(fade_end):
        sd.line((0, yy, W, yy), fill=(0, 0, 0, int(165 * (1 - yy / fade_end) ** 1.25)))
    img = Image.alpha_composite(img, scrim)
    d = ImageDraw.Draw(img)

    def T(xy, text, font, fill="white", anchor="la", **kw):
        d.text(xy, text, font=font, fill=fill, anchor=anchor,
               stroke_width=2, stroke_fill=(0, 0, 0, 255), **kw)

    impact = item.get("impact") or "Medium"
    bot.rounded_icon(d, pad, y_head + 14, bot.IMPACTS.get(impact, bot.IMPACTS["Medium"]), size=30)
    T((pad + 44, y_head + 28), f"BREAKING NEWS  •  {impact.upper()} IMPACT", f_head, anchor="lm")
    now = datetime.now(ZoneInfo(bot.TZ_NAME))
    T((W - pad, y_head + 28), now.strftime("%H:%M  •  %b %d"), f_small, (220, 228, 245), "rm")
    d.line((pad, y_line1, W - pad, y_line1), fill=(255, 255, 255, 170), width=2)

    for i, line in enumerate(en_lines):
        T((pad, y_en + i * lh_en), line, f_en)
    if fa_lines:
        d.line((pad, y_line2, W - pad, y_line2), fill=(255, 255, 255, 90), width=1)
        for i, line in enumerate(fa_lines):
            T((W - pad, y_fa + i * lh_fa), line, f_fa, (255, 224, 130), "ra",
              direction="rtl", language="fa")
    if item.get("source"):
        T((pad, y_src), f"Source: {item['source']}", f_small, (200, 212, 235))

    out = io.BytesIO()
    img.convert("RGB").save(out, "PNG", optimize=True)
    return out.getvalue()


def build_caption(item, trans):
    impact = item.get("impact") or "Medium"
    parts = [f"{EMOJI.get(impact, '🟠')} خبر مهم ({FA_LABEL.get(impact, '')})"]
    if trans:
        parts.append(trans)
    if item.get("source"):
        parts.append(f"منبع: {item['source']}")
    parts.append(item["url"])
    return "\n\n".join(parts)[:1000]


# ------------------------------------------------------------ modes
def run_probe():
    items = fetch_items()
    counts = {}
    for it in items:
        counts[it["impact"]] = counts.get(it["impact"], 0) + 1
    print(f"Stories parsed: {len(items)}   by impact: {counts}")
    for it in items[:12]:
        print(f"  [{it['impact'] or '-':6}] {it['id']}  {it['title'][:90]}  (from {it['source'] or '?'})")
    print("\n--- raw HTML of the first 3 stories (for debugging) ---")
    for it in items[:3]:
        print(it["_box"], "\n")
    if not items:
        print("WARNING: no stories found. The page layout may differ from what the parser expects.")
        return 1
    return 0


def run_check():
    items = fetch_items()
    if not items:
        print("WARNING: no stories parsed (blocked or layout changed). Run the probe.")
        return 1
    wanted = [it for it in items if it["impact"] in WANTED]
    print(f"Parsed {len(items)} stories, {len(wanted)} red/orange.")
    test_latest = os.getenv("TEST_LATEST", "").lower() == "true"

    if not os.path.exists(SEEN_PATH):
        save_seen([it["id"] for it in items])
        print("First run: current stories recorded as already seen (nothing posted).")
        pending = wanted[:1] if test_latest else []
    else:
        seen = set(load_seen())
        pending = [it for it in wanted if it["id"] not in seen]
        if test_latest and not pending:
            pending = wanted[:1]

    pending = list(reversed(pending[:MAX_PER_RUN]))  # oldest first
    clean = [{k: v for k, v in it.items() if not k.startswith("_")} for it in pending]
    with open(PENDING_PATH, "w", encoding="utf-8") as f:
        json.dump(clean, f, ensure_ascii=False)
    for it in clean:
        print(f"NEW [{it['impact']}] {it['title']}")
    set_output("new", "true" if clean else "false")
    return 0


def run_post():
    with open(PENDING_PATH, encoding="utf-8") as f:
        pending = json.load(f)
    seen = load_seen()
    for it in pending:
        trans = translate(it["title"])
        png = render_news(it, trans)
        bot.send_photo(png, build_caption(it, trans))
        seen.append(it["id"])
        save_seen(seen)
        print("Posted:", it["title"])
    return 0


def run_test():
    item = {"id": "0", "impact": "High", "source": "@financialjuice",
            "url": "https://www.forexfactory.com/news/0",
            "title": "Japan Finance Minister Katayama held an online meeting with US Treasury Secretary Bessent"}
    trans = "وزیر دارایی ژاپن، کاتایاما، با وزیر خزانه‌داری آمریکا، بسنت، یک نشست آنلاین برگزار کرد"
    with open(os.path.join(HERE, "news_preview.png"), "wb") as f:
        f.write(render_news(item, trans))
    print("Saved news_preview.png")
    return 0


if __name__ == "__main__":
    modes = {"--probe": run_probe, "--check": run_check, "--post": run_post, "--test": run_test}
    for flag, fn in modes.items():
        if flag in sys.argv:
            sys.exit(fn())
    print(__doc__)
