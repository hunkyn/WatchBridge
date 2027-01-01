"""Human-readable poll and status reports."""

from __future__ import annotations

from typing import Any


def _episode_label(item: dict[str, Any]) -> str:
    if item.get("kind") == "show" or item.get("season") is not None:
        return f"S{int(item.get('season') or 0):02d}E{int(item.get('episode') or 0):02d}"
    return "movie"


def _title_label(item: dict[str, Any]) -> str:
    label = _episode_label(item)
    if label == "movie":
        return str(item.get("title") or "")
    return f"{item.get('title')} {label}"


def format_poll_report(report: dict[str, Any]) -> str:
    mode = "dry-run" if report.get("dry_run") else "live"
    trigger = report.get("trigger") or "poll"
    outcome = report.get("outcome") or "unknown"
    lines = [f"WatchBridge poll ({trigger}, {mode}) - {outcome}"]

    if report.get("baseline"):
        cards = report.get("baseline_cards") or []
        lines.append(f"Baseline saved: {len(cards)} titles. No inference on the first snapshot.")
        for card in cards:
            item = {
                "kind": card.get("kind"),
                "title": card.get("title"),
                "season": card.get("season"),
                "episode": card.get("episode"),
            }
            suffix = ""
            if card.get("status") == "next_episode":
                suffix = " [Next Episode]"
            elif card.get("minutes_left") is not None:
                suffix = f" [{card.get('minutes_left')}m left]"
            lines.append(f"  - {_title_label(item)}{suffix}")

    dry = report.get("dry_writes") or []
    if dry:
        lines.append(f"Dry-run: would mark {len(dry)} watched (nothing written to PMDB):")
        for item in dry:
            suffix = ""
            if item.get("pmdb_checked") is False:
                suffix = " [PMDB history not checked]"
            lines.append(
                f"  - {_title_label(item)} (TMDB {item.get('tmdb_id')}, watched_at {item.get('watched_at')}){suffix}"
            )

    live = report.get("live_writes") or []
    if live:
        lines.append(f"Live: marked {len(live)} watched in PMDB:")
        for item in live:
            lines.append(
                f"  - {_title_label(item)} (TMDB {item.get('tmdb_id')}, watched_at {item.get('watched_at')})"
            )

    reviews = report.get("reviews") or []
    if reviews:
        lines.append(f"New review item(s): {len(reviews)}")
        for item in reviews:
            lines.append(f"  - [#{item.get('id')}] {item.get('message')}")

    failures = report.get("failures") or []
    if failures:
        lines.append("Failure(s):")
        for message in failures:
            lines.append(f"  - {message}")

    notes = report.get("notes") or []
    if notes:
        lines.append("Notes:")
        for message in notes:
            lines.append(f"  - {message}")

    if report.get("snapshot_path"):
        lines.append(f"Snapshot: {report['snapshot_path']}")
    if not any([report.get("baseline"), dry, live, reviews, failures, notes]):
        lines.append("No changes. Nothing to report.")
    return "\n".join(lines)


def format_status(status: dict[str, Any], cfg: Any) -> str:
    mode = "dry-run" if cfg.dry_run else "live"
    lines = [
        "WatchBridge status",
        f"mode: {mode}",
        f"profile: {cfg.profile_name}",
        f"source: {cfg.source}",
        f"poll interval: {cfg.poll_interval_seconds // 3600}h",
        f"storage: {cfg.data_dir}",
        f"snapshots: {cfg.snapshot_dir}",
        f"browser profile: {cfg.profile_dir}",
    ]
    if status.get("baseline_at"):
        lines.append(
            f"baseline: {status.get('baseline_at')} ({status.get('observed', 0)} currently observed titles)"
        )
    else:
        lines.append("baseline: not taken yet")
    if status.get("paused_reason"):
        lines.append(f"paused: {status.get('paused_reason')} since {status.get('paused_at')}")
    else:
        lines.append("paused: no")

    last = status.get("last_poll")
    if last:
        lines.append(
            "last poll: "
            f"{last.get('finished_at') or last.get('started_at')} "
            f"trigger={last.get('trigger')} outcome={last.get('outcome')} "
            f"cards={last.get('cards')}"
        )
        if last.get("message"):
            lines.append(f"last message: {last.get('message')}")
    else:
        lines.append("last poll: none")
    lines.append(
        "events: "
        f"dry-run={status.get('events_dry_run', 0)} "
        f"pending={status.get('events_pending', 0)} "
        f"written={status.get('events_written', 0)} "
        f"needs-match={status.get('events_needs_match', 0)} "
        f"already-recorded={status.get('events_skipped', 0)}"
    )
    lines.append(
        f"queue: pending PMDB writes={status.get('pending_writes', 0)}; "
        f"open review items={status.get('open_reviews', 0)}"
    )
    if status.get("last_accepted_at"):
        lines.append(f"last accepted snapshot: {status.get('last_accepted_at')}")
    if cfg.remote_view:
        lines.append("remote view: enabled (scheduled polls paused; disable after sign-in)")
    else:
        lines.append("remote view: disabled")
    return "\n".join(lines)
