#!/usr/bin/env -S uv run --quiet --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["curl_cffi>=0.7"]
# ///
"""Watch Cinépolis for new IMAX showtimes and push them to Telegram.

Reads config.json next to this file, queries the Cinépolis GraphQL billboard
API, keeps a seen-sessions state file, and notifies only about showtimes it has
never reported before.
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

HERE = Path(__file__).resolve().parent
CONFIG_PATH = HERE / "config.json"
STATE_PATH = HERE / "state" / "seen.json"

BILLBOARD_URL = "https://api-g.cinepolis.com/v1/billboards/graphql"
# Public web-client key, extracted from the cinepolis.com JS bundle.
API_KEY = "lQM6Mkvri1iHksKKCfpAiwGXq0YUZA7Nn6XAXRPr4i13LwXo"

# Cloudflare rejects plain curl/requests on TLS fingerprint, so every call goes
# through curl_cffi's Chrome impersonation.
IMPERSONATE = "chrome"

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

CINEMAS_QUERY = """
query Cinemas($country_id: String!, $cinemas: String!) {
  cinemasById(country_id: $country_id, cinemas: $cinemas) {
    edges { node { id name cityId } }
  }
}
"""
LOCATIONS_URL = "https://api-g.cinepolis.com/shared-services/locations/graphql"


def log(msg: str) -> None:
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{stamp}] {msg}", file=sys.stderr)


def graphql(url: str, query: str, variables: dict) -> dict:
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
        timeout=60,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"HTTP {resp.status_code} from {url}: {resp.text[:200]}")
    payload = resp.json()
    if payload.get("errors"):
        raise RuntimeError(f"GraphQL errors from {url}: {json.dumps(payload['errors'])[:400]}")
    return payload["data"]


def cinema_names(country_id: str, cinemas: list[str]) -> dict[str, str]:
    """Map cinema ids to display names; fall back to the id if lookup fails."""
    try:
        data = graphql(LOCATIONS_URL, CINEMAS_QUERY, {"country_id": country_id, "cinemas": ",".join(cinemas)})
        return {e["node"]["id"]: e["node"]["name"] for e in data["cinemasById"]["edges"]}
    except Exception as exc:  # names are cosmetic, never fail the run over them
        log(f"warning: cinema name lookup failed ({exc})")
        return {}


def fetch_showtimes(cfg: dict, movie_id: str) -> list[dict]:
    data = graphql(
        BILLBOARD_URL,
        BILLBOARD_QUERY,
        {
            "countryId": cfg["countryId"],
            "movieId": movie_id,
            "cinemas": ",".join(cfg["cinemas"]),
            "timezone": cfg["timezone"],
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
                        }
                    )
    return out


def matches(show: dict, cfg: dict) -> bool:
    wanted = (cfg.get("experience") or "").upper()
    if wanted:
        found = f"{show.get('experience') or ''} {show.get('format') or ''}".upper()
        if wanted not in found:
            return False

    when = datetime.fromisoformat(show["datetime"])

    min_hour = cfg.get("minHour")
    if min_hour is not None and when.hour < min_hour:
        return False

    weekdays = cfg.get("weekdays")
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


def stamp_es(when: datetime) -> str:
    """strftime is locale-dependent, so build the Spanish label by hand."""
    return f"{DAYS_ES[when.weekday()]} {when.day:02d} {MONTHS_ES[when.month - 1]} · {when:%H:%M}"


def format_message(shows: list[dict], names: dict[str, str], cfg: dict) -> str:
    label = cfg.get("experience") or "nuevas"
    lines = [f"🎬 <b>{len(shows)} nueva(s) función(es) {html.escape(label)}</b>"]
    multi_movie = len(cfg["movies"]) > 1

    by_cinema: dict[str, list[dict]] = {}
    for show in shows:
        by_cinema.setdefault(show["cinemaId"], []).append(show)

    for cinema_id, group in sorted(by_cinema.items()):
        name = names.get(cinema_id, cinema_id)
        lines.append(f"\n📍 <b>{html.escape(name)}</b>")
        for show in sorted(group, key=lambda s: s["datetime"]):
            stamp = stamp_es(datetime.fromisoformat(show["datetime"]))
            bits = [b for b in (show.get("experience"), show.get("format"), show.get("language")) if b]
            movie = f"{show['movieId']} — " if multi_movie else ""
            lines.append(
                f"  • {html.escape(stamp)} — {html.escape(movie + ' / '.join(bits))} (sala {show.get('screen')})"
            )

    movies = sorted({s["movieId"] for s in shows})
    country = cfg["countryId"].lower()
    for movie_id in movies:
        lines.append(f"\n🔗 https://cinepolis.com/{country}/pelicula/{movie_id}")

    return "\n".join(lines)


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
        impersonate=IMPERSONATE,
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
        impersonate=IMPERSONATE,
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

    state = load_state()
    first_run = not state["seen"]

    shows = []
    for movie_id in cfg["movies"]:
        shows.extend(fetch_showtimes(cfg, movie_id))
    log(f"fetched {len(shows)} showtimes for {len(cfg['movies'])} movie(s)")

    wanted = [s for s in shows if matches(s, cfg)]
    log(f"{len(wanted)} match the {cfg.get('experience')} / minHour={cfg.get('minHour')} filter")

    new = [s for s in wanted if s["sessionId"] not in state["seen"]]

    if args.dry_run:
        for show in sorted(wanted, key=lambda s: s["datetime"]):
            flag = "NEW " if show["sessionId"] in {n["sessionId"] for n in new} else "    "
            print(f"{flag}{show['cinemaId']:34} {show['datetime']} sala {show['screen']:>3} "
                  f"{show.get('experience')}/{show.get('format')} [{show['sessionId']}]")
        log(f"dry run: {len(new)} would be reported as new")
        return 0

    silent = args.seed or (first_run and not args.notify_first_run)

    if not new:
        log("no new showtimes")
    elif silent:
        log(f"seeded {len(new)} showtime(s) without notifying")
    else:
        names = cinema_names(cfg["countryId"], cfg["cinemas"])
        notify_telegram(format_message(new, names, cfg))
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
