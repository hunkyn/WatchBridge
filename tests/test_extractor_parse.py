from __future__ import annotations

import pytest

from watchbridge.extractor import ExtractionError, parse_card


def test_show_card_with_minutes_left():
    card = parse_card(
        {
            "href": "https://www.paramountplus.com/shows/video/abc123",
            "text": "1923\nS1 E2\nThe War Has Come Home\n12m left",
            "img_alt": "1923",
            "aria_label": "",
            "progress": 0.55,
        }
    )
    assert card["kind"] == "show"
    assert card["title"] == "1923"
    assert card["season"] == 1
    assert card["episode"] == 2
    assert card["status"] == "in_progress"
    assert card["minutes_left"] == 12
    assert card["progress"] == 0.55
    assert card["episode_title"] == "The War Has Come Home"


def test_show_card_next_episode():
    card = parse_card(
        {
            "href": "https://www.paramountplus.com/shows/video/abc123",
            "text": "1923\nS1:E3\nNext Episode",
            "img_alt": "1923",
        }
    )
    assert card["status"] == "next_episode"
    assert (card["season"], card["episode"]) == (1, 3)
    assert card["minutes_left"] is None


def test_movie_card_minutes_left_and_hours():
    card = parse_card(
        {
            "href": "https://www.paramountplus.com/movies/video/movie1",
            "text": "A Long Movie\n1h 5m left",
            "img_alt": "A Long Movie",
            "progress": 0.9,
        }
    )
    assert card["kind"] == "movie"
    assert card["title"] == "A Long Movie"
    assert card["season"] is None and card["episode"] is None
    assert card["minutes_left"] == 65
    assert card["status"] == "in_progress"


def test_season_episode_words_and_title_without_alt():
    card = parse_card(
        {
            "href": "https://www.paramountplus.com/shows/video/xyz",
            "text": "NCIS: Sydney\nSeason 2, Episode 4\n8m left",
            "img_alt": "",
        }
    )
    assert card["title"] == "NCIS: Sydney"
    assert (card["season"], card["episode"]) == (2, 4)
    assert card["minutes_left"] == 8


def test_show_without_season_episode_fails_safely():
    with pytest.raises(ExtractionError):
        parse_card(
            {
                "href": "https://www.paramountplus.com/shows/video/xyz",
                "text": "Broken Show\nNext Episode",
                "img_alt": "Broken Show",
            }
        )


def test_card_with_no_readable_text_fails():
    with pytest.raises(ExtractionError):
        parse_card({"href": "", "text": "", "img_alt": ""})
