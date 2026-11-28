"""Opt-in English release announcements and official trailers."""
import os, hashlib, logging, re
from urllib.parse import urlsplit
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo
import aiohttp, feedparser
from pyrogram.enums import ParseMode

log = logging.getLogger("ott.news")
LANGS = ("en",)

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

    await sql("""CREATE TABLE IF NOT EXISTS news_post_queue (
        item_key CHAR(64) PRIMARY KEY, body TEXT NOT NULL, link TEXT NOT NULL,
        published_utc DATETIME NOT NULL, status VARCHAR(16) NOT NULL DEFAULT 'queued',
        INDEX queue_order(status,published_utc)) ENGINE=InnoDB CHARACTER SET utf8mb4""")
    await sql("""CREATE TABLE IF NOT EXISTS news_post_slots (
        slot_key CHAR(13) PRIMARY KEY, item_key CHAR(64) NOT NULL UNIQUE,
        status VARCHAR(16) NOT NULL, message_id BIGINT NULL
        ) ENGINE=InnoDB CHARACTER SET utf8mb4""")

async def enqueue(sql, key, text, link, published):
    await sql("""INSERT IGNORE INTO news_post_queue(item_key,body,link,published_utc)
        SELECT %s,%s,%s,%s WHERE NOT EXISTS
        (SELECT 1 FROM news_v2_delivery WHERE item_key=%s AND lang='en')""",
        (key,text,link,published,key))

async def dispatch(app, sql, target):
    now = datetime.now(timezone.utc)
    local = now.astimezone(ZoneInfo("Asia/Kolkata"))
    slot = local.strftime("%Y-%m-%d-") + str(local.hour // 2).zfill(2)
    cutoff = (now-timedelta(hours=24)).replace(tzinfo=None)
    await sql("UPDATE news_post_queue SET status='expired' WHERE status='queued' AND published_utc<%s",(cutoff,))
    rows = await sql("""SELECT q.* FROM news_post_queue q
        WHERE q.status='queued' AND q.published_utc >= %s AND q.published_utc <= %s
        AND NOT EXISTS (SELECT 1 FROM news_post_slots s WHERE s.item_key=q.item_key)
        AND NOT EXISTS (SELECT 1 FROM news_v2_delivery d WHERE d.item_key=q.item_key AND d.lang='en')
        ORDER BY q.published_utc DESC,q.item_key LIMIT 1""",(cutoff,now.replace(tzinfo=None)),True)
    if not rows:
        return
    r = rows[0]
    key = r["item_key"]
    if not await sql("INSERT IGNORE INTO news_post_slots(slot_key,item_key,status) VALUES(%s,%s,'sending')",(slot,key),affected=True):
        return
    # Reserve slot before sending; uncertain deliveries are never retried automatically.
    if not await sql("INSERT IGNORE INTO news_v2_delivery(item_key,lang,status) VALUES(%s,'en','sending')",(key,),affected=True):
        return
    await sql("UPDATE news_post_queue SET status='sending' WHERE item_key=%s",(key,))
    try:
        msg = await app.send_message(target,r["body"][:3500]+"\n\n"+r["link"],
            parse_mode=ParseMode.DISABLED,disable_web_page_preview=False)
        await sql("UPDATE news_post_slots SET status='published',message_id=%s WHERE slot_key=%s",(msg.id,slot))
        await sql("UPDATE news_v2_delivery SET status='published',message_id=%s WHERE item_key=%s AND lang='en'",(msg.id,key))
        await sql("UPDATE news_post_queue SET status='published' WHERE item_key=%s",(key,))
        log.info("Published scheduled update in IST slot %s",slot)
    except Exception:
        log.exception("Scheduled delivery uncertain; slot retained to prevent duplicates")

async def scan(app, sql, target):
    if not enabled():
        return
    hosts = {x.strip().lower() for x in os.getenv("NEWS_TRUSTED_HOSTS","").split(",") if x.strip()}
    channels = {x.strip() for x in os.getenv("NEWS_YOUTUBE_CHANNEL_IDS","").split(",") if re.fullmatch(r"UC[A-Za-z0-9_-]{22}", x.strip())}
    feeds = [(x.strip(), "Upcoming theatrical release") for x in os.getenv("NEWS_THEATRICAL_RSS","").split(",") if safe(x.strip(),hosts)]
    feeds += [(x.strip(), "OTT release update") for x in os.getenv("NEWS_OTT_RSS","").split(",") if safe(x.strip(),hosts)]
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
                    else:
                        if not safe(link,hosts):
                            continue
                        # Conservative headline filtering; source must be an operator-approved English release feed.
                        if kind == "Upcoming theatrical release":
                            if not re.search(r"\b(theatrical|cinemas?|theaters?|theatres?)\b", title, re.I) or not re.search(r"\b(release|releasing|premiere|opens|coming|arrives)\b", title, re.I):
                                continue
                        elif not re.search(r"\b(ott|streaming|streams|netflix|prime video|jiohotstar|sonyliv|zee5|sun nxt|aha|apple tv|disney\+|hulu)\b", title, re.I) or not re.search(r"\b(release|releases|releasing|premiere|premieres|streaming|streams|coming|arrives|watch)\b", title, re.I):
                            continue
                        if re.search(r"\b(rumou?rs?|speculation|unconfirmed|leaked|box office|review|gossip)\b", title, re.I):
                            continue
                    key = hashlib.sha256(link.encode()).hexdigest()
                    await enqueue(sql,key,kind+"\n\n"+title,link,datetime(*stamp[:6]))
            except Exception as exc:
                log.warning("News feed scan failed: %s",type(exc).__name__)

    await dispatch(app, sql, target)
