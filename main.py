import os
import asyncio
import logging
import asyncpg
import re
import difflib
import html
import unicodedata
from urllib.parse import urlparse
from telegram import Update
from telegram.error import BadRequest, Forbidden, NetworkError, RetryAfter
from telegram.constants import ParseMode
from telegram.ext import Application, ChatMemberHandler, CommandHandler, ContextTypes, MessageHandler, filters
from telegram.request import HTTPXRequest

# ================= CONFIG =================

BOT_TOKEN = os.environ.get("BOT_TOKEN")
if not BOT_TOKEN:
    raise ValueError("BOT_TOKEN environment variable is missing.")

DATABASE_URL = os.environ.get("DATABASE_URL")
if not DATABASE_URL:
    raise ValueError("DATABASE_URL is missing.")

# This Telegram user is told when the bot is no longer admin in a channel.
ADMIN_ID = int(os.environ.get("ADMIN_ID", "895822435"))

# ── Proxy config (optional) ──────────────────────────────────────────────────
_proxy_host   = os.environ.get("PROXY_HOST")
_proxy_port   = os.environ.get("PROXY_PORT")
_proxy_user   = os.environ.get("PROXY_USER")
_proxy_pass   = os.environ.get("PROXY_PASS")
_proxy_scheme = os.environ.get("PROXY_SCHEME", "socks5")

def _can_reach_telegram_direct(timeout: float = 6.0) -> bool:
    """Return True if api.telegram.org is reachable without a proxy."""
    try:
        import httpx
        with httpx.Client(timeout=timeout) as c:
            c.get("https://api.telegram.org")
        return True
    except Exception:
        return False

_proxy_url_configured = None
if _proxy_host and _proxy_port:
    if _proxy_user and _proxy_pass:
        _proxy_url_configured = (
            f"{_proxy_scheme}://{_proxy_user}:{_proxy_pass}@{_proxy_host}:{_proxy_port}"
        )
    else:
        _proxy_url_configured = f"{_proxy_scheme}://{_proxy_host}:{_proxy_port}"

_proxy_status = "Direct (no proxy configured)"
_proxy_url = None
if _proxy_url_configured:
    if _can_reach_telegram_direct():
        _proxy_url = None
        _proxy_status = "Direct (proxy bypassed -- Telegram reachable from server)"
    else:
        _proxy_url = _proxy_url_configured
        _proxy_status = f"Proxy active ({_proxy_scheme}://{_proxy_host}:{_proxy_port})"

db_pool = None

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO
)
# httpx logs every request with the full URL, and that URL contains the secret bot token.
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)

# ================= TEXT NORMALIZATION (anti-homoglyph) =================
#
# "Safe-mode" bots replace Latin characters with visually identical
# Unicode lookalikes (Cyrillic, Greek, Fullwidth) so the text doesn't
# appear in Telegram search — and bypasses naive regex blacklists.
# We normalize every text string BEFORE checking it.

# 1. Invisible / zero-width characters that are silently inserted
_INVISIBLE_RE = re.compile(
    '['
    '­'            # SOFT HYPHEN
    '͏'            # COMBINING GRAPHEME JOINER
    '؜'            # ARABIC LETTER MARK
    'ᅟᅠ'      # HANGUL FILLER
    '឴឵'      # KHMER VOWEL INHERENT AQ / AA
    '᠋-᠍'     # MONGOLIAN FREE VARIATION SELECTORS
    '​-‏'     # ZERO WIDTH SPACE … RIGHT-TO-LEFT MARK
    '‪-‮'     # LTR / RTL embedding controls
    '⁠-⁤'     # WORD JOINER, INVISIBLE PLUS …
    '⁦-⁯'     # DIRECTIONAL ISOLATES, INHIBIT …
    'ㅤ'            # HANGUL FILLER
    '︀-️'     # VARIATION SELECTORS
    '﻿'            # BOM / ZERO WIDTH NO-BREAK SPACE
    ']',
    re.UNICODE
)

# 2. Homoglyph → ASCII translation table
#    Covers the most common Cyrillic, Greek, and Fullwidth lookalikes.
_HOMOGLYPH_TABLE = str.maketrans({
    # ── Cyrillic ──────────────────────────────
    'а': 'a', 'А': 'A',
    'в': 'b', 'В': 'B',
    'с': 'c', 'С': 'C',
    'е': 'e', 'Е': 'E',
    'і': 'i', 'І': 'I',
    'ӏ': 'l',                # Cyrillic palochka
    'о': 'o', 'О': 'O',
    'р': 'p', 'Р': 'P',
    'к': 'k', 'К': 'K',
    'т': 't', 'Т': 'T',
    'м': 'm', 'М': 'M',
    'н': 'h', 'Н': 'H',
    'у': 'y', 'У': 'Y',
    'х': 'x', 'Х': 'X',
    'ѕ': 's', 'Ѕ': 'S',
    'ј': 'j', 'Ј': 'J',
    'ч': '4',
    # ── Greek ─────────────────────────────────
    'α': 'a', 'Α': 'A',
    'β': 'b', 'Β': 'B',
    'ε': 'e', 'Ε': 'E',
    'ζ': 'z', 'Ζ': 'Z',
    'η': 'h', 'Η': 'H',
    'ι': 'i', 'Ι': 'I',
    'κ': 'k', 'Κ': 'K',
    'μ': 'u', 'Μ': 'M',
    'ν': 'v', 'Ν': 'N',
    'ο': 'o', 'Ο': 'O',
    'ρ': 'p', 'Ρ': 'P',
    'τ': 't', 'Τ': 'T',
    'υ': 'u', 'Υ': 'Y',
    'χ': 'x', 'Χ': 'X',
    # ── Fullwidth ASCII (！ … ～) ───────────────
    **{chr(0xFF01 + i): chr(0x21 + i) for i in range(94)},
    # ── Lookalike digits ──────────────────────
    '０': '0', '１': '1', '２': '2', '３': '3', '４': '4',
    '５': '5', '６': '6', '７': '7', '８': '8', '９': '9',
    # ── Small capitals ────────────────────────
    **dict(zip('ᴀʙᴄᴅᴇꜰɢʜɪᴊᴋʟᴍɴᴏᴘʀꜱᴛᴜᴠᴡʏᴢ', 'abcdefghijklmnoprstuvwyz')),
})


def normalize_text(text: str) -> str:
    """
    Convert safe-mode / homoglyph text back to plain ASCII-like text so
    the blacklist regex can match it.

    Steps:
      1. NFKC  — collapses compatibility variants (ﬁ→fi, ² →2, ａ→a, …)
      2. Remove invisible / zero-width characters
      3. Translate Cyrillic / Greek / Fullwidth homoglyphs → ASCII
      4. Lowercase (so the caller doesn't need re.IGNORECASE)
    """
    if not text:
        return text
    text = unicodedata.normalize('NFKC', text)
    text = _INVISIBLE_RE.sub('', text)
    text = text.translate(_HOMOGLYPH_TABLE)
    return text.lower()


# ================= BLACKLIST =================

BLACKLIST = [
    "casino", "stakeid", "stake", "bharosa", "punters",
    "download", "bonus", "bet",
    "exclusive", "registed",
    "khelo", "betting", "guaranteed", "guranteed", "apk", "aviator", "khiladi", "book", "withdrawal", "safe", "join", "khelo", "safety", "Gurantee",
    "playbaazi",
]

# More words can be added in Coolify without touching the code: EXTRA_BLACKLIST=word1,word2
BLACKLIST += [w.strip() for w in os.environ.get("EXTRA_BLACKLIST", "").split(",") if w.strip()]

# After normalize_text() the input is already lowercase, so IGNORECASE is
# a safety net only (costs nothing but avoids surprises).
BLACKLIST_REGEX = re.compile(
    r'\b(?:' + '|'.join(re.escape(w) for w in BLACKLIST) + r')\b',
    re.IGNORECASE
)

# Brand names are found in every spelling and also inside longer words and links:
# PlayBaazi, playbazi, Play Baazi, play-baazi, playbaazi247, www.playbaazi.com
BRAND_REGEX = re.compile(r'play[\W_]{0,3}ba+z+i')

# ================= DATABASE =================

async def init_postgres(application: Application):
    global db_pool
    db_pool = await asyncpg.create_pool(
        DATABASE_URL,
        min_size=2,
        max_size=10,
        # Recycle idle connections every 60 s so stale server-side
        # connections (closed by Postgres after hours of inactivity)
        # never silently break the pool.
        max_inactive_connection_lifetime=60.0,
        # Avoid prepared-statement cache conflicts after a reconnect.
        statement_cache_size=0,
        command_timeout=30,
    )

    async with db_pool.acquire() as conn:
        # One row per channel: the currently tracked promo poster.
        #
        # below_status — what happened directly below the tracked poster:
        #   'open'   : nothing has arrived below the poster yet
        #   'spam'   : the FIRST msg below the poster met a delete condition
        #              (recorded in below_msgs; only RESENDS of that same
        #               message get recorded after it)
        #   'closed' : the FIRST msg below the poster was innocent — the
        #              promoter sent nothing, so NOTHING below this poster
        #              is ever recorded or deleted.
        #
        # below_text — normalized text of the FIRST spam msg below the
        # poster; used to recognize its safe-mode resends (same text
        # re-encoded with homoglyphs → high similarity after decoding).
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS tracked_msgs (
                channel_id    BIGINT PRIMARY KEY,
                poster_msg_id BIGINT,
                poster_text   TEXT,
                below_status  TEXT DEFAULT 'open',
                below_text    TEXT,
                poster_group  TEXT,
                below_group   TEXT
            );
        """)

        # The recorded spam below the current poster
        # (first qualifying msg + its resends only).
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS below_msgs (
                channel_id BIGINT NOT NULL,
                msg_id     BIGINT NOT NULL,
                reason     TEXT,
                PRIMARY KEY (channel_id, msg_id)
            );
        """)

        # Deletions that did not work yet (Telegram busy, or the bot has no right).
        # They are repeated until they work, so no old poster is forgotten.
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS pending_deletes (
                channel_id BIGINT NOT NULL,
                msg_id     BIGINT NOT NULL,
                what       TEXT,
                tries      INTEGER NOT NULL DEFAULT 0,
                next_try   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                PRIMARY KEY (channel_id, msg_id)
            );
        """)

        # Every channel the bot has worked in, with its name. (Telegram doesn't give the name any more
        # once the bot has been removed.) warned: the admin knows that the delete right is missing.
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS known_channels (
                channel_id BIGINT PRIMARY KEY,
                title      TEXT,
                warned     BOOLEAN NOT NULL DEFAULT FALSE
            );
        """)
        await conn.execute("INSERT INTO known_channels(channel_id) SELECT channel_id FROM tracked_msgs ON CONFLICT DO NOTHING")

        # --- Migrations ---
        for col, definition in [
            ("poster_msg_id", "BIGINT"),
            ("poster_text",   "TEXT"),
            ("below_status",  "TEXT DEFAULT 'open'"),
            ("below_text",    "TEXT"),
            ("poster_group",  "TEXT"),
            ("below_group",   "TEXT"),
        ]:
            exists = await conn.fetchval("""
                SELECT COUNT(*) FROM information_schema.columns
                WHERE table_name='tracked_msgs' AND column_name=$1
            """, col)
            if not exists:
                await conn.execute(f"ALTER TABLE tracked_msgs ADD COLUMN {col} {definition};")
                logger.info("Migration: added column '%s'", col)

        # Channels that already have recorded below-msgs are in 'spam' state.
        await conn.execute("""
            UPDATE tracked_msgs SET below_status='spam'
            WHERE below_status IS NULL AND channel_id IN (SELECT DISTINCT channel_id FROM below_msgs)
        """)
        await conn.execute("""
            UPDATE tracked_msgs SET below_status='open' WHERE below_status IS NULL
        """)

        # Move any still-tracked single below-msg into the new table, then
        # drop all legacy columns.
        has_next_id = await conn.fetchval("""
            SELECT COUNT(*) FROM information_schema.columns
            WHERE table_name='tracked_msgs' AND column_name='next_msg_id'
        """)
        if has_next_id:
            await conn.execute("""
                INSERT INTO below_msgs(channel_id, msg_id, reason)
                SELECT channel_id, next_msg_id, 'migrated'
                FROM tracked_msgs WHERE next_msg_id IS NOT NULL
                ON CONFLICT DO NOTHING
            """)
            logger.info("Migration: moved legacy next_msg_id values into below_msgs")

        for col in ("next_msg_id", "next_msg_text", "next_msg_force_delete",
                    "next_msg_has_link", "next_msg_is_audio", "msg_id",
                    "candidate_id", "candidate_text"):
            has_col = await conn.fetchval("""
                SELECT COUNT(*) FROM information_schema.columns
                WHERE table_name='tracked_msgs' AND column_name=$1
            """, col)
            if has_col:
                await conn.execute(f"ALTER TABLE tracked_msgs DROP COLUMN {col};")
                logger.info("Migration: dropped legacy column '%s'", col)

        await conn.execute("DROP TABLE IF EXISTS spam_candidates;")
        await conn.execute("DROP TABLE IF EXISTS channel_state;")

    logger.info("PostgreSQL connected and tables ready.")
    application.bot_data["retry_task"] = asyncio.create_task(retry_pending_deletes(application.bot))
    application.bot_data["check_task"] = asyncio.create_task(check_loop(application.bot))

# ================= HELPERS =================

# Telegram-owned domains — links to these are NOT considered external
_TELEGRAM_DOMAINS = ("t.me", "telegram.me", "telegram.dog", "t.dog", "telegra.ph", "telegram.org")


def _extract_host(url: str) -> str:
    """Return the hostname of a URL ('' if unparseable)."""
    u = url.strip().lower()
    if "://" not in u:
        u = "http://" + u
    try:
        return urlparse(u).hostname or ""
    except Exception:
        return ""


def _is_telegram_host(host: str) -> bool:
    """Exact-domain match (incl. subdomains) — substring tricks like
    'nott.me-scam.com' or 'evil.com/t.me' do NOT count as Telegram."""
    return any(host == d or host.endswith("." + d) for d in _TELEGRAM_DOMAINS)


def _is_external_url(url: str) -> bool:
    """Return True if url is a real external link (not a Telegram link)."""
    host = _extract_host(url)
    return bool(host) and not _is_telegram_host(host)


# Plain-text URL fallback — catches obfuscated links that Telegram did NOT
# turn into url entities (e.g. homoglyph 'ｗｗｗ.ｓｉｔｅ.ｃｏｍ' after
# normalization). Kept conservative: scheme / www. / bare domain with a
# common TLD only.
_URL_IN_TEXT_RE = re.compile(
    r'(?:https?://|www\.)\S+'
    r'|\b[a-z0-9][a-z0-9.-]*\.(?:com|net|org|in|io|co|me|app|xyz|site|club|'
    r'online|top|live|win|vip|bet|link|store|pro|fun|cc|dog|ph)\b(?:/\S*)?'
)


def hidden_urls(message) -> list:
    """Links that are not visible in the text: linked words and buttons."""
    urls = [e.url for e in (*(message.entities or ()), *(message.caption_entities or ())) if e.type == "text_link" and e.url]
    if message.reply_markup and hasattr(message.reply_markup, "inline_keyboard"):
        urls += [b.url for row in message.reply_markup.inline_keyboard for b in row if b.url]
    return urls


def has_brand(text: str) -> bool:
    return bool(text) and bool(BRAND_REGEX.search(normalize_text(text)))


def has_promo_words(message) -> bool:
    """Blacklisted word in the text, or a blacklisted brand in a hidden link or button."""
    return has_blacklisted_words(message.text or message.caption or "") or any(has_brand(u) for u in hidden_urls(message))


def contains_external_link(message) -> bool:
    """True if the message contains at least one external (non-Telegram) URL.

    Checks (a) real URL entities, then (b) URL-looking strings inside the
    NORMALIZED text so homoglyph-obfuscated links are also caught.
    """
    text = message.text or message.caption or ""
    for entities in filter(None, [message.entities, message.caption_entities]):
        for ent in entities:
            if ent.type == "url":
                url = text[ent.offset : ent.offset + ent.length]
                if _is_external_url(url):
                    return True
            elif ent.type == "text_link":
                if _is_external_url(ent.url or ""):
                    return True
    # Fallback: obfuscated / plain-text URLs (safe-mode homoglyph evasion)
    if any(has_brand(u) for u in hidden_urls(message)):      # e.g. a PlayBaazi button
        return True
    normalized = normalize_text(text)
    for m in _URL_IN_TEXT_RE.finditer(normalized):
        if _is_external_url(m.group(0)):
            return True
    return False


def has_blacklisted_words(text: str) -> bool:
    """
    True if text contains ANY blacklisted word (case-insensitive).
    Even a single match triggers deletion.

    The text is normalized FIRST to defeat homoglyph / safe-mode evasion:
    Cyrillic 'а' → 'a', invisible chars removed, fullwidth → ASCII, etc.
    """
    if not text:
        return False
    normalized = normalize_text(text)
    matched = bool(BLACKLIST_REGEX.search(normalized) or BRAND_REGEX.search(normalized))
    if matched:
        logger.debug("Blacklist match in normalized text (raw=%r, norm=%r)", text[:80], normalized[:80])
    return matched


def is_poster(message) -> bool:
    """
    A poster = photo, video or GIF message that has ALL of:
      1. A non-empty caption
      2. At least ONE blacklisted word in the caption (homoglyph-normalized)
      3. At least ONE external (non-Telegram) link in the caption

    ALL three must hold — a normal channel photo with a link but no promo
    words, or promo words but no external link, is NOT a poster and is
    never touched. A TEXT-ONLY message can never be a poster.
    """
    return not poster_missing(message)


def poster_missing(message) -> list:
    """What this message lacks to be a poster ([] = it is one). Also used to explain skips in the log."""
    if not (message.photo or message.video or message.animation):
        return ["photo or video"]
    if not message.caption:
        return ["caption"]
    missing = []
    if not has_promo_words(message):
        missing.append("blacklist word")
    if not contains_external_link(message):
        missing.append("external link")
    return missing


def _is_apk(document) -> bool:
    """True only for real APK files (by filename or mime type) — a normal
    document (PDF, schedule, image file) is NOT deleted on its own."""
    if not document:
        return False
    name = (getattr(document, "file_name", "") or "").lower()
    mime = (getattr(document, "mime_type", "") or "").lower()
    return name.endswith(".apk") or mime == "application/vnd.android.package-archive"


def get_delete_reason(message):
    """
    Returns a human-readable reason string if the message meets ANY of the
    five delete conditions for the message below the poster, else None:

      1. one or more blacklisted words (homoglyph-normalized)
      2. any external (non-Telegram) link
      3. audio file
      4. APK file
      5. voice note WITH a caption

    A message matching NONE of these is from a normal admin, not the
    promoter — it is never stored and never deleted.
    """
    reasons = []
    if has_promo_words(message):
        reasons.append("blacklist word(s)")
    if contains_external_link(message):
        reasons.append("external link")
    if message.audio:
        reasons.append("audio file")
    if _is_apk(message.document):
        reasons.append("apk file")
    if message.voice and message.caption:
        reasons.append("voice note with caption")
    return " + ".join(reasons) if reasons else None


def _is_cyrillic_heavy(s: str) -> bool:
    """True if >8% of chars are Cyrillic — the fingerprint of safe-mode encoding."""
    if not s:
        return False
    return sum(1 for c in s if 'Ѐ' <= c <= 'ӿ') / len(s) > 0.08


def _norm_similarity(a: str, b: str) -> float:
    """Similarity ratio (0..1) between two already-normalized strings."""
    if not a or not b:
        return 0.0
    return difflib.SequenceMatcher(None, a, b).ratio()


def is_below_resend(message, stored_below_text: str) -> bool:
    """
    True ONLY if this message looks like a safe-mode RESEND of the first
    spam message recorded below the poster (same content re-sent, possibly
    homoglyph-encoded).

    Rules:
      - both have text: normalized similarity must be >70%
        (a safe-mode resend is the same text re-encoded → ~1.0)
      - both have NO text: only a captionless audio/APK counts
        (a re-sent captionless media file)

    A DIFFERENT message — even one with links or blacklist words — is NOT
    a resend and must never be recorded or deleted here.
    """
    norm = normalize_text(message.text or message.caption or "")[:500]
    stored = stored_below_text or ""
    if norm and stored:
        return _norm_similarity(norm, stored) > 0.7
    if not norm and not stored:
        return bool(message.audio or _is_apk(message.document))
    return False


def is_likely_safe_mode_resent(message, stored_poster_text: str = "") -> bool:
    """
    True if this photo/video message looks like a safe-mode re-sent version
    of the TRACKED poster (Latin chars replaced with Cyrillic homoglyphs, so
    URL entities are gone but the message is still a photo/video).

    STRICT — ALL must hold:
      1. The normalized caption contains at least one BLACKLISTED word
         (after homoglyph decoding — this is the real promo fingerprint).
      2. The caption is visibly Cyrillic-heavy (>8% Cyrillic chars).
      3. The normalized caption is SIMILAR (>70%) to the tracked poster's
         normalized text — a safe-mode resend is the SAME text re-encoded,
         so similarity is ~1.0. A different spam photo below the poster will
         NOT match and therefore can never delete the active poster early.

    Requiring blacklist + similarity means an innocent Russian/Ukrainian
    channel photo can NEVER trigger this path — Cyrillic alone is not enough.
    """
    if not (message.photo or message.video or message.animation):
        return False
    if contains_external_link(message):
        return False   # still has a recoverable URL -- handled by the poster path
    caption = message.caption or ""
    if not caption:
        # A photo/video with no caption at all is NOT treated as a safe-mode
        # resend -- it is far more likely to be a regular channel photo.
        return False
    # Must contain promo words once homoglyphs are decoded.
    if not has_blacklisted_words(caption):
        return False
    # And must be visibly homoglyph-encoded (Cyrillic-heavy).
    if not _is_cyrillic_heavy(caption):
        return False
    # And must be the SAME text as the tracked poster (re-encoded).
    if not stored_poster_text:
        return False
    return _norm_similarity(
        normalize_text(caption)[:500],
        normalize_text(stored_poster_text)[:500]
    ) > 0.7


# ================= MAIN HANDLER =================

async def handle_channel_post(update: Update, context: ContextTypes.DEFAULT_TYPE):
    # Wrap the entire handler so a single bad message never silently kills
    # processing for all subsequent messages.
    try:
        await _handle_channel_post_inner(update, context)
    except Exception as exc:
        logger.error(
            "Unhandled error in handle_channel_post: %s", exc, exc_info=True
        )


RETRY_MINUTES = [1, 5, 15, 60]        # after that once per hour
MAX_TRIES = 72                        # about three days


async def _try_delete(bot, channel_id, msg_id, what, reason="") -> bool:
    """True when the message is gone (deleted now or before). False: has to be tried again."""
    for attempt in range(3):
        try:
            await bot.delete_message(chat_id=channel_id, message_id=msg_id)
            logger.info(
                "Deleted %s (channel=%s, msg=%s%s)",
                what, channel_id, msg_id, f", reason={reason}" if reason else ""
            )
            return True
        except RetryAfter as e:
            wait = e.retry_after if isinstance(e.retry_after, (int, float)) else e.retry_after.total_seconds()
            if wait > 5:
                logger.warning("Telegram is busy, deleting %s later (channel=%s, msg=%s)", what, channel_id, msg_id)
                return False
            await asyncio.sleep(wait + 0.5)
        except BadRequest as e:           # (is a NetworkError too, so it has to come first)
            if "not found" in str(e).lower() and "message" in str(e).lower():
                logger.info("%s was already gone (channel=%s, msg=%s)", what, channel_id, msg_id)
                return True
            logger.error("NO RIGHT to delete %s (channel=%s, msg=%s): %s. Give the bot 'Delete messages' in this "
                         "channel, then I delete it by myself.", what, channel_id, msg_id, e)
            return False
        except Forbidden as e:
            logger.error("Bot is not admin in channel %s any more: %s", channel_id, e)
            return False
        except NetworkError as e:
            logger.warning("Connection problem while deleting %s (msg=%s): %s", what, msg_id, e)
            await asyncio.sleep(1 + attempt)
    return False


async def _delete_msg(bot, conn, channel_id, msg_id, what, reason=""):
    """Delete one message. If it doesn't work now, remember it and try again later."""
    if not await _try_delete(bot, channel_id, msg_id, what, reason):
        await conn.execute("""
            INSERT INTO pending_deletes(channel_id, msg_id, what, next_try)
            VALUES($1, $2, $3, NOW() + INTERVAL '1 minute') ON CONFLICT DO NOTHING
        """, channel_id, msg_id, what)


async def retry_pending_deletes(bot):
    """Every 30 seconds: repeat deletions that did not work before."""
    while True:
        await asyncio.sleep(30)
        try:
            rows = await db_pool.fetch(
                "SELECT * FROM pending_deletes WHERE next_try <= NOW() ORDER BY next_try LIMIT 50")
            for row in rows:
                key = (row["channel_id"], row["msg_id"])
                if await _try_delete(bot, *key, row["what"]) or row["tries"] + 1 >= MAX_TRIES:
                    await db_pool.execute("DELETE FROM pending_deletes WHERE channel_id=$1 AND msg_id=$2", *key)
                else:
                    minutes = RETRY_MINUTES[min(row["tries"], len(RETRY_MINUTES) - 1)]
                    await db_pool.execute(
                        "UPDATE pending_deletes SET tries=tries+1, next_try=NOW() + make_interval(mins => $3) "
                        "WHERE channel_id=$1 AND msg_id=$2", *key, minutes)
                await asyncio.sleep(0.2)
        except Exception as exc:
            logger.error("Retrying deletions: %s", exc)


# ================= IS THE BOT STILL ADMIN EVERYWHERE? =================

CHECK_EVERY = 6 * 3600
_check_lock = asyncio.Lock()
_titles = {}          # channel id -> name already saved
_checks = set()       # keeps running background checks alive


async def remember_channel(chat):
    """Save the channel's name (only when it is new or has changed)."""
    if chat.title and _titles.get(chat.id) != chat.title:
        await db_pool.execute("""
            INSERT INTO known_channels(channel_id, title) VALUES($1, $2)
            ON CONFLICT(channel_id) DO UPDATE SET title = EXCLUDED.title
        """, chat.id, chat.title)
        _titles[chat.id] = chat.title


async def channel_state(bot, channel_id) -> str:
    """'ok', 'no_right' (admin, but may not delete), 'lost' (not admin) or 'unknown' (Telegram didn't answer)."""
    try:
        me = await bot.get_chat_member(channel_id, bot.id)
        if me.status != "administrator":
            return "lost"
        return "ok" if me.can_delete_messages else "no_right"
    except Forbidden:
        return "lost"
    except BadRequest as e:
        text = str(e).lower()
        return "lost" if "chat not found" in text or "inaccessible" in text or "user not found" in text else "unknown"
    except Exception as e:
        logger.info("Can't check channel %s now: %s", channel_id, e)
        return "unknown"


async def check_channels(bot, asked: bool = False, pause: float = 20):
    """
    Check all channels live. Tell the admin about those where the bot is not admin, then remove them.
    Every lost channel is checked a second time just before the message is sent, so a channel where the bot
    is admin (again) is never reported. Nothing is removed unless the message has arrived.
    """
    async with _check_lock:
        rows = await db_pool.fetch("SELECT * FROM known_channels ORDER BY title NULLS LAST, channel_id")
        names = {row["channel_id"]: row["title"] for row in rows}
        warned = {row["channel_id"] for row in rows if row["warned"]}
        state = {}
        for cid in names:
            state[cid] = await channel_state(bot, cid)
            if state[cid] == "ok" and not names[cid]:
                try:
                    await remember_channel(await bot.get_chat(cid))
                except Exception:
                    pass
            await asyncio.sleep(0.1)

        if any(x == "lost" for x in state.values()):
            await asyncio.sleep(pause)
            for cid in [c for c, x in state.items() if x == "lost"]:
                state[cid] = await channel_state(bot, cid)
                await asyncio.sleep(0.1)

        lost = [c for c, x in state.items() if x == "lost"]
        no_right = [c for c, x in state.items() if x == "no_right"]
        good = sum(x == "ok" for x in state.values())
        logger.info("Channel check: admin in %d of %d, not admin in %d, no delete right in %d",
                    good, len(state), len(lost), len(no_right))
        await db_pool.execute("UPDATE known_channels SET warned=FALSE WHERE warned AND channel_id=ANY($1::bigint[])",
                              [c for c, x in state.items() if x == "ok"])

        def lines(ids):
            return [f"• <b>{html.escape(names[c] or 'Name unknown')}</b>\n   <code>{c}</code>" for c in ids]

        new_no_right = [c for c in no_right if asked or c not in warned]
        if lost and await tell_admin(bot, f"⚠️ <b>I am not admin in {len(lost)} channel(s) any more</b>\n"
                                          "I removed them from my list:", lines(lost),
                                     "To use one again, add me as admin with <b>Delete messages</b>. I notice it by myself."):
            for table in ("tracked_msgs", "below_msgs", "pending_deletes", "known_channels"):
                await db_pool.execute(f"DELETE FROM {table} WHERE channel_id=ANY($1::bigint[])", lost)
            for c in lost:
                _titles.pop(c, None)
            logger.info("Told the admin about %d lost channel(s) and removed them", len(lost))
        if new_no_right and await tell_admin(bot, f"🔒 <b>I may not delete posts in {len(new_no_right)} channel(s)</b>\n"
                                                  "I am admin there, but <b>Delete messages</b> is off:", lines(new_no_right),
                                             "Please switch it on in the channel's admin settings."):
            await db_pool.execute("UPDATE known_channels SET warned=TRUE WHERE channel_id=ANY($1::bigint[])", new_no_right)
        if asked and not lost and not no_right:
            await tell_admin(bot, f"✅ <b>Everything is fine.</b> I am admin and can delete posts in all {good} channel(s).", [], "")


async def tell_admin(bot, head: str, lines: list, foot: str) -> bool:
    """Send a list, split into several messages if it is long. True if all of it arrived."""
    parts = [lines[i:i + 25] for i in range(0, len(lines), 25)] or [[]]
    for i, part in enumerate(parts):
        text = "\n\n".join(x for x in (head if i == 0 else "", "\n".join(part), foot if i == len(parts) - 1 else "") if x)
        for attempt in range(3):
            try:
                await bot.send_message(ADMIN_ID, text, parse_mode=ParseMode.HTML)
                break
            except RetryAfter as e:
                wait = e.retry_after if isinstance(e.retry_after, (int, float)) else e.retry_after.total_seconds()
                await asyncio.sleep(min(wait, 60) + 1)
            except (Forbidden, BadRequest) as e:
                logger.warning("ADMIN %s CAN'T BE REACHED (%s). Open @%s in Telegram with that account and press Start.",
                               ADMIN_ID, e, bot.username)
                return False
            except NetworkError:
                await asyncio.sleep(3)
        else:
            return False
    return True


async def check_loop(bot):
    await asyncio.sleep(15)
    while True:
        try:
            await check_channels(bot)
        except Exception as exc:
            logger.error("Channel check failed: %s", exc)
        await asyncio.sleep(CHECK_EVERY)


async def handle_my_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """The bot was added to a channel, removed, or its rights were changed."""
    change = update.my_chat_member
    if change.chat.type != "channel":
        return
    await remember_channel(change.chat)
    logger.info("My status in %r (%s): %s", change.chat.title, change.chat.id, change.new_chat_member.status)
    member = change.new_chat_member
    if member.status == "administrator" and member.can_delete_messages:
        return

    async def later():             # maybe the admin is just adding the bot again
        await asyncio.sleep(120)
        await check_channels(context.bot)
    task = asyncio.create_task(later())
    _checks.add(task)
    task.add_done_callback(_checks.discard)


async def handle_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("🔎 Checking all channels, one moment...")
    task = asyncio.create_task(check_channels(context.bot, asked=True))
    _checks.add(task)
    task.add_done_callback(_checks.discard)


async def _handle_channel_post_inner(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.channel_post
    if not message:
        return

    channel_id = message.chat_id
    msg_id     = message.message_id
    if db_pool:
        await remember_channel(message.chat)

    if not db_pool:
        logger.error("Database pool not initialized.")
        return

    async with db_pool.acquire() as conn:

        if is_poster(message):
            row = await conn.fetchrow(
                "SELECT poster_msg_id FROM tracked_msgs WHERE channel_id=$1",
                channel_id
            )

            # --- Delete the old poster ---
            if row and row["poster_msg_id"]:
                await _delete_msg(
                    context.bot, conn, channel_id, row["poster_msg_id"], "old poster"
                )

            # --- Delete the recorded spam below the old poster (the first
            #     qualifying msg + its resends) ---
            below = await conn.fetch(
                "SELECT msg_id, reason FROM below_msgs WHERE channel_id=$1 ORDER BY msg_id",
                channel_id
            )
            for b in below:
                await _delete_msg(
                    context.bot, conn, channel_id, b["msg_id"],
                    "msg below poster", b["reason"] or ""
                )
            if below:
                await conn.execute(
                    "DELETE FROM below_msgs WHERE channel_id=$1", channel_id
                )

            # --- Track the new poster; below-slot re-opens ---
            new_poster_text = (message.caption or message.text or "")[:500]
            await conn.execute("""
                INSERT INTO tracked_msgs(channel_id, poster_msg_id, poster_text, below_status, below_text,
                                         poster_group, below_group)
                VALUES($1, $2, $3, 'open', NULL, $4, NULL)
                ON CONFLICT(channel_id) DO UPDATE SET
                    poster_msg_id = EXCLUDED.poster_msg_id,
                    poster_text   = EXCLUDED.poster_text,
                    below_status  = 'open',
                    below_text    = NULL,
                    poster_group  = EXCLUDED.poster_group,
                    below_group   = NULL
            """, channel_id, msg_id, new_poster_text, message.media_group_id)

            logger.info("New poster tracked (channel=%s, msg=%s)", channel_id, msg_id)

        else:
            missing = poster_missing(message)
            if len(missing) == 1 and missing[0] in ("blacklist word", "external link"):
                logger.info("Not a poster, %s is missing (channel=%s, msg=%s, text=%r)",
                            missing[0], channel_id, msg_id, normalize_text(message.caption or "")[:60])

            row = await conn.fetchrow(
                "SELECT poster_msg_id, poster_text, below_status, below_text, poster_group, below_group "
                "FROM tracked_msgs WHERE channel_id=$1",
                channel_id
            )
            if not (row and row["poster_msg_id"]):
                return   # no poster tracked in this channel — never touch anything

            stored_poster_text = row["poster_text"] or ""
            below_status       = row["below_status"] or "open"

            # ── Other photos of an album ─────────────────────────────────────
            # Only one photo of an album carries the caption. The others belong to the same post:
            # they are deleted with it and don't count as "the message below the poster".
            group = message.media_group_id
            if group and group in (row["poster_group"], row["below_group"]):
                await conn.execute("""
                    INSERT INTO below_msgs(channel_id, msg_id, reason) VALUES($1, $2, 'same album')
                    ON CONFLICT DO NOTHING
                """, channel_id, msg_id)
                logger.info("Album photo recorded with its post (channel=%s, msg=%s)", channel_id, msg_id)
                return

            # ── Safe-mode re-sent poster detection ───────────────────────────
            # The safe-mode bot deletes the original poster and re-sends it
            # with Cyrillic homoglyphs (no URL entity). That re-sent message
            # looks like a non-poster photo/video. Move the tracker to it so
            # the next cleanup deletes the message actually in the channel.
            # The below-slot state is NOT changed — the resend replaces the
            # poster itself, not the message below it.
            if is_likely_safe_mode_resent(message, stored_poster_text):
                old_poster_id = row["poster_msg_id"]

                # Delete the original poster — the safe-mode bot usually
                # already did; if not, clean it up ourselves.
                await _delete_msg(
                    context.bot, conn, channel_id, old_poster_id,
                    "original poster (safe-mode resend)"
                )

                await conn.execute("""
                    UPDATE tracked_msgs
                    SET poster_msg_id=$2, poster_text=$3, poster_group=$4
                    WHERE channel_id=$1
                """, channel_id, msg_id, (message.caption or "")[:500], group)
                logger.info(
                    "Safe-mode re-sent poster detected — tracker updated "
                    "(channel=%s, old_id=%s, new_id=%s)",
                    channel_id, old_poster_id, msg_id
                )
                return

            # ── The message JUST BELOW the poster decides everything ─────────
            if below_status == "closed":
                # First msg below the poster was innocent — the promoter sent
                # nothing below. NOTHING here is recorded or deleted until the
                # next poster arrives.
                return

            if below_status == "open":
                # This is the FIRST message below the poster.
                reason = get_delete_reason(message)
                if reason:
                    # Promoter's below-msg — record it for deletion.
                    norm = normalize_text(message.text or message.caption or "")[:500]
                    await conn.execute("""
                        INSERT INTO below_msgs(channel_id, msg_id, reason)
                        VALUES($1, $2, $3)
                        ON CONFLICT DO NOTHING
                    """, channel_id, msg_id, reason)
                    await conn.execute("""
                        UPDATE tracked_msgs SET below_status='spam', below_text=$2, below_group=$3
                        WHERE channel_id=$1
                    """, channel_id, norm, group)
                    logger.info(
                        "Below-msg is promoter spam — recorded for deletion "
                        "(channel=%s, msg=%s, reason=%s, text_preview=%r)",
                        channel_id, msg_id, reason, norm[:60]
                    )
                else:
                    # Innocent — promoter sent nothing below this poster.
                    # Close the slot: nothing below this poster will ever be
                    # recorded or deleted.
                    await conn.execute(
                        "UPDATE tracked_msgs SET below_status='closed' WHERE channel_id=$1",
                        channel_id
                    )
                    logger.info(
                        "Below-msg is innocent — slot closed, nothing below "
                        "this poster will be deleted (channel=%s, msg=%s)",
                        channel_id, msg_id
                    )

            elif below_status == "spam":
                # First below-msg already qualified. ONLY a resend of that
                # SAME message (safe-mode re-send: same text homoglyph-encoded,
                # or the same captionless audio/apk re-sent) is recorded here.
                # ANY other message — even one containing links or blacklist
                # words — is left completely alone.
                if is_below_resend(message, row["below_text"] or ""):
                    reason = get_delete_reason(message) or "resend of below-msg"
                    await conn.execute("""
                        INSERT INTO below_msgs(channel_id, msg_id, reason)
                        VALUES($1, $2, $3)
                        ON CONFLICT DO NOTHING
                    """, channel_id, msg_id, reason)
                    logger.info(
                        "Safe-mode resend of below-msg recorded "
                        "(channel=%s, msg=%s, reason=%s)", channel_id, msg_id, reason
                    )

# ================= ENTRY POINT =================

async def on_error(update, context):
    logger.warning("Telegram connection: %s (it reconnects by itself)", context.error)


def main():
    builder = Application.builder().token(BOT_TOKEN).post_init(init_postgres)
    logger.info("Proxy status: %s", _proxy_status)
    if _proxy_url:
        builder = (
            builder
            .request(HTTPXRequest(proxy=_proxy_url))
            .get_updates_request(HTTPXRequest(proxy=_proxy_url))
        )
    application = builder.build()
    application.add_handler(
        MessageHandler(filters.ChatType.CHANNEL, handle_channel_post)
    )
    application.add_handler(ChatMemberHandler(handle_my_status, ChatMemberHandler.MY_CHAT_MEMBER))
    application.add_handler(CommandHandler("start", handle_start, filters.User(ADMIN_ID) & filters.ChatType.PRIVATE))
    application.add_error_handler(on_error)
    logger.info("Bot started successfully. Blacklist: %d words + PlayBaazi in all spellings", len(BLACKLIST))
    application.run_polling(
        # Only what is needed: channel posts, changes of the bot's own rights, and /start from the admin.
        allowed_updates=["channel_post", "my_chat_member", "message"],
        # Never throw away updates that arrived while the bot was restarting.
        drop_pending_updates=False,
        # Reconnect quickly if the long-poll connection drops.
        poll_interval=0.0,
        timeout=30,
    )

if __name__ == "__main__":
    main()
