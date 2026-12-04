#!/usr/bin/env python3
"""
Nightly USD high/medium-impact news image -> Telegram channel.

Usage:
  python3 bot.py            # fetch, render, send to Telegram
  python3 bot.py --dry      # fetch + render only (saves out.png, no send)
  python3 bot.py --test     # render with sample data (no network)

Config via environment variables (or edit the defaults below):
  BOT_TOKEN   Telegram bot token from @BotFather
  CHAT_ID     e.g. @my_channel   (bot must be an admin of the channel)
  TZ_NAME     timezone shown on the image, default Asia/Tehran
  DAY_OFFSET  0 = today's news, 1 = tomorrow's news (default 1, since it posts at night)
"""
import io
import os
import sys
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import requests
from PIL import Image, ImageDraw, ImageEnhance, ImageFont

BOT_TOKEN = os.getenv("BOT_TOKEN", "PUT_YOUR_BOT_TOKEN_HERE")
CHAT_ID = os.getenv("CHAT_ID", "@your_channel")
TZ_NAME = os.getenv("TZ_NAME", "Asia/Tehran")
DAY_OFFSET = int(os.getenv("DAY_OFFSET", "1"))
CURRENCY = "USD"
IMPACTS = {"High": (214, 48, 49), "Medium": (240, 140, 30)}  # red, orange

HERE = os.path.dirname(os.path.abspath(__file__))
BG_PATH = os.path.join(HERE, "bg.png")
FEED_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"

FONT_CANDIDATES = [
    os.getenv("FONT_PATH", ""),
    os.path.join(HERE, "font.ttf"),
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    "C:/Windows/Fonts/segoeui.ttf",
    "C:/Windows/Fonts/arial.ttf",
    "/System/Library/Fonts/Supplemental/Arial.ttf",
]
BOLD_CANDIDATES = [
    os.getenv("FONT_BOLD_PATH", ""),
    os.path.join(HERE, "font-bold.ttf"),
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "C:/Windows/Fonts/segoeuib.ttf",
    "C:/Windows/Fonts/arialbd.ttf",
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
]


def load_font(cands, size):
    for p in cands:
        if p and os.path.exists(p):
            return ImageFont.truetype(p, size)
    return ImageFont.load_default()


# ---------------------------------------------------------------- data
def fetch_events(day):
    """Return USD High/Medium events for the given date (in TZ_NAME)."""
    tz = ZoneInfo(TZ_NAME)
    data = None
    for attempt in range(4):
        r = requests.get(FEED_URL, timeout=30, headers={"User-Agent": "Mozilla/5.0"})
        if r.status_code == 200:
            data = r.json()
            break
        time.sleep(15 * (attempt + 1))  # rate limited -> wait and retry
    if data is None:
        raise RuntimeError("Could not fetch calendar feed (rate limited or blocked)")

    out = []
    for e in data:
        if e.get("country") != CURRENCY or e.get("impact") not in IMPACTS:
            continue
        dt = datetime.fromisoformat(e["date"]).astimezone(tz)
        if dt.date() != day:
            continue
        out.append({
            "dt": dt,
            "title": e.get("title", ""),
            "impact": e["impact"],
            "forecast": e.get("forecast") or "",
            "previous": e.get("previous") or "",
        })
    out.sort(key=lambda x: x["dt"])
    return out


def sample_events(day):
    tz = ZoneInfo(TZ_NAME)
    mk = lambda h, m: datetime(day.year, day.month, day.day, h, m, tzinfo=tz)
    return [
        {"dt": mk(14, 30), "title": "Core PCE Price Index m/m", "impact": "High", "forecast": "0.2%", "previous": "0.3%"},
        {"dt": mk(14, 30), "title": "Unemployment Claims", "impact": "Medium", "forecast": "225K", "previous": "218K"},
        {"dt": mk(16, 0), "title": "ISM Services PMI", "impact": "Medium", "forecast": "54.6", "previous": "54.5"},
        {"dt": mk(16, 0), "title": "Fed Chair Powell Speaks", "impact": "High", "forecast": "", "previous": ""},
    ]


# ---------------------------------------------------------------- meanings
# Short Persian explanation shown under each event name. Add your own lines freely:
# key = event title in lowercase (exactly as Forex Factory writes it).
MEANINGS = {
    "core pce price index m/m": "شاخص تورم PCE؛ معیار اصلی تورم فدرال‌رزرو",
    "pce price index y/y": "شاخص قیمت مخارج مصرفی (تورم سالانه)",
    "non-farm employment change": "تغییر اشتغال غیرکشاورزی (NFP)",
    "adp non-farm employment change": "تغییر اشتغال بخش خصوصی (ADP)",
    "unemployment rate": "نرخ بیکاری آمریکا",
    "average hourly earnings m/m": "رشد دستمزد ساعتی",
    "cpi m/m": "شاخص قیمت مصرف‌کننده (تورم ماهانه)",
    "cpi y/y": "شاخص قیمت مصرف‌کننده (تورم سالانه)",
    "core cpi m/m": "تورم پایه (بدون غذا و انرژی)",
    "ppi m/m": "شاخص قیمت تولیدکننده",
    "core ppi m/m": "شاخص قیمت تولیدکننده (بدون غذا و انرژی)",
    "federal funds rate": "اعلام نرخ بهره فدرال‌رزرو",
    "fomc statement": "بیانیه سیاست پولی فدرال‌رزرو",
    "fomc meeting minutes": "صورتجلسه نشست فدرال‌رزرو",
    "fomc press conference": "کنفرانس خبری رئیس فدرال‌رزرو",
    "ism services pmi": "شاخص مدیران خرید بخش خدمات",
    "ism manufacturing pmi": "شاخص مدیران خرید بخش تولید",
    "unemployment claims": "آمار هفتگی درخواست بیمه بیکاری",
    "retail sales m/m": "فروش خرده‌فروشی (قدرت خرید مردم)",
    "core retail sales m/m": "فروش خرده‌فروشی (بدون خودرو)",
    "advance gdp q/q": "رشد اقتصادی (GDP) – برآورد اولیه",
    "prelim gdp q/q": "رشد اقتصادی (GDP) – برآورد دوم",
    "final gdp q/q": "رشد اقتصادی (GDP) – برآورد نهایی",
    "jolts job openings": "تعداد فرصت‌های شغلی خالی",
    "prelim uom consumer sentiment": "شاخص اعتماد مصرف‌کننده (میشیگان)",
    "prelim uom inflation expectations": "انتظارات تورمی مصرف‌کنندگان (میشیگان)",
    "revised uom inflation expectations": "انتظارات تورمی مصرف‌کنندگان (میشیگان) – نهایی",
    "revised uom consumer sentiment": "اعتماد مصرف‌کننده (میشیگان) – نهایی",
    "cb consumer confidence": "شاخص اعتماد مصرف‌کننده (کنفرانس‌بورد)",
    "durable goods orders m/m": "سفارش کالاهای بادوام",
    "core durable goods orders m/m": "سفارش کالاهای بادوام (بدون حمل‌ونقل)",
    "crude oil inventories": "ذخایر نفت خام آمریکا",
    "building permits": "تعداد پروانه‌های ساخت مسکن",
    "housing starts": "تعداد شروع ساخت‌وساز مسکن",
    "existing home sales": "فروش مسکن موجود",
    "new home sales": "فروش مسکن نوساز",
    "trade balance": "تراز تجاری آمریکا",
    "empire state manufacturing index": "شاخص تولید منطقه نیویورک",
    "philly fed manufacturing index": "شاخص تولید منطقه فیلادلفیا",
}
KEYWORD_MEANINGS = [  # (substring, text) checked in order if no exact match
    ("fed chair", "سخنرانی رئیس فدرال‌رزرو؛ احتمال نوسان شدید"),
    ("fomc member", "سخنرانی عضو فدرال‌رزرو"),
    ("president", "سخنرانی رئیس‌جمهور آمریکا"),
    ("speaks", "سخنرانی؛ احتمال نوسان بازار"),
    ("gdp", "رشد اقتصادی (GDP)"),
    ("pmi", "شاخص مدیران خرید"),
    ("cpi", "شاخص قیمت مصرف‌کننده (تورم)"),
    ("claims", "آمار درخواست بیمه بیکاری"),
]


def meaning_for(title):
    t = title.strip().lower()
    if t in MEANINGS:
        return MEANINGS[t]
    for key, text in KEYWORD_MEANINGS:
        if key in t:
            return text
    return ""


# ---------------------------------------------------------------- render
def rounded_icon(draw, x, y, color, size=26):
    draw.rounded_rectangle((x, y, x + size, y + size - 4), radius=5, fill=color)
    draw.rectangle((x + 3, y - 3, x + 12, y + 2), fill=color)  # folder tab


def render(events, day):
    W = H = 1080
    pad = 40
    head_h, row_h = 50, 84

    # background: the original image, full brightness, cover-fit
    bg = Image.open(BG_PATH).convert("RGB")
    s = max(W / bg.width, H / bg.height)
    bg = bg.resize((int(bg.width * s) + 1, int(bg.height * s) + 1), Image.LANCZOS)
    bg = bg.crop(((bg.width - W) // 2, (bg.height - H) // 2,
                  (bg.width - W) // 2 + W, (bg.height - H) // 2 + H))
    img = bg.convert("RGBA")

    left, right = pad, W - pad
    top = 40
    n = max(len(events), 1)
    block_h = 56 + head_h + row_h * n

    # very light top scrim (fades out) only so white text stays readable
    scrim = Image.new("RGBA", img.size, (0, 0, 0, 0))
    sd = ImageDraw.Draw(scrim)
    fade_end = min(H, top + block_h + 80)
    for yy in range(fade_end):
        a = int(150 * (1 - yy / fade_end) ** 1.3)
        sd.line((0, yy, W, yy), fill=(0, 0, 0, a))
    img = Image.alpha_composite(img, scrim)
    d = ImageDraw.Draw(img)

    f_title = load_font(BOLD_CANDIDATES, 32)
    f_head = load_font(FONT_CANDIDATES, 21)
    f_row = load_font(FONT_CANDIDATES, 25)
    f_rowb = load_font(BOLD_CANDIDATES, 25)
    f_event = load_font(BOLD_CANDIDATES, 23)

    def T(xy, text, font, fill="white", anchor="lm"):
        d.text(xy, text, font=font, fill=fill, anchor=anchor,
               stroke_width=2, stroke_fill=(0, 0, 0, 255))

    # title
    title = f"{day.strftime('%a')}: {day.strftime('%b')} {day.day}"
    T((left, top + 24), title, f_title)
    T((right, top + 24), f"USD  •  High / Medium  •  {TZ_NAME}", f_head, (225, 232, 245), "rm")

    cx = {"time": left, "cur": left + 120, "imp": left + 270,
          "event": left + 370, "fc": right - 170, "prev": right - 30}
    hy = top + 56 + head_h // 2
    d.line((left, top + 56, right, top + 56), fill=(255, 255, 255, 170), width=2)
    for key, label, anc in [("time", "Time", "lm"), ("cur", "Currency", "lm"), ("imp", "Impact", "lm"),
                            ("event", "Event", "lm"), ("fc", "Forecast", "rm"), ("prev", "Previous", "rm")]:
        T((cx[key], hy), label, f_head, (200, 212, 235), anc)
    d.line((left, top + 56 + head_h, right, top + 56 + head_h), fill=(255, 255, 255, 170), width=2)

    y0 = top + 56 + head_h
    if not events:
        T(((left + right) // 2, y0 + row_h // 2), "No high/medium impact USD news", f_row, "white", "mm")
    for i, e in enumerate(events):
        y = y0 + i * row_h
        cy = y + row_h // 2
        if i:
            d.line((left, y, right, y), fill=(255, 255, 255, 70), width=1)
        T((cx["time"], cy), e["dt"].strftime("%H:%M"), f_rowb)
        T((cx["cur"], cy), CURRENCY, f_row)
        rounded_icon(d, cx["imp"] + 6, cy - 12, IMPACTS[e["impact"]])
        title_txt = e["title"]
        max_w = cx["fc"] - 90 - cx["event"]
        efs = 23
        f_event = load_font(BOLD_CANDIDATES, efs)
        while d.textlength(title_txt, font=f_event) > max_w and efs > 15:
            efs -= 1
            f_event = load_font(BOLD_CANDIDATES, efs)
        mean = meaning_for(e["title"])
        if mean:
            T((cx["event"], cy - 14), title_txt, f_event)
            fs = 20
            while fs > 13:
                fm = load_font(FONT_CANDIDATES, fs)
                if d.textlength(mean, font=fm, direction="rtl", language="fa") <= max_w:
                    break
                fs -= 1
            d.text((cx["event"], cy + 18), mean, font=fm, fill=(255, 224, 130),
                   anchor="lm", direction="rtl", language="fa",
                   stroke_width=2, stroke_fill=(0, 0, 0, 255))
        else:
            T((cx["event"], cy), title_txt, f_event)
        T((cx["fc"], cy), e["forecast"], f_row, "white", "rm")
        T((cx["prev"], cy), e["previous"], f_row, "white", "rm")

    out = io.BytesIO()
    img.convert("RGB").save(out, "PNG", optimize=True)
    return out.getvalue()


# ---------------------------------------------------------------- telegram
def send_photo(png, caption):
    """Send a photo. Optional TELEGRAM_PROXY (e.g. http://127.0.0.1:10809) is used only for Telegram."""
    proxy = os.getenv("TELEGRAM_PROXY", "")
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{BOT_TOKEN}/sendPhoto",
            data={"chat_id": CHAT_ID, "caption": caption},
            files={"photo": ("news.png", png, "image/png")},
            proxies={"http": proxy, "https": proxy} if proxy else None,
            timeout=60,
        )
        r.raise_for_status()
    except requests.RequestException as e:  # never print the URL (it contains the bot token)
        code = getattr(getattr(e, "response", None), "status_code", None)
        raise RuntimeError(f"Telegram send failed: {type(e).__name__} (HTTP {code})") from None


def main():
    tz = ZoneInfo(TZ_NAME)
    if "--date" in sys.argv:  # e.g. python bot.py --dry --date 2026-12-04
        y, m, d_ = map(int, sys.argv[sys.argv.index("--date") + 1].split("-"))
        day = datetime(y, m, d_).date()
    else:
        day = (datetime.now(tz) + timedelta(days=DAY_OFFSET)).date()

    if "--test" in sys.argv:
        events = sample_events(day)
    else:
        events = fetch_events(day)
        print(f"Events found on {day} ({TZ_NAME}):")
        for e in events:
            print(f"  {e['dt']:%H:%M}  {e['impact']:<6}  {e['title']}  "
                  f"forecast={e['forecast'] or '-'}  previous={e['previous'] or '-'}")
        if not events:
            print(f"No USD high/medium news on {day}; nothing posted.")
            return

    png = render(events, day)
    if "--test" in sys.argv or "--dry" in sys.argv:
        with open(os.path.join(HERE, "out.png"), "wb") as f:
            f.write(png)
        print("Saved out.png")
        return

    caption = f"📅 USD high/medium impact news – {day.strftime('%A, %b %d')}"
    send_photo(png, caption)
    print("Posted.")

    # create one-time cron-job.org jobs: 1 minute after each release time
    try:
        import scheduler
        scheduler.schedule_results(events)
    except Exception as ex:  # never break the nightly post because of this
        print("Could not schedule result jobs:", ex)


if __name__ == "__main__":
    main()
