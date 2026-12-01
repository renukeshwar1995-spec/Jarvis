"""Which place is a question about? Shared by the curated knowledge base and the live Microsoft 365 search.

Rule: a question that NAMES a place is about that place ("Bangalore holiday calendar" from a Chennai associate means
Bengaluru). Only when no place is named does the associate's own base location apply ("what are my holidays?").

Spelling variants (Bangalore / Bengaluru, Gurgaon / Gurugram, Bombay / Mumbai ...) fold to one canonical name, so an
entry or document written one way matches a question written the other way.

The city list is for RECOGNISING place names only - it doesn't claim the company has an office in any of them. Names that
are also common words or people's names (Nice, Reading, Rogers, San Jose ...) are left out on purpose: knowledge-base
entries add their own locations at runtime via ``extra``.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

# canonical state -> (ISO country, other spellings, postal codes used in directory profiles - matched on profiles only)
STATES: dict[str, tuple[str, tuple[str, ...], tuple[str, ...]]] = {
    "karnataka": ("IN", (), ("KA",)), "tamil nadu": ("IN", ("tamilnadu",), ("TN",)),
    "telangana": ("IN", (), ("TG", "TS")), "haryana": ("IN", (), ("HR",)), "maharashtra": ("IN", (), ("MH",)),
    "west bengal": ("IN", (), ("WB",)), "kerala": ("IN", (), ("KL",)), "gujarat": ("IN", (), ("GJ",)),
    "uttar pradesh": ("IN", (), ("UP",)), "andhra pradesh": ("IN", (), ("AP",)),
    "arkansas": ("US", (), ("AR",)), "california": ("US", (), ("CA",)), "texas": ("US", (), ("TX",)),
    "new jersey": ("US", (), ("NJ",)), "virginia": ("US", (), ("VA",)),
}

# canonical city -> (ISO country, canonical state or "", other spellings)
CITIES: dict[str, tuple[str, str, tuple[str, ...]]] = {
    # India
    "bengaluru": ("IN", "karnataka", ("bangalore",)), "mysuru": ("IN", "karnataka", ("mysore",)),
    "chennai": ("IN", "tamil nadu", ("madras",)), "coimbatore": ("IN", "tamil nadu", ()),
    "hyderabad": ("IN", "telangana", ("secunderabad",)), "gurugram": ("IN", "haryana", ("gurgaon",)),
    "mumbai": ("IN", "maharashtra", ("bombay",)), "pune": ("IN", "maharashtra", ("poona",)),
    "delhi": ("IN", "", ("new delhi",)), "noida": ("IN", "uttar pradesh", ()),
    "kolkata": ("IN", "west bengal", ("calcutta",)), "kochi": ("IN", "kerala", ("cochin",)),
    "thiruvananthapuram": ("IN", "kerala", ("trivandrum",)), "ahmedabad": ("IN", "gujarat", ()),
    "vadodara": ("IN", "gujarat", ("baroda",)), "visakhapatnam": ("IN", "andhra pradesh", ("vizag",)),
    "jaipur": ("IN", "", ()), "chandigarh": ("IN", "", ()), "puducherry": ("IN", "", ("pondicherry",)),
    # United States
    "bentonville": ("US", "arkansas", ()), "fayetteville": ("US", "arkansas", ()), "springdale": ("US", "arkansas", ()),
    "sunnyvale": ("US", "california", ()), "san bruno": ("US", "california", ()),
    "san francisco": ("US", "california", ()), "los angeles": ("US", "california", ()),
    "dallas": ("US", "texas", ()), "austin": ("US", "texas", ()), "plano": ("US", "texas", ()),
    "hoboken": ("US", "new jersey", ()), "reston": ("US", "virginia", ()),
    "new york": ("US", "", ("new york city", "nyc")), "chicago": ("US", "", ()), "seattle": ("US", "", ()),
    "atlanta": ("US", "", ()), "boston": ("US", "", ()),
    # Mexico, Canada, Central / South America
    "mexico city": ("MX", "", ("ciudad de mexico", "cdmx")), "monterrey": ("MX", "", ()),
    "guadalajara": ("MX", "", ()), "toronto": ("CA", "", ()), "mississauga": ("CA", "", ()),
    "vancouver": ("CA", "", ()), "montreal": ("CA", "", ()), "guatemala city": ("GT", "", ("ciudad de guatemala",)),
    "san salvador": ("SV", "", ()), "tegucigalpa": ("HN", "", ()), "managua": ("NI", "", ()),
    "santiago": ("CL", "", ()),
    # China, Africa, Europe
    "shenzhen": ("CN", "", ()), "shanghai": ("CN", "", ()), "beijing": ("CN", "", ("peking",)),
    "guangzhou": ("CN", "", ()), "chengdu": ("CN", "", ()), "johannesburg": ("ZA", "", ()),
    "cape town": ("ZA", "", ()), "london": ("GB", "", ()),
}

# ISO country -> names recognised in questions ("us" is deliberately absent: "tell us", "for us").
COUNTRIES: dict[str, tuple[str, ...]] = {
    "IN": ("india",), "US": ("united states", "united states of america", "usa"), "MX": ("mexico",),
    "CA": ("canada",), "GB": ("united kingdom", "uk", "england"), "CL": ("chile",), "CN": ("china",),
    "CR": ("costa rica",), "GT": ("guatemala",), "HN": ("honduras",), "SV": ("el salvador",),
    "NI": ("nicaragua",), "ZA": ("south africa",), "CO": ("colombia",), "PE": ("peru",), "SG": ("singapore",),
    "PH": ("philippines",), "JP": ("japan",), "BR": ("brazil",), "AR": ("argentina",),
}

_SEARCH_NOISE = {"city", "new", "san", "los", "de", "the", "of", "cape", "ciudad"}   # never boosted on their own
# Capitalised "US" / "U.S." / "USA" is the country; lowercase "us" ("tell us") is not, so it's matched case-sensitively.
_US_RE = re.compile(r"(?<![A-Za-z.])U\.?S\.?(?:A\.?)?(?![A-Za-z])")


@dataclass(frozen=True)
class Place:
    name: str            # canonical, lowercase: "bengaluru", "tamil nadu", "india"
    kind: str            # "city" | "state" | "country" | "other" (a location typed into a knowledge-base entry)
    country: str = ""    # ISO-2 when known
    state: str = ""      # canonical state of a city, when known

    def names(self) -> set[str]:
        """Names a scope can match on: the place itself, and a city's state."""
        return {self.name} | ({self.state} if self.state else set())

    def label(self) -> str:
        if self.kind == "country":
            return next((n for n in COUNTRIES.get(self.country, ()) if len(n) > 3), self.name).title()
        alts = [a for a in _ALIASES_OF.get(self.name, ()) if a not in ("nyc", "cdmx")]
        return self.name.title() + (f" (also written {alts[0].title()})" if alts else "")


def normalize(text: str | None) -> str:
    """Lowercase, accents removed, words separated by single spaces: 'Ciudad de México!' -> 'ciudad de mexico'."""
    s = unicodedata.normalize("NFKD", (text or "").lower())
    s = "".join(c for c in s if not unicodedata.combining(c))
    return " ".join(re.findall(r"[^\W_]+", s))


_ALIASES_OF: dict[str, tuple[str, ...]] = {**{c: v[2] for c, v in CITIES.items()}, **{s: v[1] for s, v in STATES.items()}}
_CANON: dict[str, str] = {a: c for c, aliases in _ALIASES_OF.items() for a in aliases}
_FOLD = sorted(_CANON.items(), key=lambda kv: -len(kv[0]))            # longest first: "new york city" before others
_SINGLE = {a: c for a, c in _CANON.items() if " " not in a}


def canonical(name: str | None) -> str:
    n = normalize(name)
    return _CANON.get(n, n)


def fold_word(word: str) -> str:
    """'bangalore' -> 'bengaluru' (single-word spellings only)."""
    return _SINGLE.get(word, word)


def fold_text(text: str | None) -> str:
    """normalize() with every known spelling replaced by its canonical name, padded with spaces for ' x ' matching."""
    s = f" {normalize(text)} "
    for alias, canon in _FOLD:
        if f" {alias} " in s:
            s = s.replace(f" {alias} ", f" {canon} ")
    return s


def spellings(place: Place) -> set[str]:
    """Every way the place is written (for searching documents that use the other spelling)."""
    if place.kind == "country":
        return set(COUNTRIES.get(place.country, ())) or {place.name}
    return {place.name, *_ALIASES_OF.get(place.name, ())}


def _patterns(extra: tuple[str, ...]) -> list[tuple[str, Place]]:
    pats = [(c, Place(c, "city", v[0], v[1])) for c, v in CITIES.items()]
    pats += [(s, Place(s, "state", v[0])) for s, v in STATES.items()]
    pats += [(n, Place(names[0], "country", iso)) for iso, names in COUNTRIES.items() for n in names]
    known = {p for p, _ in pats}
    pats += [(c, Place(c, "other")) for c in (canonical(x) for x in extra) if c and c not in known]
    return sorted(pats, key=lambda t: -len(t[0]))


_BUILTIN = _patterns(())


def detect(text: str | None, extra: tuple[str, ...] = ()) -> list[Place]:
    """Places named in the text, longest names first ('mexico city' wins over 'mexico'). Each place once."""
    s = fold_text(text)
    out: list[Place] = []
    for pattern, place in (_patterns(tuple(extra)) if extra else _BUILTIN):
        if f" {pattern} " in s:
            s = s.replace(f" {pattern} ", " | ")                         # don't match the same words twice
            if place not in out:
                out.append(place)
    us = Place(COUNTRIES["US"][0], "country", "US")
    if us not in out and _US_RE.search(text or ""):
        out.append(us)
    return out


def countries_of(places: list[Place]) -> set[str]:
    return {p.country for p in places if p.country}


def home(profile) -> set[str]:
    """Canonical names of the associate's own base location (city, state, and places in work_location)."""
    if profile is None:
        return set()
    country = (getattr(profile, "country", None) or "").upper()
    out = set()
    for field in ("city", "state"):
        raw = (getattr(profile, field, None) or "").strip()
        if not raw:
            continue
        state_from_code = next((s for s, v in STATES.items() if v[0] == country and raw.upper() in v[2]), None)
        out.add(state_from_code or canonical(raw))
    for p in detect(getattr(profile, "work_location", None) or ""):
        if p.kind != "country":
            out |= p.names()
    city = canonical(getattr(profile, "city", None))
    if city in CITIES and CITIES[city][1]:
        out.add(CITIES[city][1])
    return {x for x in out if x}


def describe(places: list[Place]) -> str:
    """'Bengaluru (also written Bangalore), India' - for prompts."""
    return ", ".join(dict.fromkeys(p.label() for p in places))


def search_terms(places: list[Place]) -> set[str]:
    """Words to rank documents by for these places (all spellings, minus filler like 'city' / 'new')."""
    return {w for p in places for name in spellings(p) for w in name.split() if len(w) > 2 and w not in _SEARCH_NOISE}
