"""
Новостной бот для Telegram-канала «Празька блискавка» (@PrazskaBleskovka) — новости Праги для украинцев.
(До 13.12.2026 постил в группу @UkrainianPraha.)

Расписание (по Праге/Берлину — один часовой пояс):
  ☀️ 8:30   — утренний пост: точная погода на день (Open-Meteo) + одна полезная новость
  😁 13:30  — короткий живой пост о Праге или Чехии
  📰 19:00  — главная новость дня для украинцев: законы, временная защита, работа, жильё, город

Как работает пост:
  1. Собирает свежие новости (последние 24 часа) из чешских сайтов и Google News (чешский и украинский).
  2. Gemini выбирает ОДНУ новость, самую важную/интересную для украинцев в Праге, которой ещё не было.
  3. Бот открывает саму статью и даёт Gemini её полный текст — так меньше неточностей.
  4. Gemini пишет пост на украинском (переводит и пересказывает); бот публикует его с картинкой
     из статьи и запоминает в posted.json, чтобы не повторяться.
"""

import datetime as dt
import html
import json
import os
import re
import sys
import time
from urllib.parse import quote_plus, urljoin, urlparse
from zoneinfo import ZoneInfo

import feedparser
import requests

# ----------------------------- НАСТРОЙКИ -----------------------------

TIMEZONE = ZoneInfo(os.getenv("TIMEZONE", "Europe/Prague"))


def _times(name, default):
    return [t.strip() for t in os.getenv(name, default).split(",") if t.strip()]


# Время постов (по Праге), формат ЧЧ:ММ через запятую.
MORNING_TIMES = _times("MORNING_TIMES", "8:30")
LIVELY_TIMES = _times("LIVELY_TIMES", "11:00,13:30,20:00")
NEWS_TIMES = _times("NEWS_TIMES", "9:30,12:00,14:30,15:30,16:30,17:30,19:00,21:00")  # 12 постов в день с 15.12.2026
WEEKEND_TIMES = _times("WEEKEND_TIMES", "17:00")  # афиша «Куди піти на вихідних» — только по пятницам
WEEKEND_WEEKDAY = 4  # пятница (понедельник = 0)
STYLES = ("morning", "lively", "news", "weekend", "weekend_check")
MANUAL_STYLE = os.getenv("POST_STYLE", "news")  # для ручного запуска: morning, lively, news, weekend, weekend_check
SLOT_WINDOW_MIN = 90  # GitHub часто опаздывает — пост выходит, если опоздание до 1,5 часа (берётся самый поздний слот)
LANGUAGE = os.getenv("POST_LANGUAGE", "українською мовою")

TELEGRAM_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT = os.getenv("TELEGRAM_CHAT", "")  # @адрес канала (@PrazskaBleskovka) или числовой ID (-100…)
GEMINI_KEY = os.getenv("GEMINI_API_KEY", "")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "")  # можно задать вручную; иначе бот выберет сам
GEMINI_API = "https://generativelanguage.googleapis.com/v1beta"
PREFERRED_MODELS = [m.strip() for m in os.getenv("PREFERRED_MODELS", "gemini-3.8-flash,gemini-3.6-flash,gemini-3-flash-preview").split(",") if m.strip()]
GEMINI_TIME_BUDGET = 8 * 60  # не дольше 8 минут на один запрос к ИИ
GEMINI_ROUNDS = 1            # кругов по моделям при перегрузке (было 4, с 14.12 — 2, с 22.12 — 1: неудачные попытки Google тоже засчитывает в дневной лимит; дальше ждём будильника-повтора через 40 мин)
GEMINI_PAUSE = 13            # секунд между попытками: бесплатно 5 запросов в минуту на модель
GEMINI_TIMEOUT = 120         # сколько секунд ждать ответа одной модели (длинный пост пишется долго)

FORCE = os.getenv("FORCE", "false").lower() == "true"     # запуск вручную — постить сразу
DRY_RUN = os.getenv("DRY_RUN", "false").lower() == "true"  # не отправлять, только показать
DRY_RUN_SKIP_IMAGE_CHECK = False  # True — не проверять картинку (только для отладки)

STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "posted.json")
MAX_AGE_HOURS = 24
MAX_ITEMS_FOR_AI = 90
ARTICLE_CHARS = 6000  # сколько текста статьи отдаём ИИ

PRAGUE_LAT, PRAGUE_LON = 50.0755, 14.4378


def _gnews(query, lang="cs", days=1):
    region = {"cs": "CZ", "uk": "UA"}[lang]
    return (f"https://news.google.com/rss/search?q={quote_plus(query + f' when:{days}d')}"
            f"&hl={lang}&gl={region}&ceid={region}:{lang}")


FEEDS = {
    # сайты для украинцев и иностранцев в Чехии (в приоритете при выборе новости)
    "ProUkrainu": "https://proukrainu.blesk.cz/rss",
    "IC Praha": "https://www.icpraha.com/feed/",
    "Google News: ProUkrainu": _gnews("site:proukrainu.blesk.cz", "uk", 2),
    "Google News: Vinegret": _gnews("site:vinegret.cz", "uk", 2),
    "Google News: 420on": _gnews("site:420on.cz", "uk", 2),
    "Google News: Naši Ukrajinci": _gnews("site:nasiukrajinci.cz", "uk", 7),
    "Google News: Metropole všech": _gnews("site:metropolevsech.eu", "cs", 7),
    # крупные чешские новостные сайты
    "ČT24": "https://ct24.ceskatelevize.cz/rss/hlavni-zpravy",
    "iROZHLAS": "https://www.irozhlas.cz/rss/irozhlas",
    "iROZHLAS Domov": "https://www.irozhlas.cz/rss/irozhlas/section/zpravy-domov",
    "Novinky.cz": "https://www.novinky.cz/rss",
    "Seznam Zprávy": "https://www.seznamzpravy.cz/rss",
    # Google News: Прага, украинцы в Чехии, транспорт
    "Google News: Praha": _gnews("Praha"),
    "Google News: Ukrajinci v Česku": _gnews(
        "Ukrajinci OR \"dočasná ochrana\" OR \"uprchlíci z Ukrajiny\" OR \"lex Ukrajina\"", "cs", 3),
    "Google News: doprava Praha": _gnews(
        "DPP OR výluka OR tramvaje OR metro OR \"Lítačka\" Praha"),
    "Google News: Чехія (укр.)": _gnews(
        "Чехія українці OR Прага OR \"тимчасовий захист\" Чехія", "uk"),
    # добавлено 13.12.2026: сайты, которые не пускают бота напрямую, — через поиск Google News
    "Google News: AroundPrague": _gnews("site:aroundprague.cz", "cs", 2),
    "Google News: New in Prague": _gnews("site:newinprague.cz", "cs", 7),
    "Google News: iDNES Praha": _gnews("site:idnes.cz Praha"),
    # с 22.12.2026: происшествия в Праге (решение пользователя: ~30% постов)
    "Google News: události Praha": _gnews("Praha (nehoda OR požár OR krádež OR policie OR hasiči OR záchranáři OR zadržel OR vykradl)"),
    # добавлено 13.12.2026: сбои транспорта PID (берём только крупное в самой Праге, см. FEED_FILTERS)
    "PID mimořádnosti": "https://pid.cz/feed/rss-mimoradnosti",
}

# Фильтр для отдельных лент: новость берётся, только если в заголовке/описании есть такие слова.
# В ленте PID много мелких сбоев автобусов в области — оставляем метро, трамваи и перекрытия в Праге.
FEED_FILTERS = {
    "PID mimořádnosti": re.compile(r"\bmetr|tramvaj|Praha|Praze|pražsk|uzavírk|výluk|přerušen", re.I),
}

# Источники, которые пишут прямо для украинцев — ИИ видит их со звёздочкой ⭐ и выбирает в первую очередь.
# Мэрия (Metropole všech) и МВД (Naši Ukrajinci) без звёздочки с 10.12.2026: там в основном справки, а не новости.
PRIORITY_SITES = re.compile(r"proukrainu|vinegret|420on|icpraha|ic praha|integrační centrum", re.I)
# Для страниц со старыми материалами (портал МВД, мэрия) — разрешаем возраст до 7 дней
SLOW_FEEDS = {"Google News: New in Prague": 7 * 24, "Google News: Naši Ukrajinci": 7 * 24, "Google News: Metropole všech": 7 * 24,
              "Google News: Ukrajinci v Česku": 3 * 24, "Google News: ProUkrainu": 48,
              "Google News: Vinegret": 48, "Google News: 420on": 48}

# ---- Telegram-каналы про Прагу и Чехию (с 19.12.2026, решение пользователя) ----
# Бот читает открытую страницу t.me/s/<канал> (без входа в Telegram). Правила (решение пользователя):
#  - название и @имя чужого канала в наших постах НИКОГДА не появляются (не рекламируем другие каналы);
#  - есть ссылка на статью СМИ — пишем по статье, «Джерело» = сайт статьи (как у обычных новостей);
#  - ссылки нет, но канал называет источник (Novinky, полиция…) — «Джерело: <источник>» без ссылки;
#  - источник не назван — строки «Джерело» нет;
#  - без ссылки пост канала берётся, только если в нём от MIN_ARTICLE_CHARS символов текста;
#  - реклама, розыгрыши, дайджесты со множеством ссылок — отбрасываются;
#  - фото из канала не берём (на них часто водяной знак чужого канала).
TG_CHANNELS = {
    # канал: (приоритет ⭐, собственные сайты канала — ссылки на них не считаем статьёй СМИ)
    "praga_chehiya_czech": (True, ()),
    "help_UA_Czech": (True, ()),
    "the_cesko": (False, ("the-cesko.cz", "thecesko.cz")),
    "czech_info": (False, ()),
    "icizinec": (False, ("icizinec",)),
}
TG_SKIP_LINK = re.compile(r"t\.me/|telegram\.|instagram\.|facebook\.|fb\.com|youtube\.|youtu\.be|tiktok\.|"
                          r"bit\.ly|telegra\.ph|wa\.me|forms\.gle|linktr\.ee", re.I)
TG_ADS = re.compile(r"реклам|#ad\b|промокод|розыгрыш|розіграш|erid|партнерск|партнёрск|"
                    r"скидк\w* по ссылке|переходи(те)? по ссылке|вакансі|вакансии", re.I)
# Известные СМИ: если канал их называет, ставим «Джерело: <название>» без ссылки
# (полицию/МВД не ищем: «сообщите в полицию» — совет, а не источник)
TG_SOURCES = [
    (r"novinky", "Novinky.cz"), (r"irozhlas|český rozhlas|чешское радио|чеське радіо", "iROZHLAS"),
    (r"čt24|ct24|česk[áé] televiz|чешское телевидение|чеське телебачення", "ČT24"),
    (r"seznam ?zpr", "Seznam Zprávy"), (r"idnes", "iDNES.cz"), (r"blesk", "Blesk"), (r"deník|denik", "Deník"),
    (r"aktuálně|aktualne", "Aktuálně.cz"), (r"proukrainu", "ProUkrainu"), (r"\bčtk\b|\bctk\b|ЧТК", "ČTK"),
    (r"radio prague|radio praha", "Radio Prague"), (r"expats\.cz", "Expats.cz"),
]
TG_MAX_LINKS = 3  # больше внешних ссылок в посте — это дайджест, не одна новость

HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; PragueNewsBot/1.0)"}
BROWSER_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/140.0 Safari/537.36",
    "Accept-Language": "cs-CZ,cs;q=0.9,uk;q=0.8,en;q=0.7",
}

MONTHS_UK = ["січня", "лютого", "березня", "квітня", "травня", "червня",
             "липня", "серпня", "вересня", "жовтня", "листопада", "грудня"]

# Коды погоды Open-Meteo (WMO) → описание
WEATHER_UK = {
    0: ("ясно", "☀️"), 1: ("переважно ясно", "🌤"), 2: ("мінлива хмарність", "⛅️"), 3: ("хмарно", "☁️"),
    45: ("туман", "🌫"), 48: ("туман з інеєм", "🌫"),
    51: ("легка мряка", "🌦"), 53: ("мряка", "🌦"), 55: ("сильна мряка", "🌧"),
    56: ("крижана мряка", "🧊"), 57: ("сильна крижана мряка", "🧊"),
    61: ("невеликий дощ", "🌦"), 63: ("дощ", "🌧"), 65: ("сильний дощ", "🌧"),
    66: ("крижаний дощ", "🧊"), 67: ("сильний крижаний дощ", "🧊"),
    71: ("невеликий сніг", "🌨"), 73: ("сніг", "🌨"), 75: ("сильний снігопад", "❄️"), 77: ("снігова крупа", "🌨"),
    80: ("короткочасний дощ", "🌦"), 81: ("злива", "🌧"), 82: ("сильна злива", "⛈"),
    85: ("снігопад", "🌨"), 86: ("сильний снігопад", "❄️"),
    95: ("гроза", "⛈"), 96: ("гроза з градом", "⛈"), 99: ("сильна гроза з градом", "⛈"),
}


# ----------------------------- СОСТОЯНИЕ -----------------------------

def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            state = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        state = {}
    state.setdefault("posted", [])
    state.setdefault("slots", [])
    return state


def save_state(state):
    state["posted"] = state["posted"][-400:]
    state["slots"] = state["slots"][-60:]
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def current_slot():
    """Возвращает (метка слота, вид поста) или (None, None), если сейчас не время поста.
    Если подходят несколько слотов, берётся самый поздний."""
    now = dt.datetime.now(TIMEZONE)
    if FORCE:
        style = MANUAL_STYLE if MANUAL_STYLE in STYLES else "news"
        return now.strftime("%Y-%m-%d %H:%M manual"), style
    minutes_now = now.hour * 60 + now.minute
    best = None
    plan = [(MORNING_TIMES, "morning"), (LIVELY_TIMES, "lively"), (NEWS_TIMES, "news")]
    if now.weekday() == WEEKEND_WEEKDAY:
        plan.append((WEEKEND_TIMES, "weekend"))
    for times, style in plan:
        for t in times:
            h, m = (int(x) for x in t.split(":"))
            start = h * 60 + m
            if start <= minutes_now < start + SLOT_WINDOW_MIN and (best is None or start > best[0]):
                best = (start, now.strftime("%Y-%m-%d ") + f"{h:02d}:{m:02d}", style)
    return (best[1], best[2]) if best else (None, None)


# ----------------------------- НОВОСТИ -----------------------------

def clean_text(raw, limit=300):
    text = re.sub(r"<[^>]+>", " ", raw or "")
    text = html.unescape(text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit]


IMG_RE = re.compile(r"<img[^>]+src=[\"']([^\"']+)", re.I)


def image_from_entry(entry):
    """Ищет картинку новости прямо в RSS."""
    for key in ("media_content", "media_thumbnail"):
        for media in entry.get(key) or []:
            url = media.get("url", "")
            if url.startswith("http") and media.get("medium", "image") == "image":
                return url
    for enc in entry.get("enclosures") or []:
        if str(enc.get("type", "")).startswith("image") and enc.get("href", "").startswith("http"):
            return enc["href"]
    raw = " ".join([entry.get("summary") or ""] + [c.get("value", "") for c in entry.get("content") or []])
    found = IMG_RE.search(raw)
    return html.unescape(found.group(1)) if found and found.group(1).startswith("http") else ""


def decode_google_link(url):
    """Раскрывает ссылку Google News (news.google.com/rss/articles/…) в настоящий адрес статьи."""
    found = re.search(r"/articles/([^/?#]+)", url)
    if not found:
        return ""
    gid = found.group(1)
    for page_url in (f"https://news.google.com/articles/{gid}", f"https://news.google.com/rss/articles/{gid}"):
        try:
            page = requests.get(page_url, headers=BROWSER_HEADERS, timeout=20).text
            sig = re.search(r'data-n-a-sg="([^"]+)"', page)
            ts = re.search(r'data-n-a-ts="([^"]+)"', page)
            if not sig or not ts:
                continue
            inner = ('["garturlreq",[["X","X",["X","X"],null,null,1,1,"US:en",null,1,null,null,null,null,null,0,1],'
                     f'"X","X",1,[1,1,1],1,1,null,0,0,null,0],"{gid}",{ts.group(1)},"{sig.group(1)}"]')
            r = requests.post("https://news.google.com/_/DotsSplashUi/data/batchexecute",
                              headers={**BROWSER_HEADERS,
                                       "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8"},
                              data={"f.req": json.dumps([[["Fbv4je", inner]]])}, timeout=20)
            r.raise_for_status()
            chunk = r.text.split("\n\n", 1)[1]
            data = json.loads(chunk)
            real = json.loads(data[0][2])[1]
            if isinstance(real, str) and real.startswith("http") and "news.google.com" not in real:
                return real
        except Exception as e:
            print(f"[!] Не удалось раскрыть ссылку Google News ({page_url[:40]}…): {e}")
    return ""


def resolve_google_link(url):
    """Google News даёт ссылку-переадресацию — пробуем узнать настоящий адрес статьи."""
    if "news.google.com" not in url:
        return url
    real = decode_google_link(url)
    if real:
        return real
    try:
        r = requests.get(url, headers=BROWSER_HEADERS, timeout=20, allow_redirects=True)
        if "news.google.com" not in r.url:
            return r.url
        for pattern in (r'data-n-au="(https?://[^"]+)"', r'<a[^>]+href="(https?://(?!news\.google|www\.google)[^"]+)"'):
            found = re.search(pattern, r.text)
            if found:
                return html.unescape(found.group(1))
    except Exception as e:
        print(f"[!] Не удалось раскрыть ссылку Google News: {e}")
    return url


# с 20.12.2026: мировые разделы чешских сайтов — не показываем ИИ (11:00 вышла история из США про плюшевую выдру)
WORLD_RE = re.compile(r"novinky\.cz/clanek/(zahranicni|koktejl)|irozhlas\.cz/zpravy-svet|ct24\.ceskatelevize\.cz/(clanek/)?svet|"
                      r"seznamzpravy\.cz/(clanek|sekce)/zahranicni|idnes\.cz/zpravy/zahranicni|aktualne\.cz/zahranici|"
                      r"denik\.cz/ze_sveta|blesk\.cz/zpravy-svet|/zahranici/|/zahranicni/|/svet/", re.I)


def fetch_news(feeds=None, max_age_hours=MAX_AGE_HOURS):
    now = dt.datetime.now(dt.timezone.utc)
    items = []
    for source, url in (feeds or FEEDS).items():
        source_max_age = max(max_age_hours, SLOW_FEEDS.get(source, 0))
        try:
            resp = requests.get(url, headers=HEADERS, timeout=20)
            resp.raise_for_status()
            feed = feedparser.parse(resp.content)
        except Exception as e:  # один сломанный сайт не должен ломать всё
            print(f"[!] {source}: не удалось загрузить ({e})")
            continue

        count = 0
        for entry in feed.entries[:40]:
            title = clean_text(entry.get("title"), 200)
            link = entry.get("link", "").strip()
            if not title or not link or WORLD_RE.search(link):
                continue
            stamp = entry.get("published_parsed") or entry.get("updated_parsed")
            if stamp:
                published = dt.datetime(*stamp[:6], tzinfo=dt.timezone.utc)
                age_h = (now - published).total_seconds() / 3600
                if age_h > source_max_age or age_h < -2:
                    continue
            else:
                age_h = None
            content = " ".join(c.get("value", "") for c in entry.get("content") or [])
            summary = clean_text(entry.get("summary") or entry.get("description"))
            if source in FEED_FILTERS and not FEED_FILTERS[source].search(title + " " + summary):
                continue
            real_source = source
            if "news.google.com" in url:
                src_tag = entry.get("source") or {}
                real_source = src_tag.get("title") or source
                summary = title  # у Google News описание — это просто заголовок
                image = ""       # картинка в ленте Google — это значок Google, берём из самой статьи
            else:
                image = image_from_entry(entry)
            items.append({
                "priority": bool(PRIORITY_SITES.search(real_source + " " + source + " " + link)),
                "source": real_source,
                "title": title,
                "link": link,
                "summary": summary,
                "rss_text": clean_text(content or entry.get("summary") or "", ARTICLE_CHARS),
                "image": image,
                "age_h": age_h,
            })
            count += 1
        print(f"[ok] {source}: {count} свежих новостей")
    return items


def _tg_clean(fragment):
    fragment = re.sub(r"<br\s*/?>", "\n", fragment)
    fragment = re.sub(r"<[^>]+>", "", fragment)
    return html.unescape(fragment).strip()


def _tg_views(raw):
    raw = raw.strip().replace(",", ".").upper()
    mult = 1000 if raw.endswith("K") else 1_000_000 if raw.endswith("M") else 1
    try:
        return int(float(raw.rstrip("KM")) * mult)
    except ValueError:
        return None


TG_HOT_RATIO = 1.5  # с 22.12.2026: пост канала набрал в 1,5 раза больше просмотров в час, чем обычно у этого канала → 🔥


def mark_tg_hot(items, channel):
    """С 22.12.2026 (решение пользователя): популярное в Telegram-каналах — 🔥 для ИИ.
    Каналы разного размера, а свежие посты ещё не набрали просмотров, поэтому сравниваем
    «просмотры в час» с серединой (медианой) по этому каналу."""
    own = [it for it in items if it.get("tg_channel") == channel and it.get("tg_views")]
    if len(own) < 3:
        return
    rate = {id(it): it["tg_views"] / max(it["age_h"], 1.0) for it in own}
    middle = sorted(rate.values())[len(rate) // 2]
    for it in own:
        if it["age_h"] >= 1 and rate[id(it)] >= middle * TG_HOT_RATIO:
            it["hot"] = f"популярне в Telegram: {it['tg_views']} переглядів"


def fetch_telegram(max_age_hours=MAX_AGE_HOURS):
    """Свежие посты открытых Telegram-каналов (страница t.me/s/<канал>) — как новости для выбора ИИ."""
    now = dt.datetime.now(dt.timezone.utc)
    items = []
    for channel, (priority, own_sites) in TG_CHANNELS.items():
        try:
            r = requests.get(f"https://t.me/s/{channel}", headers=BROWSER_HEADERS, timeout=20)
            r.raise_for_status()
            page = r.text
        except Exception as e:
            print(f"[!] Telegram {channel}: не удалось загрузить ({e})")
            continue
        count = skipped = 0
        for block in re.split(r'<div class="tgme_widget_message_wrap', page)[1:]:
            m = re.search(r'data-post="[^"/]+/(\d+)"', block)
            time_m = re.search(r'<time[^>]+datetime="([^"]+)"', block)
            text_m = re.search(r'<div class="tgme_widget_message_text[^"]*"[^>]*>(.*?)</div>', block, re.S)
            if not (m and time_m and text_m):
                continue
            published = dt.datetime.fromisoformat(time_m.group(1)).astimezone(dt.timezone.utc)
            age_h = (now - published).total_seconds() / 3600
            if age_h > max_age_hours or age_h < -2:
                continue
            raw = text_m.group(1)
            if "tgme_widget_message_forwarded_from" in block:
                skipped += 1  # репост из другого канала
                continue
            links = []
            for href in re.findall(r'<a[^>]+href="([^"]+)"', raw):
                href = html.unescape(href)
                if (href.startswith("http") and not TG_SKIP_LINK.search(href)
                        and not any(site in href for site in own_sites) and href not in links):
                    links.append(href)
            # убираем подписи канала: строки с @именами, ссылками на Telegram, «подписаться», «реклама: @…»
            lines = [ln for ln in _tg_clean(raw).split("\n")
                     if not re.search(r"@\w{4,}|t\.me/|подпис|підпис|наш канал|наш чат", ln, re.I)]
            text = "\n".join(ln for ln in lines if ln.strip()).strip()
            if TG_ADS.search(text) or len(links) > TG_MAX_LINKS:
                skipped += 1
                continue
            bold = re.search(r"<b>(.*?)</b>", raw, re.S)
            title = clean_text(_tg_clean(bold.group(1)) if bold else "", 200)
            if len(re.findall(r"\w", title)) < 15:  # жирным бывает только эмодзи — берём первую строку
                title = clean_text(text.split("\n")[0], 200)
            if not title or len(text) < 60:
                continue
            views_m = re.search(r'<span class="tgme_widget_message_views">([^<]+)</span>', block)
            photo_m = re.search(r"tgme_widget_message_photo_wrap[^>]*background-image:url\('([^']+)'\)", block)
            item = {
                "tg_photo": photo_m.group(1) if photo_m else "",
                "tg_views": _tg_views(views_m.group(1)) if views_m else None,
                "priority": priority,
                "title": title,
                "summary": clean_text(text, 300),
                "rss_text": text[:ARTICLE_CHARS],
                "image": "",  # фото канала не берём (водяные знаки чужого канала)
                "age_h": age_h,
                "tg_channel": channel,
                "tg_published": published,
            }
            if links:
                # есть ссылка на статью СМИ — дальше как обычная новость, источник = сайт статьи
                host = urlparse(links[0]).netloc.replace("www.", "")
                item.update(link=links[0], source=host, tg_link_post=f"https://t.me/{channel}/{m.group(1)}")
            else:
                named = next((name for pat, name in TG_SOURCES if re.search(pat, text, re.I)), "")
                item.update(link=f"https://t.me/{channel}/{m.group(1)}", source=named or "Telegram",
                            tg_only=True, tg_source=named)
            items.append(item)
            count += 1
        mark_tg_hot(items, channel)
        print(f"[ok] Telegram {channel}: {count} свежих постов (отброшено реклама/репосты/дайджесты: {skipped})")
    return items


TRENDS_RSS = "https://trends.google.com/trending/rss?geo=CZ"  # с 22.12.2026: что сейчас ищут в Чехии


def fetch_trends():
    """Google Trends «Trending now» по Чехии: темы, которые ищут больше обычного, и статьи к ним.
    Возвращает (список тем, список статей-новостей). Ошибка — пустые списки, пост выходит без трендов."""
    try:
        r = requests.get(TRENDS_RSS, headers=BROWSER_HEADERS, timeout=20)
        r.raise_for_status()
        xml = r.text
    except Exception as e:
        print(f"[!] Google Trends: не удалось загрузить ({e})")
        return [], []
    topics, items = [], []
    for block in re.findall(r"<item>(.*?)</item>", xml, re.S):
        term = re.search(r"<title>(.*?)</title>", block, re.S)
        if not term:
            continue
        term = html.unescape(re.sub(r"<!\[CDATA\[|\]\]>", "", term.group(1))).strip()
        traffic = re.search(r"<ht:approx_traffic>(.*?)</ht:approx_traffic>", block)
        traffic = traffic.group(1).strip() if traffic else ""
        topics.append(term)
        for news in re.findall(r"<ht:news_item>(.*?)</ht:news_item>", block, re.S)[:2]:
            t = re.search(r"<ht:news_item_title>(.*?)</ht:news_item_title>", news, re.S)
            u = re.search(r"<ht:news_item_url>(.*?)</ht:news_item_url>", news, re.S)
            if not (t and u):
                continue
            link = html.unescape(re.sub(r"<!\[CDATA\[|\]\]>", "", u.group(1))).strip()
            title = clean_text(re.sub(r"<!\[CDATA\[|\]\]>", "", t.group(1)), 200)
            if WORLD_RE.search(link):
                continue
            items.append({"priority": False, "title": title, "link": link,
                          "source": urlparse(link).netloc.replace("www.", ""), "summary": title,
                          "rss_text": "", "image": "", "age_h": None,
                          "hot": f"тренд Google у Чехії: «{term}» {traffic}".strip()})
    print(f"[ok] Google Trends: {len(topics)} тем, {len(items)} статей")
    return topics, items


def mark_trend_hot(items, topics):
    """Новость, в заголовке которой есть тема из трендов Google по Чехии, — тоже 🔥."""
    for it in items:
        if it.get("hot"):
            continue
        title = (it.get("title") or "").lower()
        for term in topics:
            words = [w for w in re.findall(r"\w+", term.lower()) if len(w) >= 4]
            if words and all(w[:6] in title for w in words):
                it["hot"] = f"тренд Google у Чехії: «{term}»"
                break


def normalize_link(link):
    return link.split("?")[0].rstrip("/").lower()


# ---- защита от повторов по смыслу заголовка ----
REPEAT_DAYS = 7          # сколько дней помнить опубликованные истории
REPEAT_SIMILARITY = 0.6  # доля общих слов, при которой заголовки считаются одной историей


def title_words(title):
    """Значимые слова заголовка: без хвоста « - Источник», без коротких слов, в нижнем регистре."""
    t = str(title or "")
    parts = re.split(r"\s+[-–—|]\s+", t)
    if len(parts) > 1 and len(parts[-1]) <= 40:  # хвост с названием сайта (« - ProUkrainu»)
        t = " ".join(parts[:-1])
    return {w[:6] for w in re.findall(r"[^\W\d_]{4,}", t.lower())}  # первые 6 букв — чтобы «допомогу/допомоги» совпали


def same_story(a, b):
    wa, wb = title_words(a), title_words(b)
    if len(wa) < 3 or len(wb) < 3:
        return False
    common = len(wa & wb)
    return common >= 4 and common / min(len(wa), len(wb)) >= REPEAT_SIMILARITY


def recent_posted(state, days=REPEAT_DAYS):
    border = (dt.datetime.now(TIMEZONE) - dt.timedelta(days=days)).strftime("%Y-%m-%d")
    return [p for p in state["posted"] if p.get("date", "") >= border]


# с 30.12.2026 (решение пользователя: «слишком много новостей про зоопарк, все про скидки» — 7 постов за 18–30.12):
# тема не чаще одного поста за TOPIC_DAYS дней; список можно расширять
TOPIC_DAYS = 7
TOPIC_LIMITS = {
    "зоопарк": re.compile(r"zoo|зоопарк|зоосад", re.I),
}


def topic_of(text):
    for name, rx in TOPIC_LIMITS.items():
        if rx.search(text or ""):
            return name
    return None


def topic_used(item, state):
    """Название темы, если пост на эту тему уже был за TOPIC_DAYS дней, иначе None."""
    topic = topic_of(" ".join([item.get("title", ""), item.get("link", "")]))
    if not topic:
        return None
    for p in recent_posted(state, TOPIC_DAYS):
        if topic_of(" ".join([p.get("headline", ""), p.get("source_title", ""), p.get("link", "")])) == topic:
            return topic
    return None


def already_posted(item_title, link, state):
    """True, если эта статья или эта же история уже выходили за последние дни."""
    key = normalize_link(link)
    for p in recent_posted(state):
        if normalize_link(p["link"]) == key:
            return True
        if same_story(item_title, p.get("source_title")) or same_story(item_title, p.get("headline")):
            return True
    return False


# Сайты-справочники: много страниц-инструкций без даты, Google News выдаёт их за свежие (случай 10.12.2026)
REFERENCE_SITES = re.compile(r"metropolevsech\.eu|nasiukrajinci\.cz", re.I)
MAX_ARTICLE_AGE_DAYS = 30  # статья старше — не новость


def _parse_date(text):
    found = re.search(r"(20\d\d)-(\d\d)-(\d\d)", text or "")
    if found:
        try:
            return dt.date(int(found.group(1)), int(found.group(2)), int(found.group(3)))
        except ValueError:
            return None
    return None


def article_date(page, image):
    """Настоящая дата статьи: (дата, откуда взята) или (None, "")."""
    for pattern in (r'<meta[^>]+(?:property|name|itemprop)=["\'](?:article:published_time|datePublished|'
                    r'pubdate|publishdate|date|dc\.date)["\'][^>]+content=["\']([^"\']+)',
                    r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+(?:property|name|itemprop)=["\']'
                    r'(?:article:published_time|datePublished)["\']',
                    r'"datePublished"\s*:\s*"([^"]+)"'):
        found = re.search(pattern, page, re.I)
        if found and _parse_date(found.group(1)):
            return _parse_date(found.group(1)), "дата публикации на странице"
    # запасной признак: папка загрузки картинки вида /2024/06/
    for src in [image] + re.findall(r'<img[^>]+src=["\']([^"\']+)', page)[:10]:
        found = re.search(r"/(20\d\d)/(0[1-9]|1[0-2])/", src or "")
        if found:
            return dt.date(int(found.group(1)), int(found.group(2)), 1), "папка картинки"
    return None, ""


MIN_ARTICLE_CHARS = 400  # с 19.12.2026: меньше — пост вышел бы «по заголовку» (Pražský deník, 91 символ)
ARTICLE_FAILED = "не открылась"  # с 13.12.2026: сайт не пустил бота — берём другую новость (нет ни текста, ни картинки)


def load_article(url):
    """Открывает статью: возвращает (полный текст, картинка og:image, дата статьи, откуда дата)."""
    try:
        r = requests.get(url, headers=BROWSER_HEADERS, timeout=20)
        r.raise_for_status()
        page = r.text[:800000]
    except Exception as e:
        print(f"[!] Не удалось открыть статью: {e}")
        return "", "", None, ARTICLE_FAILED

    image = ""
    for prop in ("og:image", "twitter:image"):
        for pattern in (rf'<meta[^>]+(?:property|name)=["\']{prop}["\'][^>]+content=["\']([^"\']+)',
                        rf'<meta[^>]+content=["\']([^"\']+)["\'][^>]+(?:property|name)=["\']{prop}["\']'):
            found = re.search(pattern, page, re.I)
            if found and found.group(1).startswith("http"):
                image = html.unescape(found.group(1))
                break
        if image:
            break

    body = re.sub(r"(?is)<(script|style|noscript|nav|header|footer|aside|form)[^>]*>.*?</\1>", " ", page)
    article = re.search(r"(?is)<article[^>]*>(.*?)</article>", body)
    if article:
        body = article.group(1)
    paragraphs = [clean_text(p, 2000) for p in re.findall(r"(?is)<p[^>]*>(.*?)</p>", body)]
    paragraphs = [p for p in paragraphs if len(p) > 40]
    text = "\n".join(paragraphs)[:ARTICLE_CHARS]
    published, how = article_date(page, image)
    return text, image, published, how


def too_old(item, published, how):
    """Причина отказа (строка), если статья старая или справка без даты; иначе пустая строка."""
    reference = bool(REFERENCE_SITES.search(item["link"]))
    if published:
        age = (dt.datetime.now(TIMEZONE).date() - published).days
        # папка картинки — признак неточный, доверяем ему только на сайтах-справочниках
        if age > MAX_ARTICLE_AGE_DAYS and (how != "папка картинки" or reference):
            return f"статья старая: {published.isoformat()} ({how}), {age} дн."
        return ""
    if reference:
        return "страница сайта-справочника без даты — похоже на справку, а не на новость"
    return ""


# ----------------------------- ПОГОДА -----------------------------

def get_weather():
    """Точная погода на сегодня в Праге (Open-Meteo, бесплатно, без ключа)."""
    r = requests.get("https://api.open-meteo.com/v1/forecast", params={
        "latitude": PRAGUE_LAT, "longitude": PRAGUE_LON, "timezone": "Europe/Prague", "forecast_days": 1,
        "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max,"
                 "precipitation_sum,wind_speed_10m_max,wind_gusts_10m_max",
    }, headers=HEADERS, timeout=20)
    r.raise_for_status()
    d = {k: v[0] for k, v in r.json()["daily"].items()}
    return d


def weather_block(w):
    name, emoji = WEATHER_UK.get(int(w.get("weather_code") or 0), ("", "🌡"))
    tmin, tmax = round(w["temperature_2m_min"]), round(w["temperature_2m_max"])
    fmt = lambda t: f"+{t}" if t > 0 else str(t)
    lines = [f"{emoji} <b>Погода в Празі:</b> {name}, від {fmt(tmin)}° до {fmt(tmax)}°"]
    details = []
    rain = w.get("precipitation_probability_max")
    if rain is not None:
        details.append(f"☔️ опади: {round(rain)}%")
    wind = w.get("wind_speed_10m_max")
    if wind is not None:
        details.append(f"💨 вітер до {round(wind)} км/год")
    if details:
        lines.append(" · ".join(details))
    # короткие предупреждения — по точным цифрам, без ИИ
    warn = []
    gusts = w.get("wind_gusts_10m_max") or 0
    if gusts >= 60:
        warn.append(f"⚠️ Сильні пориви вітру — до {round(gusts)} км/год")
    if tmin <= -10:
        warn.append("⚠️ Сильний мороз — вдягайтеся тепліше")
    if tmax >= 32:
        warn.append("⚠️ Спека — пийте більше води")
    if tmin <= 0 and (w.get("precipitation_sum") or 0) > 0:
        warn.append("⚠️ Можлива ожеледиця — обережно на тротуарах і дорогах")
    if int(w.get("weather_code") or 0) in (95, 96, 99):
        warn.append("⚠️ Гроза — будьте обережні")
    lines += warn
    return "\n".join(lines)


# ----------------------------- GEMINI -----------------------------

def list_gemini_models():
    """Спрашивает у Google, какие модели доступны прямо сейчас, и сортирует их: лучшие — первыми."""
    if GEMINI_MODEL:
        return [GEMINI_MODEL]
    names = []
    try:
        r = requests.get(f"{GEMINI_API}/models", params={"key": GEMINI_KEY, "pageSize": 200}, timeout=30)
        r.raise_for_status()
        for m in r.json().get("models", []):
            name = m.get("name", "").replace("models/", "")
            if "generateContent" not in m.get("supportedGenerationMethods", []):
                continue
            if "flash" not in name or any(bad in name for bad in (
                    "image", "tts", "audio", "live", "embed", "thinking", "learnlm", "robotics", "computer")):
                continue
            names.append(name)
    except Exception as e:
        print(f"[!] Не удалось получить список моделей Gemini: {e}")

    def rank(name):
        version = re.search(r"gemini-(\d+(?:\.\d+)?)", name)
        v = float(version.group(1)) if version else (50.0 if "latest" in name else 0.0)
        unstable = any(w in name for w in ("preview", "exp"))
        return (unstable, "lite" in name, re.search(r"-\d{3}$", name) is not None, -v)

    names = sorted(set(names), key=rank)
    # С 14.12.2026: берём только модели с бесплатным лимитом (у 3.7/3.5 его нет, flash-latest = та же 3.8)
    print(f"[..] Flash-модели у Google: {', '.join(names)}")
    usable = [m for m in PREFERRED_MODELS if m in names]
    if usable:
        print(f"[ok] Модели Gemini по порядку: {', '.join(usable)}")
        return usable
    for preferred in reversed(PREFERRED_MODELS):
        if preferred in names:
            names.remove(preferred)
            names.insert(0, preferred)
    names = names[:5]
    if not names:
        names = ["gemini-flash-latest", "gemini-flash-lite-latest"]
    print(f"[ok] Модели Gemini по порядку: {', '.join(names)}")
    return names


_MODELS_CACHE = []


def ask_gemini(prompt, required_field):
    """Пробует модели по очереди; при перегрузке Google ждёт и повторяет. Возвращает JSON-ответ."""
    if not _MODELS_CACHE:
        _MODELS_CACHE.extend(list_gemini_models())
    models = _MODELS_CACHE
    body = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.7, "responseMimeType": "application/json"},
    }
    deadline = time.time() + GEMINI_TIME_BUDGET
    last_error = None
    # С 14.12.2026: не больше 2 кругов и пауза между попытками — неудачные попытки тоже съедают дневной лимит
    for round_no in range(1, GEMINI_ROUNDS + 1):
        for model in list(models):
            if time.time() > deadline:
                raise RuntimeError(f"Gemini не ответил вовремя: {last_error}")
            try:
                r = requests.post(f"{GEMINI_API}/models/{model}:generateContent",
                                  params={"key": GEMINI_KEY}, json=body, timeout=GEMINI_TIMEOUT)
                if r.status_code == 404:
                    models.remove(model)
                    raise LookupError(f"модель {model} недоступна")
                if r.status_code == 429 and "PerDay" in r.text:
                    models.remove(model)
                    raise LookupError(f"у модели {model} кончился дневной лимит — больше её не трогаем")
                r.raise_for_status()
                text = r.json()["candidates"][0]["content"]["parts"][0]["text"]
                text = re.sub(r"^```(?:json)?|```$", "", text.strip()).strip()
                result = json.loads(text)
                if not result.get(required_field) and result.get(required_field) != 0:
                    raise ValueError(f"в ответе нет поля «{required_field}»")
                print(f"[ok] Gemini ({model}) ответил")
                models.remove(model)
                models.insert(0, model)
                return result
            except Exception as e:
                last_error = e
                print(f"[!] Gemini {model}, круг {round_no}: {e}")
                time.sleep(GEMINI_PAUSE)
        if not models or round_no == GEMINI_ROUNDS:
            break
        pause = 60
        print(f"[..] Google перегружен — ждём {pause} сек и пробуем снова")
        time.sleep(pause)
    raise RuntimeError(f"Gemini не ответил: {last_error}")


IMAGE_CHECK_BUDGET = 150  # секунд на проверку картинки; не успели — пост без картинки


def image_ok(image_url, post_text):
    """Gemini смотрит на картинку: подходит ли к посту и нет ли крови, раненых, тел.
    True — ставим; False — без картинки; None — проверить не удалось (решает unchecked_image_ok)."""
    import base64
    try:
        r = requests.get(image_url, headers=BROWSER_HEADERS, timeout=20)
        r.raise_for_status()
        mime = r.headers.get("Content-Type", "image/jpeg").split(";")[0].strip()
        if not mime.startswith("image/") or len(r.content) > 6_000_000:
            print(f"[!] Картинка не подходит для проверки ({mime}, {len(r.content)} байт) — пост без картинки")
            return False
        data = base64.b64encode(r.content).decode()
    except Exception as e:
        print(f"[!] Не удалось скачать картинку для проверки: {e}")
        return None
    plain = re.sub(r"<[^>]+>", "", html.unescape(post_text))[:1500]
    prompt = f"""Це картинка, яку бот хоче поставити над постом у Telegram-каналі новин Праги для українців. Текст поста:
---
{plain}
---
Дай відповідь двома пунктами:
1) "fits": картинка відповідає темі поста (те саме місце, подія, люди чи предмет, про які пост)? true/false
2) "graphic": на картинці є кров, поранені, тіла загиблих, жорстокі сцени, руйнування з жертвами? true/false
Поверни ТІЛЬКИ JSON: {{"fits": true/false, "graphic": true/false, "why": "<коротко>"}}"""
    if not _MODELS_CACHE:
        _MODELS_CACHE.extend(list_gemini_models())
    body = {"contents": [{"parts": [{"inline_data": {"mime_type": mime, "data": data}}, {"text": prompt}]}],
            "generationConfig": {"temperature": 0, "responseMimeType": "application/json"}}
    deadline = time.time() + IMAGE_CHECK_BUDGET
    for model in list(_MODELS_CACHE):
        if time.time() > deadline:
            break
        try:
            resp = requests.post(f"{GEMINI_API}/models/{model}:generateContent", params={"key": GEMINI_KEY},
                                 json=body, timeout=60)
            resp.raise_for_status()
            text = resp.json()["candidates"][0]["content"]["parts"][0]["text"]
            ans = json.loads(re.sub(r"^```(?:json)?|```$", "", text.strip()).strip())
            ok = ans.get("fits") is True and ans.get("graphic") is False
            print(f"[ok] Проверка картинки ({model}): подходит={ans.get('fits')}, жёсткая={ans.get('graphic')} — "
                  f"{ans.get('why', '')} → {'ставим' if ok else 'пост без картинки'}")
            return ok
        except Exception as e:
            print(f"[!] Проверка картинки, {model}: {e}")
            time.sleep(GEMINI_PAUSE)
    print("[!] Картинку проверить не удалось (Gemini не ответил)")
    return None


# С 13.12.2026: если ИИ не смог проверить картинку — ставим её, кроме постов на тяжёлые темы
# (там может быть кровь или раненые, без проверки рисковать нельзя).
HEAVY_WORDS = re.compile(r"удар|обстріл|загибл|загин|поранен|постражд|жертв|смерт|вбит|вбив|ДТП|аварі|катастроф|"
                         r"війн|вибух|ракет|стрілян|напад|трагеді|труп|тіл[оа] ", re.I)


def unchecked_image_ok(post_text):
    plain = re.sub(r"<[^>]+>", "", html.unescape(post_text))
    heavy = HEAVY_WORDS.search(plain)
    if heavy:
        print(f"[!] Тяжёлая тема («{heavy.group(0)}») — без проверки картинку не ставим")
        return False
    print("[ok] Тема обычная — ставим картинку без проверки")
    return True


def news_list(items):
    lines = []
    for i, it in enumerate(items):
        age = f"{it['age_h']:.0f} год. тому" if it["age_h"] is not None else "нещодавно"
        star = "⭐ " if it.get("priority") else ""
        hot = f"🔥 [{it['hot']}] " if it.get("hot") else ""
        lines.append(f"[{i}] {star}{hot}({it['source']}, {age}) {it['title']} — {it['summary'][:200]}")
    return "\n".join(lines)


CALM_UNTIL = "11:00"  # с 19.12.2026: посты до 11:00 (8:30 утро, 9:30) — без тяжёлых тем (решение пользователя)


def is_calm_slot(slot):
    found = re.search(r" (\d\d):(\d\d)$", slot or "")
    hhmm = f"{found.group(1)}:{found.group(2)}" if found else dt.datetime.now(TIMEZONE).strftime("%H:%M")
    return hhmm < CALM_UNTIL


INCIDENT_SHARE = 0.3  # с 22.12.2026: ~30% постов — происшествия в Праге (решение пользователя)


def incidents_needed(slot, incidents_today):
    """Сколько происшествий должно было выйти к этому слоту (считая его) — норма растёт по дню.
    Утренние спокойные слоты не считаются. Возвращает True, если сейчас стоит взять происшествие."""
    times = sorted({t for t in MORNING_TIMES + LIVELY_TIMES + NEWS_TIMES}, key=lambda t: [int(x) for x in t.split(":")])
    active = [t for t in times if f"{int(t.split(':')[0]):02d}:{t.split(':')[1]}" >= CALM_UNTIL]
    found = re.search(r" (\d\d):(\d\d)", slot or "")
    now_hm = f"{found.group(1)}:{found.group(2)}" if found else dt.datetime.now(TIMEZONE).strftime("%H:%M")
    if now_hm < CALM_UNTIL or not active:
        return False
    done = sum(1 for t in active if f"{int(t.split(':')[0]):02d}:{t.split(':')[1]}" <= now_hm)
    per_day = round(len(times) * INCIDENT_SHARE)
    target = -(-per_day * done // len(active))  # округление вверх
    return incidents_today < target


MAX_POLITICS_PER_DAY = 1  # с 19.12.2026: политика — не больше ~10% постов (решение пользователя)

ROLE = "Ти — редактор Telegram-каналу новин для українців, які живуть у Празі (Чехія)."

PICK_WHAT = {
    "news": """найцікавішу новину для українців, які живуть у Празі та Чехії. З 19.12.2026 (рішення власника каналу)
у пріоритеті ЖИВІ новини, які хочеться прочитати й переслати:
- ПОДІЇ ТА ПРИГОДИ в Празі й Чехії: пожежі, аварії, поліція розшукує, незвичайні випадки, порятунки, затримання,
  НП у транспорті (без смакування жертв і жорстоких подробиць);
- МІСЬКІ ПОДІЇ: ярмарки, свята, роздачі, відкриття, акції та знижки, безкоштовний вхід, події для сімей з дітьми,
  зміни в транспорті й місті - коли є дата, ціна, умови;
- ЦІКАВІ НОВИНИ ЧЕХІЇ: рекорди, курйози, незвичайні рішення, те, що зараз обговорюють усі, ціни, погода, здоров'я;
- ВАЖЛИВЕ ДЛЯ УКРАЇНЦІВ: тимчасовий захист, документи, виплати, МВС - лише коли є реальна зміна чи строк
  (це практична користь, а не політика).
Нудні політичні новини (партії, уряд, суперечки міністрів, вибори, зовнішня політика) - лише як виняток.""",
    "morning": """одну ПРАКТИЧНО КОРИСНУ новину на сьогодні для українців у Празі: зміни, що діють з сьогодні,
перекриття і зміни в транспорті (DPP, метро, трамваї), страйки, нові правила, важливі терміни для документів,
попередження, ціни, події в місті, акції та знижки, безкоштовний вхід, події для сімей з дітьми.
Якщо такого немає — найважливішу свіжу новину Праги або Чехії.""",
    "lively": """одну ЖИВУ, цікаву історію, яка СПРАВДІ СТАЛАСЯ В ПРАЗІ (не в іншому місті Чехії), про яку приємно
чи весело поговорити: курйоз, незвичайна подія, рекорд, цікаве відкриття, щось смішне чи зворушливе, новинка в місті,
гучна подія, а також приємні практичні новини: акції, знижки, безкоштовний вхід, свята і події для сімей з дітьми.
Без трагедій, загиблих і жорстоких злочинів.
ТІЛЬКИ РЕАЛЬНА ПОДІЯ: те, що вже сталося або точно оголошено (відкрили, запустили, встановили рекорд, відбулося).
НЕ бери: сатиру й жартівливі статті, колонки думок, рекламу, чутки («кажуть, що…»), історії з інших міст.
Якщо цікавої празької історії немає — обери корисну празьку новину (її подадуть живим стилем).""",
}


def pick_prompt(items, recent_titles, style, politics_today=0, calm=False, want_incident=False):
    incident_rule = ("\nЗАРАЗ ПОТРІБНА ПРИГОДА В ПРАЗІ (власник каналу хоче ~30% таких дописів, сьогодні їх ще мало):\n"
                     "першою назви свіжу подію в Празі - НП, аварію чи ДТП, пожежу, крадіжку, затримання, розшук поліцією,\n"
                     "порятунок. Тільки те, що справді сталося в Празі за останні дні; без смакування жертв.\n"
                     "Якщо такої свіжої празької пригоди в списку немає - обирай звичайну новину за правилами.\n"
                     if want_incident else "")
    calm_rule = ("\nЗАРАЗ РАНОК: НЕ обирай важкі теми - пригоди з постраждалими, напади, смерті, ДТП й аварії, війну,\n"
                 "катастрофи, жорсткі злочини. Обирай спокійне й корисне: місто, транспорт, події, документи, ціни, погода.\n"
                 if calm else "")
    politics_rule = ("Сьогодні політична новина ВЖЕ БУЛА - політику НЕ обирай." if politics_today >= MAX_POLITICS_PER_DAY
                     else "Сьогодні політики ще не було - можна одну, якщо вона справді важлива.")
    recent = "\n".join(f"- {t}" for t in recent_titles) or "- (поки нічого)"
    # recent_titles — заголовки наших постів і оригінальні заголовки статей за останні дні
    return f"""{ROLE}
Нижче — свіжі новини з чеських та українських сайтів.
Новини зі зірочкою ⭐ — з сайтів, що пишуть саме для українців у Чехії (ProUkrainu, Vinegret, 420on,
Інтеграційний центр Праги). Якщо серед них є так само цікава свіжа
новина — віддай їй перевагу (але не обирай нудну новину лише через зірочку).
Новини з 🔥 зараз популярні: багато переглядів у Telegram-каналах про Чехію або тема в трендах пошуку Google у Чехії.
Якщо 🔥-новина підходить за всіма правилами нижче (Прага/Чехія, не спорт, не плітки, не політика понад норму) -
обирай її першою. Нудну чи непідходящу не бери лише через 🔥.
Обери {PICK_WHAT[style]}

НЕ НОВИНА (не обирай): довідкові статті та інструкції («як оформити…», «що потрібно знати про…»),
опис правил, які діють уже давно (наприклад, «з 1 січня 2024 року…»), сторінки-пам'ятки сайтів мерії та МВС.
Обирай лише те, що сталося, оголошено або змінилося за останні дні.
Уникай: реклами, результатів спортивних матчів, світських пліток,
новин, що не стосуються Чехії (якщо вони не дуже важливі для українців у Чехії).
ПОЛІТИКА (партії, уряд, парламент, суперечки політиків, вибори, зовнішня політика) - не більше ОДНІЄЇ новини на день.
{politics_rule}{calm_rule}{incident_rule}
Закони й рішення, що прямо змінюють життя людей (тимчасовий захист, виплати, ціни, транспорт), - не політика, а користь.

ДУЖЕ ВАЖЛИВО: не обирай історію, яка вже була в каналі — навіть якщо про неї пише інше джерело
або заголовок звучить інакше. Та сама історія = той самий закон, та сама подія, те саме рішення
(наприклад, «зміни до Lex Ukrajina в Палаті депутатів» — це одна історія, хоч би як її називали).
Акція, знижка, пільговий вхід, розпродаж в одному місці (зоопарк, музей, мережа магазинів) — ТЕЖ одна історія:
«вхід за 100 крон», «знижки на свята», «пільговий вхід на Новий рік» в тому ж місці = повтор, навіть з іншої статті.
Нова новість про це місце — лише справді нова подія (народилося звіря, відкрили новий павільйон, закриття).
Виняток — НОВИЙ ЕТАП: закон схвалив Сенат, підписав президент, набрав чинності, з'явилися нові конкретні дати
чи суми. Тоді це нова новість — і в ній треба прямо згадати, що змінилося.
Вже опубліковано за останні дні (наші заголовки й заголовки статей):
{recent}

Новини:
{news_list(items)}

Назви ДО ТРЬОХ найкращих різних новин за порядком (перша - найкраща): якщо статтю першої не вдасться відкрити,
бот візьме другу, потім третю. КОЖНА з них має відповідати ВСІМ правилам вище - так само, як перша:
подія в Празі чи Чехії (для живого допису - тільки в Празі). Новини з інших країн - НІ, крім прямо важливих для
українців у Чехії (напр. рішення ЄС про тимчасовий захист). Якщо підходящих менше трьох - назви одну чи дві,
не додавай невідповідні.
Поверни ТІЛЬКИ JSON:
{{"picks": [
  {{"index": <номер новини>, "related": [<номери інших новин про ту саму історію>],
   "politics": <true, якщо новина політична, інакше false>,
   "incident": <true, якщо це пригода/НП/аварія/пожежа/крадіжка/затримання в Празі, інакше false>}},
  {{"index": ..., "related": [...], "politics": ..., "incident": ...}},
  {{"index": ..., "related": [...], "politics": ..., "incident": ...}}
]}}"""


TAGS_RULE = """- "hashtags": 1-3 короткі тематичні хештеги УКРАЇНСЬКОЮ без пробілів у стилі CamelCase
  (наприклад "#Транспорт", "#ТимчасовийЗахист", "#Документи", "#Робота", "#Житло", "#Погода", "#Події")."""

NEWS_TASK = """Напиши пост {lang} з двох частин (переклади й перекажи своїми словами, джерела чеською):
1) "news" — сама новина СПОКІЙНОЮ, ОФІЦІЙНОЮ мовою, як в інформаційному агентстві:
   2-4 речення, лише факти — що сталося, де, коли, з якої дати, які цифри. Без емоцій і оцінок.
   Чеські назви вулиць, станцій, установ можна залишати як є.
2) "discussion" — пояснення ЖИВОЮ простою мовою, ніби досвідчений земляк пояснює новачкові:
   2 короткі абзаци (розділи їх порожнім рядком), 3-5 речень разом — що це означає
   САМЕ для українців у Празі, на що звернути увагу, що варто перевірити чи зробити.
   Не давай юридичних чи податкових порад як остаточних — радь уточнювати деталі на офіційних сайтах.
   Будь політично нейтральним, без оцінок політиків і партій.
Поверни ТІЛЬКИ JSON такого вигляду:
{{
  "emoji": "<одне доречне емодзі>",
  "headline": "<короткий заголовок, до 90 символів>",
  "news": "<суха новина>",
  "discussion": "<пояснення>",
  "hashtags": ["#Прага", "..."]
}}
""" + TAGS_RULE

# С 13.12.2026 (решение пользователя): все посты — один живой формат, пишет спокойный редактор местного канала.
STYLE_RULES = """ПРАВИЛА СТИЛЮ (обов'язково):
1. Пиши як спокійний живий редактор місцевого каналу в Празі, «свій у місті»: по суті, з фокусом на практичну користь
   для українців у Чехії. Одразу відповідай на питання «як це стосується мене» (запис, документи, транспорт, гроші).
2. ЗАБОРОНЕНО: жарти, іронія, мораль у кінці, заклики «стежте за оновленнями», знаки оклику, запитання до читачів,
   відсилання «подробиці у джерелі», «деталі за посиланням», «більше — на сайті» (з 27.12.2026). Мало фактів — коротший текст.
   Закінчуй текст останнім корисним фактом.
3. Заголовок — БЕЗ емодзі, просто зміст новини.
4. У тексті — максимум ОДНЕ емодзі і лише там, де воно справді доречне (можна й без жодного).
5. Не використовуй довге тире «—», пиши дефіс «-» або коми.
6. Офіційні чеські назви й абревіатури (OAMP, KACPU, Cizinecká policie, VZP, Úřad práce, назви вулиць, станцій,
   установ) копіюй ТОЧНО як у статті, нічого в них не змінюй і не «виправляй».
7. Якщо є розподіл «що працює / що ні», умови, строки, адреси — оформи коротким списком, кожен пункт з нового рядка через «- ».
8. НЕ давай обіцянок від імені каналу («опублікуємо», «повідомимо», «стежимо»).
9. КОРОТКО (з 19.12.2026): текст 400-700 символів, 2-3 абзаци по 1-2 речення, розділені порожнім рядком.
   Перше речення - одразу суть: що, де, коли, головна цифра. Без вступів і без повтору заголовка.
   Кожне речення має містити новий факт. Не копіюй чужі тексти — пиши своїми словами.
   ЗАБОРОНЕНО «воду»: «це важливо для українців», «варто зазначити», «варто звернути увагу», «ситуація викликає
   занепокоєння», «це може вплинути на», «радимо уточнювати», загальні пояснення, які не додають фактів.
10. Не вставляй посилань у текст (посилання на джерело бот додасть сам). Без політики, без образ.
11. Номери телефонів, адреси, години роботи, дати, суми, e-mail переписуй зі статті ТОЧНО, нічого не пропускай.
    Якщо пишеш «телефонуйте», «пишіть», «приходьте» - поруч обов'язково має бути сам номер / адреса.
    Якщо в статті номера чи адреси немає - напиши «подробиці та контакти - у джерелі», а не «за спеціальним номером».
12. ГОЛОВНІ ФАКТИ виділяй жирним через **подвійні зірочки**: дати, ціни, суми, строки, вік, години роботи, ключова умова
    (напр. «**24 грудня**», «**до 15 років**», «**лише в касах**»). 3-6 виділень на пост, не цілі речення.
13. Якщо в новині є умови, ціни, години роботи, як купити / як записатися, документи - після 1-2 абзаців суті додай блок:
    рядок «**Що важливо знати:**», далі список через «- », кожен пункт починається з короткого жирного підзаголовка,
    напр. «- **Як купити:** квитки продають лише в касах біля входу». 2-3 пункти, не повторюй те, що вже є в тексті. Якщо таких деталей немає - блок не потрібен.
    У блоці ТІЛЬКИ конкретика зі статті: цифри, дати, суми, адреси, години, умови. Заборонено загальні поради й «вода»:
    «уточнюйте у постачальника / на офіційному сайті», «стежте за новинами», «від сотень до тисяч» без точних чисел.
    Якщо конкретних пунктів менше двох - блок НЕ додавай.
14. Заголовок може мати зачіпку, що спонукає дочитати: головний факт + інтрига з тексту
    (напр. «До Празького зоопарку - за 1 крону. Але є одна умова»). Тільки правда зі статті, без клікбейту,
    без емодзі і без знаку оклику.
15. Строки, що вже минули, пиши однозначно (з 29.12.2026): НЕ «зачиняється через 100 років» (звучить як «через 100 років
    у майбутньому»), а «зачиняється після майже 100 років роботи». Кількість років, людей, сум - ТОЧНО зі статті, не округлюй
    (працює з 1929 року = 97 років, не «100»; можна «майже 100»)."""

_JSON_SHAPE = """Окремо "summary" — 1-2 короткі речення (до 200 символів): суть для тих, хто не розгортає повний текст
(з 27.12.2026 текст "body" в каналі згорнутий, видно лише заголовок і "summary"). Не повторюй дослівно перше речення "body".
Поверни ТІЛЬКИ JSON такого вигляду:
{{
  "headline": "<заголовок без емодзі, до 90 символів>",
  "summary": "<1-2 речення суті, до 200 символів>",
  "body": "<текст: короткі абзаци, розділені порожнім рядком; списки через «- »; головні факти в **зірочках**>",
  "hashtags": ["#Прага", "..."]
}}
"""

LIVELY_TASK = """Напиши пост {lang} про цікаву подію, яка справді сталася в Празі.
ФАКТИ — ТІЛЬКИ ЗІ СТАТТІ: що сталося, де, коли, хто, цифри — лише з наданих матеріалів; нічого не вигадуй і не прикрашай.
""" + STYLE_RULES + "\n" + _JSON_SHAPE + TAGS_RULE

NEWS_LIVELY_TASK = """Напиши пост-новину {lang}: що сталося і що це означає для українців у Празі.
Один текст, без поділу на «сухий факт» і «обговорення». Спочатку суть (що, де, коли, головні цифри зі статті),
далі - що робити, ТІЛЬКИ якщо в статті є конкретна дія (записатися до дати, подати документ, купити в касі).
Немає конкретної дії - закінчуй фактами. Порада «уточнюйте на офіційних сайтах» - лише для законів, податків і документів.
Будь політично нейтральним.
""" + STYLE_RULES + "\n" + _JSON_SHAPE + TAGS_RULE


MAX_BODY_CHARS = 700  # с 19.12.2026: длиннее — просим ИИ сократить


def shorten_prompt(body):
    return f"""Скороти текст поста для Telegram-каналу до 400-600 символів. Залиш усі конкретні факти: цифри, дати, суми,
адреси, телефони, години, умови. Прибери повтори, вступи, загальні фрази і поради без фактів. Нічого не додавай.
Збережи формат: короткі абзаци через порожній рядок, списки через «- », головні факти в **зірочках**,
блок «**Що важливо знати:**» (максимум 3 пункти), якщо він є. У блоці не повторюй те, що вже сказано в тексті:
або факт у тексті, або в блоці. Прибери пункти без конкретики («подробиці у джерелі»).

Текст:
{body}

Поверни ТІЛЬКИ JSON: {{"body": "<скорочений текст>"}}"""


def write_prompt(main_item, related, article_text, style):
    others = "\n".join(f"- ({it['source']}) {it['title']} — {it['summary'][:200]}" for it in related[:4])
    task = (LIVELY_TASK if style == "lively" else NEWS_LIVELY_TASK).format(lang=LANGUAGE)
    return f"""{ROLE}

Головна новина ({main_item['source'] if not main_item.get('tg_only') else 'допис'}): {main_item['title']}
Короткий опис: {main_item['summary']}

Текст статті:
{article_text or '(текст статті недоступний — спирайся на заголовок і опис)'}

Інші джерела про цю ж історію:
{others or '- (немає)'}

НЕ згадуй Telegram-канали, їхні назви та @імена, «за даними каналу» тощо.
ВАЖЛИВО: використовуй лише факти з цих матеріалів. Нічого не вигадуй —
ні цифр, ні дат, ні цитат, ні подробиць, яких тут немає.

НЕ ВТРАЧАЙ ГОЛОВНИЙ КОНТЕКСТ: заголовок і текст поста мають передавати головне з заголовка статті —
привід, причину, місце й подію (наприклад, якщо стаття «пожертвує 100 млн після ударів по Запоріжжю» —
у пості обов'язково має бути «після ударів по Запоріжжю»). Не обрізай новину до однієї деталі.

{task}"""


# ----------------------------- АФИША НА ВЫХОДНЫЕ -----------------------------

# Страницы афиш с событиями на выходные: адрес ({sat}/{sun} — даты субботы и воскресенья) и вид ссылок на сами события.
# Проверено 6.12.2026 во встроенном браузере. GoOut (события рисуются скриптом), Vikendo (404), Around Prague и
# Mticket (403 — сайт не пускает бота) не подошли. Biletkartina убрана: много российских артистов — не для украинской группы.
WEEKEND_PAGES = {
    "Kudy z nudy": ("https://www.kudyznudy.cz/kalendar-akci/hlavni-mesto-praha?datum={sat},{sun}",
                    r"^https://www\.kudyznudy\.cz/akce/(?!nova-akce)[\w-]+"),
    "Eventland": ("https://eventland.eu/prague/weekend/", r"^https://eventland\.eu/prague/event/\d+/"),
    "AllEvents": ("https://allevents.in/prague/this-weekend", r"^https://allevents\.in/prague/[^/]+/\d{6,}"),
    "Vinegret": ("https://www.vinegret.cz/afisha", r"^https://www\.vinegret\.cz/\d{5,}/"),
    # добавлено 13.12.2026: украинские концерты и события в Праге
    "Karabas": ("https://praha.karabas.com/", r"^https://praha\.karabas\.com/(?!order/|ua/|en/|cs/)[\w-]{4,}/?$"),
    "Concert.ua": ("https://concert.ua/en/catalog/prague/all-categories", r"^https://concert\.ua/en/event/[\w-]+-prague"),
}
# Сайты, где чаще бывают события для украинцев — в приоритете
WEEKEND_PRIORITY = {"Vinegret", "Karabas", "Concert.ua"}
WEEKEND_FEEDS = {
    "Google News: víkend v Praze": _gnews("víkend Praha akce OR \"tipy na víkend\" Praha OR \"co dělat o víkendu\" Praha", "cs", 4),
    "Google News: українці Прага події": _gnews("Прага концерт OR Прага вихідні OR Прага фестиваль OR \"українці в Празі\"", "uk", 7),
}
MAX_EVENTS_PER_SITE = 40



def _event_from_ld(obj, base_url, out):
    """Ищет события в разметке schema.org (её используют многие афиши)."""
    if isinstance(obj, list):
        for o in obj:
            _event_from_ld(o, base_url, out)
        return
    if not isinstance(obj, dict):
        return
    for key in ("@graph", "itemListElement", "item", "subEvent"):
        if key in obj:
            _event_from_ld(obj[key], base_url, out)
    kind = obj.get("@type")
    kinds = kind if isinstance(kind, list) else [kind]
    if not any(isinstance(k, str) and k.endswith("Event") for k in kinds):
        return
    name = clean_text(str(obj.get("name") or ""), 150)
    if not name:
        return
    loc = obj.get("location") or {}
    if isinstance(loc, list):
        loc = loc[0] if loc else {}
    place = clean_text(str(loc.get("name") or "") if isinstance(loc, dict) else str(loc), 80)
    offers = obj.get("offers") or {}
    if isinstance(offers, list):
        offers = offers[0] if offers else {}
    price = ""
    if isinstance(offers, dict) and (offers.get("price") or offers.get("lowPrice")):
        price = f"{offers.get('price') or offers.get('lowPrice')} {offers.get('priceCurrency') or ''}".strip()
    url = obj.get("url") or base_url
    if isinstance(url, list):
        url = url[0]
    out.append({"title": name, "link": urljoin(base_url, str(url)), "date": str(obj.get("startDate") or "")[:16],
                "end": str(obj.get("endDate") or "")[:16], "place": place, "price": price,
                "info": clean_text(str(obj.get("description") or ""), 200)})


def events_from_page(url, link_pattern):
    """Открывает страницу афиши и достаёт события: из разметки schema.org и из ссылок на страницы событий.
    Для каждой ссылки берём текст вокруг неё — там обычно дата, место и цена."""
    r = requests.get(url, headers=BROWSER_HEADERS, timeout=25)
    r.raise_for_status()
    page = r.text[:2_000_000]
    events = []
    for raw in re.findall(r'(?is)<script[^>]+application/ld\+json[^>]*>(.*?)</script>', page):
        try:
            _event_from_ld(json.loads(html.unescape(raw.strip())), r.url, events)
        except Exception:
            continue
    events = [e for e in events if re.search(link_pattern, e["link"])]
    seen = {normalize_link(e["link"]) for e in events}
    pattern = re.compile(link_pattern)
    by_link = {}
    for m in re.finditer(r'(?is)<a[^>]+href=["\']([^"\'#]+)["\'][^>]*>(.*?)</a>', page):
        link = urljoin(r.url, html.unescape(m.group(1)))
        if not pattern.search(link):
            continue
        title = clean_text(m.group(2), 150)
        context = clean_text(page[max(0, m.start() - 700):m.end() + 500], 2000)
        key = normalize_link(link)
        if key in seen and key not in by_link:
            continue
        item = by_link.get(key)
        if item is None:
            item = {"title": "", "link": link, "date": "", "end": "", "place": "", "price": "", "info": ""}
            by_link[key] = item
            events.append(item)
        if len(title) > len(item["title"]):
            item["title"] = title
        if not item["info"]:
            pos = context.find(title) if title else -1
            item["info"] = (context[max(0, pos - 120):pos + len(title) + 120] if pos >= 0 else context[:240]).strip()
    events = [e for e in events if len(e["title"]) >= 6]
    return events, "schema.org + ссылки"


def weekend_dates():
    """Ближайшие суббота и воскресенье."""
    today = dt.datetime.now(TIMEZONE).date()
    saturday = today + dt.timedelta(days=(5 - today.weekday()) % 7)
    return saturday, saturday + dt.timedelta(days=1)


def fetch_events():
    sat, sun = weekend_dates()
    events = []
    for site, (url, link_pattern) in WEEKEND_PAGES.items():
        url = url.format(sat=sat.isoformat(), sun=sun.isoformat())
        try:
            got, how = events_from_page(url, link_pattern)
            print(f"[ok] {site}: {len(got)} событий ({how}) — {url}")
        except Exception as e:
            print(f"[!] {site}: {url} — не открылась ({e})")
            got = []
        for ev in got[:MAX_EVENTS_PER_SITE]:
            ev["source"] = site
            ev["priority"] = site in WEEKEND_PRIORITY
            events.append(ev)
    for it in fetch_news(WEEKEND_FEEDS):
        events.append({"title": it["title"], "link": it["link"], "date": "", "end": "", "place": "", "price": "",
                       "info": it["summary"] if it["summary"] != it["title"] else "", "source": it["source"],
                       "priority": False})
    seen, unique = set(), []
    for ev in events:
        key = normalize_link(ev["link"])
        if key not in seen:
            seen.add(key)
            unique.append(ev)
    return unique


def events_list(events):
    lines = []
    for i, ev in enumerate(events):
        star = "⭐ " if ev.get("priority") else ""
        extra = " · ".join(x for x in (
            f"дата: {ev['date']}" + (f" – {ev['end']}" if ev.get("end") else "") if ev.get("date") else "",
            f"місце: {ev['place']}" if ev.get("place") else "",
            f"ціна: {ev['price']}" if ev.get("price") else "",
            ev.get("info", "")) if x)
        lines.append(f"[{i}] {star}({ev['source']}) {ev['title']}" + (f" — {extra}" if extra else ""))
    return "\n".join(lines)


def weekend_prompt(events, sat, sun):
    return f"""{ROLE}
Зроби пятничну афішу «Куди піти на вихідних у Празі» на суботу {sat.day} і неділю {sun.day} {MONTHS_UK[sun.month - 1]} {LANGUAGE}.

Нижче — події з пражських афіш і новин. Події зі зірочкою ⭐ — з сайту для українців і русскоязычных у Чехії (Vinegret).
Українські артисти та події для українців — у пріоритеті: якщо такі є саме в ці вихідні, обов'язково візьми їх першими.
Далі обирай найцікавіше для родин і дорослих: ярмарки, фестивалі, концерти, виставки, події для дітей,
безкоштовні акції. Різноманітно — не 5 концертів підряд.

ДУЖЕ ВАЖЛИВО:
- обирай лише події, які ТОЧНО відбуваються в суботу {sat.isoformat()} або неділю {sun.isoformat()}
  (або тривають у ці дні) і точно в Празі — це має випливати з даних нижче (дата, назва, опис);
- якщо дата незрозуміла — не бери таку подію;
- нічого не вигадуй: час, місце, ціну пиши лише якщо вони є в даних; немає — пропусти поле (порожній рядок);
- краще менше подій, ніж вигадані: якщо надійних подій менше 5 — поверни стільки, скільки є;
- серед даних можуть бути звичайні новини (не події) — їх не бери;
- НЕ бери події з російськими артистами, російськомовні гастролі «зірок» з Росії та все, що пов'язане з Росією —
  це канал для українців;
- назву події можна залишити мовою оригіналу або коротко перекласти.

Події:
{events_list(events)}

Поверни ТІЛЬКИ JSON:
{{
  "events": [
    {{"index": <номер події зі списку>, "emoji": "<одне емодзі>", "title": "<назва, до 70 символів>",
      "when": "<день і час, напр. «сб 19:00» або «сб–нд», або порожньо>", "where": "<місце або порожньо>",
      "price": "<ціна, «вхід вільний» або порожньо>", "about": "<одне коротке речення, чим цікаво>"}}
  ],
  "outro": "<коротке спокійне побажання гарних вихідних, без знаків оклику>"
}}"""


NUM_EMOJI = ["1️⃣", "2️⃣", "3️⃣", "4️⃣", "5️⃣"]


def build_weekend(events):
    sat, sun = weekend_dates()
    esc = lambda x: html.escape(str(x or "").strip())
    answer = ask_gemini(weekend_prompt(events, sat, sun), "events")
    picked, used = [], set()
    for e in answer.get("events") or []:
        i = e.get("index")
        if isinstance(i, int) and 0 <= i < len(events) and i not in used and str(e.get("title") or "").strip():
            used.add(i)
            picked.append((e, events[i]))
        if len(picked) == 5:
            break
    if not picked:
        return "", []
    dates = (f"{sat.day}–{sun.day} {MONTHS_UK[sun.month - 1]}" if sat.month == sun.month
             else f"{sat.day} {MONTHS_UK[sat.month - 1]} – {sun.day} {MONTHS_UK[sun.month - 1]}")
    parts = [f"🎭 <b>Куди піти на вихідних у Празі · {dates}</b>"]
    for n, (e, ev) in enumerate(picked):
        if "news.google.com" in ev["link"]:
            ev["link"] = resolve_google_link(ev["link"])
        link = html.escape(ev["link"], quote=True)
        head = f'{NUM_EMOJI[n]} {esc(e.get("emoji"))} <b><a href="{link}">{esc(e.get("title"))}</a></b>'
        details = " · ".join(esc(e.get(k)) for k in ("when", "where", "price") if str(e.get(k) or "").strip())
        block = head + (f"\n🕒 {details}" if details else "")
        if str(e.get("about") or "").strip():
            block += f"\n{esc(e.get('about'))}"
        parts.append(block)
    parts.append(esc(answer.get("outro") or "Гарних вихідних."))
    parts.append(esc(tag_line(["#Події", "#Афіша"])))
    return "\n\n".join(parts), [ev for _, ev in picked]


# ----------------------------- TELEGRAM -----------------------------

GROUP_TAG = os.getenv("GROUP_HASHTAG", "#НовиниПраги")


def tag_line(hashtags):
    """Строка тегов в конце поста: #Транспорт #Документи #НовиниПраги."""
    group = re.sub(r"[^\w]", "", GROUP_TAG)
    seen, out = {group.lower()}, []
    for h in list(hashtags or [])[:3]:
        h = re.sub(r"[^\w]", "", str(h))
        if len(h) > 1 and not h.isdigit() and h.lower() not in seen:
            seen.add(h.lower())
            out.append(f"#{h}")
    out.append(f"#{group}")
    return " ".join(out)


BOLD_RE = re.compile(r"\*\*(.+?)\*\*", re.S)


def bold_marks(text):
    """**факт** от ИИ → <b>факт</b> (с 15.12.2026: главные факты жирным); лишние звёздочки убираются."""
    text = BOLD_RE.sub(lambda m: f"<b>{m.group(1).strip()}</b>" if "\n\n" not in m.group(1) else m.group(1), text)
    return text.replace("**", "")


# с 27.12.2026 (решение пользователя): в новостях и живых постах видно заголовок + 1-2 предложения сути,
# полный текст — в свёрнутой цитате Telegram (раскрывается по нажатию). Утро и афиша — открытые.
COLLAPSE_FULL_TEXT = True
COLLAPSE_STYLES = ("news", "lively")


FILLER_RE = re.compile(r"[^.!?\n]*(?:у джерелі|в джерелі|у першоджерелі|за посиланням|на сайті джерела|"
                       r"більше\s+—?\s*на сайті)[^.!?\n]*[.!?]?\s*[\U0001F000-\U0001FFFF\u2600-\u27BF]*", re.I)


def strip_filler(text):
    """С 27.12.2026: вырезаем фразы-отговорки «подробиці у джерелі» и т.п."""
    return re.sub(r"[ \t]+\n", "\n", FILLER_RE.sub("", str(text or ""))).strip()


def _summary(choice):
    s = str(choice.get("summary") or "").strip()
    if s:
        return s
    m = re.match(r"(.+?[.!?])(\s|$)", str(choice.get("body") or "").replace("*", "").strip(), re.S)
    return m.group(1).strip() if m else ""


def format_post(choice, item, style="news", weather=""):
    esc = lambda s: html.escape(str(s or "").strip())
    tags = esc(tag_line(choice.get("hashtags")))
    # С 13.12.2026 все посты (живые, новости, утро) — в живом формате: заголовок, текст, источник, теги
    source = f'🔗 <a href="{html.escape(item["link"], quote=True)}">Джерело: {esc(item["source"])}</a>'
    if item.get("tg_only"):
        # с 19.12.2026: пост Telegram-канала без ссылки — канал не упоминаем; источник без ссылки или никакого
        source = f"🔗 Джерело: {esc(item['tg_source'])}" if item.get("tg_source") else ""
    parts = []
    if style == "morning":
        now = dt.datetime.now(TIMEZONE)
        parts.append(f"☀️ <b>Доброго ранку, Прага! · {now.day} {MONTHS_UK[now.month - 1]}</b>")
        if weather:
            parts.append(weather)
        # с 22.12.2026 (решение пользователя): надписи «📌 Новина дня» нет — в 8:30 день только начался
    headline = EMOJI_RE.sub("", str(choice.get("headline") or "")).strip()  # заголовок без эмодзи (правило 13.12.2026)
    headline = headline.replace("*", "").rstrip("!").strip()  # заголовок и так жирный; без «!» (правило 13.12.2026)
    body = bold_marks(esc(strip_filler(choice.get("body"))))
    if COLLAPSE_FULL_TEXT and style in COLLAPSE_STYLES and body and _summary(choice):
        body = f"{esc(_summary(choice).replace('*', ''))}\n\n<blockquote expandable>{body}</blockquote>"
    parts += [
        f"<b>{esc(headline)}</b>",
        body,
        f"{source}\n{tags}" if source else tags,
    ]
    return "\n\n".join(p for p in parts if p)


def send_to_telegram(text, image=""):
    """Картинка показывается НАД текстом; превью-баннер сайта не показывается."""
    if image:
        preview = {"url": image, "show_above_text": True, "prefer_large_media": True}
    else:
        preview = {"is_disabled": True}
    payload = {"chat_id": TELEGRAM_CHAT, "text": text, "parse_mode": "HTML",
               "link_preview_options": preview}
    data = requests.post(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage",
                         json=payload, timeout=30).json()
    if not data.get("ok") and image:
        print(f"[!] С картинкой не получилось ({data.get('description')}), отправляю без неё")
        payload["link_preview_options"] = {"is_disabled": True}
        data = requests.post(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage",
                             json=payload, timeout=30).json()
    if not data.get("ok"):
        raise RuntimeError(f"Telegram ответил ошибкой: {data}")
    print("[ok] Пост опубликован в канале")


EMOJI_RE = re.compile("[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F\u200D\u2B00-\u2BFF]+")


def publish(text, image, crop=False):
    text = text.replace("—", "-").replace("–", "-")  # длинное тире → дефис (правило 13.12.2026)
    print("\n----- ПОСТ -----\n" + text + "\n----------------\n")
    print(f"[ok] Картинка: {image or 'нет'}" + (" (из Telegram-канала, края обрезаются)" if crop else ""))
    if DRY_RUN:
        if crop:
            photo = cropped_photo(image)
            print(f"DRY_RUN: обрезанное фото — {len(photo) if photo else 0} байт, подпись {visible_len(text)} символов")
        print("DRY_RUN: в Telegram не отправляем.")
        return False
    if crop and send_cropped_photo(text, image):
        return True
    send_to_telegram(text, "" if crop else image)  # фото канала без обрезки не ставим
    return True


CROP_SHARE = 0.10  # обрезка краёв фото канала — пробовали 28.12.2026, пользователь отказался (не используется, crop=False)
CAPTION_LIMIT = 1024  # Telegram: подпись к фото — не больше 1024 видимых символов


def visible_len(text):
    return len(html.unescape(re.sub(r"<[^>]+>", "", text)))


def cropped_photo(url):
    """Скачиваем фото из Telegram-канала и обрезаем края. Ошибка — None."""
    try:
        from io import BytesIO
        from PIL import Image
        r = requests.get(url, headers=BROWSER_HEADERS, timeout=20)
        r.raise_for_status()
        img = Image.open(BytesIO(r.content)).convert("RGB")
        w, h = img.size
        dx, dy = int(w * CROP_SHARE), int(h * CROP_SHARE)
        img = img.crop((dx, dy, w - dx, h - dy))
        out = BytesIO()
        img.save(out, "JPEG", quality=90)
        return out.getvalue()
    except Exception as e:
        print(f"[!] Фото канала не удалось обрезать: {e}")
        return None


def send_cropped_photo(text, url):
    """С 28.12.2026: фото из канала с обрезанными краями — отдельным фото с подписью (ссылкой-превью нельзя:
    обрезанный файл негде разместить). Не влезает подпись или ошибка — False, пост уйдёт без картинки."""
    if visible_len(text) > CAPTION_LIMIT:
        print(f"[!] Текст длиннее {CAPTION_LIMIT} символов — фото канала не ставим")
        return False
    photo = cropped_photo(url)
    if not photo:
        return False
    data = requests.post(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendPhoto",
                         data={"chat_id": TELEGRAM_CHAT, "caption": text, "parse_mode": "HTML"},
                         files={"photo": ("photo.jpg", photo, "image/jpeg")}, timeout=60).json()
    if not data.get("ok"):
        print(f"[!] Фото с подписью не отправилось ({data.get('description')}), отправляю без картинки")
        return False
    print("[ok] Пост опубликован в канале (фото канала, края обрезаны)")
    return True


# ----------------------------- ГЛАВНОЕ -----------------------------

STYLE_NAMES = {"morning": "утро: погода + полезная новость", "lively": "живой короткий",
               "news": "главная новость дня", "weekend": "афиша на выходные",
               "weekend_check": "проверка источников афиши (без ИИ и без поста)"}


MAX_PICK_REQUESTS = 2  # с 20.12.2026: не больше 2 запросов на выбор (каждый — до 3 новостей)


def parse_picks(pick, items):
    """Ответ ИИ → список (новость, связанные новости, политика, происшествие) по порядку. Номера сразу превращаем в новости,
    потому что список items потом меняется."""
    raw = pick.get("picks")
    if not isinstance(raw, list):  # старый формат ответа {"index": ...}
        raw = [pick] if "index" in pick else []
    result, seen = [], set()
    for p in raw[:3]:
        if not isinstance(p, dict):
            continue
        i = p.get("index")
        if not isinstance(i, int) or not 0 <= i < len(items) or i in seen:
            continue
        seen.add(i)
        related = [items[j] for j in p.get("related", []) or []
                   if isinstance(j, int) and 0 <= j < len(items) and j != i]
        result.append((items[i], related, bool(p.get("politics")), bool(p.get("incident"))))
    return result


def is_junk_link(link):
    path = urlparse(link).path
    return path in ("", "/") or bool(re.search(r"/galerie/|/gallery/|/fotogalerie/|[?&]foto=", link, re.I))


ENRICH_UNDER = 1000  # с 27.12.2026: статья короче — добираем текст из статей о том же событии (без запросов к ИИ)


def _story_words(title):
    return {w[:5] for w in re.findall(r"\w+", (title or "").lower()) if len(w) >= 5}


def same_story(a, b):
    return len(_story_words(a) & _story_words(b)) >= 2


def enrich_text(item, article_text, related, rejected):
    """С 27.12.2026 (решение пользователя: «пост кажется ненастоящим без подробностей»): если статья короткая,
    добавляем тексты 1–2 других статей о том же событии; у страниц без текста (видео) — хотя бы заголовок и описание."""
    if len(article_text) >= ENRICH_UNDER:
        return article_text
    extra, used = [], 0
    pool = list(related) + [r for r in rejected if same_story(r["title"], item["title"])]
    for other in pool:
        if used >= 2 or other is item:
            continue
        text = ""
        if other.get("tg_only"):
            text = other.get("rss_text", "")
        elif not other.get("_loaded"):
            try:
                link = resolve_google_link(other["link"]) if "news.google.com" in other["link"] else other["link"]
                text, _img, _pub, how = load_article(link)
                text = "" if how == ARTICLE_FAILED else (text or "")
            except Exception:
                text = ""
        piece = text[:1500] if len(text) >= 150 else f"{other['title']}. {other.get('summary', '')}"
        extra.append(f"\n\n[Ще одне джерело про цю ж подію — {other['source']}]\n{piece}")
        used += 1
    if extra:
        print(f"[ok] Статья короткая — добавлены ещё {used} источника о том же событии")
    return article_text + "".join(extra)


def check_candidate(item, state):
    """Проверка выбранной новости без ИИ: повтор, статья открылась, есть текст, не старая.
    Возвращает (причина отказа или "", текст, картинка, дата, как узнали дату)."""
    if "news.google.com" in item["link"]:
        item["link"] = resolve_google_link(item["link"])
        print(f"[ok] Настоящая ссылка: {item['link']}")
    if WORLD_RE.search(item["link"]):
        return "мировая новость, не про Чехию", "", "", None, ""
    if is_junk_link(item["link"]):
        # с 27.12.2026: главная страница сайта или фотогалерея — не статья
        return "не статья (главная страница или галерея)", "", "", None, ""
    # Ссылка Google News раскрывается только теперь — проверяем, не публиковали ли эту статью
    if already_posted(item["title"], item["link"], state):
        return "это уже было в канале", "", "", None, ""
    if topic_used(item, state):
        return f"тема «{topic_used(item, state)}» уже была за {TOPIC_DAYS} дней", "", "", None, ""
    if item.get("tg_only"):
        # с 19.12.2026: пост Telegram-канала без ссылки — пишем по тексту поста, картинки нет
        text = item["rss_text"]
        reason = f"в посте канала мало текста ({len(text)} символов)" if len(text) < MIN_ARTICLE_CHARS else ""
        # с 28.12.2026 (решение пользователя): фото из поста канала как есть (без обрезки; логотип канала может остаться)
        return reason, text, item.get("tg_photo", ""), item["tg_published"].date(), "пост Telegram"
    article_text, page_image, published, how = load_article(item["link"])
    if how == ARTICLE_FAILED:
        # с 13.12.2026 (решение пользователя): по одному заголовку не пишем — лучше пропустить слот
        reason = "сайт статьи не открылся (нет текста и картинки)"
    elif len(article_text or "") < MIN_ARTICLE_CHARS:
        # с 19.12.2026: сайт открылся, но текста почти нет (платный доступ и т.п.) — тоже другая новость
        reason = f"в статье почти нет текста ({len(article_text or '')} символов)"
    else:
        reason = too_old(item, published, how)
    if published:
        print(f"[ok] Дата статьи: {published.isoformat()} ({how})")
    return reason, article_text or "", page_image, published, how


def main():
    slot, style = current_slot()
    if not slot:
        print("Сейчас не время для поста — выходим.")
        return
    print(f"Слот: {slot}, вид: {STYLE_NAMES[style]}")
    state = load_state()
    if slot in state["slots"]:
        print(f"В слоте {slot} пост уже был — выходим.")
        return

    # ---- проверка источников афиши: только лог, без ИИ и без поста ----
    if style == "weekend_check":
        events = fetch_events()
        print(f"\nВсего событий: {len(events)}. Примеры:")
        by_site = {}
        for ev in events:
            by_site.setdefault(ev["source"], []).append(ev)
        for site, evs in by_site.items():
            print(f"\n== {site}: {len(evs)}")
            for ev in evs[:5]:
                print(f"   - {ev['title']} | {ev['date']} | {ev['place']} | {ev['link']}")
        return

    if not DRY_RUN and (not TELEGRAM_TOKEN or not TELEGRAM_CHAT):
        sys.exit("Не заданы TELEGRAM_BOT_TOKEN или TELEGRAM_CHAT")
    if not GEMINI_KEY:
        sys.exit("Не задан GEMINI_API_KEY")

    # ---- афиша на выходные ----
    if style == "weekend":
        events = fetch_events()
        if not events:
            print("Событий не нашлось — пропускаем.")
            return
        try:
            text, picked = build_weekend(events)
        except Exception as e:
            print(f"[!] ИИ не ответил, афишу пропускаем: {e}")
            return
        if not text:
            print("[!] ИИ не выбрал ни одного события — пропускаем.")
            return
        if not publish(text, ""):
            return
        today = dt.datetime.now(TIMEZONE).strftime("%Y-%m-%d")
        for ev in picked:
            state["posted"].append({"date": today, "link": ev["link"], "headline": "", "source_title": ev["title"]})
        state["slots"].append(slot)
        save_state(state)
        return

    weather = ""
    if style == "morning":
        try:
            weather = weather_block(get_weather())
        except Exception as e:
            print(f"[!] Не удалось получить погоду: {e}")

    posted_links = {normalize_link(p["link"]) for p in state["posted"]}
    seen, items, skipped, topic_skipped = set(), [], 0, 0
    trend_topics, trend_items = fetch_trends()
    for it in fetch_news() + fetch_telegram() + trend_items:
        key = normalize_link(it["link"])
        if key in seen:
            continue
        seen.add(key)
        if key in posted_links or already_posted(it["title"], it["link"], state):
            skipped += 1
            continue
        if topic_used(it, state):
            topic_skipped += 1
            continue
        items.append(it)
    print(f"[ok] Отброшено как уже опубликованное (та же статья или та же история): {skipped}")
    print(f"[ok] Отброшено по лимиту темы (зоопарк и т.п. — не чаще раза в {TOPIC_DAYS} дн.): {topic_skipped}")
    mark_trend_hot(items, trend_topics)
    print(f"[ok] Популярное сейчас (🔥): {sum(1 for it in items if it.get('hot'))}")
    items = sorted(items, key=lambda x: (not x.get("priority") and not x.get("hot"),
                                         x["age_h"] if x["age_h"] is not None else 99))[:MAX_ITEMS_FOR_AI]
    if not items:
        print("Новых новостей не нашлось — пропускаем этот раз.")
        return

    recent = recent_posted(state)
    today_str = dt.datetime.now(TIMEZONE).strftime("%Y-%m-%d")
    politics_today = sum(1 for p in state["posted"] if p.get("date") == today_str and p.get("politics"))
    print(f"[ok] Политических постов сегодня: {politics_today} из {MAX_POLITICS_PER_DAY}")
    incidents_today = sum(1 for p in state["posted"] if p.get("date") == today_str and p.get("incident"))
    want_incident = style != "weekend" and incidents_needed(slot, incidents_today)
    print(f"[ok] Происшествий сегодня: {incidents_today}" + (" — сейчас нужно происшествие в Праге" if want_incident else ""))
    recent_titles = ([p["headline"] for p in recent if p.get("headline")][-20:]
                     + [p["source_title"] for p in recent if p.get("source_title")][-20:])
    calm = is_calm_slot(slot)
    if calm:
        print("[ok] Утренний слот — без тяжёлых тем (происшествия с пострадавшими, смерти, аварии, война)")
    try:
        # с 20.12.2026: ИИ за ОДИН запрос называет 3 новости по порядку; пустая статья → следующая без нового запроса
        # (раньше каждый перевыбор стоил запрос к Gemini — 19.12 так уходило ~12 запросов в день)
        queue, pick_requests, item = [], 0, None
        rejected = []  # с 27.12.2026: отброшенные (пустые) статьи — их заголовки помогут дополнить короткую
        for heavy_try in (1, 2):
            item = None
            while item is None:
                if not queue:
                    if pick_requests >= MAX_PICK_REQUESTS or not items:
                        raise RuntimeError("подходящей новой новости не нашлось")
                    pick = ask_gemini(pick_prompt(items, recent_titles, style, politics_today, calm, want_incident), "picks")
                    pick_requests += 1
                    queue = parse_picks(pick, items)
                    if not queue:
                        raise ValueError(f"ИИ не назвал ни одной новости: {pick}")
                    print(f"[ok] ИИ предложил {len(queue)} новости по порядку")
                cand, related, is_politics, is_incident = queue.pop(0)
                if cand not in items:
                    continue  # уже отброшена раньше
                reason, article_text, page_image, published, how = check_candidate(cand, state)
                if reason:
                    print(f"[!] Не подходит ({reason}): {cand['link']} — берём следующую новость")
                    if "мало текста" in reason or "почти нет текста" in reason or "не открылся" in reason:
                        rejected.append(cand)
                    items.remove(cand)
                    continue
                item = cand
            related = [r for r in related if r in items and r is not item]
            print(f"[ok] Выбрана новость: ({item['source']}) {item['title']}")

            if len(article_text) < 300 and len(item.get("rss_text", "")) > len(article_text):
                article_text = item["rss_text"]
            print(f"[ok] Текст статьи: {len(article_text)} символов")
            article_text = enrich_text(item, article_text, related, rejected)

            choice = ask_gemini(write_prompt(item, related, article_text, style),
                                "body")
            # с 19.12.2026: утром тяжёлые темы не публикуем — ИИ выбрал такую, берём следующую новость (один раз)
            heavy = HEAVY_WORDS.search(str(choice.get("headline", "")) + " " + str(choice.get("body", "")))
            if not (calm and heavy):
                break
            print(f"[!] Утром тяжёлая тема («{heavy.group(0)}») — берём следующую новость")
            items.remove(item)
            if heavy_try == 2:
                raise RuntimeError("утром спокойной новости не нашлось")
    except Exception as e:
        # Без ИИ не публикуем (иначе вышел бы сырой чешский текст) — ждём следующего раза.
        print(f"[!] ИИ не ответил, этот пост пропускаем: {e}")
        return

    # с 19.12.2026: посты короче — если ИИ написал длиннее MAX_BODY_CHARS, просим сократить (1 запрос, только для длинных)
    body = str(choice.get("body") or "")
    if len(body) > MAX_BODY_CHARS:
        print(f"[..] Текст длинный ({len(body)} символов) — просим ИИ сократить")
        try:
            short = ask_gemini(shorten_prompt(body), "body")
            if 150 < len(str(short.get("body") or "")) < len(body):
                choice["body"] = short["body"]
                print(f"[ok] Сокращено до {len(choice['body'])} символов")
        except Exception as e:
            print(f"[!] Сократить не удалось, оставляем как есть: {e}")
    text = format_post(choice, item, style, weather)
    # С 13.12.2026: сначала большая картинка со страницы статьи (og:image), картинка из RSS — только если её нет
    # (в RSS часто маленькая миниатюра, и Telegram показывает её значком сбоку, а не крупно над текстом)
    image = page_image or item.get("image")
    crop = False  # с 28.12.2026 (решение пользователя): фото канала без обрезки, как обычная картинка над текстом
    # С 19.12.2026 (решение пользователя): картинку ИИ НЕ проверяем совсем — экономим лимит Gemini; тест.
    # Если проскочит жёсткое фото — вернуть image_ok для тяжёлых тем (HEAVY_WORDS). Утром тяжёлых тем нет вообще.
    if not publish(text, image, crop):
        return

    today = dt.datetime.now(TIMEZONE).strftime("%Y-%m-%d")
    for it in [item] + related:
        state["posted"].append({
            "date": today,
            "link": it["link"],
            "headline": choice.get("headline") if it is item else "",
            "source_title": it["title"],
            "politics": is_politics if it is item else False,
            "incident": is_incident if it is item else False,
            # с 22.12.2026: почему выбрана — 🔥 популярное (Telegram/тренды Google); для недельной проверки в stats.py
            "hot": item.get("hot") if it is item else None,
        })
    state["slots"].append(slot)
    save_state(state)


if __name__ == "__main__":
    main()
