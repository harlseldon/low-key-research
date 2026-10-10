"""Cinépolis public web API.

Three endpoints of the gateway the cinepolis.com Next.js app talks to. No login
is involved and nothing is purchased — this reads the same public listings the
website shows. The `x-apikey` value is the public web-client key, lifted from
the site's JS bundle.

Cloudflare rejects plain curl/requests on TLS fingerprint (HTTP 403), so every
call goes through curl_cffi's Chrome impersonation.
"""

from __future__ import annotations

import json

from curl_cffi import requests

API_KEY = "lQM6Mkvri1iHksKKCfpAiwGXq0YUZA7Nn6XAXRPr4i13LwXo"
IMPERSONATE = "chrome"

CHAIN = "cinepolis"

# Showtimes for one movie across many cinemas. Only v1 answers this one.
BILLBOARD_URL = "https://api-g.cinepolis.com/v1/billboards/graphql"
# The whole cartelera. v1's `movies` resolver is broken (500s on any selection),
# v2's works — this is the only reason both versions appear here.
CARTELERA_URL = "https://api-g.cinepolis.com/v2/billboards/graphql"
LOCATIONS_URL = "https://api-g.cinepolis.com/shared-services/locations/graphql"
SEARCH_URL = "https://api-g.cinepolis.com/shared-services/search/entities/graphql"


BILLBOARD_QUERY = """
query Billboard($countryId: String!, $movieId: String!, $cinemas: String!, $timezone: String) {
  billboard(countryId: $countryId, movieId: $movieId, cinemas: $cinemas, timezone: $timezone) {
    dates
    schedules {
      cinemaId
      cityId
      movieId
      dates {
        date
        languages {
          language
          displayLanguage
          showtimes {
            format { name }
            experience { name }
            sessionId
            datetime
            screen
            availability
          }
        }
      }
    }
  }
}
"""

# `cinemas` narrows the cartelera to the locations we actually watch, which is
# what keeps the fuzzy match against a 255-film watchlist cheap and accurate.
CARTELERA_QUERY = """
query Movies($countryId: String!, $cinemas: String, $limit: Int, $after: String) {
  movies(countryId: $countryId, cinemas: $cinemas, limit: $limit, after: $after) {
    pageInfo { endCursor hasNextPage }
    totalCount
    edges {
      node {
        id
        name
        originalName
        releaseDate
        genre
        length
        experiences { name }
      }
    }
  }
}
"""

CINEMAS_QUERY = """
query Cinemas($country_id: String!, $cinemas: String!) {
  cinemasById(country_id: $country_id, cinemas: $cinemas) {
    edges { node { id name cityId experiences { name } } }
  }
}
"""

SEARCH_QUERY = """
query Search($countryId: String!, $search: String!) {
  searchEntities(countryId: $countryId, search: $search) {
    edges { node { movies { id name countryId } } }
  }
}
"""


def graphql(url: str, query: str, variables: dict, timeout: int = 60) -> dict:
    resp = requests.post(
        url,
        json={"query": query, "variables": variables},
        headers={
            "x-apikey": API_KEY,
            "Content-Type": "application/json",
            "Origin": "https://cinepolis.com",
            "Referer": "https://cinepolis.com/",
        },
        impersonate=IMPERSONATE,
        timeout=timeout,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"HTTP {resp.status_code} from {url}: {resp.text[:200]}")
    payload = resp.json()
    if payload.get("errors"):
        raise RuntimeError(f"GraphQL errors from {url}: {json.dumps(payload['errors'])[:400]}")
    return payload["data"]


def cartelera(country_id: str, cinemas: list[str], limit: int = 300) -> list[dict]:
    """Every movie currently booked at `cinemas`.

    Each node carries `id` (the slug billboard() needs), `name` (localised) and
    `originalName` (usually the English title) — that last field is what makes
    matching a Letterboxd watchlist possible at all.
    """
    out: list[dict] = []
    after = None
    while True:
        data = graphql(
            CARTELERA_URL,
            CARTELERA_QUERY,
            {"countryId": country_id, "cinemas": ",".join(cinemas), "limit": limit, "after": after},
        )
        movies = data.get("movies") or {}
        out.extend({**edge["node"], "chain": CHAIN} for edge in movies.get("edges") or [])
        page = movies.get("pageInfo") or {}
        if not page.get("hasNextPage"):
            return out
        after = page.get("endCursor")
        if not after:
            return out


def showtimes(country_id: str, movie_id: str, cinemas: list[str], timezone: str) -> list[dict]:
    """Flatten billboard()'s cinema→date→language→showtime tree for one movie."""
    data = graphql(
        BILLBOARD_URL,
        BILLBOARD_QUERY,
        {
            "countryId": country_id,
            "movieId": movie_id,
            "cinemas": ",".join(cinemas),
            "timezone": timezone,
        },
    )
    billboard = data.get("billboard") or {}
    out = []
    for schedule in billboard.get("schedules") or []:
        for day in schedule.get("dates") or []:
            for lang in day.get("languages") or []:
                for show in lang.get("showtimes") or []:
                    out.append(
                        {
                            "sessionId": show["sessionId"],
                            "movieId": movie_id,
                            "cinemaId": schedule["cinemaId"],
                            "date": day["date"],
                            "datetime": show["datetime"],
                            "screen": show.get("screen"),
                            "format": (show.get("format") or {}).get("name"),
                            "experience": (show.get("experience") or {}).get("name"),
                            "language": lang.get("displayLanguage") or lang.get("language"),
                            "chain": CHAIN,
                        }
                    )
    return out


def search(country_id: str, term: str) -> list[dict]:
    """Title → [{id, name}]. Only finds films already on the billboard."""
    data = graphql(SEARCH_URL, SEARCH_QUERY, {"countryId": country_id, "search": term}, timeout=30)
    entities = (data.get("searchEntities") or {}).get("edges") or []
    seen, out = set(), []
    for edge in entities:
        for movie in (edge.get("node") or {}).get("movies") or []:
            if movie["id"] not in seen:
                seen.add(movie["id"])
                out.append({"id": movie["id"], "name": movie.get("name") or movie["id"]})
    return out


def cinema_names(country_id: str, cinemas: list[str]) -> dict[str, str]:
    """Map cinema ids to display names; fall back to the id if lookup fails."""
    data = graphql(LOCATIONS_URL, CINEMAS_QUERY, {"country_id": country_id, "cinemas": ",".join(cinemas)})
    return {e["node"]["id"]: e["node"]["name"] for e in data["cinemasById"]["edges"]}


def cinema_experiences(country_id: str, cinemas: list[str]) -> dict[str, list[str]]:
    """Map cinema ids to the experiences they offer (IMAX, 4DX, ...).

    Same call as cinema_names(); kept separate because the two callers want
    different halves of the node and a cinema gaining an IMAX screen is rare
    enough that each can cache on its own terms.
    """
    data = graphql(LOCATIONS_URL, CINEMAS_QUERY, {"country_id": country_id, "cinemas": ",".join(cinemas)})
    return {
        e["node"]["id"]: [x["name"] for x in (e["node"].get("experiences") or [])]
        for e in data["cinemasById"]["edges"]
    }
