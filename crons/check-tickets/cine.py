"""The cinema watchlist `/cine` writes and the cron reads.

Both halves now live in this project, so the file is plain local state rather
than something shared across repos: `talleyrand_bot.py` writes it,
`watchlist.load_extras` reads it on every cron run.

Everything that talks to Cinépolis goes through `cinepolis.py` — this module
only owns the file and the shape of the entries in it.
"""

from __future__ import annotations

import json
import re
import threading
import unicodedata
from datetime import datetime, timezone
from pathlib import Path

import cineteca
import cinepolis

HERE = Path(__file__).resolve().parent
CONFIG_PATH = HERE / "config.json"
CINE_FILE = HERE / "state" / "cine-watchlist.json"
# Targets the cron must skip. Needed because a pin lives in config.json and a
# Letterboxd match lives on letterboxd.com — neither can be deleted from here,
# so "stop watching this" has to be recorded rather than enacted.
IGNORE_FILE = HERE / "state" / "cine-ignored.json"
# What the last cron run actually resolved, so /watching costs no network.
STATE_FILE = HERE / "state" / "seen.json"

# Cinépolis' real experience names, by how common they are nationwide. The
# picker offers these; "any" is the empty list rather than an entry here.
EXPERIENCES = ["IMAX", "4DX", "XE", "SP", "3D", "Tradicional"]

# Offered as the third step. None means "any time".
HOUR_CHOICES = [(None, "Any time"), (17, "From 17:00"), (19, "From 19:00")]

_lock = threading.Lock()
_cinema_cache: dict[str, list[str]] | None = None


def config() -> dict:
    try:
        return json.loads(CONFIG_PATH.read_text())
    except (json.JSONDecodeError, OSError):
        return {}


def country() -> str:
    return config().get("countryId") or "MX"


def cinema_choices() -> list[dict]:
    """The shortlist /cine offers, as [{id, name, experiences}].

    Names come from config so the buttons work even offline; the experiences
    each cinema actually has are looked up once and cached for the process,
    since a cinema gains an IMAX screen roughly never.
    """
    global _cinema_cache
    choices = [dict(c) for c in (config().get("cinemaChoices") or [])]
    if not choices:
        return []
    if _cinema_cache is None:
        # Cineteca has no premium formats at all, and is not in the Cinépolis
        # locations API — so it is answered locally rather than asked about.
        cinepolis_ids = [c["id"] for c in choices if not cineteca.owns(c["id"])]
        try:
            _cinema_cache = cinepolis.cinema_experiences(country(), cinepolis_ids) \
                if cinepolis_ids else {}
        except Exception:
            # Unknown capabilities: offer every cinema rather than none.
            _cinema_cache = {}
    for choice in choices:
        choice["experiences"] = [] if cineteca.owns(choice["id"]) \
            else _cinema_cache.get(choice["id"], [])
    return choices


def cinemas_for(experiences: list[str]) -> list[dict]:
    """Shortlist entries that can actually screen one of `experiences`.

    An empty result is meaningful — no cinema on the shortlist screens that
    format — so it is returned as-is rather than falling back to everything.
    The fallback applies only when the capability lookup itself failed, where
    an extra button beats a missing one.
    """
    choices = cinema_choices()
    if not experiences:
        return choices
    if not _cinema_cache:  # lookup failed; capabilities unknown
        return choices
    wanted = {e.upper() for e in experiences}
    return [c for c in choices if wanted & {x.upper() for x in c["experiences"]}]


def chain_of(venue_id: str) -> str:
    """Which chain a venue belongs to, for grouping the picker's buttons."""
    return cineteca.CHAIN if cineteca.owns(venue_id) else cinepolis.CHAIN


# The order the wizard asks about them in, with the labels it shows.
CHAINS = [
    (cinepolis.CHAIN, "🎟 Cinépolis"),
    (cineteca.CHAIN, "🎞 Cineteca Nacional"),
]
CHAIN_LABEL = dict(CHAINS)


def cinemas_in(chain: str, experiences: list[str]) -> list[dict]:
    """The venues of one chain that could screen `experiences`.

    Formats are a Cinépolis concept, so they only narrow that chain; Cineteca's
    sedes are offered whole, which is why a Cineteca-only request never gets
    asked about formats at all.
    """
    if chain == cineteca.CHAIN:
        return [c for c in cinema_choices() if cineteca.owns(c["id"])]
    return [c for c in cinemas_for(experiences) if not cineteca.owns(c["id"])]


def search(term: str) -> list[dict]:
    """Title → [{id, name}]. Only finds films Cinépolis has already booked."""
    return cinepolis.search(country(), term)


def load() -> dict:
    try:
        data = json.loads(CINE_FILE.read_text())
    except (json.JSONDecodeError, OSError):
        return {"movies": []}
    for entry in data.get("movies") or []:
        # v1 carried a single imaxOnly flag; v2 carries a list of formats.
        if "imaxOnly" in entry and entry.get("experiences") is None:
            entry["experiences"] = ["IMAX"] if entry.pop("imaxOnly") else []
        entry.pop("imaxOnly", None)
    return data


def _save(data: dict) -> None:
    CINE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = CINE_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1))
    tmp.replace(CINE_FILE)


def entry_key(entry: dict) -> str:
    """Identifies one watchlist entry. The single source of truth: the cron
    tags its targets with this so the bot can ask about one film by name."""
    return entry.get("slug") or ("?" + _norm(entry.get("query", "")))


# Kept because the wizard and the list already call it.
_key = entry_key


def _norm(text: str | None) -> str:
    folded = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", " ", folded.lower()).strip()


def add(query: str, slug: str | None = None, title: str | None = None,
        experiences: list[str] | None = None, cinemas: list[str] | None = None,
        min_hour: int | None = None, chat_id: int | None = None) -> tuple[dict, bool]:
    """Add or update one tracked movie. Returns (entry, created).

    `slug` is set when Cinépolis already knows the film. Without one the raw
    query is kept and re-matched against the cartelera on every cron run, which
    is how a film that has not been booked yet waits for its release.

    The two list fields deliberately differ, because the questions differ:

      * `experiences: []` means the answer *was* "any format" — an explicit
        choice, which outranks a config rule that would have narrowed it.
      * `cinemas: null` means no cinema was chosen, so the config default
        applies. Writing `[]` there would read as "nowhere" and the movie
        would never be polled.
    """
    entry = {
        "query": query,
        "slug": slug,
        "title": title or query,
        "experiences": list(experiences or []),
        "cinemas": list(cinemas) if cinemas else None,
        "minHour": min_hour,
        "addedBy": chat_id,
        "addedAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    with _lock:
        data = load()
        movies = data.setdefault("movies", [])
        for i, existing in enumerate(movies):
            if _key(existing) == _key(entry):
                # Re-running /cine on the same film rewrites its preferences.
                entry["addedAt"] = existing.get("addedAt", entry["addedAt"])
                movies[i] = entry
                _save(data)
                return entry, False
        movies.append(entry)
        _save(data)
    return entry, True


def describe(entry: dict) -> str:
    """`IMAX · Perisur, Universidad · from 17:00` — what this entry tracks."""
    names = {c["id"]: c["name"] for c in (config().get("cinemaChoices") or [])}
    bits = ["/".join(entry.get("experiences") or []) or "any format"]
    where = [names.get(c, c) for c in (entry.get("cinemas") or [])]
    bits.append(", ".join(where) if where else "default cinemas")
    if entry.get("minHour") is not None:
        bits.append(f"from {entry['minHour']:02d}:00")
    return " · ".join(bits)


# ---- what the cron is watching, and what it has been told to skip ----------
def watching() -> list[dict]:
    """The targets the last run resolved, newest state on disk wins.

    Read rather than recomputed: resolving means fetching both carteleras, far
    too slow to do inside a Telegram handler, and the cron has just done it.
    """
    try:
        return json.loads(STATE_FILE.read_text()).get("watching") or []
    except (json.JSONDecodeError, OSError):
        return []


def load_ignored() -> dict:
    try:
        data = json.loads(IGNORE_FILE.read_text())
    except (json.JSONDecodeError, OSError):
        return {}
    return data.get("ignored") or {}


def _save_ignored(ignored: dict) -> None:
    IGNORE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = IGNORE_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps({"ignored": ignored}, ensure_ascii=False, indent=1))
    tmp.replace(IGNORE_FILE)


def ignore(key: str, title: str, chat_id: int | None = None) -> None:
    """Stop reporting one target. Reversible with `unignore`."""
    with _lock:
        ignored = load_ignored()
        ignored[key] = {
            "title": title,
            "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "by": chat_id,
        }
        _save_ignored(ignored)


def unignore(key: str) -> dict | None:
    with _lock:
        ignored = load_ignored()
        gone = ignored.pop(key, None)
        if gone is not None:
            _save_ignored(ignored)
    return gone


def remove(index: int | None) -> dict | None:
    """Drop entry `index` (0-based). Returns the removed entry or None."""
    with _lock:
        data = load()
        movies = data.get("movies") or []
        if index is None or not 0 <= index < len(movies):
            return None
        gone = movies.pop(index)
        _save(data)
    return gone
