"""Read-only Paramount+ Keep Watching extraction and pure card parsing."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from .config import Config
from .util import iso_now, slugify

class ExtractionError(RuntimeError):
    """The Keep Watching row or a card could not be read safely."""


class SessionExpiredError(ExtractionError):
    """A sign-in wall was found. WatchBridge never tries to log in."""


class ProfileMismatchError(ExtractionError):
    """The expected profile label was not present."""


@dataclass
class ExtractionResult:
    snapshot: dict[str, Any]
    row_found: bool
    warnings: list[str] = field(default_factory=list)


SEE_RE = re.compile(
    r"\bS(?:eason)?\s*(\d{1,2})\s*[:\-–—]?\s*E(?:p(?:isode)?)?\s*(\d{1,3})\b", re.I
)
SEASON_EPISODE_RE = re.compile(r"\bSeason\s+(\d{1,2})\s*[,:\-–—]?\s*Episode\s+(\d{1,3})\b", re.I)
MINUTES_RE = re.compile(
    r"(?:(\d+)\s*(?:h|hr|hour)s?\s*)?(?:(\d+)\s*(?:m|min|minute)s?\s*)?(?:left|remaining)\b", re.I
)
NEXT_EPISODE_RE = re.compile(r"\bnext\s+episode\b", re.I)
YEAR_RE = re.compile(r"\(((?:19|20)\d{2})\)")
GENERIC_TEXT = {
    "keep watching",
    "next episode",
    "edit",
    "play",
    "resume",
    "watch now",
    "add to list",
    "my list",
    "remove",
    "more info",
    "paramount+",
    "paramount plus",
}
LOGIN_MARKERS = (
    "sign in to continue",
    "sign in to your account",
    "sign in to paramount",
    "log in to continue",
    "enter your password",
    "forgot password",
    "create an account",
    "start your free trial",
    "sign in with your provider",
    "captcha",
    "verify you are human",
    "verify you are not a robot",
    "checking your browser",
    "unusual activity",
)


def _clean(value: Any) -> str:
    if value is None:
        return ""
    return " ".join(str(value).replace("\u00a0", " ").split()).strip()


def _strip_edges(value: str) -> str:
    return value.strip(" \t\n\r·•|,-–—:")


def _find_see(text: str) -> tuple[int, int] | None:
    match = SEE_RE.search(text) or SEASON_EPISODE_RE.search(text)
    if not match:
        return None
    try:
        return int(match.group(1)), int(match.group(2))
    except (TypeError, ValueError):
        return None


def _find_minutes(text: str) -> int | None:
    for match in MINUTES_RE.finditer(text):
        hours, minutes = match.group(1), match.group(2)
        if hours is None and minutes is None:
            continue
        try:
            total = (int(hours) if hours else 0) * 60 + (int(minutes) if minutes else 0)
        except ValueError:
            continue
        return total
    return None


def _first_title_from_alt(alt: str) -> str:
    text = _clean(alt)
    if not text:
        return ""
    text = re.sub(r"^keep watching\s*[:\-–—]?\s*", "", text, flags=re.I)
    text = re.sub(r"^watch\s+", "", text, flags=re.I)
    match = SEE_RE.search(text) or SEASON_EPISODE_RE.search(text)
    if match:
        text = text[: match.start()]
    text = NEXT_EPISODE_RE.sub("", text)
    text = MINUTES_RE.sub("", text)
    return _strip_edges(_clean(text))


def _line_is_metadata(line: str) -> bool:
    lowered = line.casefold().strip(" .:-–—")
    if not lowered or lowered in GENERIC_TEXT:
        return True
    if NEXT_EPISODE_RE.fullmatch(lowered):
        return True
    if _find_see(line) is not None:
        rest = _strip_edges(SEE_RE.sub("", SEASON_EPISODE_RE.sub("", line)))
        if not rest:
            return True
    if _find_minutes(line) is not None:
        rest = _strip_edges(MINUTES_RE.sub("", line))
        if not rest or rest.casefold() in {"in", "left"}:
            return True
    if re.fullmatch(r"\d{1,3}\s*%", lowered):
        return True
    if YEAR_RE.fullmatch(line.strip()):
        return True
    return False


def _title_from_line(line: str) -> str:
    text = _clean(line)
    text = re.sub(r"^keep watching\s*[:\-–—]?\s*", "", text, flags=re.I)
    text = re.sub(r"^watch\s+", "", text, flags=re.I)
    match = SEE_RE.search(text) or SEASON_EPISODE_RE.search(text)
    if match and text[: match.start()].strip(" -:–—"):
        text = text[: match.start()]
    text = NEXT_EPISODE_RE.sub("", text)
    text = MINUTES_RE.sub("", text)
    return _strip_edges(_clean(text))


def parse_card(raw: dict[str, Any]) -> dict[str, Any]:
    """Turn one raw DOM card into the small snapshot card shape."""
    text = str(raw.get("text") or "")
    lines = [_clean(line) for line in re.split(r"[\r\n]+", text) if _clean(line)]
    aria = _clean(raw.get("aria_label"))
    alt = _clean(raw.get("img_alt"))
    href = str(raw.get("href") or "")
    meta_text = " | ".join(part for part in (text, aria, alt) if part)
    if not meta_text:
        raise ExtractionError("Keep Watching card has no readable text")

    see = _find_see(meta_text)
    minutes_left = _find_minutes(meta_text)
    is_next = bool(NEXT_EPISODE_RE.search(meta_text))
    href_lower = href.lower()
    if "/movies/" in href_lower:
        kind = "movie"
    elif "/shows/" in href_lower:
        kind = "show"
    elif see is not None:
        kind = "show"
    elif minutes_left is not None or raw.get("progress") is not None:
        kind = "movie"
    else:
        raise ExtractionError("Keep Watching card cannot be classified as show or movie")

    title = _first_title_from_alt(alt)
    if not title or title.casefold() in GENERIC_TEXT:
        title = ""
        for line in lines:
            if _line_is_metadata(line):
                continue
            candidate = _title_from_line(line)
            if candidate and candidate.casefold() not in GENERIC_TEXT:
                title = candidate
                break
    if not title:
        title = _first_title_from_alt(aria)
    if not title:
        raise ExtractionError("Keep Watching card has no title")
    if len(title) > 200:
        title = title[:200].strip()

    if kind == "show" and see is None:
        raise ExtractionError(f"{title}: show card has no season/episode label")
    if kind == "movie":
        season = None
        episode = None
        see = None
    else:
        season, episode = see  # type: ignore[misc]

    title_key = slugify(title)
    if kind == "show":
        status = "next_episode" if is_next else "in_progress"
    else:
        status = "in_progress"

    episode_title: str | None = None
    if kind == "show":
        cleaned_lines: list[str] = []
        for line in lines:
            if _line_is_metadata(line):
                continue
            candidate = _title_from_line(line)
            if not candidate:
                continue
            if candidate.casefold() == title.casefold():
                continue
            if candidate.casefold() in GENERIC_TEXT:
                continue
            cleaned_lines.append(candidate)
        # An episode title is optional; keep only a plausible extra line.
        if cleaned_lines:
            episode_title = cleaned_lines[0][:200]

    progress_raw = raw.get("progress")
    progress: float | None = None
    if progress_raw is not None:
        try:
            value = float(progress_raw)
        except (TypeError, ValueError):
            value = -1.0
        if 0.0 <= value <= 1.0:
            progress = round(value, 4)

    year: int | None = None
    year_match = YEAR_RE.search(text) or YEAR_RE.search(aria)
    if year_match:
        try:
            year = int(year_match.group(1))
        except ValueError:
            year = None

    return {
        "kind": kind,
        "title": title,
        "title_key": title_key,
        "year": year,
        "season": season,
        "episode": episode,
        "episode_title": episode_title,
        "status": status,
        "minutes_left": minutes_left,
        "progress": progress,
        "href": href,
    }


JS_FIND_EXACT_TEXT = r"""
(expected) => {
  const wanted = String(expected || "").trim().toUpperCase();
  if (!wanted) return false;
  const visible = (el) => {
    const style = window.getComputedStyle(el);
    if (style.display === "none" || style.visibility === "hidden" || Number(style.opacity) === 0) return false;
    const rect = el.getBoundingClientRect();
    return rect.width > 0 && rect.height > 0;
  };
  const nodes = document.querySelectorAll("body *");
  for (const el of nodes) {
    if (el.children.length > 2) continue;
    if (!visible(el)) continue;
    const text = (el.innerText || el.textContent || "").trim().toUpperCase();
    if (text === wanted) return true;
    const aria = (el.getAttribute("aria-label") || "").trim().toUpperCase();
    if (aria === wanted) return true;
  }
  return false;
}
"""

JS_AUTH_STATE = r"""
() => {
  const visible = (el) => {
    const style = window.getComputedStyle(el);
    if (style.display === "none" || style.visibility === "hidden" || Number(style.opacity) === 0) return false;
    const rect = el.getBoundingClientRect();
    return rect.width > 0 && rect.height > 0;
  };
  const hasPassword = Array.from(document.querySelectorAll('input[type="password"]')).some(visible);
  const body = (document.body && (document.body.innerText || document.body.textContent)) || "";
  return {
    url: String(location.href || ""),
    hasPassword,
    bodyText: body.slice(0, 12000),
  };
}
"""

JS_CLICK_PROFILE = r"""
() => {
  const visible = (el) => {
    const style = window.getComputedStyle(el);
    if (style.display === "none" || style.visibility === "hidden" || Number(style.opacity) === 0) return false;
    const rect = el.getBoundingClientRect();
    return rect.width > 0 && rect.height > 0;
  };
  const selectors = [
    'button[aria-label*="profile" i]',
    '[role="button"][aria-label*="profile" i]',
    'button[aria-label*="account" i]',
    '[data-testid*="profile" i]',
    '[data-testid*="avatar" i]',
    'header img[alt*="profile" i]',
  ];
  for (const selector of selectors) {
    for (const el of document.querySelectorAll(selector)) {
      if (!visible(el)) continue;
      el.click();
      return true;
    }
  }
  return false;
}
"""

JS_EXTRACT_KEEP_WATCHING = r"""
() => {
  const clean = (value) => String(value || "").replace(/\u00a0/g, " ").replace(/\s+/g, " ").trim();
  const visible = (el) => {
    if (!el) return false;
    const style = window.getComputedStyle(el);
    if (style.display === "none" || style.visibility === "hidden" || Number(style.opacity) === 0) return false;
    const rect = el.getBoundingClientRect();
    return rect.width > 0 && rect.height > 0;
  };
  const isCardHref = (href) => /\/shows\/|\/movies\/|\/video\//i.test(String(href || ""));
  const cardTextSignal = (text) => /(\d+\s*(?:h|hr|hour|m|min|minute)s?\s*(?:left|remaining)\b)|(\bnext\s+episode\b)|(\bS\d{1,2}\s*[:\-–—]?\s*E\d{1,3}\b)|(\bSeason\s+\d{1,2}\b.*\bEpisode\s+\d{1,3}\b)/i.test(text || "");
  const distinctCardHrefs = (node) => {
    const set = new Set();
    if (!node) return set;
    const anchors = [node, ...node.querySelectorAll("a[href]")];
    for (const a of anchors) {
      if (a.tagName !== "A") continue;
      if (!visible(a)) continue;
      const href = a.href || a.getAttribute("href") || "";
      if (!isCardHref(href)) continue;
      set.add(href.split("#")[0].split("?")[0]);
    }
    return set;
  };
  const ancestorWithCards = (heading) => {
    let node = heading;
    for (let i = 0; i < 7 && node; i++, node = node.parentElement) {
      if (distinctCardHrefs(node).size > 0) return node;
    }
    return null;
  };
  const exactHeadings = [];
  const headingNodes = document.querySelectorAll('h1,h2,h3,h4,h5,h6,[role="heading"],div,span,p,button,a');
  for (const el of headingNodes) {
    if (!visible(el)) continue;
    const text = clean(el.innerText || el.textContent);
    if (text.toLowerCase() !== "keep watching") continue;
    if (el.querySelector && el.querySelector("*") && (el.innerText || "").trim().length > 40) continue;
    exactHeadings.push(el);
  }
  if (exactHeadings.length === 0) {
    return {rowFound: false, headingText: "", cards: [], url: String(location.href || "")};
  }
  const tagRank = (el) => {
    if (/^H[1-6]$/.test(el.tagName)) return 0;
    if (el.getAttribute && el.getAttribute("role") === "heading") return 1;
    if (el.tagName === "BUTTON" || el.tagName === "A") return 3;
    return 2;
  };
  exactHeadings.sort((a, b) => tagRank(a) - tagRank(b));
  let chosen = null;
  let section = null;
  for (const heading of exactHeadings) {
    const ancestor = ancestorWithCards(heading);
    if (ancestor) {
      chosen = heading;
      section = ancestor;
      break;
    }
  }
  if (!chosen) {
    chosen = exactHeadings[0];
    section = chosen.parentElement || chosen;
  }

  const progressOf = (card) => {
    const nodes = card.querySelectorAll('[role="progressbar"], progress, [aria-valuenow]');
    for (const el of nodes) {
      const nowRaw = el.getAttribute("aria-valuenow");
      const valueRaw = el.getAttribute("value");
      const now = nowRaw !== null ? nowRaw : valueRaw;
      if (now === null) continue;
      const maxRaw = el.getAttribute("aria-valuemax") || el.getAttribute("max") || "100";
      const value = Number(now);
      const max = Number(maxRaw) || 100;
      if (Number.isFinite(value) && max > 0) {
        return Math.max(0, Math.min(1, value / max));
      }
    }
    const fills = card.querySelectorAll('[class*="progress" i], [class*="fill" i], [data-testid*="progress" i]');
    for (const el of fills) {
      const style = (el.getAttribute("style") || "") + " " + window.getComputedStyle(el).width;
      const pct = String(el.getAttribute("style") || "").match(/width\s*:\s*([\d.]+)%/i);
      if (pct) {
        const value = Number(pct[1]);
        if (Number.isFinite(value) && value >= 0 && value <= 100) return value / 100;
      }
    }
    return null;
  };

  const cards = [];
  const anchors = Array.from(section.querySelectorAll("a[href]")).filter((a) => visible(a) && isCardHref(a.href));
  const groups = new Map();
  for (const anchor of anchors) {
    const href = (anchor.href || "").split("#")[0].split("?")[0];
    if (!groups.has(href)) groups.set(href, []);
    groups.get(href).push(anchor);
  }
  for (const [href, group] of groups.entries()) {
    group.sort((a, b) => ((b.innerText || "").length + (b.querySelector("img[alt]") ? 20 : 0)) - ((a.innerText || "").length + (a.querySelector("img[alt]") ? 20 : 0)));
    const base = group[0];
    let card = base;
    let node = base;
    for (let i = 0; i < 5 && node && node !== section; i++, node = node.parentElement) {
      if (!node || node === section) break;
      if (distinctCardHrefs(node).size > 1) break;
      const text = clean(node.innerText || "");
      if (!text) continue;
      card = node;
      if (cardTextSignal(text)) break;
    }
    if (distinctCardHrefs(card).size > 1) card = base;
    const cardText = (card.innerText || base.innerText || base.textContent || "").trim();
    const image = card.querySelector("img[alt]") || base.querySelector("img[alt]");
    const imgAlt = image ? clean(image.getAttribute("alt")) : "";
    const ariaLabel = clean(base.getAttribute("aria-label") || card.getAttribute("aria-label") || "");
    cards.push({
      href,
      text: cardText,
      img_alt: imgAlt,
      aria_label: ariaLabel,
      progress: progressOf(card),
    });
  }

  if (cards.length === 0) {
    const fallback = Array.from(section.querySelectorAll('[data-testid*="card" i], [class*="card" i], [class*="tile" i], li')).filter(visible);
    const seen = new Set();
    for (const el of fallback.slice(0, 80)) {
      const text = (el.innerText || "").trim();
      if (!text || text.length > 1500 || !cardTextSignal(text)) continue;
      if (seen.has(text)) continue;
      seen.add(text);
      const link = el.querySelector("a[href]");
      const image = el.querySelector("img[alt]");
      cards.push({
        href: link && isCardHref(link.href) ? link.href : "",
        text,
        img_alt: image ? clean(image.getAttribute("alt")) : "",
        aria_label: clean(el.getAttribute("aria-label") || ""),
        progress: progressOf(el),
      });
      if (cards.length >= 60) break;
    }
  }

  return {
    rowFound: true,
    headingText: clean(chosen.innerText || chosen.textContent),
    cards,
    url: String(location.href || ""),
  };
}
"""


def _login_wall(state: dict[str, Any]) -> bool:
    url = str(state.get("url") or "").lower()
    if re.search(r"/(?:login|signin|sign-in|auth)(?:/|$|\?)", url):
        return True
    if state.get("hasPassword"):
        return True
    body = str(state.get("bodyText") or "").lower()
    return any(marker in body for marker in LOGIN_MARKERS)


def _expected_present(page: Any, profile_name: str) -> bool:
    try:
        return bool(page.evaluate(JS_FIND_EXACT_TEXT, profile_name))
    except Exception:
        return False


def verify_profile_and_session(page: Any, profile_name: str) -> None:
    """Verify SRIKANTH is visible. Never submit credentials or solve CAPTCHAs."""
    if _expected_present(page, profile_name):
        return

    # Only open the profile menu; never click a menu item, sign in, or change a profile.
    try:
        clicked = page.evaluate(JS_CLICK_PROFILE)
    except Exception:
        clicked = False
    if clicked:
        try:
            page.wait_for_timeout(800)
        except Exception:
            pass
        if _expected_present(page, profile_name):
            try:
                page.keyboard.press("Escape")
            except Exception:
                pass
            return

    try:
        state = page.evaluate(JS_AUTH_STATE)
    except Exception as exc:
        raise ExtractionError(f"cannot inspect page session: {exc}") from exc
    if _login_wall(state):
        raise SessionExpiredError("Paramount+ shows a sign-in wall; re-login in the remote view")
    raise ProfileMismatchError(
        f"profile label {profile_name!r} is not visible; poll aborted without changes"
    )


def extract_keep_watching(page: Any, cfg: Config) -> ExtractionResult:
    verify_profile_and_session(page, cfg.profile_name)
    try:
        raw = page.evaluate(JS_EXTRACT_KEEP_WATCHING)
    except Exception as exc:
        raise ExtractionError(f"Keep Watching extraction failed: {exc}") from exc
    if not isinstance(raw, dict) or not raw.get("rowFound"):
        raise ExtractionError("Keep Watching row was not found on the Home page")

    cards: list[dict[str, Any]] = []
    warnings: list[str] = []
    for index, raw_card in enumerate(raw.get("cards") or []):
        if not isinstance(raw_card, dict):
            raise ExtractionError(f"Keep Watching card {index + 1} is not readable")
        cards.append(parse_card(raw_card))

    captured_at = iso_now()
    snapshot = {
        "schema": 1,
        "source": cfg.source,
        "profile": cfg.profile_name,
        "captured_at": captured_at,
        "row_found": True,
        "cards": cards,
    }
    return ExtractionResult(snapshot=snapshot, row_found=True, warnings=warnings)
