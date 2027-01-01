from __future__ import annotations

import json
import threading
import urllib.parse
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from watchbridge.config import Config
from watchbridge.db import connect, load_observed, status_snapshot
from watchbridge.extractor import ExtractionResult, SessionExpiredError
from watchbridge.pipeline import run_poll


def snapshot(cards: list[dict[str, Any]], at: str) -> dict[str, Any]:
    return {
        "schema": 1,
        "source": "paramountplus",
        "profile": "SRIKANTH",
        "captured_at": at,
        "row_found": True,
        "cards": cards,
    }


def show_card(title: str, season: int, episode: int, minutes_left: int = 20) -> dict[str, Any]:
    return {
        "kind": "show",
        "title": title,
        "season": season,
        "episode": episode,
        "status": "in_progress",
        "minutes_left": minutes_left,
        "progress": 0.5,
    }


class FakeBrowser:
    def __init__(self):
        self.items: list[Any] = []

    def add(self, item: Any) -> None:
        self.items.append(item)

    def capture(self) -> ExtractionResult:
        item = self.items.pop(0)
        if isinstance(item, Exception):
            raise item
        return ExtractionResult(snapshot=item, row_found=True)


@pytest.fixture
def fake_services():
    state = {
        "tmdb_requests": [],
        "pmdb_requests": [],
        "watched": [],
        "fail_next_post": False,
    }

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
            return

        def _json(self, status, payload):
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            query = urllib.parse.parse_qs(parsed.query)
            if parsed.path.startswith("/api/external/watched"):
                state["pmdb_requests"].append(("GET", parsed.path, query, None))
                self._json(
                    200,
                    {
                        "items": list(state["watched"]),
                        "total": len(state["watched"]),
                        "page": 1,
                        "perPage": 500,
                        "totalPages": 1 if state["watched"] else 0,
                    },
                )
                return
            state["tmdb_requests"].append(("GET", parsed.path, query, None))
            if parsed.path == "/search/tv":
                self._json(
                    200,
                    {
                        "results": [
                            {
                                "id": 100,
                                "name": "Example Show",
                                "original_name": "Example Show",
                                "first_air_date": "2020-01-01",
                            }
                        ]
                    },
                )
                return
            if parsed.path == "/tv/100":
                self._json(
                    200,
                    {
                        "name": "Example Show",
                        "first_air_date": "2020-01-01",
                        "seasons": [
                            {"season_number": 1, "episode_count": 10},
                            {"season_number": 2, "episode_count": 8},
                        ],
                    },
                )
                return
            if parsed.path == "/search/movie":
                self._json(
                    200,
                    {"results": [{"id": 200, "title": "Example Movie", "release_date": "2021-01-01"}]},
                )
                return
            if parsed.path == "/movie/200":
                self._json(200, {"title": "Example Movie", "release_date": "2021-01-01"})
                return
            self._json(404, {"error": "not found"})

        def do_POST(self):  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            query = urllib.parse.parse_qs(parsed.query)
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            state["pmdb_requests"].append(("POST", parsed.path, query, body))
            if state["fail_next_post"]:
                state["fail_next_post"] = False
                self._json(503, {"error": "unavailable"})
                return
            body["id"] = f"play-{len(state['watched']) + 1}"
            state["watched"].append(body)
            self._json(200, {"success": True, "item": body})

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        yield base, state
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def make_config(tmp_path, base: str, dry_run: bool = True) -> Config:
    return Config(
        data_dir=tmp_path / "data",
        profile_dir=tmp_path / "profile",
        dry_run=dry_run,
        pmdb_base_url=base,
        pmdb_api_key="pm-test",
        tmdb_base_url=base,
        tmdb_api_key="tmdb-test",
        settle_seconds=0,
    )


def test_baseline_then_dry_run_then_live_and_retry(tmp_path, fake_services):
    base, state = fake_services
    cfg = make_config(tmp_path, base, dry_run=True)
    browser = FakeBrowser()

    # 1. Baseline: no TMDB call, no inference, no PMDB call.
    browser.add(snapshot([show_card("Example Show", 1, 1)], "2027-01-01T00:00:00Z"))
    first = run_poll(cfg, browser, trigger="manual")
    assert first["outcome"] == "baseline"
    assert first["baseline"] is True
    assert first["cards"] == 1
    assert first["dry_writes"] == []
    assert state["tmdb_requests"] == []
    assert state["pmdb_requests"] == []
    assert cfg.db_path.exists()
    assert len(list(cfg.snapshot_dir.glob("*.json"))) == 1

    # 2. Advance S1E1 -> S1E3: dry-run reports S1E1 and S1E2, writes nothing.
    browser.add(snapshot([show_card("Example Show", 1, 3)], "2027-01-01T06:00:00Z"))
    second = run_poll(cfg, browser, trigger="manual")
    assert second["outcome"] == "ok"
    assert [(w["season"], w["episode"]) for w in second["dry_writes"]] == [(1, 1), (1, 2)]
    assert all(w["tmdb_id"] == 100 for w in second["dry_writes"])
    assert state["watched"] == []
    assert not [r for r in state["pmdb_requests"] if r[0] == "POST"]

    # 3. Same snapshot again: silent, no new events.
    browser.add(snapshot([show_card("Example Show", 1, 3)], "2027-01-01T12:00:00Z"))
    third = run_poll(cfg, browser, trigger="manual")
    assert third["outcome"] == "ok"
    assert third["dry_writes"] == []
    assert third["reviews"] == []
    assert third["important"] is False

    # 4. Flip to live. S1E3 -> S1E4 marks only S1E3; dry-run events are not replayed.
    live_cfg = replace(cfg, dry_run=False)
    browser.add(snapshot([show_card("Example Show", 1, 4)], "2027-01-01T18:00:00Z"))
    fourth = run_poll(live_cfg, browser, trigger="manual")
    assert fourth["outcome"] == "ok"
    assert len(fourth["live_writes"]) == 1
    assert (fourth["live_writes"][0]["season"], fourth["live_writes"][0]["episode"]) == (1, 3)
    assert state["watched"][0]["episode"] == 3
    assert len(state["watched"]) == 1

    # 5. PMDB write fails: queue it. Next poll retries and succeeds without a new watch event.
    browser.add(snapshot([show_card("Example Show", 1, 5)], "2027-01-02T00:00:00Z"))
    state["fail_next_post"] = True
    fifth = run_poll(live_cfg, browser, trigger="manual")
    assert fifth["outcome"] == "write_error"
    assert fifth["live_writes"] == []
    assert fifth["failures"]
    conn = connect(live_cfg.db_path)
    try:
        assert status_snapshot(conn)["pending_writes"] == 1
    finally:
        conn.close()

    browser.add(snapshot([show_card("Example Show", 1, 5)], "2027-01-02T06:00:00Z"))
    sixth = run_poll(live_cfg, browser, trigger="manual")
    assert sixth["outcome"] == "ok"
    assert len(sixth["live_writes"]) == 1
    assert (sixth["live_writes"][0]["season"], sixth["live_writes"][0]["episode"]) == (1, 4)
    assert len(state["watched"]) == 2
    assert [item["episode"] for item in state["watched"]] == [3, 4]

    # 6. Backward jump: review only, no un-mark, no repeat next poll.
    browser.add(snapshot([show_card("Example Show", 1, 2)], "2027-01-02T12:00:00Z"))
    seventh = run_poll(live_cfg, browser, trigger="manual")
    assert seventh["outcome"] == "ok"
    assert seventh["live_writes"] == []
    assert [item["kind"] for item in seventh["reviews"]] == ["backward_jump"]
    assert state["watched"] and len(state["watched"]) == 2

    browser.add(snapshot([show_card("Example Show", 1, 2)], "2027-01-02T18:00:00Z"))
    eighth = run_poll(live_cfg, browser, trigger="manual")
    assert eighth["outcome"] == "ok"
    assert eighth["reviews"] == []
    assert eighth["live_writes"] == []
    assert eighth["important"] is False


def test_movie_near_end_is_written_live(tmp_path, fake_services):
    base, state = fake_services
    cfg = make_config(tmp_path, base, dry_run=False)
    browser = FakeBrowser()
    movie = {
        "kind": "movie",
        "title": "Example Movie",
        "status": "in_progress",
        "minutes_left": 4,
        "progress": 0.95,
    }
    browser.add(snapshot([movie], "2027-01-01T00:00:00Z"))
    assert run_poll(cfg, browser, trigger="manual")["outcome"] == "baseline"
    browser.add(snapshot([], "2027-01-01T06:00:00Z"))
    report = run_poll(cfg, browser, trigger="manual")
    assert report["outcome"] == "ok"
    assert len(report["live_writes"]) == 1
    assert state["watched"][0]["media_type"] == "movie"
    assert state["watched"][0]["tmdb_id"] == 200
    assert "season" not in state["watched"][0]
    assert "episode" not in state["watched"][0]


def test_session_wall_pauses_and_manual_poll_clears_it(tmp_path, fake_services):
    base, _ = fake_services
    cfg = make_config(tmp_path, base, dry_run=True)
    browser = FakeBrowser()
    browser.add(snapshot([show_card("Example Show", 1, 1)], "2027-01-01T00:00:00Z"))
    assert run_poll(cfg, browser, trigger="manual")["outcome"] == "baseline"

    conn = connect(cfg.db_path)
    try:
        before = load_observed(conn)
    finally:
        conn.close()

    browser.add(SessionExpiredError("sign-in wall"))
    failed = run_poll(cfg, browser, trigger="schedule")
    assert failed["outcome"] == "session_expired"
    conn = connect(cfg.db_path)
    try:
        assert status_snapshot(conn)["paused_reason"] == "needs_relogin"
        assert load_observed(conn) == before
    finally:
        conn.close()

    skipped = run_poll(cfg, browser, trigger="schedule")
    assert skipped["outcome"] == "paused"

    browser.add(snapshot([show_card("Example Show", 1, 1)], "2027-01-01T12:00:00Z"))
    recovered = run_poll(cfg, browser, trigger="manual")
    assert recovered["outcome"] == "ok"
    conn = connect(cfg.db_path)
    try:
        assert status_snapshot(conn)["paused_reason"] is None
    finally:
        conn.close()
