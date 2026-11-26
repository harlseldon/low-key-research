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
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from pathlib import Path

from curl_cffi import requests

import cine
import cineteca
import cinepolis
import tmdb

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
        {"title": e["title"], "year": _year(e.get("release_year")),
         "imdb": e.get("imdb_id")}
        for e in entries
        if e.get("title")
    ]


# An upcoming film's Mexican title can still change before release, so those
# are asked again after this long; a released film's title is kept for good.
LOCAL_TITLE_REFRESH = timedelta(days=7)


def local_titles(films: list[dict], cache_path: Path, log) -> dict[str, str]:
    """Mexican release titles for Letterboxd films, keyed by IMDb id.

    Cached in `cache_path`, since the watchlist holds hundreds of films and is
    read every run. Without `TMDB_API_KEY` this returns nothing and matching
    falls back to the English titles alone.
    """
    if not tmdb.enabled():
        return {}
    try:
        cache = json.loads(cache_path.read_text())
    except (FileNotFoundError, ValueError):
        cache = {}

    now = datetime.now(timezone.utc)
    asked = 0
    for film in films:
        imdb_id = film.get("imdb")
        if not imdb_id:
            continue
        entry = cache.get(imdb_id)
        if entry:
            upcoming = (film.get("year") or 0) >= now.year or not entry.get("title")
            fresh = now - datetime.fromisoformat(entry["at"]) < LOCAL_TITLE_REFRESH
            if fresh or not upcoming:
                continue
        try:
            title = tmdb.local_title(imdb_id)
        except Exception as exc:
            log(f"warning: tmdb {imdb_id} ({film['title']}): {exc}")
            continue  # not cached, so retried next run
        cache[imdb_id] = {"title": title, "at": now.isoformat(timespec="seconds")}
        asked += 1

    if asked:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = cache_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(cache, ensure_ascii=False, indent=1, sort_keys=True))
        tmp.replace(cache_path)
        log(f"tmdb: looked up the Mexican title of {asked} watchlist film(s)")
    return {k: v["title"] for k, v in cache.items() if v.get("title")}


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

    The list mixes both chains; `split_chains` separates them again.
    """
    found = list(cfg.get("defaults", {}).get("cinemas") or [])
    for rule in cfg.get("rules") or []:
        found += rule.get("cinemas") or []
    for entry in load_extras(extras_path, log):
        found += entry.get("cinemas") or []
    return list(dict.fromkeys(found))  # de-duplicate, keep order


def best_match(title: str, year: int | None, billed: list[dict], threshold: float) -> tuple[dict, float] | None:
    """Closest cartelera entry to `title`, or None.

    Every name a film is known by is a candidate: `originalName` carries the
    English title a Letterboxd entry will use, `name` the localised one a
    person typing into Telegram is more likely to reach for, and `altTitles`
    whatever TMDB knows besides.

    That last one is not redundant. Cineteca programmes world cinema under
    Spanish titles and frequently publishes no original title at all, and even
    when it does the original can be in a third language — *Tierra de mi padre*
    is *Fatherland* on Letterboxd and `Ojczyzna` in Polish, so the two sides
    only meet through the wider set.
    """
    target = normalize(title)
    if not target:
        return None

    best: tuple[dict, float] | None = None
    for movie in billed:
        candidates = [movie.get("originalName"), movie.get("name")]
        candidates += movie.get("altTitles") or []
        for candidate in candidates:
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


def load_ignored(path: Path) -> dict:
    """Targets the bot has been told to stop reporting, keyed `chain:id`."""
    try:
        return (json.loads(path.read_text()) or {}).get("ignored") or {}
    except (json.JSONDecodeError, OSError):
        return {}


def split_chains(venues: list[str]) -> tuple[list[str], list[str]]:
    """A mixed venue list → (cinepolis ids, cineteca ids)."""
    cineteca_ids = [v for v in venues if cineteca.owns(v)]
    cinepolis_ids = [v for v in venues if not cineteca.owns(v)]
    return cinepolis_ids, cineteca_ids


def key_of(chain: str, movie_id: str) -> str:
    """One film can be booked by both chains under different ids, and the two
    are polled separately, so everything downstream is keyed by the pair."""
    return f"{chain}:{movie_id}"


def resolve(cfg: dict, extras_path: Path, log) -> list[dict]:
    """Every movie to poll this run, as [{key, chain, slug, title, source, prefs}].

    Each source is matched against each chain's cartelera separately, so one
    Letterboxd film playing at both a Cinépolis and a Cineteca screen produces
    two entries that share preferences but are polled, reported and remembered
    on their own.
    """
    every_cinema = all_cinemas(cfg, extras_path, log)
    cinepolis_venues, cineteca_venues = split_chains(every_cinema)
    threshold = cfg.get("matchThreshold", 0.87)

    pools: dict[str, list[dict]] = {}

    if cinepolis_venues:
        pools[cinepolis.CHAIN] = cinepolis.cartelera(cfg["countryId"], cinepolis_venues)
        log(f"cartelera: {len(pools[cinepolis.CHAIN])} movie(s) booked at "
            f"{len(cinepolis_venues)} cinema(s)")

    if cineteca_venues:
        titles_path = extras_path.parent / "cineteca-titles.json"
        pools[cineteca.CHAIN] = cineteca.cartelera(titles_path, log=log)
        log(f"cineteca: {len(pools[cineteca.CHAIN])} film(s) booked at "
            f"{len(cineteca_venues)} sede(s)")

    billed = [m for pool in pools.values() for m in pool]
    by_key = {key_of(m["chain"], m["id"]): m for m in billed}

    watched: dict[str, dict] = {}

    def add(chain: str, slug: str, title: str, source: str, prefs: dict | None = None,
            entry_key: str | None = None) -> None:
        key = key_of(chain, slug)
        # First source to claim a target names it; manual pins are added first.
        if key not in watched:
            watched[key] = {"key": key, "chain": chain, "slug": slug,
                            "title": title, "source": source, "prefs": prefs or {},
                            "entryKey": entry_key}
        elif entry_key and not watched[key].get("entryKey"):
            # Letterboxd may have claimed it first; the /cine entry still owns it
            # for the purposes of "show me this film".
            watched[key]["entryKey"] = entry_key
        if key in watched and prefs:
            # A /cine entry's preferences still apply to a target Letterboxd or
            # a pin already claimed — otherwise choosing IMAX would silently do
            # nothing for a film that is also on the watchlist.
            watched[key]["prefs"] = {**prefs, **watched[key]["prefs"]}

    def add_everywhere(title: str, year: int | None, source: str,
                       prefs: dict | None = None, skip: str | None = None,
                       entry_key: str | None = None) -> None:
        """Claim the best match in every chain's cartelera, not just the best
        one overall — otherwise whichever chain happened to score higher would
        hide the same film playing at the other."""
        for chain, pool in pools.items():
            if chain == skip:
                continue
            hit = best_match(title, year, pool, threshold)
            if hit:
                add(chain, hit[0]["id"], hit[0].get("name") or title, source, prefs,
                    entry_key=entry_key)

    for slug in cfg.get("movies") or []:
        name = (by_key.get(key_of(cinepolis.CHAIN, slug)) or {}).get("name") or slug
        add(cinepolis.CHAIN, slug, name, "pinned")
        # A pin names a Cinépolis slug, so reach its Cineteca booking by title.
        add_everywhere(name, None, "pinned", skip=cinepolis.CHAIN)

    for entry in load_extras(extras_path, log):
        prefs = {f: entry[f] for f in PREF_FIELDS if entry.get(f) is not None}
        title = entry.get("title") or entry["query"]
        ekey = cine.entry_key(entry)
        if entry.get("slug"):
            add(cinepolis.CHAIN, entry["slug"], title, "telegram", prefs, entry_key=ekey)
            # The stored slug is Cinépolis', so the other chain still needs a
            # title match to be reached.
            add_everywhere(title, None, "telegram", prefs, skip=cinepolis.CHAIN,
                           entry_key=ekey)
            continue
        add_everywhere(entry["query"], None, "telegram", prefs, entry_key=ekey)

    matched = 0
    films = fetch_letterboxd(cfg, log)
    spanish = local_titles(films, extras_path.parent / "letterboxd-titles.json", log)
    for film in films:
        before = len(watched)
        add_everywhere(film["title"], film["year"], "letterboxd")
        # Cinépolis may publish only the Mexican title, which the English one
        # cannot reach by similarity ("Dune: Part Three" vs "Duna: Parte Tres").
        local = spanish.get(film.get("imdb") or "")
        if local and normalize(local) != normalize(film["title"]):
            add_everywhere(local, film["year"], "letterboxd")
        if len(watched) > before:
            matched += 1
    log(f"letterboxd: {matched} watchlist film(s) are in a cartelera")

    # Dropped last, so a target ignored by hand stays ignored no matter which
    # source claimed it — a pin and a Letterboxd match reach the same key.
    ignored = load_ignored(extras_path.parent / "cine-ignored.json")
    if ignored:
        skipped = [k for k in watched if k in ignored]
        for key in skipped:
            del watched[key]
        if skipped:
            log(f"ignored: {len(skipped)} target(s) skipped by /watching")

    for key, movie in watched.items():
        movie["prefs"] = merge_prefs(cfg, movie, by_key.get(key) or {})

    return sorted(watched.values(), key=lambda m: (m["chain"], m["slug"]))
