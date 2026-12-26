"""First-party, cookie-free SQLite visit and WebGPU usage metrics.

Persists aggregate daily counters to ``/home/data/metrics.db`` on Azure App
Service Linux (or ``instance/metrics.db`` locally) without storing raw IP
addresses, cookies, or visitor prompt text.
"""

from __future__ import annotations

import datetime
import hashlib
import hmac
import os
import pathlib
import re
import secrets
import sqlite3
import threading
import urllib.parse
from typing import Any, Dict, List, Optional, Tuple

MAX_DAILY_UNIQUE_TRACKED = 50_000
MAX_DAILY_EVENT_GUARDS = 50_000
MAX_DAILY_REFERRER_SOURCES = 100

EVENT_LIMITS_PER_VISITOR_DAY: Dict[str, int] = {
    "model_fast": 3,
    "model_accurate": 3,
    "ai_ask": 30,
}

EVENT_COLUMNS: Dict[str, str] = {
    "model_fast": "model_fast_loads",
    "model_accurate": "model_accurate_loads",
    "ai_ask": "ai_questions",
}

BOT_UA_RE = re.compile(
    r"(?:bot\b|crawl|spider|slurp|bingpreview|mediapartners|facebookexternalhit|"
    r"linkedinbot|redditbot|discordbot|telegrambot|whatsapp|slackbot|twitterbot|"
    r"applebot|semrush|ahrefs|mj12bot|dotbot|bytespider|gptbot|claudebot|anthropic|"
    r"perplexity|ccbot|amazonbot|curl/|wget/|python-requests|python-urllib|"
    r"go-http-client|headlesschrome|lighthouse|uptimerobot|pingdom|statuscake|"
    r"alwayson|healthcheck|azure-)",
    re.IGNORECASE,
)

MOBILE_UA_RE = re.compile(r"iPhone|iPad|iPod|Android|Mobile|Windows Phone", re.IGNORECASE)
HOSTNAME_RE = re.compile(r"^[a-z0-9.-]{1,120}$")
SUBREDDIT_PATH_RE = re.compile(r"^/r/([A-Za-z0-9_]{2,28})(?:/|$)")

SELF_HOST_SUFFIXES: Tuple[str, ...] = (
    "shawnmittal.com",
    "shawn-personal-website.azurewebsites.net",
    "localhost",
    "127.0.0.1",
)

KNOWN_PUBLIC_SUBREDDITS = frozenset(
    {
        "lowendlocalai",
        "localllama",
        "localai",
        "machinelearning",
        "artificial",
        "singularity",
        "selfhosted",
        "webdev",
        "javascript",
        "python",
        "programming",
        "opensource",
        "homelab",
        "webgpu",
    }
)

KNOWN_PUBLIC_DOMAINS: Dict[str, str] = {
    "github.com": "github.com",
    "linkedin.com": "linkedin.com",
    "lnkd.in": "linkedin.com",
    "news.ycombinator.com": "news.ycombinator.com",
    "google.com": "google.com",
    "bing.com": "bing.com",
    "duckduckgo.com": "duckduckgo.com",
    "kagi.com": "kagi.com",
    "x.com": "x.com",
    "twitter.com": "x.com",
    "t.co": "x.com",
    "bsky.app": "bsky.app",
    "huggingface.co": "huggingface.co",
    "youtube.com": "youtube.com",
    "colab.research.google.com": "colab.research.google.com",
}

_INIT_LOCK = threading.Lock()
_INITIALIZED_PATHS: set[str] = set()


def resolve_db_path(default_instance_path: str) -> pathlib.Path:
    """Select persistent ``/home/data/metrics.db`` on Azure App Service or ``instance/`` locally."""
    override = os.environ.get("METRICS_DB_PATH", "").strip()
    if override:
        return pathlib.Path(override)
    if os.environ.get("WEBSITE_SITE_NAME"):
        return pathlib.Path("/home/data/metrics.db")
    return pathlib.Path(default_instance_path) / "metrics.db"


def _utc_today() -> datetime.date:
    return datetime.datetime.now(datetime.timezone.utc).date()


def _connect(db_path: pathlib.Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=3.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 3000")
    try:
        conn.execute("PRAGMA journal_mode = TRUNCATE")
    except sqlite3.OperationalError:
        conn.execute("PRAGMA journal_mode = DELETE")
    conn.execute("PRAGMA synchronous = NORMAL")

    key = str(db_path.resolve())
    if key not in _INITIALIZED_PATHS:
        with _INIT_LOCK:
            if key not in _INITIALIZED_PATHS:
                _init_schema(conn)
                _INITIALIZED_PATHS.add(key)
    return conn


def _init_schema(conn: sqlite3.Connection) -> None:
    with conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS daily_stats (
                day TEXT PRIMARY KEY,
                pageviews INTEGER NOT NULL DEFAULT 0,
                unique_visitors INTEGER NOT NULL DEFAULT 0,
                bot_hits INTEGER NOT NULL DEFAULT 0,
                mobile_views INTEGER NOT NULL DEFAULT 0,
                desktop_views INTEGER NOT NULL DEFAULT 0,
                model_fast_loads INTEGER NOT NULL DEFAULT 0,
                model_accurate_loads INTEGER NOT NULL DEFAULT 0,
                ai_questions INTEGER NOT NULL DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS daily_visitors (
                day TEXT NOT NULL,
                visitor_hash TEXT NOT NULL,
                PRIMARY KEY (day, visitor_hash)
            ) WITHOUT ROWID;

            CREATE TABLE IF NOT EXISTS daily_referrers (
                day TEXT NOT NULL,
                source TEXT NOT NULL,
                public_bucket TEXT NOT NULL,
                hits INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (day, source)
            ) WITHOUT ROWID;

            CREATE TABLE IF NOT EXISTS daily_event_guards (
                day TEXT NOT NULL,
                visitor_hash TEXT NOT NULL,
                event TEXT NOT NULL,
                count INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (day, visitor_hash, event)
            ) WITHOUT ROWID;
            """
        )


def _strip_port(raw_ip: str) -> str:
    ip = raw_ip.strip()
    if ip.startswith("[") and "]:" in ip:
        ip = ip[1 : ip.rfind("]:")]
    elif ip.count(":") == 1:
        ip = ip.split(":", 1)[0]
    return ip[:64]


def extract_client_ip(headers: Any, remote_addr: Optional[str]) -> str:
    """Extract client IP behind Azure App Service proxy while stripping ephemeral TCP ports."""
    azure_ip = (headers.get("X-Azure-ClientIP") or headers.get("X-Client-IP") or "").strip()
    if azure_ip:
        return _strip_port(azure_ip.split(",")[0])

    xff = (headers.get("X-Forwarded-For") or "").strip()
    if xff:
        parts = [p.strip() for p in xff.split(",") if p.strip()]
        if parts:
            return _strip_port(parts[-1])

    return _strip_port(remote_addr or "0.0.0.0")


def is_bot_user_agent(ua: str) -> bool:
    cleaned = (ua or "").strip()
    if len(cleaned) < 8:
        return True
    return bool(BOT_UA_RE.search(cleaned))


def classify_referrer(referer: str, request_host: str = "") -> Optional[Tuple[str, str]]:
    """Return ``(detailed_source, public_safe_bucket)`` or ``None`` for internal self-referrals."""
    raw = (referer or "").strip()
    if not raw:
        return ("(direct)", "(direct)")

    try:
        parsed = urllib.parse.urlsplit(raw[:512])
    except ValueError:
        return ("(direct)", "(direct)")

    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return ("(direct)", "(direct)")

    host = parsed.hostname.lower().strip(".")
    if not HOSTNAME_RE.fullmatch(host) or "." not in host:
        return ("(direct)", "(direct)")

    req_host = _strip_port((request_host or "").lower().strip("."))
    if req_host and (host == req_host or host == f"www.{req_host}"):
        return None
    for suffix in SELF_HOST_SUFFIXES:
        if host == suffix or host.endswith(f".{suffix}"):
            return None

    for prefix in ("www.", "m.", "old.", "np."):
        if host.startswith(prefix) and len(host) > len(prefix) + 3:
            host = host[len(prefix) :]
            break

    if host == "reddit.com" or host.endswith(".reddit.com"):
        m = SUBREDDIT_PATH_RE.match(parsed.path or "")
        if m:
            sub = m.group(1).lower()
            detailed = f"reddit.com/r/{sub}"
            public = detailed if sub in KNOWN_PUBLIC_SUBREDDITS else "reddit.com"
            return (detailed, public)
        return ("reddit.com", "reddit.com")

    for domain, canonical in KNOWN_PUBLIC_DOMAINS.items():
        if host == domain or host.endswith(f".{domain}"):
            return (canonical, canonical)

    return (host, "(other external)")


def _ensure_daily_salt_and_prune(conn: sqlite3.Connection, today_str: str, cutoff_90d: str) -> str:
    row_day = conn.execute("SELECT value FROM meta WHERE key = 'salt_day'").fetchone()
    row_salt = conn.execute("SELECT value FROM meta WHERE key = 'daily_salt'").fetchone()
    if row_day and row_salt and row_day["value"] == today_str and row_salt["value"]:
        return str(row_salt["value"])

    new_salt = secrets.token_hex(32)
    conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('salt_day', ?)", (today_str,))
    conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('daily_salt', ?)", (new_salt,))
    conn.execute("DELETE FROM daily_visitors WHERE day < ?", (today_str,))
    conn.execute("DELETE FROM daily_event_guards WHERE day < ?", (today_str,))
    conn.execute("DELETE FROM daily_referrers WHERE day < ?", (cutoff_90d,))
    return new_salt


def _compute_visitor_hash(salt: str, day_str: str, client_ip: str, ua: str) -> str:
    payload = f"{day_str}|{client_ip}|{(ua or '')[:160]}".encode("utf-8", errors="ignore")
    return hmac.new(salt.encode("ascii"), payload, hashlib.sha256).hexdigest()[:24]


def _ensure_daily_row(conn: sqlite3.Connection, day_str: str) -> None:
    conn.execute("INSERT OR IGNORE INTO daily_stats(day) VALUES (?)", (day_str,))


def record_pageview(
    headers: Any,
    remote_addr: Optional[str],
    request_host: str,
    db_path: pathlib.Path,
) -> None:
    """Record a single pageview into daily aggregate SQLite tables."""
    today = _utc_today()
    today_str = today.isoformat()
    cutoff_90d = (today - datetime.timedelta(days=90)).isoformat()
    ua = headers.get("User-Agent") or ""

    conn = _connect(db_path)
    try:
        with conn:
            _ensure_daily_row(conn, today_str)
            if is_bot_user_agent(ua):
                conn.execute(
                    "UPDATE daily_stats SET bot_hits = bot_hits + 1 WHERE day = ?",
                    (today_str,),
                )
                return

            salt = _ensure_daily_salt_and_prune(conn, today_str, cutoff_90d)
            client_ip = extract_client_ip(headers, remote_addr)
            vhash = _compute_visitor_hash(salt, today_str, client_ip, ua)
            is_mobile = bool(MOBILE_UA_RE.search(ua))

            cur_unique_row = conn.execute(
                "SELECT unique_visitors FROM daily_stats WHERE day = ?",
                (today_str,),
            ).fetchone()
            cur_unique = int(cur_unique_row["unique_visitors"]) if cur_unique_row else 0

            added_unique = 0
            if cur_unique < MAX_DAILY_UNIQUE_TRACKED:
                cur = conn.execute(
                    "INSERT OR IGNORE INTO daily_visitors(day, visitor_hash) VALUES (?, ?)",
                    (today_str, vhash),
                )
                added_unique = 1 if cur.rowcount == 1 else 0

            conn.execute(
                """
                UPDATE daily_stats
                SET pageviews = pageviews + 1,
                    unique_visitors = unique_visitors + ?,
                    mobile_views = mobile_views + ?,
                    desktop_views = desktop_views + ?
                WHERE day = ?
                """,
                (
                    added_unique,
                    1 if is_mobile else 0,
                    0 if is_mobile else 1,
                    today_str,
                ),
            )

            ref_info = classify_referrer(headers.get("Referer") or "", request_host)
            if ref_info is not None:
                detailed_src, public_bucket = ref_info
                existing = conn.execute(
                    "SELECT 1 FROM daily_referrers WHERE day = ? AND source = ?",
                    (today_str, detailed_src),
                ).fetchone()
                if existing:
                    conn.execute(
                        "UPDATE daily_referrers SET hits = hits + 1 WHERE day = ? AND source = ?",
                        (today_str, detailed_src),
                    )
                else:
                    cnt_row = conn.execute(
                        "SELECT COUNT(*) AS c FROM daily_referrers WHERE day = ?",
                        (today_str,),
                    ).fetchone()
                    if int(cnt_row["c"]) >= MAX_DAILY_REFERRER_SOURCES:
                        detailed_src = "(other external)"
                        public_bucket = "(other external)"
                    conn.execute(
                        """
                        INSERT INTO daily_referrers(day, source, public_bucket, hits)
                        VALUES (?, ?, ?, 1)
                        ON CONFLICT(day, source) DO UPDATE SET hits = hits + 1
                        """,
                        (today_str, detailed_src, public_bucket),
                    )
    finally:
        conn.close()


def record_event(
    headers: Any,
    remote_addr: Optional[str],
    event: str,
    db_path: pathlib.Path,
) -> bool:
    """Record a rate-limited first-party WebGPU usage event (``model_fast``, ``model_accurate``, ``ai_ask``)."""
    col = EVENT_COLUMNS.get(event)
    limit = EVENT_LIMITS_PER_VISITOR_DAY.get(event)
    if not col or not limit:
        return False

    ua = headers.get("User-Agent") or ""
    if is_bot_user_agent(ua):
        return False

    today = _utc_today()
    today_str = today.isoformat()
    cutoff_90d = (today - datetime.timedelta(days=90)).isoformat()

    conn = _connect(db_path)
    try:
        with conn:
            _ensure_daily_row(conn, today_str)
            salt = _ensure_daily_salt_and_prune(conn, today_str, cutoff_90d)
            client_ip = extract_client_ip(headers, remote_addr)
            vhash = _compute_visitor_hash(salt, today_str, client_ip, ua)

            row = conn.execute(
                "SELECT count FROM daily_event_guards WHERE day = ? AND visitor_hash = ? AND event = ?",
                (today_str, vhash, event),
            ).fetchone()
            if row is not None:
                if int(row["count"]) >= limit:
                    return False
                conn.execute(
                    "UPDATE daily_event_guards SET count = count + 1 WHERE day = ? AND visitor_hash = ? AND event = ?",
                    (today_str, vhash, event),
                )
            else:
                guard_cnt = conn.execute(
                    "SELECT COUNT(*) AS c FROM daily_event_guards WHERE day = ?",
                    (today_str,),
                ).fetchone()
                if int(guard_cnt["c"]) >= MAX_DAILY_EVENT_GUARDS:
                    return False
                conn.execute(
                    "INSERT INTO daily_event_guards(day, visitor_hash, event, count) VALUES (?, ?, ?, 1)",
                    (today_str, vhash, event),
                )

            conn.execute(f"UPDATE daily_stats SET {col} = {col} + 1 WHERE day = ?", (today_str,))
            return True
    finally:
        conn.close()


def get_stats_summary(db_path: pathlib.Path, *, include_private: bool = False) -> Dict[str, Any]:
    """Return aggregate site visit and WebGPU model metrics."""
    today = _utc_today()
    today_str = today.isoformat()
    start_7d = (today - datetime.timedelta(days=6)).isoformat()
    start_30d = (today - datetime.timedelta(days=29)).isoformat()

    conn = _connect(db_path)
    try:
        totals_row = conn.execute(
            """
            SELECT
                COALESCE(SUM(pageviews), 0) AS pageviews,
                COALESCE(SUM(unique_visitors), 0) AS unique_visitors,
                COALESCE(SUM(bot_hits), 0) AS bot_hits,
                COALESCE(SUM(mobile_views), 0) AS mobile_views,
                COALESCE(SUM(desktop_views), 0) AS desktop_views,
                COALESCE(SUM(model_fast_loads), 0) AS model_fast_loads,
                COALESCE(SUM(model_accurate_loads), 0) AS model_accurate_loads,
                COALESCE(SUM(ai_questions), 0) AS ai_questions,
                MIN(day) AS since_day
            FROM daily_stats
            """
        ).fetchone()

        rows_7d = {
            r["day"]: r
            for r in conn.execute(
                """
                SELECT day, pageviews, unique_visitors, model_fast_loads, model_accurate_loads, ai_questions
                FROM daily_stats
                WHERE day >= ?
                ORDER BY day ASC
                """,
                (start_7d,),
            ).fetchall()
        }

        last_7_days: List[Dict[str, Any]] = []
        for offset in range(6, -1, -1):
            d = (today - datetime.timedelta(days=offset)).isoformat()
            r = rows_7d.get(d)
            last_7_days.append(
                {
                    "day": d,
                    "unique_visitors": int(r["unique_visitors"]) if r else 0,
                    "pageviews": int(r["pageviews"]) if r else 0,
                    "ai_questions": int(r["ai_questions"]) if r else 0,
                }
            )

        public_sources = [
            {"source": str(r["public_bucket"]), "hits": int(r["total_hits"])}
            for r in conn.execute(
                """
                SELECT public_bucket, SUM(hits) AS total_hits
                FROM daily_referrers
                WHERE day >= ?
                GROUP BY public_bucket
                ORDER BY total_hits DESC, public_bucket ASC
                LIMIT 8
                """,
                (start_30d,),
            ).fetchall()
        ]

        today_entry = last_7_days[-1]
        result: Dict[str, Any] = {
            "since": str(totals_row["since_day"] or today_str),
            "today": today_entry,
            "last_7_days": last_7_days,
            "totals": {
                "unique_visitors": int(totals_row["unique_visitors"]),
                "pageviews": int(totals_row["pageviews"]),
                "mobile_views": int(totals_row["mobile_views"]),
                "desktop_views": int(totals_row["desktop_views"]),
                "bot_hits_filtered": int(totals_row["bot_hits"]),
                "model_fast_loads": int(totals_row["model_fast_loads"]),
                "model_accurate_loads": int(totals_row["model_accurate_loads"]),
                "ai_questions": int(totals_row["ai_questions"]),
            },
            "top_sources_30d": public_sources,
        }

        if include_private:
            result["raw_referrers_30d"] = [
                {"source": str(r["source"]), "hits": int(r["total_hits"])}
                for r in conn.execute(
                    """
                    SELECT source, SUM(hits) AS total_hits
                    FROM daily_referrers
                    WHERE day >= ?
                    GROUP BY source
                    ORDER BY total_hits DESC, source ASC
                    LIMIT 25
                    """,
                    (start_30d,),
                ).fetchall()
            ]
        return result
    finally:
        conn.close()
