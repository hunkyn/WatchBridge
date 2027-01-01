from __future__ import annotations

from watchbridge.resolver import TmdbResolver


class FakeResolver(TmdbResolver):
    def __init__(self, search_results, details):
        self.search_results = search_results
        self.details = details

    @property
    def configured(self) -> bool:
        return True

    def _get(self, path, params=None):
        if path.startswith("/search/"):
            return {"results": self.search_results}
        if path.startswith("/tv/") or path.startswith("/movie/"):
            tmdb_id = int(path.rsplit("/", 1)[-1])
            return self.details[tmdb_id]
        raise AssertionError(path)


def office_search():
    return [
        {"id": 100, "name": "The Office", "original_name": "The Office", "first_air_date": "2001-07-09"},
        {"id": 200, "name": "The Office", "original_name": "The Office", "first_air_date": "2005-03-24"},
    ]


def office_details():
    return {
        100: {"name": "The Office", "first_air_date": "2001-07-09", "seasons": [{"season_number": 1, "episode_count": 6}]},
        200: {"name": "The Office", "first_air_date": "2005-03-24", "seasons": [{"season_number": 1, "episode_count": 6}, {"season_number": 2, "episode_count": 22}]},
    }


def test_same_title_without_year_is_ambiguous():
    resolver = FakeResolver(office_search(), office_details())
    resolution = resolver.resolve("The Office", "show", None)
    assert resolution.status == "ambiguous"
    assert {candidate.tmdb_id for candidate in resolution.candidates} == {100, 200}


def test_same_title_with_year_resolves_and_loads_season_counts():
    resolver = FakeResolver(office_search(), office_details())
    resolution = resolver.resolve("The Office", "show", 2005)
    assert resolution.status == "resolved"
    assert resolution.resolved is not None
    assert resolution.resolved.tmdb_id == 200
    assert resolution.resolved.seasons == {"1": 6, "2": 22}


def test_year_mismatch_does_not_auto_pick():
    resolver = FakeResolver(office_search(), office_details())
    resolution = resolver.resolve("The Office", "show", 1999)
    assert resolution.status == "ambiguous"


def test_unique_exact_title_resolves_without_year():
    resolver = FakeResolver(
        [{"id": 55, "name": "Unique Show", "original_name": "Unique Show", "first_air_date": "2020-01-01"}],
        {55: {"name": "Unique Show", "first_air_date": "2020-01-01", "seasons": [{"season_number": 1, "episode_count": 8}]}},
    )
    resolution = resolver.resolve("Unique Show", "show", None)
    assert resolution.status == "resolved"
    assert resolution.resolved.tmdb_id == 55


def test_no_exact_title_is_unmatched():
    resolver = FakeResolver(
        [{"id": 55, "name": "Different Show", "original_name": "Different Show", "first_air_date": "2020-01-01"}],
        {},
    )
    resolution = resolver.resolve("Unique Show", "show", None)
    assert resolution.status == "unmatched"
