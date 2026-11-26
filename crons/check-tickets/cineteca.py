"""Cineteca Nacional México — its three sedes, as a second source of showtimes.

Nothing here resembles the Cinépolis gateway: this is the plain JSON endpoint
the cartelera page's own jQuery calls, plus one HTML page scraped for the
original title. Both are public and read-only.

The shapes returned by `cartelera()` and `showtimes()` deliberately match
`cinepolis.py`'s, so the rest of the pipeline treats the two chains alike.

Two differences are inherent rather than missing work:

  * No experiences. IMAX and 4DX are a Cinépolis vocabulary; asking for one
    therefore excludes Cineteca, which is the right answer rather than a bug.
  * No screen or language on a showtime, and no per-showtime date — the
    endpoint answers one `fecha` at a time, so the date comes from the query
    and is pinned back onto each showtime here.
"""

from __future__ import annotations

import json
import re
from datetime import date, timedelta
from pathlib import Path

from curl_cffi import requests

import tmdb

# The cartelera page's own script calls this relative to /cartelera.php, so it
# lives at the site root. The older copy under /ProyectoAlt/ was left behind and
# answers every request with status "error" (seen from 2026-11-19 at the latest).
CARTELERA_URL = "https://www.cinetecanacional.net/obtener_cartelera.php"
DETAIL_URL = "https://www.cinetecanacional.net/detallePelicula.php"
IMPERSONATE = "chrome"

CHAIN = "cineteca"

# The venue ids used in config.json and the watchlist, and the `sede` code the
# endpoint wants for each. Ids are prefixed so a venue's chain is readable from
# the id alone, which is what `owns()` relies on.
VENUES = {
    "cineteca-mexico": ("003", "Cineteca México"),
    "cineteca-artes": ("002", "Cineteca de las Artes"),
    "cineteca-chapultepec": ("001", "Cineteca Chapultepec"),
}
_BY_SEDE = {sede: vid for vid, (sede, _) in VENUES.items()}

# Cineteca books about a week ahead; past that every date answers empty.
WINDOW_DAYS = 8

_window: dict[str, list[dict]] | None = None


def owns(venue_id: str) -> bool:
    """Is this one of Cineteca's venues? Used to split a mixed `cinemas` list."""
    return venue_id in VENUES


def names() -> dict[str, str]:
    return {vid: label for vid, (_, label) in VENUES.items()}


def _get(params: dict) -> list[dict]:
    resp = requests.get(CARTELERA_URL, params=params, impersonate=IMPERSONATE, timeout=40)
    if resp.status_code != 200:
        raise RuntimeError(f"HTTP {resp.status_code} from Cineteca cartelera")
    payload = resp.json()
    if payload.get("status") != "success":
        raise RuntimeError(f"Cineteca returned status={payload.get('status')!r}")
    return payload.get("data") or []


def window(days: int = WINDOW_DAYS, log=None) -> dict[str, list[dict]]:
    """`{"2026-10-10": [film, ...], ...}` for the booked days ahead.

    Fetched once per process: every watched movie reads showtimes out of this
    same window, so the run costs a handful of calls no matter how many films
    are being followed — the opposite of the per-movie billboard call Cinépolis
    needs.
    """
    global _window
    if _window is not None:
        return _window
    out: dict[str, list[dict]] = {}
    today = date.today()
    for offset in range(days):
        day = (today + timedelta(days=offset)).isoformat()
        try:
            data = _get({"fecha": day})
        except Exception as exc:
            if log:
                log(f"warning: cineteca {day}: {exc}")
            continue
        if data:
            out[day] = data
    _window = out
    if log:
        shows = sum(len(s["horarios"]) for films in out.values() for f in films for s in f["sedes"])
        log(f"cineteca: {shows} showtime(s) across {len(out)} day(s)")
    return _window


# ---- original titles --------------------------------------------------------
# The cartelera carries only the Spanish title, which a Letterboxd watchlist
# will rarely match. The detail page shows `Título (ORIGINAL, País, Año)`, so
# that one line is scraped per film and cached forever — a film_id's original
# title does not change.

_DETAIL_RE = re.compile(
    r'cartelera\s+(.{1,160}?)\s*\((.{1,160}?),?\s*Dur\.:\s*(\d+)\s*mins?\.\)', re.S)
_YEAR_RE = re.compile(r'\b(?:19|20)\d{2}\b')


def _detail(film_id: str) -> dict:
    """`{originalName, releaseDate}` for one film, or empty if unparseable."""
    resp = requests.get(DETAIL_URL, params={"FilmId": film_id},
                        impersonate=IMPERSONATE, timeout=30)
    if resp.status_code != 200:
        return {}
    text = re.sub(r'<(script|style)[^>]*>.*?</\1>', ' ', resp.text, flags=re.S)
    text = ' '.join(re.sub(r'<[^>]+>', ' ', text).split())
    m = _DETAIL_RE.search(text)
    if not m:
        return {}
    # The parenthetical is `ORIGINAL TITLE, Country, Year`, with country and
    # year both often missing. The title is everything before the first comma;
    # the year is the last four-digit number anywhere in it.
    inside = m.group(2)
    original = inside.split(",")[0].strip()
    years = _YEAR_RE.findall(inside)
    return {
        "originalName": original or None,
        "releaseDate": years[-1] if years else None,
    }


def titles(film_ids: list[str], cache_path: Path, names_by_id: dict[str, str],
           log=None) -> dict[str, dict]:
    """Every known name for `film_ids`, fetching only what is not yet cached.

    Two sources, both cached forever because neither answer changes:
    Cineteca's own detail page, and TMDB's alternate-title set. The second is
    what makes a Spanish-only programme reachable from an English watchlist.
    """
    try:
        cache = json.loads(cache_path.read_text())
    except (json.JSONDecodeError, OSError):
        cache = {}

    dirty = False

    missing = [f for f in film_ids if f not in cache]
    for film_id in missing:
        try:
            cache[film_id] = _detail(film_id)
        except Exception as exc:
            if log:
                log(f"warning: cineteca detail {film_id}: {exc}")
            cache[film_id] = {}  # cache the failure too; retried on next release
        dirty = True
    if missing and log:
        log(f"cineteca: scraped {len(missing)} new detail page(s)")

    if tmdb.enabled():
        # `tmdbDone` rather than a truthy check: a film TMDB genuinely does not
        # have must not be looked up again on every run, but a network failure
        # must be.
        pending = [f for f in film_ids if not (cache.get(f) or {}).get("tmdbDone")]
        asked = 0
        for film_id in pending:
            entry = cache.setdefault(film_id, {})
            spanish = names_by_id.get(film_id)
            if not spanish:
                continue
            try:
                found = tmdb.names(spanish, _as_year(entry.get("releaseDate")))
            except Exception as exc:
                if log:
                    log(f"warning: tmdb {spanish!r}: {exc}")
                continue  # not marked done, so retried next run
            entry["altTitles"] = found["titles"]
            entry["tmdbDone"] = True
            if found["year"] and not entry.get("releaseDate"):
                entry["releaseDate"] = str(found["year"])
            asked += 1
            dirty = True
        if asked and log:
            log(f"tmdb: resolved alternate titles for {asked} film(s)")
    elif log and any(not (cache.get(f) or {}).get("originalName") for f in film_ids):
        log("tmdb: no TMDB_API_KEY set — Spanish-only titles stay unmatched")

    if dirty:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = cache_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(cache, ensure_ascii=False, indent=1, sort_keys=True))
        tmp.replace(cache_path)
    return cache


def _as_year(value) -> int | None:
    try:
        return int(str(value)[:4])
    except (TypeError, ValueError):
        return None


# ---- the two functions the pipeline actually calls ---------------------------
def cartelera(cache_path: Path, log=None) -> list[dict]:
    """Every film booked in the window, shaped like cinepolis.cartelera()."""
    days = window(log=log)
    films: dict[str, dict] = {}
    for data in days.values():
        for film in data:
            films.setdefault(film["film_id"], film)
    spanish = {fid: f["titulo"] for fid, f in films.items()}
    extra = titles(sorted(films), cache_path, spanish, log=log)
    return [
        {
            "id": film_id,
            "name": film["titulo"],
            "originalName": (extra.get(film_id) or {}).get("originalName"),
            "altTitles": (extra.get(film_id) or {}).get("altTitles") or [],
            "releaseDate": (extra.get(film_id) or {}).get("releaseDate"),
            "chain": CHAIN,
        }
        for film_id, film in films.items()
    ]


def showtimes(film_id: str, venues: list[str], log=None) -> list[dict]:
    """Showtimes for one film at `venues`, shaped like cinepolis.showtimes()."""
    sedes = {VENUES[v][0] for v in venues if v in VENUES}
    out = []
    for day, data in window(log=log).items():
        for film in data:
            if film["film_id"] != film_id:
                continue
            for sede in film["sedes"]:
                code = sede["codigo_sede"]
                if code not in sedes:
                    continue
                for slot in sede["horarios"]:
                    out.append({
                        "sessionId": f"cn-{slot['session_id']}",
                        "movieId": film_id,
                        "cinemaId": _BY_SEDE[code],
                        "date": day,
                        "datetime": f"{day}T{slot['hora']}:00",
                        "screen": None,
                        "format": None,
                        "experience": None,
                        "language": None,
                        "chain": CHAIN,
                    })
    return out
