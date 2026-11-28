"""Opt-in multilingual official entertainment feed publisher."""
import os, hashlib, logging, re
from urllib.parse import urlsplit
from datetime import datetime, timezone
import aiohttp, feedparser
from pyrogram.enums import ParseMode

log = logging.getLogger("ott.news")
LANGS = ("en", "ml", "ta", "hi", "te", "kn")

def enabled():
    return os.getenv("NEWS_V2_ENABLED", "false").lower() == "true"

def safe(url, hosts):
    try:
        u = urlsplit(url)
        return u.scheme == "https" and u.hostname in hosts and not u.username and not u.password and u.port in (None, 443)
    except ValueError:
        return False

async def initialize(sql):
    await sql("""CREATE TABLE IF NOT EXISTS news_v2_delivery (
        item_key CHAR(64) NOT NULL, lang VARCHAR(8) NOT NULL,
        status VARCHAR(16) NOT NULL, message_id BIGINT NULL,
        PRIMARY KEY(item_key,lang)) CHARACTER SET utf8mb4""")

async def translate(session, text, lang):
    if lang == "en":
        return text
    # Unofficial public web translation endpoint; no SLA or API key.
    endpoint = "https://translate.googleapis.com/translate_a/single"
    params = {"client": "gtx", "sl": "auto", "tl": lang, "dt": "t", "q": text}
    async with session.get(endpoint, params=params, allow_redirects=False,
                           timeout=aiohttp.ClientTimeout(total=20)) as response:
        if response.status != 200:
            raise RuntimeError("Translation unavailable: " + str(response.status))
        data = await response.json(content_type=None)
    translated = "".join(part[0] for part in data[0] if part and isinstance(part[0], str))
    if not translated.strip():
        raise ValueError("Empty translation")
    return translated

async def deliver(app, sql, session, target, key, text, link):
    for lang in LANGS:
        existing = await sql("SELECT status FROM news_v2_delivery WHERE item_key=%s AND lang=%s", (key, lang), True)
        if existing:
            continue
        try:
            translated = await translate(session, text, lang)
        except Exception as exc:
            log.warning("Translation unavailable for %s: %s", lang, type(exc).__name__)
            continue
        claimed = await sql("INSERT IGNORE INTO news_v2_delivery(item_key,lang,status) VALUES(%s,%s,'sending')", (key, lang), affected=True)
        if not claimed:
            continue
        try:
            msg = await app.send_message(target, translated[:3500] + "\n\n" + link,
                                         parse_mode=ParseMode.DISABLED, disable_web_page_preview=False)
            await sql("UPDATE news_v2_delivery SET status='published',message_id=%s WHERE item_key=%s AND lang=%s", (msg.id,key,lang))
        except Exception:
            log.exception("Uncertain news delivery; retained sending state")

async def scan(app, sql, target):
    if not enabled():
        return
    hosts = {x.strip().lower() for x in os.getenv("NEWS_TRUSTED_HOSTS","").split(",") if x.strip()}
    channels = {x.strip() for x in os.getenv("NEWS_YOUTUBE_CHANNEL_IDS","").split(",") if re.fullmatch(r"UC[A-Za-z0-9_-]{22}", x.strip())}
    feeds = [(x.strip(), "Movie and series news") for x in os.getenv("NEWS_OFFICIAL_RSS","").split(",") if safe(x.strip(),hosts)]
    feeds += [(x.strip(), "OTT release news") for x in os.getenv("NEWS_OTT_RSS","").split(",") if safe(x.strip(),hosts)]
    feeds += [("https://www.youtube.com/feeds/videos.xml?channel_id="+c, "Official trailer") for c in sorted(channels)]
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=25)) as session:
        for url, kind in feeds:
            try:
                async with session.get(url, allow_redirects=False) as response:
                    if response.status != 200:
                        continue
                    body = await response.content.read(1000001)
                if len(body)>1000000:
                    continue
                for item in feedparser.parse(body).entries[:15]:
                    title = str(item.get("title","")).strip()[:300]
                    link = item.get("link","")
                    stamp = item.get("published_parsed")
                    if not title or not stamp:
                        continue
                    age = (datetime.now(timezone.utc)-datetime(*stamp[:6],tzinfo=timezone.utc)).total_seconds()
                    if not 0 <= age <= 86400:
                        continue
                    if kind == "Official trailer":
                        if item.get("yt_channelid") not in channels or not safe(link, {"www.youtube.com","youtube.com"}) or not re.search(r"\b(trailer|teaser)\b",title,re.I):
                            continue
                    elif not safe(link,hosts):
                        continue
                    key = hashlib.sha256(link.encode()).hexdigest()
                    await deliver(app,sql,session,target,key,kind+"\n\n"+title,link)
            except Exception as exc:
                log.warning("News feed scan failed: %s",type(exc).__name__)
