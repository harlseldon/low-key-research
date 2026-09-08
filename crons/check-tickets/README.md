# check-tickets

Polls Cinépolis for **new showtimes of the movies you want to see** at chosen
cinemas and pushes them to Telegram.

What to watch comes from three places, merged every run:

| Source | Where it comes from |
|---|---|
| 📌 pinned | `movies` in `config.json` — slugs you always watch |
| 🟠 letterboxd | your Letterboxd watchlist, read through the local bridge |
| 💬 telegram | titles added with movie-bot's `/cine` command |

Most films are worth seeing in any format at Perisur, so the default filter
passes every showtime there. A few are only worth it in IMAX — those are listed
in `imaxOnly` and get a stricter rule instead: IMAX only, 17:00 or later, and
Universidad joins Perisur as somewhere worth going.

Only **newly appeared** showtimes are reported. Every showtime already seen is
recorded in `state/seen.json` by its `sessionId`, so a normal run is silent.

## How it works

Cinépolis' web app is a Next.js client that talks to a GraphQL gateway at
`api-g.cinepolis.com`. `cinepolis.py` wraps four of its endpoints:

- `v2/billboards/graphql` → `movies(countryId, cinemas, limit)` returns the whole
  cartelera for the requested cinemas. Each entry carries `id` (the slug), `name`
  (localised) and **`originalName`** — usually the English title, which is what
  makes matching a Letterboxd watchlist possible at all.
  *(v1 has this query too but its resolver is broken; v2's works. That is the only
  reason both API versions appear in the code.)*
- `v1/billboards/graphql` → `billboard(countryId, movieId, cinemas, timezone)`
  returns ~5 days of showtimes for **one** movie across all requested cinemas.
  Each showtime carries `experience { name }` — that is where `IMAX` shows up.
  *(Only v1 answers this one.)*
- `shared-services/search/entities/graphql` → `searchEntities(countryId, search)`
  turns a typed title into a slug. Used by the bot's `/cine`.
- `shared-services/locations/graphql` → `cinemasById(...)` just to turn cinema
  ids into display names for the message.

### Resolving titles to slugs

`billboard()` needs a Cinépolis slug, but Letterboxd and Telegram both speak
titles, so `watchlist.py` fuzzy-matches them against the current cartelera
(accent-folded, tag-prefixes like `RE`/`TCF` stripped, year used as a guard
against remakes). A title nobody is showing simply resolves to nothing and is
retried next run — that is how a film like Dune 3, which has **no slug until it
is booked**, waits for its release.

The `x-apikey` header value is the public web-client key, lifted from the site's
JS bundle. No login is involved and nothing is purchased — this only reads the
same public listings the website shows.

**Cloudflare note:** the gateway blocks plain `curl`/`requests` on TLS
fingerprint (HTTP 403). Requests go through `curl_cffi` with Chrome
impersonation, which is why that is the script's one dependency.

## Deploy on the Arch VPS

### 1. Dependencies

Arch ships **no cron daemon** — `crontab` is not there until you install one.

```bash
sudo pacman -S --needed uv cronie git
sudo systemctl enable --now cronie
```

`uv` resolves the script's one dependency from the PEP 723 header at run time —
no venv, no `pip install`, nothing to keep in sync.

### 2. Clone

Run it as your normal user, not root — `run.sh` resolves `uv` through `$HOME`.

```bash
git clone <your-remote> ~/projects/low-key-research
cd ~/projects/low-key-research/crons/check-tickets
chmod +x run.sh check_tickets.py
```

### 3. Telegram credentials

`.env` is gitignored, so it never travels with the repo — create it on the VPS.

```bash
cp .env.example .env
$EDITOR .env               # follow the two steps in the comments
chmod 600 .env             # the bot token is a credential
./run.sh --test-telegram && tail -2 logs/check-tickets.log
```

### 4. Baseline, then schedule

```bash
uv run check_tickets.py --resolve   # which movies resolved, and under which rule
uv run check_tickets.py --dry-run   # what matches right now; sends/writes nothing
uv run check_tickets.py --seed      # record current showtimes silently
crontab -e
```

```cron
*/30 * * * * /home/YOUR_USER/projects/low-key-research/crons/check-tickets/run.sh
```

`run.sh` sets a `PATH` that finds `uv` (cron's own is minimal), sources `.env`,
rotates the log past 1 MB, and appends stdout+stderr to
`logs/check-tickets.log`.

```bash
tail -f logs/check-tickets.log      # the script's own output
journalctl -u cronie -f             # whether cron fired at all
```

### Updating

```bash
cd ~/projects/low-key-research && git pull
```

`.env`, `state/` and `logs/` are gitignored, so a pull never clobbers your
credentials or the seen-showtimes history.

### Timezone

The VPS is almost certainly UTC, while the API returns wall-clock times for
`America/Mexico_City`. The script pins its own process timezone to
`config.json`'s `timezone` at startup, so `minHour`, pruning and log stamps are
all correct regardless of the server clock. Nothing to configure — but this is
why the config carries a `timezone` field.

## Flags

| Flag | Effect |
|---|---|
| *(none)* | fetch, notify on new showtimes, update state |
| `--dry-run` | print every match with a `NEW` marker; sends nothing, writes nothing |
| `--resolve` | print the resolved watch list and which rule each movie gets, then exit |
| `--seed` | record current showtimes as seen without notifying |
| `--notify-first-run` | notify on the very first run instead of seeding silently |
| `--test-telegram` | send a test message and exit |
| `--find-chat-id` | list the chat ids that have messaged the bot |

### Telegram troubleshooting

`run.sh` redirects everything to `logs/check-tickets.log`, so a failed
`--test-telegram` looks silent. Read the log, or bypass the wrapper:

```bash
set -a; source .env; set +a
uv run check_tickets.py --test-telegram
```

| Error | Cause |
|---|---|
| `400 chat not found` | wrong `TELEGRAM_CHAT_ID`, or you never messaged the bot — a bot cannot open a conversation, so your chat id does not exist until you do |
| `401 Unauthorized` | wrong `TELEGRAM_BOT_TOKEN` |
| `404` | malformed token (the `bot<TOKEN>` URL did not resolve) |

To fix `chat not found`: open Telegram, send any message to your bot, then

```bash
set -a; source .env; set +a
uv run check_tickets.py --find-chat-id
```

and paste the printed id into `.env`. Personal chat ids are positive; group ids
are negative and must keep the leading `-`.

## Changing what is watched

Everything lives in `config.json`:

```json
{
  "countryId": "MX",
  "timezone": "America/Mexico_City",
  "cinemas": ["cinepolis-perisur-cdmx", "cinepolis-universidad-cdmx"],

  "letterboxd": {
    "enabled": true,
    "bridgeUrl": "http://127.0.0.1:5000",
    "user": "seldon_hr",
    "list": "watchlist",
    "timeout": 180
  },

  "extrasFile": "state/cine-watchlist.json",
  "movies": ["la-odisea"],
  "imaxOnly": ["odisea", "odyssey", "dune"],

  "filters": {
    "default": {
      "experience": "",
      "minHour": null,
      "weekdays": null,
      "cinemas": ["cinepolis-perisur-cdmx"]
    },
    "imax": {
      "experience": "IMAX",
      "minHour": 17,
      "weekdays": null,
      "cinemas": ["cinepolis-perisur-cdmx", "cinepolis-universidad-cdmx"]
    }
  },

  "matchThreshold": 0.87
}
```

- `movies` — slugs from the movie page URL, e.g.
  `cinepolis.com/mx/pelicula/la-odisea` → `la-odisea`. Always watched.
- `letterboxd` — see below. Set `enabled: false` to watch only pins and `/cine`.
- `list` — `watchlist`, or `list/<list-slug>` for a named Letterboxd list.
- `extrasFile` — where movie-bot's `/cine` writes. Relative to this directory.
- `imaxOnly` — **title patterns**, not slugs. A movie gets the `filters.imax`
  rule if any pattern appears in its slug or in either of its titles. Patterns
  are used rather than slugs because an unreleased film has no slug yet —
  `"dune"` will match Dune 3 the day Cinépolis books it.
- `filters.default` / `filters.imax` — the two rules. Each takes:
  - `experience` — substring matched against `experience` + `format`, so `"4DX"`,
    `"2D"`, or `""` (no filter) all work.
  - `minHour` — local hour, `null` to disable.
  - `weekdays` — Python weekday numbers (Mon=0 … Sun=6), e.g. `[5, 6]` for
    weekends only. `null` means every day.
  - `cinemas` — which cinemas this rule cares about; omit to use every cinema in
    the top-level `cinemas`. Universidad is listed **only** under `imax`, so it
    is reported for an IMAX booking and ignored for a Tradicional one, while
    Perisur is worth the trip either way.

The top-level `cinemas` stays the union of both rules: it is what the cartelera
is fetched for, so a film is still *discovered* at a cinema that only the IMAX
rule will act on.
- `matchThreshold` — 0–1 similarity needed to call a title a match. Raise it if
  you get false positives, lower it if a film you expected was missed. Check the
  effect with `--resolve`.

### The Letterboxd bridge

The watchlist is read from the `letterboxd-list-radarr` container that already
runs in the jellyfin stack for Radarr's import list — it scrapes the public
watchlist and caches it in Redis, so this script just consumes its JSON and adds
no scraping of its own.

That container is on the `jellyfin_default` docker network, while this script
runs on the host from cron, so the jellyfin compose file publishes it on
loopback:

```yaml
  letterboxd:
    ports:
      - "127.0.0.1:5000:5000"
```

Check it independently — a cold cache takes a while on the first request:

```bash
curl -s http://127.0.0.1:5000/seldon_hr/watchlist/ | head -c 200
```

If the bridge is down the run logs a warning and carries on with pins and
`/cine` entries only; it never takes the whole run down.

Three things worth knowing about it:

- **It walks every page.** `getList` follows the "next" link until there is none,
  so a 10-page watchlist comes back whole, not just the first 28 films.
- **Additions show up within 30 minutes.** The list is cached in Redis under
  `LIST_CACHE_TIMEOUT = 30 * 60`, so a film you add to Letterboxd is picked up on
  the first cron run after that key expires — nothing to restart or invalidate.
  (The `/film/<slug>/` keys never expire, but those hold immutable per-film TMDB
  metadata, not list membership, so they cannot make the list itself stale.)
- **Films with no TMDB id are dropped** — the bridge skips them because Radarr
  errors on an entry without one. Today that is exactly one of 256.

### Known limitation: Spanish-only titles

Matching leans on Cinépolis' `originalName`, which is normally the English title
and therefore lines up with Letterboxd. Some bookings — local releases, concert
films, film-cycle screenings — carry the Spanish title in *both* name fields. An
English-titled watchlist entry cannot match those. Pin the slug in `movies` if
you need one of them.

### Adding movies from Telegram

`/cine <title>` in movie-bot appends to `state/cine-watchlist.json`, which this
script reads every run. The bot writes, the cron reads — see `../../../movie-bot`.
Entries with no `slug` are matched by title against the cartelera on every run,
so a film that has not opened yet waits there until it does.

### All 15 IMAX cinemas in Mexico

```
cinepolis-perisur-cdmx                      Perisur (CDMX)
cinepolis-universidad-cdmx                  Universidad (CDMX)
cinepolis-satelite-cdmx                     Satélite (CDMX)
cinepolis-forum-buenavista-cdmx             Fórum Buenavista (CDMX)
cinepolis-galerias-guadalajara              Galerías Guadalajara
cinepolis-forum-tlaquepaque-guadalajara     Fórum Tlaquepaque (GDL)
cinepolis-galerias-monterrey                Galerías Monterrey
cinepolis-galerias-valle-oriente-monterrey  Galerías Valle Oriente (MTY)
cinepolis-angelopolis-puebla                Angelópolis (Puebla)
cinepolis-galerias-metepec-toluca           Galerías Metepec (Toluca)
cinepolis-plaza-rio-tijuana                 Plaza Río (Tijuana)
cinepolis-puerto-cancun                     Puerto Cancún
cinepolis-las-misiones-cd-juarez            Las Misiones (Cd. Juárez)
cinepolis-cuernavaca                        Galerías Cuernavaca
cinepolis-las-americas-veracruz             Las Américas Veracruz
```

## Files

```
check_tickets.py           entrypoint: filtering, state, Telegram (uv PEP 723 deps)
cinepolis.py               the four Cinépolis GraphQL endpoints
watchlist.py               pins + Letterboxd + /cine → resolved slugs
config.json                what to watch
run.sh                     cron entrypoint: PATH + .env + logging
.env                       Telegram secrets (gitignored)
state/seen.json            sessionIds already reported (gitignored, auto-pruned)
state/cine-watchlist.json  written by movie-bot's /cine (gitignored)
logs/                      cron output (gitignored, rotated at 1 MB)
```

Runs on the Arch VPS and on macOS unchanged — `run.sh` probes `~/.local/bin`,
`/usr/bin` and `/opt/homebrew/bin` for `uv`.
