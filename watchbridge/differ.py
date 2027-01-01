"""Pure, browser-free forward-only inference over Keep Watching snapshots."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Sequence

from .util import binding_key, json_dumps, media_type_for_kind, observed_key, slugify


class SnapshotError(ValueError):
    """A snapshot cannot be normalized safely."""


class EpisodeCountsUnavailable(ValueError):
    """A cross-season advance needs TMDB season episode counts."""


@dataclass(frozen=True)
class Observation:
    kind: str
    title: str
    title_key: str
    season: int | None = None
    episode: int | None = None
    episode_title: str | None = None
    status: str = "in_progress"
    minutes_left: int | None = None
    progress: float | None = None
    year: int | None = None

    @property
    def key(self) -> str:
        return observed_key(self.kind, self.title_key)

    @property
    def point(self) -> tuple[int, int] | None:
        if self.kind == "show" and self.season is not None and self.episode is not None:
            return (self.season, self.episode)
        return None


@dataclass(frozen=True)
class CandidateEvent:
    source: str
    kind: str
    title: str
    title_key: str
    season: int | None
    episode: int | None
    episode_title: str | None
    watched_at: str
    detected_at: str
    year: int | None = None
    reason: str = "episode_advance"
    confidence: str = "auto"


@dataclass(frozen=True)
class ReviewItem:
    kind: str
    title_key: str
    title: str
    message: str
    fingerprint: str
    details: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class DifferSettings:
    near_end_minutes: int = 5
    binge_cap: int = 10
    source: str = "paramountplus"


@dataclass
class DiffResult:
    events: list[CandidateEvent] = field(default_factory=list)
    reviews: list[ReviewItem] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def _fingerprint(kind: str, title_key: str, details: Mapping[str, Any]) -> str:
    payload = json_dumps({"kind": kind, "title_key": title_key, "details": details})
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:20]


def _review(
    kind: str,
    title_key: str,
    title: str,
    message: str,
    details: Mapping[str, Any],
    detected_at: str,
) -> ReviewItem:
    full_details = dict(details)
    full_details["detected_at"] = detected_at
    fingerprint = _fingerprint(kind, title_key, full_details)
    return ReviewItem(
        kind=kind,
        title_key=title_key,
        title=title,
        message=message,
        fingerprint=fingerprint,
        details=full_details,
    )


def observation_from_card(card: Mapping[str, Any]) -> Observation:
    if not isinstance(card, Mapping):
        raise SnapshotError("card is not an object")
    raw_kind = str(card.get("kind") or "").strip().lower()
    if raw_kind in {"tv", "series", "show"}:
        kind = "show"
    elif raw_kind == "movie":
        kind = "movie"
    else:
        raise SnapshotError(f"unknown card kind: {raw_kind!r}")
    title = str(card.get("title") or "").strip()
    if not title:
        raise SnapshotError("card has no title")
    title_key = str(card.get("title_key") or slugify(title))
    year = card.get("year")
    if year is not None:
        try:
            year = int(year)
        except (TypeError, ValueError):
            year = None

    status = str(card.get("status") or "").strip().lower()
    if status not in {"in_progress", "next_episode"}:
        status = "in_progress" if kind == "movie" else status
    if status not in {"in_progress", "next_episode"}:
        raise SnapshotError(f"{title}: unknown status {card.get('status')!r}")

    minutes_left = card.get("minutes_left")
    if minutes_left is not None:
        try:
            minutes_left = int(minutes_left)
        except (TypeError, ValueError) as exc:
            raise SnapshotError(f"{title}: minutes_left must be an integer") from exc
        if minutes_left < 0:
            raise SnapshotError(f"{title}: minutes_left must not be negative")

    progress = card.get("progress")
    if progress is not None:
        try:
            progress = float(progress)
        except (TypeError, ValueError) as exc:
            raise SnapshotError(f"{title}: progress must be a number") from exc

    episode_title = card.get("episode_title")
    if episode_title is not None:
        episode_title = str(episode_title).strip() or None

    if kind == "movie":
        return Observation(
            kind=kind,
            title=title,
            title_key=title_key,
            status="in_progress",
            minutes_left=minutes_left,
            progress=progress,
            year=year,
        )

    season, episode = card.get("season"), card.get("episode")
    if season is None or episode is None:
        raise SnapshotError(f"{title}: show card needs season and episode")
    try:
        season, episode = int(season), int(episode)
    except (TypeError, ValueError) as exc:
        raise SnapshotError(f"{title}: season and episode must be integers") from exc
    if season < 0 or episode < 1:
        raise SnapshotError(f"{title}: invalid season/episode {season}/{episode}")
    return Observation(
        kind=kind,
        title=title,
        title_key=title_key,
        season=season,
        episode=episode,
        episode_title=episode_title,
        status=status,
        minutes_left=minutes_left,
        progress=progress,
        year=year,
    )


def observations_from_snapshot(snapshot: Mapping[str, Any]) -> list[Observation]:
    cards = snapshot.get("cards")
    if not isinstance(cards, list):
        raise SnapshotError("snapshot has no cards list")
    observations: list[Observation] = []
    seen: set[str] = set()
    for card in cards:
        obs = observation_from_card(card)
        if obs.key in seen:
            raise SnapshotError(f"duplicate card for {obs.title!r}")
        seen.add(obs.key)
        observations.append(obs)
    return observations


def observation_to_dict(obs: Observation) -> dict[str, Any]:
    return {
        "kind": obs.kind,
        "title": obs.title,
        "title_key": obs.title_key,
        "year": obs.year,
        "season": obs.season,
        "episode": obs.episode,
        "episode_title": obs.episode_title,
        "status": obs.status,
        "minutes_left": obs.minutes_left,
        "progress": obs.progress,
    }


def check_extraction_collapse(
    previous_count: int,
    current_count: int,
    row_found: bool,
    *,
    collapse_min_previous: int = 4,
    collapse_ratio: float = 0.4,
) -> str | None:
    """Return an error when an extraction looks like a row loss, not real viewing."""
    if not row_found:
        return "Keep Watching row was not found"
    if previous_count >= collapse_min_previous and current_count <= previous_count * collapse_ratio:
        return f"card count collapsed from {previous_count} to {current_count}"
    return None


def _season_count(counts: Mapping[Any, Any], season: int) -> int:
    raw = counts.get(str(season), counts.get(season))
    try:
        value = int(raw)
    except (TypeError, ValueError) as exc:
        raise EpisodeCountsUnavailable(f"no episode count for season {season}") from exc
    if value < 1:
        raise EpisodeCountsUnavailable(f"episode count for season {season} is not positive")
    return value


def enumerate_episodes(
    old: tuple[int, int],
    new: tuple[int, int],
    counts: Mapping[Any, Any] | None = None,
) -> list[tuple[int, int]]:
    """Episodes from old (inclusive) up to new (exclusive)."""
    old_season, old_episode = old
    new_season, new_episode = new
    if new <= old:
        return []
    if old_season == new_season:
        return [(old_season, number) for number in range(old_episode, new_episode)]

    if counts is None:
        raise EpisodeCountsUnavailable("cross-season advance needs season episode counts")
    episodes: list[tuple[int, int]] = []
    last_in_old_season = _season_count(counts, old_season)
    if old_episode > last_in_old_season:
        raise EpisodeCountsUnavailable(
            f"old episode S{old_season}E{old_episode} is past season length {last_in_old_season}"
        )
    episodes.extend((old_season, number) for number in range(old_episode, last_in_old_season + 1))
    for season in range(old_season + 1, new_season):
        episodes.extend((season, number) for number in range(1, _season_count(counts, season) + 1))
    episodes.extend((new_season, number) for number in range(1, new_episode))
    return episodes


def _episodes_to_json(episodes: Iterable[tuple[int, int]], limit: int = 50) -> list[dict[str, int]]:
    output = []
    for index, (season, episode) in enumerate(episodes):
        if index >= limit:
            break
        output.append({"season": season, "episode": episode})
    return output


def diff_observations(
    previous: Mapping[str, Observation],
    current: Sequence[Observation],
    detected_at: str,
    season_counts: Mapping[str, Mapping[Any, Any]] | None = None,
    settings: DifferSettings | None = None,
) -> DiffResult:
    """Compare one accepted snapshot with the previous one.

    `season_counts` is keyed by show observation key (`show:<title_key>`) and
    maps season numbers to episode counts. It is only needed when an advance
    crosses a season boundary. Everything here is offline and deterministic.
    """
    cfg = settings or DifferSettings()
    counts_by_show = season_counts or {}
    result = DiffResult()
    current_by_key: dict[str, Observation] = {}
    for obs in current:
        if obs.key in current_by_key:
            raise SnapshotError(f"duplicate observation for {obs.title!r}")
        current_by_key[obs.key] = obs

    for key in sorted(previous):
        prev = previous[key]
        curr = current_by_key.get(key)
        if curr is None:
            _handle_disappearance(prev, detected_at, cfg, result)
            continue
        _handle_common(prev, curr, detected_at, counts_by_show.get(key), cfg, result)

    for key in sorted(current_by_key):
        if key in previous:
            continue
        curr = current_by_key[key]
        if curr.kind != "show":
            continue
        if curr.season == 1 and curr.episode == 1:
            # A new show at S1E1 is a local baseline only. No earlier episode exists.
            continue
        point = f"S{curr.season:02d}E{curr.episode:02d}"
        details = {
            "kind": curr.kind,
            "title": curr.title,
            "season": curr.season,
            "episode": curr.episode,
            "status": curr.status,
            "reason": "new_show_mid_season",
        }
        result.reviews.append(
            _review(
                "new_show_mid_season",
                curr.title_key,
                curr.title,
                f"{curr.title}: first seen at {point}. Earlier episodes were not marked.",
                details,
                detected_at,
            )
        )
    return result


def _handle_common(
    prev: Observation,
    curr: Observation,
    detected_at: str,
    counts: Mapping[Any, Any] | None,
    cfg: DifferSettings,
    result: DiffResult,
) -> None:
    if prev.kind == "movie":
        # A movie still present is not finished yet, regardless of minutes left.
        return

    if prev.point is None or curr.point is None:
        return
    old_point, new_point = prev.point, curr.point

    if new_point < old_point:
        details = {
            "kind": "show",
            "title": curr.title,
            "previous": {"season": old_point[0], "episode": old_point[1], "status": prev.status},
            "current": {"season": new_point[0], "episode": new_point[1], "status": curr.status},
            "reason": "backward_jump",
        }
        result.reviews.append(
            _review(
                "backward_jump",
                curr.title_key,
                curr.title,
                (
                    f"{curr.title}: resume point went backward from "
                    f"S{old_point[0]:02d}E{old_point[1]:02d} to "
                    f"S{new_point[0]:02d}E{new_point[1]:02d}. Nothing was un-marked."
                ),
                details,
                detected_at,
            )
        )
        return

    if new_point == old_point:
        if prev.status == "in_progress" and curr.status == "next_episode":
            details = {
                "kind": "show",
                "title": curr.title,
                "position": {"season": old_point[0], "episode": old_point[1]},
                "previous_status": prev.status,
                "current_status": curr.status,
                "reason": "status_changed_same_point",
            }
            result.reviews.append(
                _review(
                    "status_changed_same_point",
                    curr.title_key,
                    curr.title,
                    (
                        f"{curr.title}: status became Next Episode at the same point "
                        f"S{old_point[0]:02d}E{old_point[1]:02d}. Not marked automatically."
                    ),
                    details,
                    detected_at,
                )
            )
        # Minutes-left changes alone are deliberately silent.
        return

    # Forward advance: old point through the episode before the new point.
    try:
        episodes = enumerate_episodes(old_point, new_point, counts)
    except EpisodeCountsUnavailable as exc:
        details = {
            "kind": "show",
            "title": curr.title,
            "previous": {"season": old_point[0], "episode": old_point[1]},
            "current": {"season": new_point[0], "episode": new_point[1]},
            "error": str(exc),
            "reason": "episode_counts_unknown",
        }
        result.reviews.append(
            _review(
                "episode_counts_unknown",
                curr.title_key,
                curr.title,
                (
                    f"{curr.title}: advance S{old_point[0]:02d}E{old_point[1]:02d} to "
                    f"S{new_point[0]:02d}E{new_point[1]:02d} crosses seasons and has no "
                    "episode counts. Not marked automatically."
                ),
                details,
                detected_at,
            )
        )
        return

    count = len(episodes)
    if count > cfg.binge_cap:
        details = {
            "kind": "show",
            "title": curr.title,
            "previous": {"season": old_point[0], "episode": old_point[1]},
            "current": {"season": new_point[0], "episode": new_point[1]},
            "episode_count": count,
            "limit": cfg.binge_cap,
            "episodes": _episodes_to_json(episodes),
            "truncated": count > 50,
            "reason": "binge_cap",
        }
        result.reviews.append(
            _review(
                "binge_cap",
                curr.title_key,
                curr.title,
                (
                    f"{curr.title}: advance S{old_point[0]:02d}E{old_point[1]:02d} to "
                    f"S{new_point[0]:02d}E{new_point[1]:02d} covers {count} episodes, "
                    f"more than the {cfg.binge_cap}-episode cap. Review only."
                ),
                details,
                detected_at,
            )
        )
        return

    if prev.status == "next_episode" and curr.status == "next_episode":
        reason = "next_episode_advance"
    elif curr.status == "next_episode" and new_point == (old_point[0], old_point[1] + 1):
        reason = "next_episode_flip"
    else:
        reason = "episode_advance"

    for index, (season, episode) in enumerate(episodes):
        result.events.append(
            CandidateEvent(
                source=cfg.source,
                kind="show",
                title=curr.title,
                title_key=curr.title_key,
                season=season,
                episode=episode,
                episode_title=prev.episode_title if count == 1 and index == 0 else None,
                watched_at=detected_at,
                detected_at=detected_at,
                year=curr.year or prev.year,
                reason=reason,
            )
        )


def _handle_disappearance(
    prev: Observation,
    detected_at: str,
    cfg: DifferSettings,
    result: DiffResult,
) -> None:
    if prev.kind == "movie":
        if prev.minutes_left is not None and prev.minutes_left <= cfg.near_end_minutes:
            result.events.append(
                CandidateEvent(
                    source=cfg.source,
                    kind="movie",
                    title=prev.title,
                    title_key=prev.title_key,
                    season=None,
                    episode=None,
                    episode_title=None,
                    watched_at=detected_at,
                    detected_at=detected_at,
                    year=prev.year,
                    reason="movie_near_end_disappeared",
                )
            )
            return
        details = {
            "kind": "movie",
            "title": prev.title,
            "minutes_left": prev.minutes_left,
            "progress": prev.progress,
            "reason": "disappeared_with_lots_left",
        }
        if prev.minutes_left is None:
            message = f"{prev.title}: disappeared from Keep Watching with progress unknown. Review only."
        else:
            message = (
                f"{prev.title}: disappeared with {prev.minutes_left} minutes left "
                f"(near-end threshold is {cfg.near_end_minutes}). Review only."
            )
        result.reviews.append(
            _review(
                "disappeared_with_lots_left",
                prev.title_key,
                prev.title,
                message,
                details,
                detected_at,
            )
        )
        return

    if prev.status == "in_progress" and prev.minutes_left is not None and prev.minutes_left <= cfg.near_end_minutes:
        result.events.append(
            CandidateEvent(
                source=cfg.source,
                kind="show",
                title=prev.title,
                title_key=prev.title_key,
                season=prev.season,
                episode=prev.episode,
                episode_title=prev.episode_title,
                watched_at=detected_at,
                detected_at=detected_at,
                year=prev.year,
                reason="tv_near_end_disappeared",
            )
        )
        return

    point = f"S{prev.season:02d}E{prev.episode:02d}" if prev.point else "unknown episode"
    details = {
        "kind": "show",
        "title": prev.title,
        "season": prev.season,
        "episode": prev.episode,
        "status": prev.status,
        "minutes_left": prev.minutes_left,
        "progress": prev.progress,
        "reason": "disappeared_with_lots_left",
    }
    if prev.status == "next_episode":
        message = (
            f"{prev.title}: disappeared while showing Next Episode {point}. "
            "The next episode was not marked."
        )
    elif prev.minutes_left is None:
        message = f"{prev.title}: disappeared at {point} with progress unknown. Review only."
    else:
        message = (
            f"{prev.title}: disappeared at {point} with {prev.minutes_left} minutes left "
            f"(near-end threshold is {cfg.near_end_minutes}). Review only."
        )
    result.reviews.append(
        _review(
            "disappeared_with_lots_left",
            prev.title_key,
            prev.title,
            message,
            details,
            detected_at,
        )
    )


def binding_key_for(obs_or_kind: Observation | str, title_key: str | None = None) -> str:
    if isinstance(obs_or_kind, Observation):
        return binding_key(obs_or_kind.kind, obs_or_kind.title_key)
    return binding_key(obs_or_kind, title_key or "")


def media_type(obs: Observation) -> str:
    return media_type_for_kind(obs.kind)
