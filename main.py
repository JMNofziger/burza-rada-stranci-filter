"""
main.py
CLI entrypoint. There is no `serve` mode — the jobs board is GitHub Pages.

    python main.py bootstrap         # score matches; seed 6-day backlog (no Telegram)
    python main.py daily             # collect new matches, Telegram, prune, export board
    python main.py full-scrape       # resumable scrape (`--phase` list|details|notify|status|all; `--resume-help`)
    python main.py export-web        # rewrite docs/jobs.json from the current DB
    python main.py smoke             # cheap live probe; no Telegram, no DB writes
    python main.py telegram-check    # validate bot token + chat id; no scrape
    python main.py chat-id           # print chats and ping
    python main.py alert-critical    # send a CRITICAL Telegram

Wrapped in a top-level try/except so a failure logs a full traceback and
exits non-zero (visible in GitHub Actions) instead of dying silently.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import zlib
from datetime import date, datetime
from pathlib import Path

from dotenv import load_dotenv

import config
import digest
import notify
import scoring
import shortage
from http_client import build_session
from scraper import (
    JobListing,
    fetch_detail,
    iter_zagreb_candidates,
    listed_count_from_label,
    occupation_key,
    parse_hr_date,
)
from storage import StateStore, telegram_settlement_allowed
from web.export import write_jobs_json

log = logging.getLogger("hzz_pipeline")


def setup_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )


def load_local_secrets() -> None:
    """Load `.env` from the repo root if present. Does not override existing env vars
    (so GitHub Actions secrets win)."""
    env_path = Path(__file__).resolve().parent / ".env"
    load_dotenv(env_path, override=False)


def get_telegram_token() -> str:
    token = os.environ.get(config.TELEGRAM_ENV_TOKEN)
    if not token:
        raise RuntimeError(
            f"Set {config.TELEGRAM_ENV_TOKEN} in `.env` (see `.env.example`) "
            "or as an environment variable."
        )
    return token


def get_telegram_creds() -> tuple[str, str]:
    token = get_telegram_token()
    chat_id = os.environ.get(config.TELEGRAM_ENV_CHAT_ID)
    if not chat_id:
        raise RuntimeError(
            f"Set {config.TELEGRAM_ENV_TOKEN} and {config.TELEGRAM_ENV_CHAT_ID} "
            "in a local `.env` file (see `.env.example`) or as environment "
            "variables (GitHub Actions: repo secrets). "
            "Run `python main.py chat-id` after messaging the bot to find your chat id."
        )
    return token, chat_id


def _apply_scores(detailed: JobListing) -> bool:
    full_text = f"{detailed.title} {detailed.employer} {detailed.description}"
    detailed.foreign_score, detailed.matched_keywords = scoring.score_foreign_friendly(full_text)
    detailed.location_score = scoring.score_location(
        detailed.location_raw,
        detailed.description,
        in_zagreb_county=True,
    )
    shortage.apply_shortage(detailed)
    return detailed.location_score > 0 and (
        detailed.foreign_score >= config.FOREIGN_SCORE_THRESHOLD
        or detailed.shortage_match
    )


def promote_shortage_from_inspected(store: StateStore) -> int:
    """Title-match UV occupations on inspected rows; upsert shortage-track jobs.

    Does not fetch details. Telegram publishes the Zagreb settlement only.
    """
    uv_list = shortage.load_uv_list()
    added = 0
    for row in store.iter_inspected():
        listing = inspected_row_to_listing(row)
        hits = shortage.apply_shortage(listing, uv_list)
        if not hits:
            continue
        listing.location_score = scoring.score_location(
            listing.location_raw,
            in_zagreb_county=True,
        )
        if listing.location_score <= 0:
            continue
        if not store.is_seen(listing.web_sifra):
            added += 1
        store.upsert_job(listing, digest_day=None)
    if added:
        log.info("Promoted %d shortage-track listings from inspected titles.", added)
    return added


def category_recheck_due(key: str, today: date) -> bool:
    """True on the one weekday when this occupation group is opened even if its count is flat."""
    span = config.CATEGORY_RECHECK_DAYS
    if span <= 1:
        return True
    bucket = zlib.crc32(key.encode("utf-8")) % span
    return today.toordinal() % span == bucket


def unchanged_category(store: StateStore, label: str, today: date | None = None) -> bool:
    """True when daily should not open this occupation group.

    A group opens when we have never stored its count, the browse-page count
    changed, or today is that group's weekly recheck day. A group already
    opened today stays closed if the count is still the same.
    """
    today = today or date.today()
    key = occupation_key(label)
    count = listed_count_from_label(label)
    row = store.get_category_count(key)
    if row is None or int(row["listed_count"]) != count:
        return False
    if row["walked_on"] == today.isoformat():
        return True
    return not category_recheck_due(key, today)


def remember_category_count(store: StateStore, label: str, today: date | None = None) -> None:
    today = today or date.today()
    store.save_category_count(
        occupation_key(label),
        listed_count_from_label(label),
        label,
        today.isoformat(),
    )


def collect_and_score(session, store: StateStore, skip_seen: bool) -> list:
    """Shared scrape+score step for both bootstrap and daily runs."""
    if config.IS_SMOKE or config.MAX_CATEGORIES or config.MAX_LISTINGS:
        log.info(
            "Limited collect: smoke=%s max_categories=%s max_listings=%s db=%s",
            config.IS_SMOKE,
            config.MAX_CATEGORIES or "all",
            config.MAX_LISTINGS or "all",
            config.DB_PATH,
        )

    def skip_category(event_target: str, label: str) -> bool:
        # Bootstrap and an empty DB still walk every group. Daily does not.
        if not skip_seen:
            return False
        if unchanged_category(store, label):
            log.info("Skipping unchanged occupation group %s", label)
            return True
        return False

    def on_category_complete(event_target: str, label: str) -> None:
        remember_category_count(store, label)

    results = []
    fetched = 0
    for candidate in iter_zagreb_candidates(
        session,
        skip_category=skip_category,
        on_category_complete=on_category_complete,
    ):
        store.record_listing(candidate)
        if store.is_detail_fetched(candidate.web_sifra):
            continue
        if skip_seen and store.is_seen(candidate.web_sifra):
            store.mark_detail_fetched(
                candidate.web_sifra, matched=True, skip_reason="already_in_jobs"
            )
            continue
        if config.MAX_LISTINGS and fetched >= config.MAX_LISTINGS:
            log.info("Hit HZZ_MAX_LISTINGS=%d; stopping collect.", config.MAX_LISTINGS)
            break
        detailed = fetch_detail(session, candidate)
        fetched += 1
        if detailed is None:
            continue  # leave inspected.detail_fetched=0 so a later run retries
        matched = _apply_scores(detailed)
        store.mark_detail_fetched(detailed.web_sifra, matched=matched)
        if matched:
            results.append(detailed)
    return results


def _telegram_label(text: str) -> str:
    return f"SMOKE TEST — {text}" if config.IS_SMOKE else text


def _new_listings_title(store: StateStore) -> str:
    gap = store.days_since_last_success()
    if gap is not None and gap >= 2:
        return _telegram_label(f"New listings — catch-up after {gap} days")
    return _telegram_label("New listings")


def _finish_successful_collect(store: StateStore) -> None:
    store.mark_collect_success()
    removed = store.prune_expired()
    if removed:
        log.info(
            "Pruned %d stale rows (jobs + inspected; %d-day dated / %d-day open-ended).",
            removed,
            config.EXPIRED_JOB_RETENTION_DAYS,
            config.OPEN_ENDED_JOB_RETENTION_DAYS,
        )
    promote_shortage_from_inspected(store)
    write_jobs_json(store)


def seed_backlog(listings: list, store: StateStore) -> dict[int, list]:
    buckets = digest.build_initial_digest(listings)
    for day, jobs in buckets.items():
        for job in jobs:
            store.upsert_job(job, digest_day=day)
        log.info("Backlog day %d: %d jobs", day, len(jobs))
    return buckets


def should_publish_new_matches(today: date | None = None) -> bool:
    """Collection is daily; publishing new matches can later be weekly via config."""
    cadence = (config.NEW_MATCH_PUBLISH_CADENCE or "daily").lower()
    if cadence == "weekly":
        today = today or date.today()
        return today.weekday() == config.NEW_MATCH_PUBLISH_WEEKDAY
    return True


def run_bootstrap() -> None:
    session = build_session()
    with StateStore() as store:
        listings = collect_and_score(session, store, skip_seen=False)
        log.info("Bootstrap: %d matching Zagreb listings found.", len(listings))
        seed_backlog(listings, store)
        # Dispatch is left to `daily` so launch-week pacing stays one bucket/day.


def _ensure_shortage_cutoff(store: StateStore) -> str:
    """Stamp the moment shortage ads start counting as newly appeared."""
    existing = store.get_meta(config.TELEGRAM_SHORTAGE_INCLUDE_AFTER_KEY)
    if existing:
        return existing
    stamp = datetime.utcnow().isoformat(timespec="seconds")
    store.set_meta(config.TELEGRAM_SHORTAGE_INCLUDE_AFTER_KEY, stamp)
    return stamp


def _telegram_backlog_row(row) -> bool:
    if not telegram_settlement_allowed(row["location_raw"]):
        return False
    if int(row["foreign_score"] or 0) >= config.FOREIGN_SCORE_THRESHOLD:
        return True
    return bool(int(row["shortage_match"] or 0))


def _dispatch_telegram(store: StateStore, token: str, chat_id: str) -> None:
    """Send the one-time shortage catch-up, then today's new Zagreb matches."""
    promote_shortage_from_inspected(store)
    cutoff = _ensure_shortage_cutoff(store)
    backfill = store.shortage_backfill_matches(
        deadline_after=config.SHORTAGE_BACKFILL_DEADLINE_AFTER,
        seen_before=cutoff,
    )
    if backfill:
        log.info(
            "Shortage backfill: %d Zagreb listings with deadline after %s.",
            len(backfill),
            config.SHORTAGE_BACKFILL_DEADLINE_AFTER,
        )
        notify.send_telegram_digest(
            token,
            chat_id,
            _telegram_label("Shortage listings"),
            backfill,
            store=store,
        )
        for row in backfill:
            store.mark_notified(row["web_sifra"])

    if should_publish_new_matches():
        rows = store.unnotified_new_matches()
        if rows or (config.NOTIFY_WHEN_NO_NEW_MATCHES and not backfill):
            notify.send_new_matches_report(
                token, chat_id, rows, title=_new_listings_title(store), store=store
            )
        for row in rows:
            store.mark_notified(row["web_sifra"])
    else:
        log.info(
            "Collect-only day (NEW_MATCH_PUBLISH_CADENCE=%s); %d unpublished new matches stored.",
            config.NEW_MATCH_PUBLISH_CADENCE,
            len(store.unnotified_new_matches()),
        )
    _publish_next_backlog_day(store, token, chat_id)


def run_daily() -> None:
    session = build_session()
    token, chat_id = get_telegram_creds()
    with StateStore() as store:
        _ensure_shortage_cutoff(store)
        if store.is_empty():
            log.info("Empty state DB — seeding existing matches as backlog, not as 'new'.")
            listings = collect_and_score(session, store, skip_seen=False)
            log.info("Initial seed: %d matching Zagreb listings.", len(listings))
            seed_backlog(listings, store)
            _dispatch_telegram(store, token, chat_id)
            _finish_successful_collect(store)
            return

        new_listings = collect_and_score(session, store, skip_seen=True)
        log.info("Daily collect: %d newly discovered matching listings.", len(new_listings))
        for job in new_listings:
            store.upsert_job(job, digest_day=None)

        _dispatch_telegram(store, token, chat_id)
        _finish_successful_collect(store)


def _publish_next_backlog_day(store: StateStore, token: str, chat_id: str) -> None:
    """Send the next unsent 6-day backlog bucket, if any remain."""
    today_bucket_day = _current_bootstrap_day(store)
    if not today_bucket_day:
        return
    rows = [
        r
        for r in store.jobs_for_digest_day(today_bucket_day)
        if r["notified_at"] is None and _telegram_backlog_row(r)
    ]
    if not rows:
        return
    notify.send_telegram_digest(
        token, chat_id, _telegram_label(f"Existing listings — day {today_bucket_day}"), rows, store=store
    )
    for row in rows:
        store.mark_notified(row["web_sifra"])


def _current_bootstrap_day(store: StateStore) -> int | None:
    for day in range(1, config.DIGEST_DAYS + 1):
        rows = store.jobs_for_digest_day(day)
        if any(r["notified_at"] is None and _telegram_backlog_row(r) for r in rows):
            return day
    return None


def run_chat_id() -> None:
    token = get_telegram_token()
    print(
        "This bot does not reply in Telegram until we send a digest or ping.\n"
        "Open YOUR bot (not @BotFather), tap Start, send hi, then this command\n"
        "will print the chat id and send a one-line confirmation.\n"
    )
    chats = notify.fetch_chat_ids(token)
    if not chats:
        print(
            "No chats yet. In Telegram:\n"
            "  1. Open the bot you created (the one whose token is in .env)\n"
            "  2. Tap Start / send hi — it will stay silent; that is normal\n"
            "  3. Run: python main.py chat-id\n"
        )
        return
    print("Chats that have talked to this bot:")
    for chat in chats:
        print(f"  TELEGRAM_CHAT_ID={chat['id']}  ({chat['type']}: {chat['title']})")
        try:
            notify.send_connection_ping(token, chat["id"])
            print(f"  Sent a confirmation ping to {chat['id']}. Check Telegram.")
        except Exception:
            log.exception("Could not ping chat %s", chat["id"])


def run_smoke() -> None:
    """Cheap live scrape probe. No digest, no production DB writes."""
    config.MAX_CATEGORIES = config.MAX_CATEGORIES or 1
    config.MAX_LISTINGS = config.MAX_LISTINGS or 5
    session = build_session()
    candidates = []
    for listing in iter_zagreb_candidates(session):
        candidates.append(listing)
        if len(candidates) >= 3:
            break
    if not candidates:
        raise RuntimeError(
            "Smoke failed: 0 Grad Zagreb list rows. Site markup or session likely broke."
        )
    detailed = fetch_detail(session, candidates[0])
    if detailed is None or not detailed.description:
        raise RuntimeError(
            f"Smoke failed: detail page empty for WebSifra={candidates[0].web_sifra}."
        )
    log.info(
        "Smoke OK: %d list rows sampled, detail WebSifra=%s (%d chars).",
        len(candidates),
        detailed.web_sifra,
        len(detailed.description),
    )
    print(
        f"Smoke OK: {len(candidates)} list rows, "
        f"detail {detailed.web_sifra} ({len(detailed.description)} chars)."
    )


def run_alert_critical(message: str = "") -> None:
    body = (message or "").strip() or "HZZ digest failed. See GitHub Actions logs."
    token, chat_id = get_telegram_creds()
    notify.send_critical_alert(token, chat_id, body)
    print("Critical alert sent.")


def run_telegram_check() -> None:
    token = get_telegram_token()
    chat_id = os.environ.get(config.TELEGRAM_ENV_CHAT_ID)
    if not chat_id:
        raise RuntimeError(
            "TELEGRAM_CHAT_ID is missing. Add it as a GitHub Actions secret "
            "or in `.env`, then re-run."
        )
    info = notify.verify_telegram_connection(token, chat_id)
    print(
        "Telegram secrets are valid.\n"
        f"  bot: @{info['bot_username']} (id {info['bot_id']})\n"
        f"  chat: {info['chat_id']} ({info['chat_type']}: {info['chat_name']})\n"
        "No message was sent."
    )


def job_row_to_listing(row) -> JobListing:
    deadline = date.fromisoformat(row["deadline_date"]) if row["deadline_date"] else None
    keywords = [k for k in (row["matched_keywords"] or "").split(",") if k]
    keys = row.keys() if hasattr(row, "keys") else []
    occ = []
    if "shortage_occupations" in keys:
        occ = [part for part in (row["shortage_occupations"] or "").split(",") if part]
    return JobListing(
        web_sifra=row["web_sifra"],
        title=row["title"],
        employer=row["employer"] or "",
        location_raw=row["location_raw"] or "",
        deadline_raw="",
        detail_url=row["detail_url"] or "",
        deadline_date=deadline,
        foreign_score=row["foreign_score"] or 0,
        location_score=row["location_score"] or 0,
        matched_keywords=keywords,
        shortage_occupations=occ,
        shortage_match=bool(int(row["shortage_match"] or 0))
        if "shortage_match" in keys
        else False,
        category_label=(row["category_label"] or "") if "category_label" in keys else "",
    )


def inspected_row_to_listing(row) -> JobListing:
    listing = JobListing(
        web_sifra=row["web_sifra"],
        title=row["title"] or "",
        employer=row["employer"] or "",
        location_raw=row["location_raw"] or "",
        deadline_raw=row["deadline_raw"] or "",
        detail_url=row["detail_url"]
        or config.DETAIL_URL_TEMPLATE.format(web_sifra=row["web_sifra"]),
        category_label=row["category_label"] or "",
    )
    listing.deadline_date = parse_hr_date(listing.deadline_raw)
    return listing


def resolve_scrape_run(store: StateStore, reset_list: bool = False) -> int:
    latest = store.latest_scrape_run()
    if reset_list or latest is None:
        run_id = store.start_scrape_run()
        log.info("Started scrape run %s (reset_list=%s).", run_id, reset_list)
        return run_id
    if latest["notify_completed_at"]:
        run_id = store.start_scrape_run()
        log.info(
            "Previous scrape run %s already finished; started run %s.",
            latest["id"],
            run_id,
        )
        return run_id
    log.info("Resuming scrape run %s.", latest["id"])
    return int(latest["id"])


def full_scrape_status_dict(store: StateStore) -> dict:
    run = store.latest_scrape_run()
    list_complete = bool(run and run["list_completed_at"])
    details_pending = store.count_pending_details()
    unnotified = store.count_unnotified()
    notify_complete = bool(run and run["notify_completed_at"])
    if run is None or not list_complete:
        suggested = "list"
    elif details_pending > 0:
        suggested = "details"
    elif not notify_complete or unnotified > 0:
        suggested = "notify"
    else:
        suggested = "done"
    return {
        "suggested_phase": suggested,
        "open_run_id": int(run["id"]) if run else None,
        "list_complete": list_complete,
        "details_complete": bool(run and run["details_completed_at"]),
        "notify_complete": notify_complete,
        "categories_done": store.count_completed_categories(int(run["id"])) if run else 0,
        "listings": store.count_inspected(),
        "details_pending": details_pending,
        "details_fetched": store.count_details_fetched(),
        "jobs": store.count_jobs(),
        "unnotified": unnotified,
    }


def _resume_batch_size(batch_size: int | str | None = None) -> str:
    if batch_size is not None and str(batch_size).strip():
        return str(batch_size).strip()
    return (os.environ.get("BATCH") or "40").strip() or "40"


def resume_workflow_inputs(status: dict, batch_size: int | str | None = None) -> dict:
    """Map DB status to the three HZZ one-off full scrape workflow inputs."""
    suggested = status["suggested_phase"]
    batch = _resume_batch_size(batch_size)
    if suggested == "done":
        return {
            "start_phase": None,
            "detail_batch_size": batch,
            "reset_list": False,
            "why": "Nothing to resume. List, details, and notify are already complete.",
        }
    if suggested == "list":
        return {
            "start_phase": "all",
            "detail_batch_size": batch,
            "reset_list": False,
            "why": "No list checkpoint in this DB. Re-run from the occupation walk.",
        }
    if suggested == "details":
        return {
            "start_phase": "details",
            "detail_batch_size": batch,
            "reset_list": False,
            "why": (
                f"List is saved. {status['details_pending']} "
                f"detail {'page' if status['details_pending'] == 1 else 'pages'} "
                "still pending."
            ),
        }
    return {
        "start_phase": "notify",
        "detail_batch_size": batch,
        "reset_list": False,
        "why": "Details are done. Only Telegram / backlog remain.",
    }


def format_resume_instructions(status: dict, batch_size: int | str | None = None) -> str:
    """Plain-language card for Actions → Run workflow."""
    inputs = resume_workflow_inputs(status, batch_size=batch_size)
    if inputs["start_phase"] is None:
        return (
            "=== Resume settings ===\n"
            f"{inputs['why']}\n"
        )
    reset = "false" if not inputs["reset_list"] else "true"
    return (
        "=== Resume settings ===\n"
        "Actions → HZZ one-off full scrape → Run workflow\n"
        "\n"
        "Select these inputs:\n"
        f"  start_phase:        {inputs['start_phase']}\n"
        f"  detail_batch_size:  {inputs['detail_batch_size']}\n"
        f"  reset_list:         {reset}\n"
        "\n"
        f"Why: {inputs['why']}\n"
    )


def run_full_scrape_status(resume_help: bool = False) -> dict:
    with StateStore() as store:
        status = full_scrape_status_dict(store)
    if resume_help:
        print(format_resume_instructions(status), end="")
    else:
        print(json.dumps(status, sort_keys=True))
    return status


def run_full_scrape_list(reset_list: bool = False) -> None:
    with StateStore() as store:
        run_id = resolve_scrape_run(store, reset_list=reset_list)
        run = store.get_scrape_run(run_id)
        if run and run["list_completed_at"] and not reset_list:
            log.info("List phase already complete for scrape run %s.", run_id)
            return
        session = build_session()
        recorded = 0

        def skip_category(event_target: str, label: str) -> bool:
            if store.is_category_complete(run_id, event_target):
                log.info("Skipping completed category %s", label)
                return True
            return False

        def on_complete(event_target: str, label: str) -> None:
            store.mark_category_complete(run_id, event_target, label)
            remember_category_count(store, label)
            log.info("Checkpoint: category complete: %s", label)

        for listing in iter_zagreb_candidates(
            session,
            skip_category=skip_category,
            on_category_complete=on_complete,
        ):
            store.record_listing(listing)
            recorded += 1
        cats_done = store.count_completed_categories(run_id)
        if recorded == 0 and cats_done == 0:
            raise RuntimeError(
                "List phase recorded 0 listings and finished 0 occupation categories. "
                "Site markup or session likely broke; not marking list complete."
            )
        store.mark_run_list_complete(run_id)
        log.info(
            "List phase done for run %s: recorded %d listings this walk, %d inspected total.",
            run_id,
            recorded,
            store.count_inspected(),
        )


def run_full_scrape_details(limit: int = 0) -> int:
    session = build_session()
    fetched = 0
    matched_n = 0
    with StateStore() as store:
        _ensure_shortage_cutoff(store)
        pending = store.pending_inspected(limit if limit and limit > 0 else None)
        log.info("Details phase: %d pending listings in this batch.", len(pending))
        for row in pending:
            listing = inspected_row_to_listing(row)
            detailed = fetch_detail(session, listing)
            if detailed is None:
                continue
            fetched += 1
            matched = _apply_scores(detailed)
            store.mark_detail_fetched(detailed.web_sifra, matched=matched)
            if matched:
                store.upsert_job(detailed, digest_day=None)
                matched_n += 1
        remaining = store.count_pending_details()
        if remaining == 0:
            run = store.latest_scrape_run()
            if run and not run["notify_completed_at"]:
                store.mark_run_details_complete(int(run["id"]))
        log.info(
            "Details batch done: fetched=%d matched=%d remaining_pending=%d.",
            fetched,
            matched_n,
            remaining,
        )
        promote_shortage_from_inspected(store)
        write_jobs_json(store)
    return fetched


def run_full_scrape_notify() -> None:
    token, chat_id = get_telegram_creds()
    with StateStore() as store:
        _ensure_shortage_cutoff(store)
        never_collected = store.get_meta("last_successful_collect_on") is None
        if never_collected:
            rows = store.all_unnotified_jobs()
            if rows:
                listings = [job_row_to_listing(r) for r in rows]
                log.info(
                    "First fill: seeding %d matches into a 6-day backlog instead of one Telegram flood.",
                    len(listings),
                )
                seed_backlog(listings, store)
        _dispatch_telegram(store, token, chat_id)
        _finish_successful_collect(store)
        store.mark_full_scrape_success()
        run = store.latest_scrape_run()
        if run:
            store.mark_run_notify_complete(int(run["id"]))
        log.info("Notify phase complete.")


def run_full_scrape(
    phase: str,
    limit: int = 0,
    reset_list: bool = False,
    resume_help: bool = False,
) -> None:
    if phase == "status":
        run_full_scrape_status(resume_help=resume_help)
        return
    if phase == "list":
        run_full_scrape_list(reset_list=reset_list)
        return
    if phase == "details":
        run_full_scrape_details(limit=limit)
        return
    if phase == "notify":
        run_full_scrape_notify()
        return
    if phase != "all":
        raise ValueError(f"Unknown full-scrape phase: {phase}")
    run_full_scrape_list(reset_list=reset_list)
    while True:
        with StateStore() as store:
            pending = store.count_pending_details()
        if pending <= 0:
            break
        batch = limit if limit and limit > 0 else pending
        run_full_scrape_details(limit=batch)
    run_full_scrape_notify()


def run_export_web() -> None:
    with StateStore() as store:
        promote_shortage_from_inspected(store)
        path = write_jobs_json(store)
    print(f"Wrote {path}")


def main() -> None:
    setup_logging()
    load_local_secrets()
    parser = argparse.ArgumentParser(
        description=(
            "HZZ Zagreb foreign-friendly job digest. "
            "Modes: bootstrap, daily, full-scrape, export-web, smoke, "
            "telegram-check, chat-id, alert-critical. No serve — board is GitHub Pages."
        )
    )
    parser.add_argument(
        "mode",
        choices=[
            "bootstrap",
            "daily",
            "chat-id",
            "telegram-check",
            "smoke",
            "alert-critical",
            "full-scrape",
            "export-web",
        ],
    )
    parser.add_argument("message", nargs="?", default="", help="Alert body for alert-critical")
    parser.add_argument(
        "--phase",
        default="status",
        choices=["all", "list", "details", "notify", "status"],
        help="full-scrape phase (default: status)",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=0,
        help="full-scrape details: max listings this batch (0 = all remaining)",
    )
    parser.add_argument(
        "--reset-list",
        action="store_true",
        help="full-scrape list: start a new occupation walk, ignoring leftover category checkpoints",
    )
    parser.add_argument(
        "--resume-help",
        action="store_true",
        help="full-scrape status: print the workflow_dispatch inputs to resume",
    )
    args = parser.parse_args()

    try:
        if args.mode == "bootstrap":
            run_bootstrap()
        elif args.mode == "chat-id":
            run_chat_id()
        elif args.mode == "telegram-check":
            run_telegram_check()
        elif args.mode == "smoke":
            run_smoke()
        elif args.mode == "alert-critical":
            run_alert_critical(args.message)
        elif args.mode == "full-scrape":
            run_full_scrape(
                args.phase,
                limit=args.limit,
                reset_list=args.reset_list,
                resume_help=args.resume_help,
            )
        elif args.mode == "export-web":
            run_export_web()
        else:
            run_daily()
    except KeyboardInterrupt:
        sys.exit(0)
    except Exception:
        log.exception("Pipeline run failed (mode=%s)", args.mode)
        sys.exit(1)


if __name__ == "__main__":
    main()
