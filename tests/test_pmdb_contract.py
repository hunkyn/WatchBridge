from __future__ import annotations

import json
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from watchbridge.pmdb import PmdbClient, PmdbError, watched_item_dedupe_key
from watchbridge.util import dedupe_key


def test_dedupe_key_shape():
    assert dedupe_key(123, "tv", 2, 5) == "123:tv:2:5"
    assert dedupe_key(456, "movie") == "456:movie"


def test_watched_item_dedupe_key_parsing():
    assert watched_item_dedupe_key({"tmdb_id": "10", "media_type": "tv", "season": 1, "episode": 3}) == "10:tv:1:3"
    assert watched_item_dedupe_key({"tmdb_id": 11, "media_type": "movie"}) == "11:movie"
    assert watched_item_dedupe_key({"tmdb_id": 12, "media_type": "tv"}) is None
    assert watched_item_dedupe_key({"tmdb_id": "bad", "media_type": "movie"}) is None


@pytest.fixture
def pmdb_server():
    state = {"requests": [], "auth": [], "fail_next_post": False}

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
            state["requests"].append(("GET", parsed.path, query, None))
            state["auth"].append(self.headers.get("Authorization"))
            if self.headers.get("Authorization") != "Bearer pm-test":
                self._json(401, {"error": "bad key"})
                return
            page = int(query.get("page", ["1"])[0])
            if page == 1:
                items = [{"id": "w1", "tmdb_id": 10, "media_type": "tv", "season": 1, "episode": 2}]
            else:
                items = [{"id": "w2", "tmdb_id": 11, "media_type": "movie"}]
            self._json(200, {"items": items, "total": 2, "page": page, "perPage": 500, "totalPages": 2})

        def do_POST(self):  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            query = urllib.parse.parse_qs(parsed.query)
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            state["requests"].append(("POST", parsed.path, query, body))
            state["auth"].append(self.headers.get("Authorization"))
            if self.headers.get("Authorization") != "Bearer pm-test":
                self._json(401, {"error": "bad key"})
                return
            if state["fail_next_post"]:
                state["fail_next_post"] = False
                self._json(503, {"error": "temporarily unavailable"})
                return
            self._json(200, {"success": True, "item": {"id": "w3", **body}})

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", state
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_list_watched_paginates_and_uses_bearer_auth(pmdb_server):
    base_url, state = pmdb_server
    client = PmdbClient(base_url, "pm-test", timeout=5)
    keys = client.list_watched()
    assert keys == {"10:tv:1:2", "11:movie"}
    pages = [req[2]["page"][0] for req in state["requests"]]
    assert pages == ["1", "2"]
    assert all(auth == "Bearer pm-test" for auth in state["auth"])


def test_mark_watched_tv_payload_and_dedupe_query(pmdb_server):
    base_url, state = pmdb_server
    client = PmdbClient(base_url, "pm-test", timeout=5)
    client.mark_watched(
        tmdb_id=10, media_type="tv", season=1, episode=3, watched_at="2027-01-01T18:00:00Z"
    )
    method, path, query, body = state["requests"][-1]
    assert (method, path) == ("POST", "/api/external/watched")
    assert query == {"dedupe": ["true"]}
    assert body == {
        "tmdb_id": 10,
        "media_type": "tv",
        "season": 1,
        "episode": 3,
        "watched_at": "2027-01-01T18:00:00Z",
    }


def test_mark_watched_movie_omits_season_episode(pmdb_server):
    base_url, state = pmdb_server
    client = PmdbClient(base_url, "pm-test", timeout=5)
    client.mark_watched(
        tmdb_id=11, media_type="movie", season=None, episode=None, watched_at="2027-01-01T18:00:00Z"
    )
    _, _, _, body = state["requests"][-1]
    assert body == {"tmdb_id": 11, "media_type": "movie", "watched_at": "2027-01-01T18:00:00Z"}


def test_http_503_is_retryable_and_401_is_not_retryable(pmdb_server):
    base_url, state = pmdb_server
    client = PmdbClient(base_url, "pm-test", timeout=5)
    state["fail_next_post"] = True
    with pytest.raises(PmdbError) as retryable:
        client.mark_watched(tmdb_id=10, media_type="tv", season=1, episode=3, watched_at="2027-01-01T18:00:00Z")
    assert retryable.value.status == 503
    assert retryable.value.retryable is True

    bad_client = PmdbClient(base_url, "pm-wrong", timeout=5)
    with pytest.raises(PmdbError) as auth_error:
        bad_client.mark_watched(tmdb_id=10, media_type="tv", season=1, episode=3, watched_at="2027-01-01T18:00:00Z")
    assert auth_error.value.status == 401
    assert auth_error.value.retryable is False
