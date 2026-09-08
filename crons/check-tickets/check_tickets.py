#!/usr/bin/env -S uv run --quiet --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["curl_cffi>=0.7"]
# ///
"""Watch Cinépolis for new showtimes of the movies you want, push to Telegram.

What to watch comes from three places (see watchlist.py): slugs pinned in
config.json, your Letterboxd watchlist via the local bridge, and titles added
from Telegram with movie-bot's /cine command.

Most films are worth seeing in any format, so the default filter lets every
showtime through. A few are worth seeing only in IMAX — list those in
config.json's `imaxOnly` and they get the stricter `filters.imax` rule instead.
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

import cinepolis
import watchlist

HERE = Path(__file__).resolve().parent
CONFIG_PATH = HERE / "config.json"
STATE_PATH = HERE / "state" / "seen.json"


def log(msg: str) -> None:
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{stamp}] {msg}", file=sys.stderr)


def rule_for(movie: dict, cfg: dict) -> dict:
    filters = cfg.get("filters") or {}
    return filters.get("imax" if movie.get("imaxOnly") else "default") or {}


def cinemas_for(rule: dict, cfg: dict) -> list[str]:
    """Which cinemas this rule cares about.

    Not every cinema is worth the trip for every film — Universidad is only
    listed under the IMAX rule, so a Tradicional booking there is ignored while
    an IMAX one is reported. Falls back to every configured cinema.
    """
    return rule.get("cinemas") or cfg["cinemas"]


def matches(show: dict, rule: dict) -> bool:
    wanted = (rule.get("experience") or "").upper()
    if wanted:
        found = f"{show.get('experience') or ''} {show.get('format') or ''}".upper()
        if wanted not in found:
            return False

    when = datetime.fromisoformat(show["datetime"])

    min_hour = rule.get("minHour")
    if min_hour is not None and when.hour < min_hour:
        return False

    weekdays = rule.get("weekdays")
    if weekdays and when.weekday() not in weekdays:
        return False

    return True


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


def stamp_es(when: datetime) -> str:
    """strftime is locale-dependent, so build the Spanish label by hand."""
    return f"{DAYS_ES[when.weekday()]} {when.day:02d} {MONTHS_ES[when.month - 1]} · {when:%H:%M}"


# Telegram rejects a sendMessage body over 4096 characters, and a film that
# has just opened can easily bring 40+ showtimes across five days.
MAX_SHOWS_PER_MOVIE = 12


def format_message(shows: list[dict], movies: dict[str, dict], names: dict[str, str], cfg: dict) -> str:
    """Group by movie, then by cinema — several movies can now fire at once."""
    lines = [f"🎬 <b>{len(shows)} nueva(s) función(es)</b>"]
    country = cfg["countryId"].lower()

    by_movie: dict[str, list[dict]] = {}
    for show in shows:
        by_movie.setdefault(show["movieId"], []).append(show)

    for movie_id, movie_shows in sorted(by_movie.items(), key=lambda kv: movies[kv[0]]["title"]):
        movie = movies[movie_id]
        icon = SOURCE_ICON.get(movie["source"], "🎞")
        tag = " · <i>solo IMAX</i>" if movie.get("imaxOnly") else ""
        lines.append(f"\n{icon} <b>{html.escape(movie['title'])}</b>{tag}")

        # Soonest first, so the ones that survive the cap are the useful ones.
        shown = sorted(movie_shows, key=lambda s: s["datetime"])
        dropped = max(0, len(shown) - MAX_SHOWS_PER_MOVIE)
        shown = shown[:MAX_SHOWS_PER_MOVIE]

        by_cinema: dict[str, list[dict]] = {}
        for show in shown:
            by_cinema.setdefault(show["cinemaId"], []).append(show)

        for cinema_id, group in sorted(by_cinema.items()):
            lines.append(f"  📍 {html.escape(names.get(cinema_id, cinema_id))}")
            for show in sorted(group, key=lambda s: s["datetime"]):
                stamp = stamp_es(datetime.fromisoformat(show["datetime"]))
                bits = [b for b in (show.get("experience"), show.get("format"), show.get("language")) if b]
                lines.append(
                    f"    • {html.escape(stamp)} — {html.escape(' / '.join(bits))} (sala {show.get('screen')})"
                )

        if dropped:
            lines.append(f"  <i>… y {dropped} función(es) más</i>")
        lines.append(f"  🔗 https://cinepolis.com/{country}/pelicula/{movie_id}")

    text = "\n".join(lines)
    if len(text) > 4000:  # last-resort guard: many movies at once
        text = text[:3900].rsplit("\n", 1)[0] + "\n\n<i>… mensaje truncado</i>"
    return text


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
    movies = {m["slug"]: m for m in watched}

    if args.resolve:
        for movie in watched:
            rule = rule_for(movie, cfg)
            flag = "IMAX-only" if movie.get("imaxOnly") else "any format"
            where = ", ".join(c.replace("cinepolis-", "").replace("-cdmx", "") for c in cinemas_for(rule, cfg))
            print(f"{movie['source']:<11} {movie['slug']:<44} {flag:<10} "
                  f"minHour={str(rule.get('minHour')):<4} [{where}]  {movie['title']}")
        log(f"{len(watched)} movie(s) would be polled")
        return 0

    if not watched:
        log("nothing to watch — no pins, no watchlist matches, no /cine entries")
        return 0
    log(f"watching {len(watched)} movie(s): {', '.join(m['slug'] for m in watched)}")

    state = load_state()
    first_run = not state["seen"]

    wanted: list[dict] = []
    for movie in watched:
        rule = rule_for(movie, cfg)
        try:
            shows = cinepolis.showtimes(
                cfg["countryId"], movie["slug"], cinemas_for(rule, cfg), cfg["timezone"]
            )
        except Exception as exc:
            # One bad slug must not cost us the other movies' showtimes.
            log(f"warning: {movie['slug']}: {exc}")
            continue
        hits = [s for s in shows if matches(s, rule)]
        log(f"  {movie['slug']}: {len(hits)}/{len(shows)} showtime(s) match")
        wanted.extend(hits)

    new = [s for s in wanted if s["sessionId"] not in state["seen"]]

    if args.dry_run:
        for show in sorted(wanted, key=lambda s: (s["movieId"], s["datetime"])):
            flag = "NEW " if show["sessionId"] not in state["seen"] else "    "
            print(f"{flag}{show['movieId']:<34} {show['cinemaId']:<34} {show['datetime']} "
                  f"sala {show['screen']:>3} {show.get('experience')}/{show.get('format')} [{show['sessionId']}]")
        log(f"dry run: {len(new)} of {len(wanted)} would be reported as new")
        return 0

    silent = args.seed or (first_run and not args.notify_first_run)

    if not new:
        log("no new showtimes")
    elif silent:
        log(f"seeded {len(new)} showtime(s) without notifying")
    else:
        try:
            names = cinepolis.cinema_names(cfg["countryId"], cfg["cinemas"])
        except Exception as exc:  # names are cosmetic, never fail the run over them
            log(f"warning: cinema name lookup failed ({exc})")
            names = {}
        notify_telegram(format_message(new, movies, names, cfg))
        log(f"notified {len(new)} new showtime(s)")

    for show in wanted:
        state["seen"][show["sessionId"]] = {"datetime": show["datetime"], "cinemaId": show["cinemaId"]}
    state["seen"] = prune(state["seen"])
    state["lastRun"] = datetime.now().isoformat(timespec="seconds")
    save_state(state)

    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        log(f"ERROR: {exc}")
        sys.exit(1)
