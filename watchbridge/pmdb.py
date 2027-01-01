"""PublicMetaDB External API client.

Verified against https://publicmetadb.com/api-docs:
  GET  /api/external/watched?page=N&perPage=500
       -> {"items": [...], "total": N, "page": N, "perPage": N, "totalPages": N}
  POST /api/external/watched?dedupe=true
       body: tmdb_id, media_type, season+episode for TV, optional watched_at
       -> {"success": true, "item": {...}}
Auth: Authorization: Bearer pm-...
"""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Mapping

from .util import dedupe_key


class PmdbError(RuntimeError):
    def __init__(self, message: str, *, status: int | None = None, retryable: bool = True):
        super().__init__(message)
        self.status = status
        self.retryable = retryable


class PmdbClient:
    def __init__(self, base_url: str, api_key: str | None, timeout: int = 30):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout

    def _request(
        self, method: str, path: str, params: Mapping[str, Any] | None = None, body: Mapping[str, Any] | None = None
    ) -> dict[str, Any]:
        if not self.api_key:
            raise PmdbError("PMDB_API_KEY is not set", status=None, retryable=True)
        query = urllib.parse.urlencode(params or {})
        url = f"{self.base_url}{path}" + (f"?{query}" if query else "")
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Accept": "application/json",
            "User-Agent": "WatchBridge/0.1",
        }
        data: bytes | None = None
        if body is not None:
            data = json.dumps(body, separators=(",", ":")).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                raw = response.read()
                status = int(getattr(response, "status", 200))
        except urllib.error.HTTPError as exc:
            try:
                detail = exc.read(500).decode("utf-8", errors="replace").strip()
            except Exception:
                detail = ""
            message = f"PublicMetaDB returned HTTP {exc.code}" + (f": {detail[:200]}" if detail else "")
            raise PmdbError(
                message,
                status=exc.code,
                retryable=exc.code == 429 or exc.code >= 500,
            ) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise PmdbError(f"PublicMetaDB request failed: {exc}", status=None, retryable=True) from exc

        if not raw:
            return {}
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            if method == "POST" and 200 <= status < 300:
                # The write may have landed. The caller retries with dedupe=true.
                return {}
            raise PmdbError("PublicMetaDB returned unreadable JSON", status=status, retryable=True) from exc
        if not isinstance(parsed, dict):
            if method == "POST" and 200 <= status < 300:
                return {}
            raise PmdbError("PublicMetaDB returned an unexpected response", status=status, retryable=True)
        return parsed

    def list_watched(self) -> set[str]:
        """Read all PMDB history and return local dedupe keys."""
        keys: set[str] = set()
        page = 1
        for _ in range(2000):
            data = self._request(
                "GET",
                "/api/external/watched",
                params={"page": page, "perPage": 500},
            )
            items = data.get("items")
            if not isinstance(items, list):
                raise PmdbError("PublicMetaDB history response has no items list", retryable=True)
            for item in items:
                key = watched_item_dedupe_key(item)
                if key:
                    keys.add(key)
            if not items:
                break
            total_pages = _as_positive_int(data.get("totalPages"))
            if total_pages is None:
                total = _as_positive_int(data.get("total"))
                per_page = _as_positive_int(data.get("perPage")) or 500
                total_pages = max(1, (total + per_page - 1) // per_page) if total else 1
            if page >= total_pages:
                break
            page += 1
        return keys

    def mark_watched(
        self,
        *,
        tmdb_id: int,
        media_type: str,
        season: int | None,
        episode: int | None,
        watched_at: str,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "tmdb_id": int(tmdb_id),
            "media_type": "movie" if media_type == "movie" else "tv",
            "watched_at": watched_at,
        }
        if body["media_type"] == "tv":
            if season is None or episode is None:
                raise PmdbError("TV watched payload needs season and episode", retryable=False)
            body["season"] = int(season)
            body["episode"] = int(episode)
        data = self._request("POST", "/api/external/watched", params={"dedupe": "true"}, body=body)
        if data.get("success") is False:
            error = data.get("error") or data.get("message") or "PublicMetaDB rejected the write"
            raise PmdbError(str(error), retryable=False)
        return data


def _as_positive_int(value: Any) -> int | None:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number >= 0 else None


def watched_item_dedupe_key(item: Any) -> str | None:
    if not isinstance(item, Mapping):
        return None
    media_type = str(item.get("media_type") or "").strip().lower()
    try:
        tmdb_id = int(item.get("tmdb_id"))
    except (TypeError, ValueError):
        return None
    if media_type == "movie":
        return dedupe_key(tmdb_id, "movie")
    if media_type == "tv":
        try:
            season = int(item.get("season"))
            episode = int(item.get("episode"))
        except (TypeError, ValueError):
            return None
        return dedupe_key(tmdb_id, "tv", season, episode)
    return None
