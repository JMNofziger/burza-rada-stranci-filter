"""
config.py
Central, single-source-of-truth configuration for the HZZ Zagreb job pipeline.

Live ASP.NET control names below were confirmed against
https://burzarada.hzz.hr/Posloprimac_RadnaMjesta.aspx (2026-08-21).
"""

from pathlib import Path
import os

# ---------------------------------------------------------------------------
# Site endpoints
# ---------------------------------------------------------------------------
BASE_URL = "https://burzarada.hzz.hr"
LIST_URL = f"{BASE_URL}/Posloprimac_RadnaMjesta.aspx"
# Confirmed live pattern from real job postings (see README): detail pages are
# addressed by a stable numeric "WebSifra" -- use this as the canonical job ID,
# NOT a derived hash.
DETAIL_URL_TEMPLATE = f"{BASE_URL}/RadnoMjesto_Ispis.aspx?WebSifra={{web_sifra}}&AspxAutoDetectCookieSupport=1"

# ---------------------------------------------------------------------------
# HTTP behaviour
# ---------------------------------------------------------------------------
USER_AGENT = "hzz-zagreb-job-digest/1.0 (personal job search tool; contact: salmondan545@gmail.com)"
REQUEST_TIMEOUT_SECONDS = 20
REQUEST_DELAY_SECONDS = 3.0        # politeness delay between sequential requests
# Daily reopens an unchanged occupation group on one weekday out of this many,
# so a same-count job swap is not invisible forever.
CATEGORY_RECHECK_DAYS = 7
MAX_RETRIES = 3
RETRY_BACKOFF_FACTOR = 1.5
LIST_PAGE_SIZE = "75"              # site options: 10, 25, 50, 75
MAX_PAGES_PER_CATEGORY = 20        # safety cap; largest Grad Zagreb category is ~230 jobs
# Optional smoke-test limiters (unset or 0 = no limit / all categories).
MAX_CATEGORIES = int(os.environ.get("HZZ_MAX_CATEGORIES") or "0")
MAX_LISTINGS = int(os.environ.get("HZZ_MAX_LISTINGS") or "0")
IS_SMOKE = (os.environ.get("HZZ_SMOKE") or "").strip().lower() in {"1", "true", "yes"}

# County radio on the occupation-browse page.
ZUPANIJA_FIELD = "ctl00$MainContent$rblZupanija"
ZUPANIJA_GRAD_ZAGREB_VALUE = "4"          # label: "GRAD ZAGREB" (not ZAGREBAČKA)
ZUPANIJA_GRAD_ZAGREB_LABEL = "GRAD ZAGREB"
PAGE_SIZE_EVENT_TARGET = "ctl00$MainContent$ddlPageSize"
PAGE_SIZE_FIELD = "ctl00$MainContent$ddlPageSize"

# ---------------------------------------------------------------------------
# Storage / delivery
# ---------------------------------------------------------------------------
DATA_DIR = Path("data")
DB_PATH = Path(os.environ.get("HZZ_DB_PATH") or (DATA_DIR / "hzz_jobs.sqlite3"))
# Official UV (Upravno vijeće) TTR-exemption occupation list. Separate track
# from FOREIGNER_KEYWORDS. Refresh process: product/METHOD.md.
UV_LIST_PATH = DATA_DIR / "uv-occupations.json"
UV_REGION = "grad_zagreb"
UV_STALE_AFTER_DAYS = 90
# Static job board (GitHub Pages). Regenerated after each successful collect.
WEB_DIR = Path("docs")
JOBS_JSON_PATH = WEB_DIR / "jobs.json"

TELEGRAM_ENV_TOKEN = "TELEGRAM_BOT_TOKEN"
TELEGRAM_ENV_CHAT_ID = "TELEGRAM_CHAT_ID"

# ---------------------------------------------------------------------------
# Digest / publish cadence
# ---------------------------------------------------------------------------
# Collection always runs on the daily cron. Publishing *new* filter matches
# is separate so we can switch to weekly later if daily volume is too low.
# Expiry-soon alerts are intentionally not part of this path.
DIGEST_DAYS = 6
NEW_MATCH_PUBLISH_CADENCE = "daily"  # "daily" | "weekly"
NEW_MATCH_PUBLISH_WEEKDAY = 0        # Monday=0; used only when cadence is weekly
NOTIFY_WHEN_NO_NEW_MATCHES = True
URGENT_WITHIN_HOURS = 48             # reserved for a later expiry-soon notice
# Keep expired ads this many calendar days after deadline_date, then delete.
# 3 = gone on the morning of day 4.
EXPIRED_JOB_RETENTION_DAYS = 3
# Open-ended ads (no deadline) are dropped this many days after first_seen / listed.
OPEN_ENDED_JOB_RETENTION_DAYS = 90  # ≈ 3 months

# ---------------------------------------------------------------------------
# Foreign-worker-friendliness keyword lexicon (weighted, not boolean)
# ---------------------------------------------------------------------------
# Weight rationale:
#   3 = near-unambiguous legal/administrative phrasing specific to
#       third-country-national hiring
#   2 = strong supporting signal, occasionally used in unrelated contexts
#   1 = weak/ambiguous signal, only meaningful combined with other hits
#
# Each entry lists the canonical (nominative/dictionary) form plus the most
# common inflected forms we expect to see in real ad text. This is a cheap,
# high-value substitute for full lemmatization (see scoring.py).
FOREIGNER_KEYWORDS: dict[str, int] = {
    # dozvola za boravak i rad ("residence and work permit") + case variants
    "dozvola za boravak i rad": 3,
    "dozvolu za boravak i rad": 3,
    "dozvole za boravak i rad": 3,
    "radna dozvola": 3,
    "radnu dozvolu": 3,
    "radne dozvole": 3,
    # third-country nationals
    "državljani trećih zemalja": 3,
    "državljanima trećih zemalja": 3,
    "državljana trećih zemalja": 3,
    "strani državljani": 2,
    "strane radnike": 2,
    "strani radnici": 2,
    "strana radna snaga": 2,
    # employer-side sponsorship / support language
    "sponzorstvo": 2,
    "ishođenje dozvole": 3,
    "ishođenje radne dozvole": 3,
    "pomoć oko dozvole": 2,
    "posredovanje pri ishođenju": 2,
    # accommodation offers (strong correlate with recruiting non-local/foreign
    # labour, but weaker signal on its own -- keep weight lower)
    "osiguran smještaj": 1,
    "smještaj osiguran": 1,
    "smještaj obezbijeđen": 1,
    "besplatan smještaj": 1,
    # field/seasonal work often paired with foreign labour recruitment
    "terenski rad": 1,
}

# Phrases that, if found within a short window before/after a keyword hit,
# should suppress that hit (cheap negation guard -- see scoring.py).
NEGATION_MARKERS = ["ne ", "nije ", "nema ", "bez ", "isključivo eu", "samo eu državljani"]

FOREIGN_SCORE_THRESHOLD = 2  # minimum accumulated weight to flag a job

# Telegram settlement gate. The board still keeps every Grad Zagreb label.
# Plain "ZAGREB" is the only HZZ settlement label inside a 15-minute tram
# ride of Trg bana Josipa Jelačića (Črnomerec ~14 min, Park Maksimir ~13,
# Držićeva ~14). District and outer labels stay on the board only.
TELEGRAM_SETTLEMENTS = frozenset({"zagreb"})
# Shortage-title ads first seen before this stamp are not "new". The one-time
# catch-up below sends the long-deadline subset; later ads use the stamp.
TELEGRAM_SHORTAGE_INCLUDE_AFTER_KEY = "telegram_shortage_include_after"
# More than 14 days after 2026-11-16. Used once, for shortage ads already stored.
SHORTAGE_BACKFILL_DEADLINE_AFTER = "2026-11-30"

# ---------------------------------------------------------------------------
# Zagreb / city-centre location signals
# ---------------------------------------------------------------------------
ZAGREB_PATTERN = r"\bzagreb\w*\b"

CENTAR_PATTERNS = [
    r"\b10000\b",
    r"\bcentar\b",
    r"\bdonji\s+grad\b",
    r"\bgornji\s+grad\b",
    r"\bmedveščak\b",
    r"\btrg\s+(bana\s+)?jelačića\b",   # "Trg bana Jelačića" is the official name
    r"\bilica\b",
]
