"""TMDB title resolution. Exact normalized titles only; ambiguity goes to review."""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Mapping

from .config import Config
from .util import normalize_title


class TmdbUnavailable(RuntimeError):
    """TMDB could not be reached or refused the request; retry next poll."""


@dataclass(frozen=True)
class TmdbCandidate:
    tmdb_id: int
    title: str
    year: int | None
    media_type: str
    original_title: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"tmdb_id": self.tmdb_id, "title": self.title, "year": self.year, "media_type": self.media_type}


@dataclass(frozen=True)
class ResolvedTitle:
    tmdb_id: int
    kind: str
    title: str
    year: int | None
    seasons: dict[str, int] = field(default_factory=dict)


@dataclass
class Resolution:
    status: str  # resolved | ambiguous | unmatched | unavailable
    resolved: ResolvedTitle | None = None
    candidates: list[TmdbCandidate] = field(default_factory=list)
    detail: str = ""


def _year_of(date_value: Any) -> int | None:
    text = str(date_value or "").strip()
    if len(text) >= 4 and text[:4].isdigit():
        return int(text[:4])
    return None


class TmdbResolver:
    def __init__(self, cfg: Config):
        self.cfg = cfg

    @property
    def configured(self) -> bool:
        return bool(self.cfg.tmdb_bearer_token or self.cfg.tmdb_api_key)

    def _get(self, path: str, params: Mapping[str, Any] | None = None) -> dict[str, Any]:
        params = dict(params or {})
        headers = {"Accept": "application/json", "User-Agent": "WatchBridge/0.1"}
        if self.cfg.tmdb_bearer_token:
            headers["Authorization"] = f"Bearer {self.cfg.tmdb_bearer_token}"
        else:
            params["api_key"] = self.cfg.tmdb_api_key or ""
        query = urllib.parse.urlencode(params)
        url = f"{self.cfg.tmdb_base_url}{path}" + (f"?{query}" if query else "")
        request = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(request, timeout=self.cfg.request_timeout_seconds) as response:
                raw = response.read()
        except urllib.error.HTTPError as exc:
            raise TmdbUnavailable(f"TMDB returned HTTP {exc.code}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise TmdbUnavailable(f"TMDB request failed: {exc}") from exc
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise TmdbUnavailable("TMDB returned unreadable JSON") from exc
        if not isinstance(data, dict):
            raise TmdbUnavailable("TMDB returned an unexpected response")
        return data

    def _search_candidates(self, kind: str, query: str, year: int | None) -> list[TmdbCandidate]:
        media = "movie" if kind == "movie" else "tv"
        path = "/search/movie" if media == "movie" else "/search/tv"
        params: dict[str, Any] = {"query": query, "include_adult": "false", "language": "en-US", "page": 1}
        if year:
            params["year" if media == "movie" else "first_air_date_year"] = year
        data = self._get(path, params)
        results = data.get("results")
        if not isinstance(results, list):
            raise TmdbUnavailable("TMDB search response has no results list")
        output: list[TmdbCandidate] = []
        for item in results[:20]:
            if not isinstance(item, Mapping):
                continue
            try:
                tmdb_id = int(item.get("id"))
            except (TypeError, ValueError):
                continue
            raw_title = item.get("title") if media == "movie" else item.get("name")
            raw_original = item.get("original_title") if media == "movie" else item.get("original_name")
            raw_date = item.get("release_date") if media == "movie" else item.get("first_air_date")
            title = str(raw_title or raw_original or "").strip()
            if not title:
                continue
            original = str(raw_original or "").strip()
            candidate = TmdbCandidate(
                tmdb_id=tmdb_id,
                title=title,
                year=_year_of(raw_date),
                media_type=media,
                original_title=original,
            )
            output.append(candidate)
        return output

    def fetch_details(self, tmdb_id: int, kind: str) -> ResolvedTitle:
        media = "movie" if kind == "movie" else "tv"
        path = f"/movie/{int(tmdb_id)}" if media == "movie" else f"/tv/{int(tmdb_id)}"
        data = self._get(path, {"language": "en-US"})
        title = str(data.get("title") if media == "movie" else data.get("name") or "").strip()
        if not title:
            raise TmdbUnavailable(f"TMDB title {tmdb_id} has no name")
        date_value = data.get("release_date") if media == "movie" else data.get("first_air_date")
        seasons: dict[str, int] = {}
        if media == "tv":
            for season in data.get("seasons") or []:
                if not isinstance(season, Mapping):
                    continue
                try:
                    number = int(season.get("season_number"))
                    count = int(season.get("episode_count") or 0)
                except (TypeError, ValueError):
                    continue
                if number >= 0 and count > 0:
                    seasons[str(number)] = count
        return ResolvedTitle(
            tmdb_id=int(tmdb_id),
            kind="movie" if media == "movie" else "show",
            title=title,
            year=_year_of(date_value),
            seasons=seasons,
        )

    def resolve(self, title: str, kind: str, year: int | None) -> Resolution:
        if not self.configured:
            return Resolution(status="unavailable", detail="TMDB_API_KEY or TMDB_BEARER_TOKEN is not set")
        try:
            candidates = self._search_candidates(kind, title, year)
        except TmdbUnavailable as exc:
            return Resolution(status="unavailable", detail=str(exc))

        wanted = normalize_title(title)
        exact: list[TmdbCandidate] = []
        for candidate in candidates:
            original = candidate.original_title
            if normalize_title(candidate.title) == wanted or (original and normalize_title(original) == wanted):
                exact.append(candidate)

        nearby = candidates[:8]
        if not exact:
            return Resolution(
                status="unmatched",
                candidates=nearby,
                detail=f"no exact TMDB title match for {title!r}",
            )

        if year is not None:
            year_matches = [candidate for candidate in exact if candidate.year == year]
            if len(year_matches) == 1:
                chosen = year_matches[0]
            elif len(year_matches) > 1:
                return Resolution(
                    status="ambiguous",
                    candidates=year_matches,
                    detail=f"multiple TMDB titles match {title!r} ({year})",
                )
            else:
                return Resolution(
                    status="ambiguous",
                    candidates=exact,
                    detail=f"TMDB title matches for {title!r} do not have year {year}",
                )
        else:
            unique = {candidate.tmdb_id: candidate for candidate in exact}
            if len(unique) == 1:
                chosen = next(iter(unique.values()))
            else:
                return Resolution(
                    status="ambiguous",
                    candidates=list(unique.values()),
                    detail=f"multiple TMDB titles match {title!r}; year is needed or choose manually",
                )

        try:
            details = self.fetch_details(chosen.tmdb_id, kind)
        except TmdbUnavailable as exc:
            return Resolution(status="unavailable", detail=str(exc))
        return Resolution(status="resolved", resolved=details, candidates=[chosen])

    def bind_by_id(self, title: str, kind: str, year: int | None, tmdb_id: int) -> ResolvedTitle:
        """Validate a user-supplied TMDB id and return canonical details."""
        return self.fetch_details(tmdb_id, kind)


def format_candidates(candidates: list[TmdbCandidate]) -> str:
    if not candidates:
        return "no search candidates"
    rendered = []
    for candidate in candidates[:6]:
        year = f" ({candidate.year})" if candidate.year else " (year unknown)"
        rendered.append(f"{candidate.title}{year} [TMDB {candidate.tmdb_id}]")
    return "; ".join(rendered)
