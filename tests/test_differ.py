from __future__ import annotations

from conftest import load_fixture
from watchbridge.differ import (
    DifferSettings,
    Observation,
    check_extraction_collapse,
    diff_observations,
    observations_from_snapshot,
)


def run_fixture(name: str, **settings_kwargs):
    data = load_fixture(name)
    previous_list = observations_from_snapshot(data["previous"])
    current = observations_from_snapshot(data["current"])
    previous = {obs.key: obs for obs in previous_list}
    return diff_observations(
        previous,
        current,
        data["current"]["captured_at"],
        season_counts=data.get("season_counts"),
        settings=DifferSettings(source="paramountplus", **settings_kwargs),
    ), data


def test_episode_advance_marks_range_excluding_new_point():
    result, data = run_fixture("advance.json")
    assert [(event.season, event.episode) for event in result.events] == [(1, 1), (1, 2), (1, 3)]
    assert all(event.watched_at == data["current"]["captured_at"] for event in result.events)
    assert all(event.reason == "episode_advance" for event in result.events)
    assert result.reviews == []


def test_next_episode_flip_marks_previous_episode():
    result, _ = run_fixture("next_episode_flip.json")
    assert len(result.events) == 1
    event = result.events[0]
    assert (event.season, event.episode) == (1, 1)
    assert event.reason == "next_episode_flip"
    assert event.episode_title == "Pilot"
    assert result.reviews == []


def test_binge_over_cap_goes_to_review_not_auto_write():
    result, _ = run_fixture("binge.json")
    assert result.events == []
    assert len(result.reviews) == 1
    review = result.reviews[0]
    assert review.kind == "binge_cap"
    assert review.details["episode_count"] == 14
    assert review.details["limit"] == 10


def test_ten_episode_advance_is_still_auto_write():
    previous = {
        "show:ten-show": Observation(
            kind="show", title="Ten Show", title_key="ten-show", season=1, episode=1,
            status="in_progress", minutes_left=20,
        )
    }
    current = [
        Observation(
            kind="show", title="Ten Show", title_key="ten-show", season=1, episode=11,
            status="in_progress", minutes_left=20,
        )
    ]
    result = diff_observations(previous, current, "2027-01-02T00:00:00Z")
    assert [(e.season, e.episode) for e in result.events] == [(1, n) for n in range(1, 11)]
    assert result.reviews == []


def test_backward_jump_reviews_and_never_unmarks():
    result, _ = run_fixture("backward_jump.json")
    assert result.events == []
    assert len(result.reviews) == 1
    review = result.reviews[0]
    assert review.kind == "backward_jump"
    assert review.details["previous"]["episode"] == 5
    assert review.details["current"]["episode"] == 2


def test_disappearance_with_lots_left_reviews_only():
    result, _ = run_fixture("disappearance.json")
    assert result.events == []
    assert len(result.reviews) == 1
    assert result.reviews[0].kind == "disappeared_with_lots_left"
    assert result.reviews[0].details["minutes_left"] == 30


def test_movie_near_end_disappeared_marks_only_near_end_movie():
    result, _ = run_fixture("movie_near_end.json")
    assert len(result.events) == 1
    event = result.events[0]
    assert event.kind == "movie"
    assert event.title == "Nearly Done Movie"
    assert event.reason == "movie_near_end_disappeared"
    assert len(result.reviews) == 1
    review = result.reviews[0]
    assert review.kind == "disappeared_with_lots_left"
    assert review.title == "Still Early Movie"


def test_extraction_collapse_guard_uses_fixture_counts():
    data = load_fixture("extraction_collapse.json")
    previous_count = len(data["previous"]["cards"])
    current_count = len(data["current"]["cards"])
    assert previous_count == 15
    assert current_count == 0
    error = check_extraction_collapse(
        previous_count,
        current_count,
        data["current"]["row_found"],
    )
    assert error is not None
    assert "collapsed from 15 to 0" in error


def test_collapse_guard_distinguishes_missing_row_and_plausible_drop():
    assert "not found" in (check_extraction_collapse(15, 15, False) or "")
    assert check_extraction_collapse(15, 10, True) is None
    assert check_extraction_collapse(0, 0, True) is None
    assert check_extraction_collapse(3, 0, True) is None


def test_minutes_left_decrease_alone_is_silent():
    previous = {
        "show:quiet-show": Observation(
            kind="show", title="Quiet Show", title_key="quiet-show", season=1, episode=2,
            status="in_progress", minutes_left=20,
        )
    }
    current = [
        Observation(
            kind="show", title="Quiet Show", title_key="quiet-show", season=1, episode=2,
            status="in_progress", minutes_left=11,
        )
    ]
    result = diff_observations(previous, current, "2027-01-01T18:00:00Z")
    assert result.events == []
    assert result.reviews == []


def test_next_episode_unchanged_is_silent():
    previous = {
        "show:waiting": Observation(
            kind="show", title="Waiting", title_key="waiting", season=1, episode=2,
            status="next_episode",
        )
    }
    current = [
        Observation(
            kind="show", title="Waiting", title_key="waiting", season=1, episode=2,
            status="next_episode",
        )
    ]
    result = diff_observations(previous, current, "2027-01-01T18:00:00Z")
    assert result.events == []
    assert result.reviews == []


def test_new_show_mid_season_is_baseline_only_and_no_events():
    previous = {}
    current = [
        Observation(
            kind="show", title="New Midseason", title_key="new-midseason", season=2, episode=3,
            status="in_progress", minutes_left=20,
        )
    ]
    result = diff_observations(previous, current, "2027-01-01T18:00:00Z")
    assert result.events == []
    assert len(result.reviews) == 1
    assert result.reviews[0].kind == "new_show_mid_season"
    assert result.reviews[0].details["episode"] == 3


def test_new_show_at_s1e1_has_no_event_or_review():
    current = [
        Observation(
            kind="show", title="Fresh Show", title_key="fresh-show", season=1, episode=1,
            status="in_progress", minutes_left=20,
        )
    ]
    result = diff_observations({}, current, "2027-01-01T18:00:00Z")
    assert result.events == []
    assert result.reviews == []


def test_cross_season_advance_uses_episode_counts():
    result, _ = run_fixture("cross_season.json")
    assert [(event.season, event.episode) for event in result.events] == [(1, 9), (1, 10), (2, 1)]
    assert result.reviews == []


def test_cross_season_advance_without_counts_is_review_only():
    data = load_fixture("cross_season.json")
    previous = {obs.key: obs for obs in observations_from_snapshot(data["previous"])}
    current = observations_from_snapshot(data["current"])
    result = diff_observations(previous, current, data["current"]["captured_at"], season_counts=None)
    assert result.events == []
    assert len(result.reviews) == 1
    assert result.reviews[0].kind == "episode_counts_unknown"
