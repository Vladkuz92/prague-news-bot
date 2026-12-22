"""Сбор статистики просмотров канала (с 19.12.2026).

Раз в день читает открытую веб-страницу канала https://t.me/s/<канал>, собирает по каждому посту
число просмотров и сохраняет в stats.json. Gemini не нужен. Отчёт по этим данным раз в неделю
делает Claude (в чате пользователя).

stats.json:
{
  "channel": "PrazskaBleskovka",
  "updated": "2026-12-19T08:40:00+01:00",
  "posts": {
     "123": {"id": 123, "published": "2026-12-18T21:01:30+01:00", "slot": "21:00", "kind": "news",
             "headline": "...", "tags": ["#Безпека", ...], "views": 41, "forwards_hint": null,
             "history": {"2026-12-19": 41},
             "hot": "популярне в Telegram: 1200 переглядів" | null, "incident": true/false}   # с 22.12.2026, из posted.json
  }
}
"""
import datetime as dt
import html
import json
import os
import re
import sys
import time
from zoneinfo import ZoneInfo

import requests

CHANNEL = os.getenv("STATS_CHANNEL", "PrazskaBleskovka").lstrip("@")
STATS_FILE = "stats.json"
TZ = ZoneInfo("Europe/Prague")
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                         "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
           "Accept-Language": "uk,cs;q=0.8,en;q=0.6"}
MAX_PAGES = 60  # по ~20 постов на странице — хватит на ~1200 постов

# Расписание пражского бота: до 15.12.2026 — 8 постов, с 15.12 — 12 (см. bots/prague-news-bot.md).
OLD_SLOTS = {"08:30": "morning", "10:30": "lively", "12:00": "news", "13:30": "lively", "15:00": "news",
             "16:30": "news", "19:00": "news", "20:30": "lively"}
NEW_SLOTS = {"08:30": "morning", "09:30": "news", "11:00": "lively", "12:00": "news", "13:30": "lively",
             "14:30": "news", "15:30": "news", "16:30": "news", "17:30": "news", "19:00": "news",
             "20:00": "lively", "21:00": "news"}
NEW_SCHEDULE_FROM = dt.date(2026, 12, 15)


def parse_views(text):
    text = text.strip().replace(",", ".").upper()
    m = re.match(r"([\d.]+)\s*([KM]?)", text)
    if not m:
        return None
    num = float(m.group(1))
    return int(round(num * {"": 1, "K": 1000, "M": 1_000_000}[m.group(2)]))


def clean(fragment):
    fragment = re.sub(r"<br\s*/?>", "\n", fragment)
    fragment = re.sub(r"<[^>]+>", "", fragment)
    return html.unescape(fragment).strip()


def guess_slot(published):
    """Какой слот расписания был у поста: ближайший слот не позже времени выхода (опоздание до 90 мин)."""
    local = published.astimezone(TZ)
    slots = dict(NEW_SLOTS if local.date() >= NEW_SCHEDULE_FROM else OLD_SLOTS)
    if local.weekday() == 4:
        slots["17:00"] = "weekend"
    best = None
    for hhmm, kind in slots.items():
        h, m = map(int, hhmm.split(":"))
        start = local.replace(hour=h, minute=m, second=0, microsecond=0)
        late = (local - start).total_seconds() / 60
        if 0 <= late <= 90 and (best is None or late < best[2]):
            best = (hhmm, kind, late)
    if best:
        return best[0], best[1]
    return None, "manual"  # вне расписания: ручной/проверочный пост


def parse_page(page):
    posts = []
    # каждый пост начинается с <div class="tgme_widget_message_wrap ...">
    for block in re.split(r'<div class="tgme_widget_message_wrap', page)[1:]:
        m = re.search(r'data-post="[^"/]+/(\d+)"', block)
        if not m:
            continue
        pid = int(m.group(1))
        views_m = re.search(r'<span class="tgme_widget_message_views">([^<]+)</span>', block)
        time_m = re.search(r'<time[^>]+datetime="([^"]+)"', block)
        text_m = re.search(r'<div class="tgme_widget_message_text[^"]*"[^>]*>(.*?)</div>', block, re.S)
        if not time_m:
            continue
        text = clean(text_m.group(1)) if text_m else ""
        bold = re.search(r"<b>(.*?)</b>", text_m.group(1), re.S) if text_m else None
        headline = clean(bold.group(1)) if bold else text.split("\n")[0][:150]
        tags = sorted(set(re.findall(r"#[\w\u0400-\u04FF]+", text)))
        posts.append({
            "id": pid,
            "published": dt.datetime.fromisoformat(time_m.group(1)).astimezone(TZ).isoformat(),
            "views": parse_views(views_m.group(1)) if views_m else None,
            "headline": headline,
            "tags": tags,
            "length": len(text),
            "has_photo": "tgme_widget_message_photo" in block or "link_preview_image" in block,
        })
    return posts


def fetch_all():
    found = {}
    before = None
    for page_no in range(MAX_PAGES):
        url = f"https://t.me/s/{CHANNEL}" + (f"?before={before}" if before else "")
        r = requests.get(url, headers=HEADERS, timeout=30)
        r.raise_for_status()
        posts = parse_page(r.text)
        new = [p for p in posts if p["id"] not in found]
        for p in new:
            found[p["id"]] = p
        print(f"[ok] Страница {page_no + 1}: постов {len(posts)}, новых {len(new)}")
        if not new:
            break
        oldest = min(p["id"] for p in posts)
        if oldest <= 1:
            break
        before = oldest
        time.sleep(1.5)
    return found


def _norm(text):
    return re.sub(r"[^\w]+", " ", (text or "").lower()).strip()[:60]


def bot_flags():
    """С 22.12.2026: метки бота из posted.json (🔥 популярное, происшествие) — по нашему заголовку поста."""
    try:
        with open("posted.json", encoding="utf-8") as f:
            posted = json.load(f).get("posted", [])
    except (FileNotFoundError, ValueError):
        return {}
    flags = {}
    for p in posted:
        if p.get("headline") and ("hot" in p or "incident" in p):
            flags[_norm(p["headline"].replace("*", "").rstrip("!"))] = (p.get("hot"), bool(p.get("incident")))
    return flags


def main():
    try:
        with open(STATS_FILE, encoding="utf-8") as f:
            stats = json.load(f)
    except FileNotFoundError:
        stats = {"channel": CHANNEL, "posts": {}}
    found = fetch_all()
    if not found:
        print("[!] Не удалось прочитать ни одного поста — страница канала изменилась или недоступна")
        sys.exit(1)
    today = dt.datetime.now(TZ).date().isoformat()
    flags = bot_flags()
    for pid, p in found.items():
        rec = stats["posts"].setdefault(str(pid), {"id": pid, "history": {}})
        slot, kind = guess_slot(dt.datetime.fromisoformat(p["published"]))
        rec.update({k: p[k] for k in ("published", "headline", "tags", "length", "has_photo")})
        rec["slot"], rec["kind"] = slot, kind
        flag = flags.get(_norm(p["headline"]))
        if flag:
            rec["hot"], rec["incident"] = flag
        if p["views"] is not None:
            rec["views"] = p["views"]
            rec["history"][today] = p["views"]
    stats["channel"] = CHANNEL
    stats["updated"] = dt.datetime.now(TZ).isoformat(timespec="seconds")
    with open(STATS_FILE, "w", encoding="utf-8") as f:
        json.dump(stats, f, ensure_ascii=False, indent=1, sort_keys=False)
    views = [r.get("views") or 0 for r in stats["posts"].values()]
    print(f"[ok] Постов в статистике: {len(views)}, просмотров всего: {sum(views)}")
    marked = [r for r in stats["posts"].values() if "incident" in r]
    print(f"[ok] С метками бота: {len(marked)} (🔥 {sum(1 for r in marked if r.get('hot'))}, "
          f"происшествий {sum(1 for r in marked if r.get('incident'))})")


if __name__ == "__main__":
    main()
