"""TMDB, used only to learn a film's other names.

Cineteca programmes world cinema under Spanish release titles and often
publishes no original title at all, while Letterboxd holds the English one.
Neither side can bridge that on its own: *Tierra de mi padre* is *Fatherland*
on Letterboxd and `Ojczyzna` in the original Polish, so even a perfect scrape
of Cineteca's own "original title" field would not have matched.

What bridges it is the full alternate-title set, which is all this module
fetches. Nothing else here depends on TMDB — without `TMDB_API_KEY` set,
matching simply falls back to the titles the two chains publish themselves.
"""

from __future__ import annotations

import os

from curl_cffi import requests

API = "https://api.themoviedb.org/3"
TIMEOUT = 20

# The language the local release title comes back in; the one Cineteca uses.
LANGUAGE = os.environ.get("TMDB_LANGUAGE", "es-MX")


def enabled() -> bool:
    return bool(os.environ.get("TMDB_API_KEY"))


def _get(path: str, **params) -> dict:
    params["api_key"] = os.environ["TMDB_API_KEY"]
    resp = requests.get(f"{API}{path}", params=params, timeout=TIMEOUT)
    if resp.status_code != 200:
        raise RuntimeError(f"TMDB HTTP {resp.status_code} on {path}")
    return resp.json()


def names(title: str, year: int | None = None) -> dict:
    """Every known name for `title`, as `{"titles": [...], "year": int|None}`.

    Returns `{"titles": []}` when TMDB simply has no such film — a definitive
    answer the caller may cache. Anything going wrong raises instead, so a
    network blip is retried rather than remembered as "no match".
    """
    params = {"query": title, "language": LANGUAGE}
    if year:
        params["year"] = year
    results = (_get("/search/movie", **params) or {}).get("results") or []
    if not results:
        return {"titles": [], "year": None}

    best = results[0]
    found: list[str] = []
    for key in ("title", "original_title"):
        if best.get(key):
            found.append(best[key])

    # The search result carries the local and original titles; every other
    # country's release title needs this second call.
    try:
        alt = _get(f"/movie/{best['id']}/alternative_titles")
        found += [t["title"] for t in (alt.get("titles") or []) if t.get("title")]
    except Exception:
        # The two titles already in hand are worth keeping on their own.
        pass

    released = (best.get("release_date") or "")[:4]
    seen, titles = set(), []
    for name in found:
        folded = name.strip().lower()
        if folded and folded not in seen:
            seen.add(folded)
            titles.append(name.strip())
    return {"titles": titles, "year": int(released) if released.isdigit() else None}


def local_title(imdb_id: str) -> str | None:
    """The film's release title in `LANGUAGE`, looked up by IMDb id.

    Cinépolis publishes some films only under their Mexican title — Dune 3 is
    "Duna: Parte Tres" in both its name and its "original" name — so an English
    Letterboxd title can never reach it by similarity alone. Letterboxd already
    knows the IMDb id, which makes this an exact lookup rather than a search.

    Returns None when TMDB has no such film; raises when the call fails, so a
    network blip is retried rather than remembered as "no title".
    """
    found = _get(f"/find/{imdb_id}", external_source="imdb_id", language=LANGUAGE)
    for movie in found.get("movie_results") or []:
        if movie.get("title"):
            return movie["title"]
    return None
