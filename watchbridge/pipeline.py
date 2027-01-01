"""Poll orchestration: extract, guard, differ, resolve, queue/write, report."""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence

from .config import Config
from .db import (
    add_reviews,
    add_tmdb_review,
    baseline_exists,
    clear_pause,
    connect,
    enqueue_pending,
    event_with_dedupe_exists,
    events_with_status,
    fail_pending,
    finish_poll,
    get_binding,
    init_db,
    insert_event,
    list_pending,
    load_observed,
    observed_count,
    open_tmdb_review_exists,
    pause_reason,
    remove_pending,
    replace_observed,
    save_binding,
    season_counts_for,
    set_baseline,
    set_meta,
    set_pause,
    start_poll,
    update_event,
    update_event_by_dedupe,
)
from .differ import (
    CandidateEvent,
    DifferSettings,
    SnapshotError,
    check_extraction_collapse,
    diff_observations,
    observation_to_dict,
    observations_from_snapshot,
)
from .extractor import ExtractionError, ProfileMismatchError, SessionExpiredError
from .pmdb import PmdbClient, PmdbError
from .resolver import ResolvedTitle, Resolution, TmdbResolver, format_candidates
from .util import binding_key, dedupe_key, iso_now, media_type_for_kind, parse_iso, pretty_json

LOG = logging.getLogger("watchbridge.pipeline")


@dataclass
class PollReport:
    poll_id: int | None = None
    started_at: str = ""
    finished_at: str = ""
    trigger: str = "manual"
    dry_run: bool = True
    outcome: str = "ok"
    cards: int | None = None
    baseline: bool = False
    baseline_cards: list[dict[str, Any]] = field(default_factory=list)
    dry_writes: list[dict[str, Any]] = field(default_factory=list)
    live_writes: list[dict[str, Any]] = field(default_factory=list)
    reviews: list[dict[str, Any]] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    snapshot_path: str | None = None
    message: str | None = None

    @property
    def important(self) -> bool:
        return bool(
            self.baseline
            or self.dry_writes
            or self.live_writes
            or self.reviews
            or self.failures
            or self.outcome
            in {
                "baseline",
                "session_expired",
                "profile_mismatch",
                "extraction_failed",
                "write_error",
                "error",
            }
        )

    def to_dict(self) -> dict[str, Any]:
        data = dict(self.__dict__)
        data["important"] = self.important
        return data


class _PmdbRuntime:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.client = PmdbClient(cfg.pmdb_base_url, cfg.pmdb_api_key, timeout=cfg.request_timeout_seconds)
        self.loaded = False
        self.keys: set[str] | None = None
        self.error: str | None = None

    def watched(self) -> set[str] | None:
        if self.loaded:
            return self.keys
        self.loaded = True
        if not self.cfg.pmdb_api_key:
            self.error = "PMDB_API_KEY is not set"
            self.keys = None
            return None
        try:
            self.keys = self.client.list_watched()
        except PmdbError as exc:
            self.error = str(exc)
            self.keys = None
        return self.keys


def _snapshot_path(cfg: Config, captured_at: str) -> Path:
    parsed = parse_iso(captured_at)
    if parsed:
        stamp = parsed.strftime("%Y%m%dT%H%M%S.%fZ")
    else:
        stamp = parse_iso(iso_now()).strftime("%Y%m%dT%H%M%S.%fZ")  # type: ignore[union-attr]
    return cfg.snapshot_dir / f"{stamp}.json"


def _save_snapshot(cfg: Config, snapshot: dict[str, Any], accepted: bool, error: str | None = None) -> str:
    cfg.snapshot_dir.mkdir(parents=True, exist_ok=True)
    payload = dict(snapshot)
    payload["accepted"] = accepted
    payload["error"] = error
    path = _snapshot_path(cfg, str(snapshot.get("captured_at") or iso_now()))
    temp = path.with_suffix(".json.tmp")
    with temp.open("w", encoding="utf-8") as handle:
        handle.write(pretty_json(payload) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temp, path)
    return str(path)


def _error_snapshot(cfg: Config, error: str) -> dict[str, Any]:
    return {
        "schema": 1,
        "source": cfg.source,
        "profile": cfg.profile_name,
        "captured_at": iso_now(),
        "row_found": False,
        "cards": [],
        "accepted": False,
        "error": error,
    }


def _record_failure(
    conn: Any,
    cfg: Config,
    report: PollReport,
    poll_id: int,
    *,
    outcome: str,
    error: str,
    snapshot: dict[str, Any] | None = None,
    pause: str | None = None,
) -> PollReport:
    path = _save_snapshot(cfg, snapshot or _error_snapshot(cfg, error), accepted=False, error=error)
    report.snapshot_path = path
    report.outcome = outcome
    report.message = error
    report.failures.append(error)
    report.finished_at = iso_now()
    with conn:
        finish_poll(
            conn,
            poll_id,
            finished_at=report.finished_at,
            outcome=outcome,
            cards=report.cards,
            events=0,
            reviews=0,
            message=error[:500],
            snapshot_path=path,
        )
        if pause:
            set_pause(conn, pause, report.finished_at)
    return report


def run_poll(cfg: Config, browser: Any, trigger: str = "manual") -> dict[str, Any]:
    """Run one poll and return a serializable report. Never raises for poll failures."""
    cfg.ensure_dirs()
    init_db(cfg.db_path)
    conn = connect(cfg.db_path)
    report = PollReport(trigger=trigger, dry_run=cfg.dry_run, started_at=iso_now())
    try:
        if trigger != "manual" and pause_reason(conn):
            report.outcome = "paused"
            report.message = f"poll paused: {pause_reason(conn)}"
            report.finished_at = iso_now()
            return report.to_dict()
        if trigger == "manual":
            with conn:
                clear_pause(conn)

        with conn:
            poll_id = start_poll(conn, report.started_at, trigger, cfg.dry_run)
        report.poll_id = poll_id

        try:
            extraction = browser.capture()
        except SessionExpiredError as exc:
            return _record_failure(
                conn, cfg, report, poll_id, outcome="session_expired", error=str(exc), pause="needs_relogin"
            ).to_dict()
        except ProfileMismatchError as exc:
            return _record_failure(
                conn, cfg, report, poll_id, outcome="profile_mismatch", error=str(exc), pause="profile_mismatch"
            ).to_dict()
        except ExtractionError as exc:
            return _record_failure(conn, cfg, report, poll_id, outcome="extraction_failed", error=str(exc)).to_dict()
        except Exception as exc:  # browser/Playwright process failure
            LOG.error("poll browser failure: %s", str(exc)[:300])
            return _record_failure(
                conn, cfg, report, poll_id, outcome="error", error=f"browser failure: {str(exc)[:300]}"
            ).to_dict()

        snapshot = extraction.snapshot
        captured_at = str(snapshot.get("captured_at") or iso_now())
        snapshot["captured_at"] = captured_at
        try:
            current = observations_from_snapshot(snapshot)
        except SnapshotError as exc:
            return _record_failure(
                conn, cfg, report, poll_id, outcome="extraction_failed", error=f"invalid snapshot: {exc}", snapshot=snapshot
            ).to_dict()

        report.cards = len(current)
        previous_count = observed_count(conn)
        collapse = check_extraction_collapse(
            previous_count,
            len(current),
            bool(extraction.row_found),
            collapse_min_previous=cfg.collapse_min_previous,
            collapse_ratio=cfg.collapse_ratio,
        )
        if collapse:
            return _record_failure(
                conn,
                cfg,
                report,
                poll_id,
                outcome="extraction_failed",
                error=f"{collapse}; previous state kept",
                snapshot=snapshot,
            ).to_dict()

        snapshot_path = _save_snapshot(cfg, snapshot, accepted=True)
        report.snapshot_path = snapshot_path
        accepted_at = iso_now()
        settings = DifferSettings(
            near_end_minutes=cfg.near_end_minutes,
            binge_cap=cfg.binge_cap,
            source=cfg.source,
        )
        resolver = TmdbResolver(cfg)
        new_reviews: list[dict[str, Any]] = []

        with conn:
            set_meta(conn, "last_snapshot", snapshot_path)
            set_meta(conn, "last_extracted_at", captured_at)

        if not baseline_exists(conn):
            # Baseline is the first accepted snapshot. No inference, no backfill.
            with conn:
                replace_observed(conn, current, accepted_at)
                set_baseline(conn, accepted_at)
                set_meta(conn, "last_accepted_snapshot", snapshot_path)
                set_meta(conn, "last_accepted_at", accepted_at)
                finish_poll(
                    conn,
                    poll_id,
                    finished_at=iso_now(),
                    outcome="baseline",
                    cards=len(current),
                    events=0,
                    reviews=0,
                    message=f"Baseline accepted: {len(current)} titles",
                    snapshot_path=snapshot_path,
                )
            report.baseline = True
            report.outcome = "baseline"
            report.baseline_cards = [
                {
                    "title": obs.title,
                    "kind": obs.kind,
                    "season": obs.season,
                    "episode": obs.episode,
                    "status": obs.status,
                    "minutes_left": obs.minutes_left,
                }
                for obs in current
            ]
            report.reviews = []
            report.message = f"Baseline accepted: {len(current)} titles. No inference on the first snapshot."
            report.finished_at = iso_now()
            return report.to_dict()

        previous = load_observed(conn)

        # Match existing/new show titles before diff so cross-season advances have episode counts.
        prematch_reviews = _prematch_show_bindings(conn, resolver, list(previous.values()) + current, accepted_at)
        new_reviews.extend(prematch_reviews)

        season_counts = season_counts_for(conn, list(previous.values()) + current)
        diff = diff_observations(
            previous,
            current,
            captured_at,
            season_counts=season_counts,
            settings=settings,
        )

        inserted_event_ids: list[int] = []
        with conn:
            replace_observed(conn, current, accepted_at)
            set_meta(conn, "last_accepted_snapshot", snapshot_path)
            set_meta(conn, "last_accepted_at", accepted_at)
            inserted_reviews = add_reviews(conn, diff.reviews, accepted_at)
            new_reviews.extend(inserted_reviews)
            for event in diff.events:
                event_id, inserted = insert_event(conn, event, accepted_at)
                if inserted and event_id is not None:
                    inserted_event_ids.append(event_id)

        pmdb = _PmdbRuntime(cfg)
        dry_writes, live_writes, failures, notes, extra_reviews = _process_events(
            conn, cfg, resolver, pmdb, accepted_at, report
        )
        new_reviews.extend(extra_reviews)
        with conn:
            write_failures = _flush_pending(conn, cfg, pmdb, accepted_at, live_writes, failures, notes)

        report.reviews = _dedupe_reviews(new_reviews)
        report.dry_writes = dry_writes
        report.live_writes = live_writes
        report.failures.extend(failures)
        report.notes.extend(notes)
        report.outcome = "write_error" if (failures or write_failures) else "ok"
        report.message = _summary_message(report)
        report.finished_at = iso_now()

        with conn:
            finish_poll(
                conn,
                poll_id,
                finished_at=report.finished_at,
                outcome=report.outcome,
                cards=len(current),
                events=len(dry_writes) + len(live_writes),
                reviews=len(report.reviews),
                message=(report.message or "")[:500],
                snapshot_path=snapshot_path,
            )
        return report.to_dict()
    except Exception as exc:
        # Last-resort safety: keep prior state and make the failure visible.
        LOG.error("poll failed unexpectedly: %s", str(exc)[:300])
        report.outcome = "error"
        report.failures.append(f"poll failed unexpectedly: {str(exc)[:300]}")
        report.finished_at = iso_now()
        if report.poll_id is not None:
            try:
                with conn:
                    finish_poll(
                        conn,
                        report.poll_id,
                        finished_at=report.finished_at,
                        outcome="error",
                        cards=report.cards,
                        events=0,
                        reviews=0,
                        message=report.failures[-1],
                        snapshot_path=report.snapshot_path,
                    )
            except Exception:
                pass
        return report.to_dict()
    finally:
        conn.close()


def _prematch_show_bindings(
    conn: Any, resolver: TmdbResolver, observations: Sequence[Any], at: str
) -> list[dict[str, Any]]:
    unique: dict[str, Any] = {}
    for obs in observations:
        if obs.kind == "show":
            unique.setdefault(obs.key, obs)
    if not resolver.configured:
        return []

    pending: list[tuple[Any, Resolution]] = []
    for key, obs in unique.items():
        if get_binding(conn, binding_key(obs.kind, obs.title_key)):
            continue
        if open_tmdb_review_exists(conn, key):
            continue
        resolution = resolver.resolve(obs.title, obs.kind, obs.year)
        if resolution.status in {"resolved", "ambiguous", "unmatched"}:
            pending.append((obs, resolution))
        elif resolution.status == "unavailable":
            LOG.warning("TMDB unavailable while matching %s: %s", obs.title, resolution.detail)

    new_reviews: list[dict[str, Any]] = []
    if not pending:
        return new_reviews
    with conn:
        for obs, resolution in pending:
            key = binding_key(obs.kind, obs.title_key)
            if resolution.status == "resolved" and resolution.resolved:
                _save_resolved_binding(conn, obs, resolution.resolved, at, "auto")
            elif resolution.status in {"ambiguous", "unmatched"}:
                review = _add_tmdb_review(conn, obs, resolution, at)
                if review:
                    new_reviews.append(review)
    return new_reviews


def _save_resolved_binding(conn: Any, obs: Any, resolved: ResolvedTitle, at: str, by: str) -> None:
    save_binding(
        conn,
        binding_key=binding_key(obs.kind, obs.title_key),
        kind=obs.kind,
        title_key=obs.title_key,
        title=obs.title,
        year=obs.year,
        tmdb_id=resolved.tmdb_id,
        tmdb_title=resolved.title,
        tmdb_year=resolved.year,
        seasons=resolved.seasons,
        resolved_by=by,
        at=at,
    )


def _add_tmdb_review(conn: Any, obs: Any, resolution: Resolution, at: str) -> dict[str, Any] | None:
    review_key = f"{obs.kind}:{obs.title_key}"
    candidates = [candidate.to_dict() for candidate in resolution.candidates]
    message = (
        f"{obs.title}: TMDB match {resolution.status} ({resolution.detail}). "
        f"Candidates: {format_candidates(resolution.candidates)}. "
        "Run `watchbridge review` and `watchbridge bind <id> <tmdb_id>`."
    )
    details = {
        "media_kind": obs.kind,
        "title": obs.title,
        "title_key": obs.title_key,
        "year": obs.year,
        "reason": f"tmdb_{resolution.status}",
        "detail": resolution.detail,
        "candidates": candidates,
    }
    return add_tmdb_review(
        conn,
        kind=resolution.status,
        title_key=review_key,
        title=obs.title,
        message=message,
        details=details,
        at=at,
    )


def _event_from_row(row: dict[str, Any]) -> CandidateEvent:
    year = row.get("year")
    return CandidateEvent(
        source=row["source"],
        kind=row["kind"],
        title=row["title"],
        title_key=row["title_key"],
        season=row.get("season"),
        episode=row.get("episode"),
        episode_title=row.get("episode_title"),
        watched_at=row["watched_at"],
        detected_at=row["detected_at"],
        year=int(year) if year is not None else None,
        reason=row.get("reason") or "episode_advance",
    )


def _ensure_event_binding(
    conn: Any, resolver: TmdbResolver, row: dict[str, Any], at: str, report: PollReport
) -> dict[str, Any] | None:
    """Resolve an event to a binding. Returns updated row or None if held/duplicate."""
    key = binding_key(row["kind"], row["title_key"])
    binding = get_binding(conn, key)
    if binding is None:
        if not resolver.configured:
            if row["status"] == "new":
                with conn:
                    update_event(conn, row["id"], at=at, status="needs_match", reason="tmdb_not_configured")
                report.notes.append(
                    f"{row['title']}: held because TMDB_API_KEY/TMDB_BEARER_TOKEN is not set"
                )
            return None
        if open_tmdb_review_exists(conn, f"{row['kind']}:{row['title_key']}"):
            return None
        resolution = resolver.resolve(row["title"], row["kind"], row.get("year"))
        if resolution.status == "resolved" and resolution.resolved:
            with conn:
                _save_resolved_binding(conn, _obs_from_event(row), resolution.resolved, at, "auto")
            binding = get_binding(conn, key)
        elif resolution.status in {"ambiguous", "unmatched"}:
            with conn:
                review = _add_tmdb_review(conn, _obs_from_event(row), resolution, at)
                update_event(conn, row["id"], at=at, status="needs_match", reason=f"tmdb_{resolution.status}")
                if review:
                    report.reviews.append(review)
            return None
        else:
            if row.get("reason") != "tmdb_unavailable":
                LOG.warning("TMDB unavailable for event %s: %s", row["title"], resolution.detail)
            with conn:
                update_event(conn, row["id"], at=at, status="needs_match", reason="tmdb_unavailable")
            return None
    if binding is None:
        return None

    media_type = media_type_for_kind(row["kind"])
    key_value = dedupe_key(
        int(binding["tmdb_id"]),
        media_type,
        row.get("season"),
        row.get("episode"),
    )
    if event_with_dedupe_exists(conn, key_value, row["id"]):
        with conn:
            update_event(
                conn,
                row["id"],
                at=at,
                status="skipped_duplicate",
                reason="already_recorded",
            )
        return None

    with conn:
        update_event(
            conn,
            row["id"],
            at=at,
            tmdb_id=int(binding["tmdb_id"]),
            tmdb_title=binding["tmdb_title"],
            tmdb_year=binding["tmdb_year"],
            dedupe_key=key_value,
        )
    updated = dict(row)
    updated.update(
        {
            "tmdb_id": int(binding["tmdb_id"]),
            "tmdb_title": binding["tmdb_title"],
            "tmdb_year": binding["tmdb_year"],
            "dedupe_key": key_value,
            "kind": row["kind"],
            "media_type": media_type,
        }
    )
    return updated


def _obs_from_event(row: dict[str, Any]) -> Any:
    from .differ import Observation

    return Observation(
        kind=row["kind"],
        title=row["title"],
        title_key=row["title_key"],
        season=row.get("season"),
        episode=row.get("episode"),
        episode_title=row.get("episode_title"),
        status="in_progress",
        year=row.get("year"),
    )


def _process_events(
    conn: Any,
    cfg: Config,
    resolver: TmdbResolver,
    pmdb: _PmdbRuntime,
    at: str,
    report: PollReport,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str], list[str], list[dict[str, Any]]]:
    dry_writes: list[dict[str, Any]] = []
    live_writes: list[dict[str, Any]] = []
    failures: list[str] = []
    notes: list[str] = []
    reviews: list[dict[str, Any]] = []

    rows = events_with_status(conn, ("new", "needs_match"))
    for row in rows:
        was_status = row["status"]
        try:
            event = _ensure_event_binding(conn, resolver, row, at, report)
        except Exception as exc:
            LOG.warning("event match failed for %s: %s", row.get("title"), str(exc)[:200])
            failures.append(f"{row.get('title')}: TMDB lookup failed: {str(exc)[:200]}")
            continue
        if event is None:
            continue

        key_value = event["dedupe_key"]
        if cfg.dry_run:
            watched = pmdb.watched()
            entry = {
                "event_id": event["id"],
                "title": event["title"],
                "kind": event["kind"],
                "season": event.get("season"),
                "episode": event.get("episode"),
                "tmdb_id": event["tmdb_id"],
                "tmdb_title": event.get("tmdb_title"),
                "watched_at": event["watched_at"],
                "reason": event.get("reason"),
            }
            if watched is not None and key_value in watched:
                with conn:
                    update_event(conn, event["id"], at=at, status="skipped_existing", reason="already_in_pmdb")
                continue
            with conn:
                update_event(conn, event["id"], at=at, status="dry_run")
            entry["pmdb_checked"] = watched is not None
            dry_writes.append(entry)
            if watched is None and pmdb.error and pmdb.error not in notes:
                if "PMDB_API_KEY" in pmdb.error:
                    notes.append("PMDB_API_KEY is not set; dry-run reports are not checked against PMDB history")
                else:
                    notes.append(f"PMDB history check skipped in dry-run: {pmdb.error}")
        else:
            with conn:
                update_event(conn, event["id"], at=at, status="pending")
                enqueue_pending(conn, event, at)
        # Only newly resolved held events are reported; plain new events are handled above.
        _ = was_status

    # Report any TMDB reviews created while resolving events.
    if report.reviews:
        reviews.extend(report.reviews)
    return dry_writes, live_writes, failures, notes, reviews


def _flush_pending(
    conn: Any,
    cfg: Config,
    pmdb: _PmdbRuntime,
    at: str,
    live_writes: list[dict[str, Any]],
    failures: list[str],
    notes: list[str],
) -> bool:
    if cfg.dry_run:
        return False
    pending = list_pending(conn)
    if not pending:
        return False
    had_failure = False
    if not cfg.pmdb_api_key:
        error = "PMDB_API_KEY is not set; queued writes will retry next poll"
        with conn:
            for row in pending:
                fail_pending(conn, row["dedupe_key"], error, at)
        if error not in failures:
            failures.append(error)
        return True

    watched = pmdb.watched()
    if watched is None:
        error = pmdb.error or "PublicMetaDB history check failed"
        with conn:
            for row in pending:
                fail_pending(conn, row["dedupe_key"], error, at)
        failures.append(f"{error}; {len(pending)} queued write(s) kept for next poll")
        return True

    for row in pending:
        key = row["dedupe_key"]
        if key in watched:
            with conn:
                remove_pending(conn, key)
                update_event_by_dedupe(conn, key, "skipped_existing", at, "already_in_pmdb")
            continue
        try:
            pmdb.client.mark_watched(
                tmdb_id=int(row["tmdb_id"]),
                media_type=row["media_type"],
                season=row.get("season"),
                episode=row.get("episode"),
                watched_at=row["watched_at"],
            )
        except PmdbError as exc:
            error = str(exc)
            with conn:
                fail_pending(conn, key, error, at)
            failures.append(f"PMDB write failed for {row.get('title')}: {error}; queued for retry")
            had_failure = True
            if exc.status in {401, 403, 429} or not exc.retryable:
                break
            continue
        with conn:
            remove_pending(conn, key)
            update_event_by_dedupe(conn, key, "written", at)
        watched.add(key)
        live_writes.append(
            {
                "event_id": row.get("event_id"),
                "title": row.get("title"),
                "tmdb_id": row["tmdb_id"],
                "media_type": row["media_type"],
                "season": row.get("season"),
                "episode": row.get("episode"),
                "watched_at": row["watched_at"],
            }
        )
    return had_failure or bool(failures)


def _dedupe_reviews(items: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[Any] = set()
    output: list[dict[str, Any]] = []
    for item in items:
        key = item.get("id") or item.get("fingerprint") or item.get("message")
        if key in seen:
            continue
        seen.add(key)
        output.append(item)
    return output


def _summary_message(report: PollReport) -> str:
    parts = []
    if report.baseline:
        parts.append(f"baseline {report.cards} titles")
    if report.dry_writes:
        parts.append(f"{len(report.dry_writes)} would mark (dry-run)")
    if report.live_writes:
        parts.append(f"{len(report.live_writes)} marked watched")
    if report.reviews:
        parts.append(f"{len(report.reviews)} new review item(s)")
    if report.failures:
        parts.append(f"{len(report.failures)} failure(s)")
    return "; ".join(parts) if parts else "no changes"


def bind_review(cfg: Config, review_id: int, tmdb_id: int) -> dict[str, Any]:
    """Bind a TMDB ambiguity/unmatched review and remember it in state."""
    cfg.ensure_dirs()
    init_db(cfg.db_path)
    conn = connect(cfg.db_path)
    try:
        from .db import get_review, resolve_review, resolve_tmdb_reviews_for

        review = get_review(conn, review_id)
        if not review:
            raise ValueError(f"review {review_id} not found")
        if review.get("kind") not in {"tmdb_ambiguous", "tmdb_unmatched"}:
            raise ValueError(f"review {review_id} is not a TMDB match item")
        if review.get("status") != "open":
            raise ValueError(f"review {review_id} is already resolved")
        details = review.get("details") or {}
        kind = str(details.get("media_kind") or "")
        title_key = str(details.get("title_key") or review.get("title_key") or "")
        title = str(details.get("title") or review.get("title") or "")
        if kind not in {"show", "movie"} or not title_key:
            raise ValueError("review is missing its media details")
        cfg_resolver = TmdbResolver(cfg)
        if not cfg_resolver.configured:
            raise ValueError("TMDB_API_KEY or TMDB_BEARER_TOKEN is required to bind a title")
        resolved = cfg_resolver.bind_by_id(title, kind, details.get("year"), tmdb_id)
        at = iso_now()
        from .differ import Observation

        obs = Observation(kind=kind, title=title, title_key=title_key, year=details.get("year"))
        with conn:
            _save_resolved_binding(conn, obs, resolved, at, "manual")
            review_key = f"{kind}:{title_key}"
            resolve_review(conn, review_id, at)
            resolve_tmdb_reviews_for(conn, review_key, at)
        return {
            "review_id": review_id,
            "kind": kind,
            "title": title,
            "tmdb_id": resolved.tmdb_id,
            "tmdb_title": resolved.title,
            "tmdb_year": resolved.year,
            "seasons": resolved.seasons,
            "message": "Binding saved. Run `watchbridge poll` to process held events.",
        }
    finally:
        conn.close()


def ack_review(cfg: Config, review_id: int | None) -> int:
    cfg.ensure_dirs()
    init_db(cfg.db_path)
    conn = connect(cfg.db_path)
    try:
        from .db import ack_reviews

        with conn:
            return ack_reviews(conn, review_id, iso_now())
    finally:
        conn.close()
