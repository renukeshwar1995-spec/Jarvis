"""Place detection shared by the knowledge base and the live search: a named place wins over the home location."""
import types

import pytest

from services import places


def _names(text, extra=()):
    return [(p.name, p.kind, p.country) for p in places.detect(text, extra)]


@pytest.mark.parametrize("text,expected", [
    ("Bangalore holiday calendar", [("bengaluru", "city", "IN")]),
    ("holidays in Bengaluru 2026", [("bengaluru", "city", "IN")]),
    ("Gurgaon office timings", [("gurugram", "city", "IN")]),
    ("what is the Madras leave list", [("chennai", "city", "IN")]),
    ("días festivos Ciudad de México", [("mexico city", "city", "MX")]),
    ("new delhi office", [("delhi", "city", "IN")]),
    ("Karnataka holiday list", [("karnataka", "state", "IN")]),
    ("US holidays", [("united states", "country", "US")]),
    ("U.S. holiday list", [("united states", "country", "US")]),
    ("holidays in the USA", [("united states", "country", "US")]),
    ("Bangalore vs US calendar", [("bengaluru", "city", "IN"), ("united states", "country", "US")]),
])
def test_places_named_in_questions(text, expected):
    assert _names(text) == expected


@pytest.mark.parametrize("text", [
    "tell us about leave", "plug in the USB", "is it nice in reading", "how do I stop jarvis", "what are my holidays?",
])
def test_ordinary_words_are_not_places(text):
    assert places.detect(text) == []


def test_mexico_city_is_not_also_counted_as_new_words():
    assert _names("Mexico City vs Mexico holidays") == [("mexico city", "city", "MX"), ("mexico", "country", "MX")]


def test_locations_typed_by_editors_are_recognised():
    assert _names("Whitefield holiday list", extra=("Whitefield",)) == [("whitefield", "other", "")]


def test_spellings_fold_to_one_name():
    assert places.canonical("Bangalore") == places.canonical("BENGALURU") == "bengaluru"
    assert places.fold_text("Holidays in Bangalore!") == " holidays in bengaluru "
    assert places.spellings(places.detect("Gurgaon")[0]) == {"gurugram", "gurgaon"}


def test_home_location_includes_state_from_city_and_postal_codes():
    assert places.home(types.SimpleNamespace(country="IN", city="Chennai", state="TN", work_location="Chennai, TN")) \
        == {"chennai", "tamil nadu"}
    assert places.home(types.SimpleNamespace(country="IN", city="Bangalore", state="KA")) == {"bengaluru", "karnataka"}
    assert places.home(None) == set()


def test_describe_and_search_terms():
    asked = places.detect("Bangalore holiday calendar")
    assert places.describe(asked) == "Bengaluru (also written Bangalore)"
    assert places.search_terms(asked) == {"bengaluru", "bangalore"}
    assert places.search_terms(places.detect("holidays in Mexico City")) == {"mexico", "cdmx"}   # no "city" / "ciudad"
