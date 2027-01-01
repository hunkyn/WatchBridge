"""Small shared helpers: time, keys and JSON."""

from __future__ import annotations

import json
import re
import unicodedata
from datetime import datetime, timezone
from typing import Any


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso_now() -> str:
    return utc_now().isoformat(timespec="seconds").replace("+00:00", "Z")


def parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def slugify(value: str) -> str:
    text = unicodedata.normalize("NFKC", value).strip().casefold()
    text = re.sub(r"['’`]", "", text)
    text = re.sub(r"[^\w]+", "-", text, flags=re.UNICODE)
    return text.strip("-") or "untitled"


def normalize_title(value: str) -> str:
    """Normalize a title for comparison only; keep Unicode letters."""
    text = unicodedata.normalize("NFKC", value).casefold()
    text = text.replace("&", " and ")
    text = re.sub(r"['’`]", "", text)
    text = re.sub(r"[^\w]+", " ", text, flags=re.UNICODE)
    return " ".join(text.split())


def binding_key(kind: str, title_key: str) -> str:
    return f"{kind}:{title_key}"


def observed_key(kind: str, title_key: str) -> str:
    return f"{kind}:{title_key}"


def media_type_for_kind(kind: str) -> str:
    return "tv" if kind == "show" else "movie"


def dedupe_key(tmdb_id: int, media_type: str, season: int | None = None, episode: int | None = None) -> str:
    if media_type == "movie":
        return f"{int(tmdb_id)}:movie"
    return f"{int(tmdb_id)}:tv:{int(season)}:{int(episode)}"


def json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def pretty_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True)
