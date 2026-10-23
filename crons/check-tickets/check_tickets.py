#!/usr/bin/env -S uv run --quiet --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["curl_cffi>=0.7"]
# ///
"""Watch Cinépolis for new showtimes of the movies you want, push to Telegram.

What to watch comes from three places (see watchlist.py): slugs pinned in
config.json, your Letterboxd watchlist via the local bridge, and titles added
from Telegram with /cine, which talleyrand_bot.py handles.

Each movie carries its own preferences — which formats, which cinemas, how late
— resolved from three layers: the entry /cine wrote, any matching config `rule`,
then `defaults`. See watchlist.merge_prefs.
"""

from __future__ import annotations

import argparse
import html
import json
import os
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

from curl_cffi import requests

import cineteca
import cinepolis
import watchlist

HERE = Path(__file__).resolve().parent
CONFIG_PATH = HERE / "config.json"
STATE_PATH = HERE / "state" / "seen.json"


def log(msg: str) -> None:
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{stamp}] {msg}", file=sys.stderr)


def matches(show: dict, prefs: dict) -> bool:
    """Does one showtime satisfy a movie's preferences?

    `experiences` is any-of: ["IMAX", "4DX"] reports a showtime in either. An
    empty list means any format at all, which is the common case.
    """
    wanted = [e.upper() for e in (prefs.get("experiences") or []) if e]
    if wanted:
        found = f"{show.get('experience') or ''} {show.get('format') or ''}".upper()
        if not any(w in found for w in wanted):
            return False

    when = datetime.fromisoformat(show["datetime"])

    min_hour = prefs.get("minHour")
    if min_hour is not None and when.hour < min_hour:
        return False

    weekdays = prefs.get("weekdays")
    if weekdays and when.weekday() not in weekdays:
        return False

    return True


def describe(prefs: dict) -> str:
    """One-line summary of a movie's preferences, for logs and Telegram."""
    exps = "/".join(prefs.get("experiences") or []) or "any format"
    hour = f", from {prefs['minHour']:02d}:00" if prefs.get("minHour") is not None else ""
    return f"{exps}{hour}"


def poll(movie: dict, cfg: dict) -> list[dict]:
    """Every showtime of one target that matches its preferences."""
    prefs = movie["prefs"]
    venues, _ = _venues_for(movie, prefs)
    if not venues:
        # Normal rather than exceptional: a film matched at both chains while
        # only one of them has a cinema selected.
        log(f"  {movie['key']}: no {movie['chain']} cinema selected, skipped")
        return []
    try:
        if movie["chain"] == cineteca.CHAIN:
            shows = cineteca.showtimes(movie["slug"], venues, log=log)
        else:
            shows = cinepolis.showtimes(
                cfg["countryId"], movie["slug"], venues, cfg["timezone"])
    except Exception as exc:
        # One bad slug must not cost us the other movies' showtimes.
        log(f"warning: {movie['key']}: {exc}")
        return []
    hits = [s for s in shows if matches(s, prefs)]
    for hit in hits:
        hit["movieKey"] = movie["key"]
    log(f"  {movie['key']}: {len(hits)}/{len(shows)} showtime(s) match ({describe(prefs)})")
    return hits


def _venues_for(movie: dict, prefs: dict) -> tuple[list[str], list[str]]:
    """Split a movie's chosen cinemas into (this target's chain, the other's).

    Preferences carry one mixed list of venues; each target may only be polled
    at the venues belonging to its own chain.
    """
    cinepolis_ids, cineteca_ids = watchlist.split_chains(prefs.get("cinemas") or [])
    if movie["chain"] == cineteca.CHAIN:
        return cineteca_ids, cinepolis_ids
    return cinepolis_ids, cineteca_ids


def load_state() -> dict:
    if not STATE_PATH.exists():
        return {"seen": {}}
    try:
        return json.loads(STATE_PATH.read_text())
    except (json.JSONDecodeError, OSError) as exc:
        log(f"warning: unreadable state file, starting fresh ({exc})")
        return {"seen": {}}


def save_state(state: dict) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1))
    tmp.replace(STATE_PATH)


def prune(seen: dict) -> dict:
    """Drop sessions that already played, so the state file stays small."""
    cutoff = datetime.now() - timedelta(days=1)
    kept = {}
    for session_id, info in seen.items():
        try:
            if datetime.fromisoformat(info["datetime"]) >= cutoff:
                kept[session_id] = info
        except (KeyError, ValueError):
            continue
    return kept


DAYS_ES = ["lun", "mar", "mié", "jue", "vie", "sáb", "dom"]
MONTHS_ES = ["ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic"]

SOURCE_ICON = {"pinned": "📌", "letterboxd": "🟠", "telegram": "💬"}

# Alerts are grouped under these, so Cineteca's repertory programming never
# gets buried among a blockbuster's forty Cinépolis showtimes.
CHAIN_HEADING = {
    cinepolis.CHAIN: "🎟 <b>Cinépolis</b>",
    cineteca.CHAIN: "🎞 <b>Cineteca Nacional</b>",
}
CHAIN_ORDER = [cinepolis.CHAIN, cineteca.CHAIN]


def short_cinema(cinema_id: str) -> str:
    """`cinepolis-forum-buenavista-cdmx` → `forum-buenavista`, for compact logs.

    Cineteca ids keep their prefix: `cineteca-xoco` and a Cinépolis cinema in
    the same list would otherwise be indistinguishable.
    """
    if cineteca.owns(cinema_id):
        return cinema_id
    return cinema_id.replace("cinepolis-", "").removesuffix("-cdmx")


def stamp_es(when: datetime) -> str:
    """strftime is locale-dependent, so build the Spanish label by hand."""
    return f"{DAYS_ES[when.weekday()]} {when.day:02d} {MONTHS_ES[when.month - 1]} · {when:%H:%M}"


# Telegram rejects a sendMessage body over 4096 characters. Every showtime is
# reported, so a long alert is split across several messages rather than capped
# — leaving room for the headings a continuation has to repeat.
CHUNK_LIMIT = 3600


def _pack(items: list[tuple[tuple, str]]) -> list[list[str]]:
    """Greedily fill messages, re-emitting the headings a split interrupts.

    Each item carries the stack of headings it sits under, so a movie whose
    showtimes straddle a split still says which chain, film and cinema the
    second half belongs to.
    """
    chunks: list[list[str]] = []
    cur: list[str] = []
    cur_len = 0
    shown: tuple = ()

    def changed_suffix(headers: tuple, against: tuple) -> list[str]:
        for i, head in enumerate(headers):
            if i >= len(against) or against[i] != head:
                return list(headers[i:])
        return []

    for headers, line in items:
        needed = changed_suffix(headers, shown)
        cost = sum(len(x) + 1 for x in needed) + len(line) + 1
        if cur and cur_len + cost > CHUNK_LIMIT:
            chunks.append(cur)
            cur, cur_len, shown = [], 0, ()
            needed = list(headers)
            cost = sum(len(x) + 1 for x in needed) + len(line) + 1
        cur.extend(needed)
        cur.append(line)
        cur_len += cost
        shown = headers
    if cur:
        chunks.append(cur)
    return chunks


def format_messages(shows: list[dict], movies: dict[str, dict],
                    names: dict[str, str], cfg: dict, title: str = "") -> list[str]:
    """The alert, as one or more messages. Every showtime is included."""
    country = cfg["countryId"].lower()

    by_chain: dict[str, list[dict]] = {}
    for show in shows:
        by_chain.setdefault(show.get("chain") or cinepolis.CHAIN, []).append(show)

    items: list[tuple[tuple, str]] = []

    for chain in [c for c in CHAIN_ORDER if c in by_chain] + \
                 [c for c in by_chain if c not in CHAIN_ORDER]:
        chain_head = f"\n{CHAIN_HEADING.get(chain, html.escape(chain))}"

        by_movie: dict[str, list[dict]] = {}
        for show in by_chain[chain]:
            by_movie.setdefault(show["movieKey"], []).append(show)

        for movie_key, movie_shows in sorted(by_movie.items(),
                                             key=lambda kv: movies[kv[0]]["title"]):
            movie = movies[movie_key]
            icon = SOURCE_ICON.get(movie["source"], "🎞")
            exps = movie["prefs"].get("experiences") or []
            tag = f" · <i>solo {html.escape('/'.join(exps))}</i>" if exps else ""
            movie_head = f"\n{icon} <b>{html.escape(movie['title'])}</b>{tag}"

            by_cinema: dict[str, list[dict]] = {}
            for show in sorted(movie_shows, key=lambda x: x["datetime"]):
                by_cinema.setdefault(show["cinemaId"], []).append(show)

            for cinema_id, group in sorted(by_cinema.items()):
                cinema_head = f"  📍 {html.escape(names.get(cinema_id, cinema_id))}"
                headers = (chain_head, movie_head, cinema_head)
                for show in sorted(group, key=lambda x: x["datetime"]):
                    stamp = stamp_es(datetime.fromisoformat(show["datetime"]))
                    bits = [b for b in (show.get("experience"), show.get("format"),
                                        show.get("language")) if b]
                    detail = f" — {html.escape(' / '.join(bits))}" if bits else ""
                    # Cineteca publishes no screen number.
                    sala = f" (sala {show['screen']})" if show.get("screen") else ""
                    items.append((headers, f"    • {html.escape(stamp)}{detail}{sala}"))

            link = (f"  🔗 https://www.cinetecanacional.net/detallePelicula.php"
                    f"?FilmId={movie['slug']}" if movie["chain"] == cineteca.CHAIN
                    else f"  🔗 https://cinepolis.com/{country}/pelicula/{movie['slug']}")
            items.append(((chain_head, movie_head), link))

    chunks = _pack(items)
    out = []
    for n, lines in enumerate(chunks, 1):
        part = f" ({n}/{len(chunks)})" if len(chunks) > 1 else ""
        head = (title or f"🎬 <b>{len(shows)} nueva(s) función(es)</b>") + part
        body = "\n".join([head] + lines)
        if n == len(chunks):
            body += "\n\n➕ ¿Falta una peli? <code>/cine</code>"
        out.append(body)
    return out


def notify_telegram(text: str) -> None:
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        raise RuntimeError("TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID must be set")

    resp = requests.post(
        f"https://api.telegram.org/bot{token}/sendMessage",
        json={
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        },
        impersonate=cinepolis.IMPERSONATE,
        timeout=30,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"Telegram HTTP {resp.status_code}: {resp.text[:300]}")


def find_chat_id() -> None:
    """Print the chat ids that have talked to the bot.

    A bot cannot start a conversation, so the chat only exists here after you
    have sent it at least one message.
    """
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    if not token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN must be set")

    resp = requests.get(
        f"https://api.telegram.org/bot{token}/getUpdates",
        impersonate=cinepolis.IMPERSONATE,
        timeout=30,
    )
    payload = resp.json()
    if not payload.get("ok"):
        raise RuntimeError(f"Telegram: {payload.get('description')}")

    chats = {}
    for update in payload.get("result", []):
        msg = update.get("message") or update.get("channel_post") or {}
        chat = msg.get("chat")
        if chat:
            chats[chat["id"]] = chat

    if not chats:
        log("no chats yet — open Telegram, send any message to your bot, then rerun")
        log("(if you set a webhook on this bot, getUpdates stays empty until you delete it)")
        return

    for chat_id, chat in chats.items():
        label = (
            chat.get("title")
            or " ".join(p for p in (chat.get("first_name"), chat.get("last_name")) if p)
            or chat.get("username")
            or "?"
        )
        log(f"TELEGRAM_CHAT_ID={chat_id}   ({chat.get('type')}: {label})")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="print matches, send nothing, write nothing")
    parser.add_argument("--resolve", action="store_true", help="print the watch list and exit; fetches no showtimes")
    parser.add_argument("--seed", action="store_true", help="record current showtimes as seen without notifying")
    parser.add_argument("--notify-first-run", action="store_true", help="notify even when the state file is new")
    parser.add_argument("--test-telegram", action="store_true", help="send a test message and exit")
    parser.add_argument("--find-chat-id", action="store_true", help="list chat ids that have messaged the bot")
    parser.add_argument("--show-entry", metavar="KEY",
                        help="send every current showtime for one /cine entry, "
                             "whether or not it has been reported before")
    args = parser.parse_args()

    if args.find_chat_id:
        find_chat_id()
        return 0

    if args.test_telegram:
        notify_telegram("✅ check-tickets: Telegram configurado correctamente.")
        log("test message sent")
        return 0

    cfg = json.loads(CONFIG_PATH.read_text())

    # The API returns naive datetimes already converted to cfg["timezone"], so
    # pin the process to that zone. Without this, a UTC server compares CDMX
    # wall-clock times against UTC "now" and prunes/logs six hours off.
    os.environ["TZ"] = cfg["timezone"]
    time.tzset()

    extras_path = HERE / cfg.get("extrasFile", "state/cine-watchlist.json")
    watched = watchlist.resolve(cfg, extras_path, log)
    movies = {m["key"]: m for m in watched}

    if args.show_entry:
        mine = [m for m in watched if m.get("entryKey") == args.show_entry]
        if not mine:
            notify_telegram("🤔 That film is not being watched right now — it may "
                            "not be in either cartelera yet.")
            log(f"show-entry {args.show_entry}: no matching target")
            return 0
        shows = [s for m in mine for s in poll(m, cfg)]
        if not shows:
            where = describe(mine[0]["prefs"])
            notify_telegram(f"🤔 <b>{html.escape(mine[0]['title'])}</b> has no showtime "
                            f"matching <i>{html.escape(where)}</i> right now.")
            log(f"show-entry {args.show_entry}: 0 showtimes")
            return 0
        movies = {m["key"]: m for m in mine}
        venue_ids = sorted({s["cinemaId"] for s in shows})
        cp_ids, _ = watchlist.split_chains(venue_ids)
        names = cineteca.names()
        try:
            if cp_ids:
                names.update(cinepolis.cinema_names(cfg["countryId"], cp_ids))
        except Exception as exc:
            log(f"warning: cinema name lookup failed ({exc})")
        head = (f"🍿 <b>{html.escape(mine[0]['title'])}</b> — "
                f"{len(shows)} función(es)")
        # Deliberately does not touch seen.json: this is a view of what is on,
        # not a report of what changed, so it must not suppress the next alert.
        for part in format_messages(shows, movies, names, cfg, title=head):
            notify_telegram(part)
        log(f"show-entry {args.show_entry}: sent {len(shows)} showtime(s)")
        return 0

    if args.resolve:
        for movie in watched:
            prefs = movie["prefs"]
            mine, _ = _venues_for(movie, prefs)
            where = ", ".join(short_cinema(c) for c in mine)
            print(f"{movie['source']:<11} {movie['chain']:<10} {movie['slug']:<30} "
                  f"{describe(prefs):<22} [{where}]  {movie['title']}")
        log(f"{len(watched)} movie(s) would be polled")
        return 0

    if not watched:
        log("nothing to watch — no pins, no watchlist matches, no /cine entries")
        return 0
    log(f"watching {len(watched)} target(s): {', '.join(m['key'] for m in watched)}")

    state = load_state()
    first_run = not state["seen"]

    wanted: list[dict] = []
    for movie in watched:
        wanted.extend(poll(movie, cfg))

    new = [s for s in wanted if s["sessionId"] not in state["seen"]]

    if args.dry_run:
        for show in sorted(wanted, key=lambda s: (s["movieKey"], s["datetime"])):
            flag = "NEW " if show["sessionId"] not in state["seen"] else "    "
            print(f"{flag}{show['movieKey']:<44} {show['cinemaId']:<28} {show['datetime']} "
                  f"sala {str(show.get('screen') or '-'):>3} "
                  f"{show.get('experience')}/{show.get('format')} [{show['sessionId']}]")
        log(f"dry run: {len(new)} of {len(wanted)} would be reported as new")
        return 0

    silent = args.seed or (first_run and not args.notify_first_run)

    if not new:
        log("no new showtimes")
    elif silent:
        log(f"seeded {len(new)} showtime(s) without notifying")
    else:
        venue_ids = sorted({s["cinemaId"] for s in new})
        cp_ids, _ = watchlist.split_chains(venue_ids)
        names = cineteca.names()  # static, no call needed
        try:
            if cp_ids:
                names.update(cinepolis.cinema_names(cfg["countryId"], cp_ids))
        except Exception as exc:  # names are cosmetic, never fail the run over them
            log(f"warning: cinema name lookup failed ({exc})")
        parts = format_messages(new, movies, names, cfg)
        for part in parts:
            notify_telegram(part)
        log(f"notified {len(new)} new showtime(s) in {len(parts)} message(s)")

    for show in wanted:
        state["seen"][show["sessionId"]] = {"datetime": show["datetime"], "cinemaId": show["cinemaId"]}
    state["seen"] = prune(state["seen"])
    state["lastRun"] = datetime.now().isoformat(timespec="seconds")
    # What /watching lists. Recorded here because resolving costs two carteleras
    # — far too slow to repeat inside a Telegram handler.
    state["watching"] = [
        {"key": m["key"], "chain": m["chain"], "slug": m["slug"],
         "title": m["title"], "source": m["source"], "prefs": m["prefs"]}
        for m in watched
    ]
    save_state(state)

    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        log(f"ERROR: {exc}")
        sys.exit(1)
