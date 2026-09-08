"""Work out which Cinépolis slugs to watch.

Three sources feed one list:

  * `config["movies"]`  — slugs pinned by hand, always watched.
  * Letterboxd          — read through the letterboxd-list-radarr bridge that
                          already runs beside Jellyfin (it scrapes and caches
                          the public watchlist; we just consume its JSON).
  * the extras file     — titles added from Telegram by movie-bot's /cine.

Letterboxd and the extras file both speak *titles*, while billboard() needs a
*slug*, so both are resolved by fuzzy-matching against the current cartelera.
A title nobody is showing simply resolves to nothing and is retried next run —
that is how a film like Dune 3, which has no slug until it is booked, waits.
"""

from __future__ import annotations

import json
import re
import unicodedata
from difflib import SequenceMatcher
from pathlib import Path

from curl_cffi import requests

import cinepolis

# Cinépolis prefixes re-releases and film-cycle bookings with tags that are not
# part of the title ("RE Avengers", "TCF El Camino", "CLTCF Delicioso").
_TAG_PREFIX = re.compile(r"^(re|tcf|cltcf|reestreno)\s+")
_YEAR = re.compile(r"\b(19|20)\d{2}\b")


def normalize(title: str | None) -> str:
    """Fold accents, drop tag prefixes and punctuation, lowercase."""
    folded = unicodedata.normalize("NFKD", title or "").encode("ascii", "ignore").decode()
    folded = _TAG_PREFIX.sub("", folded.lower())
    return re.sub(r"[^a-z0-9]+", " ", folded).strip()


def _year(value) -> int | None:
    match = _YEAR.search(str(value or ""))
    return int(match.group()) if match else None


def fetch_letterboxd(cfg: dict, log) -> list[dict]:
    """Pull the watchlist as [{title, year}] from the local bridge.

    The bridge answers in Radarr's "StevenLu" custom-list shape:
    {id, imdb_id, title, release_year, clean_title, adult}.
    """
    lb = cfg.get("letterboxd") or {}
    if not lb.get("enabled"):
        return []

    url = f"{lb['bridgeUrl'].rstrip('/')}/{lb['user']}/{lb.get('list', 'watchlist')}/"
    try:
        # The bridge scrapes on a cold cache, which is slow the first time.
        resp = requests.get(url, timeout=lb.get("timeout", 180))
        if resp.status_code != 200:
            raise RuntimeError(f"HTTP {resp.status_code}")
        entries = resp.json()
    except Exception as exc:
        # A watchlist we cannot reach must not take down the pinned movies.
        log(f"warning: letterboxd bridge unreachable at {url} ({exc})")
        return []

    return [
        {"title": e["title"], "year": _year(e.get("release_year"))}
        for e in entries
        if e.get("title")
    ]


def load_extras(path: Path, log) -> list[dict]:
    """Read the file movie-bot writes. Entries carry a slug, a query, or both."""
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text())
    except (json.JSONDecodeError, OSError) as exc:
        log(f"warning: unreadable extras file {path} ({exc})")
        return []
    return [e for e in (data.get("movies") or []) if e.get("slug") or e.get("query")]


def all_cinemas(cfg: dict, extras_path: Path, log) -> list[str]:
    """Every cinema any layer can ask for, so the cartelera covers them all.

    A film has to be *discovered* at a cinema before its preferences can decide
    whether that cinema is worth reporting, so this union is deliberately wider
    than what any single movie will be polled for.

    `cinemaChoices` is deliberately *not* included: it is only the menu /cine
    offers. Pulling it in would resolve films playing solely at a cinema nothing
    actually polls, costing a billboard call each that returns nothing.
    """
    found = list(cfg.get("defaults", {}).get("cinemas") or [])
    for rule in cfg.get("rules") or []:
        found += rule.get("cinemas") or []
    for entry in load_extras(extras_path, log):
        found += entry.get("cinemas") or []
    return list(dict.fromkeys(found))  # de-duplicate, keep order


def best_match(title: str, year: int | None, billed: list[dict], threshold: float) -> tuple[dict, float] | None:
    """Closest cartelera entry to `title`, or None.

    Both of a movie's titles are candidates: `originalName` carries the English
    title a Letterboxd entry will use, `name` the localised one a person typing
    into Telegram is more likely to reach for.
    """
    target = normalize(title)
    if not target:
        return None

    best: tuple[dict, float] | None = None
    for movie in billed:
        for candidate in (movie.get("originalName"), movie.get("name")):
            candidate = normalize(candidate)
            if not candidate:
                continue
            score = 1.0 if candidate == target else SequenceMatcher(None, candidate, target).ratio()
            if score < threshold:
                continue
            # Guard against remakes and same-named films: a rerelease is dated
            # by its rerun, so allow a year of slack before rejecting.
            billed_year = _year(movie.get("releaseDate"))
            if year and billed_year and abs(year - billed_year) > 1:
                continue
            if best is None or score > best[1]:
                best = (movie, score)
    return best


PREF_FIELDS = ("experiences", "cinemas", "minHour", "weekdays")


def merge_prefs(cfg: dict, movie: dict, billed_movie: dict) -> dict:
    """Resolve one movie's preferences from three layers, most specific first.

      1. the entry itself   — what /cine wrote for this exact movie
      2. a matching rule    — config `rules`, keyed on title patterns
      3. `defaults`         — everything else

    Layer 2 exists because a film arriving from Letterboxd has no entry of its
    own to carry preferences: `"dune" → IMAX` is the only way to say "whenever
    this turns up, I only care about IMAX".

    Fields merge individually, and only a value that is actually set wins — a
    key that is absent or null inherits, while an empty list means "any".
    """
    prefs = {}
    haystack = " ".join(
        normalize(v)
        for v in (
            movie["slug"],
            movie.get("title"),
            billed_movie.get("name"),
            billed_movie.get("originalName"),
        )
    )

    layers = [movie.get("prefs") or {}]
    for rule in cfg.get("rules") or []:
        if any(p and normalize(p) in haystack for p in rule.get("match") or []):
            layers.append(rule)
    layers.append(cfg.get("defaults") or {})

    for field in PREF_FIELDS:
        for layer in layers:
            if layer.get(field) is not None:
                prefs[field] = layer[field]
                break
        else:
            prefs[field] = [] if field in ("experiences", "cinemas") else None
    return prefs


def resolve(cfg: dict, extras_path: Path, log) -> list[dict]:
    """Every movie to poll this run, as [{slug, title, source, prefs}]."""
    every_cinema = all_cinemas(cfg, extras_path, log)
    billed = cinepolis.cartelera(cfg["countryId"], every_cinema)
    log(f"cartelera: {len(billed)} movie(s) booked at {len(every_cinema)} cinema(s)")
    by_slug = {m["id"]: m for m in billed}
    threshold = cfg.get("matchThreshold", 0.87)

    watched: dict[str, dict] = {}

    def add(slug: str, title: str, source: str, prefs: dict | None = None) -> None:
        # First source to claim a slug names it; manual pins are added first.
        if slug not in watched:
            watched[slug] = {"slug": slug, "title": title, "source": source, "prefs": prefs or {}}
        elif prefs:
            # A /cine entry's preferences still apply to a slug Letterboxd or a
            # pin already claimed — otherwise choosing IMAX would silently do
            # nothing for a film that is also on the watchlist.
            watched[slug]["prefs"] = {**prefs, **watched[slug]["prefs"]}

    for slug in cfg.get("movies") or []:
        add(slug, (by_slug.get(slug) or {}).get("name") or slug, "pinned")

    for entry in load_extras(extras_path, log):
        prefs = {f: entry[f] for f in PREF_FIELDS if entry.get(f) is not None}
        if entry.get("slug"):
            add(entry["slug"], entry.get("title") or entry["slug"], "telegram", prefs)
            continue
        hit = best_match(entry["query"], None, billed, threshold)
        if hit:
            add(hit[0]["id"], hit[0].get("name") or hit[0]["id"], "telegram", prefs)

    matched = 0
    for film in fetch_letterboxd(cfg, log):
        hit = best_match(film["title"], film["year"], billed, threshold)
        if hit:
            matched += 1
            add(hit[0]["id"], hit[0].get("name") or film["title"], "letterboxd")
    log(f"letterboxd: {matched} watchlist film(s) are in the cartelera")

    for slug, movie in watched.items():
        movie["prefs"] = merge_prefs(cfg, movie, by_slug.get(slug) or {})

    return sorted(watched.values(), key=lambda m: m["slug"])
