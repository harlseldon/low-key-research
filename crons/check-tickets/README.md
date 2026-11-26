# check-tickets

Polls **Cinépolis** and the **Cineteca Nacional** for new showtimes of the
movies you want to see, at the cinemas you choose, and pushes them to Telegram.

Both chains are watched by the same watchlist and the same preferences, but they
are polled, deduplicated and reported separately — alerts are grouped under a
🎟 Cinépolis and a 🎞 Cineteca Nacional heading.

What to watch comes from three places, merged every run:

| Source | Where it comes from |
|---|---|
| 📌 pinned | `movies` in `config.json` — slugs you always watch |
| 🟠 letterboxd | your Letterboxd watchlist, read through the local bridge |
| 💬 telegram | titles added with the `/cine` command (see below) |

Every movie carries its own preferences — which formats, which cinemas, how late
— resolved from three layers, most specific winning, field by field:

| | |
|---|---|
| 1. the entry | what `/cine` wrote for that exact film |
| 2. a `rule` | config patterns: *any* "dune" that appears → IMAX only |
| 3. `defaults` | everything else → any format, at Perisur and the three Cinetecas |

Layer 2 exists because a film arriving from **Letterboxd has no entry of its
own** to carry preferences. `"dune" → IMAX` is the only way to say "whenever this
turns up, I only care about IMAX".

Only **newly appeared** showtimes are reported. Every showtime already seen is
recorded in `state/seen.json` by its `sessionId`, so a normal run is silent.
Cineteca session ids are stored with a `cn-` prefix so the two chains' id spaces
cannot collide there.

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

## The second chain: Cineteca Nacional

Cineteca has three sedes, offered in `/cine` exactly like the Cinépolis cinemas:

| Venue id | Sede | `sede` code |
|---|---|---|
| `cineteca-mexico` | Cineteca México (Xoco) | `003` |
| `cineteca-artes` | Cineteca de las Artes | `002` |
| `cineteca-chapultepec` | Cineteca Chapultepec | `001` |

`cineteca.py` talks to `/obtener_cartelera.php` at the site root, the plain
JSON endpoint the cartelera page's own jQuery calls. (It used to live under
`ProyectoAlt/`; that copy now answers every request with `status: "error"`.) It takes `fecha` and `sede`, and
answers roughly a week ahead; past that every date is empty.

The whole window is fetched **once per run** and every watched film reads its
showtimes out of it — so Cineteca costs a fixed handful of calls no matter how
many films are followed, where Cinépolis needs one billboard call per film.

Three differences from Cinépolis are inherent, not missing work:

- **No experiences.** IMAX and 4DX are a Cinépolis vocabulary. Asking for one
  therefore excludes Cineteca, which is the right answer rather than a bug.
- **No screen or language**, so those are left off the alert lines.
- **No date on a showtime.** The endpoint answers one `fecha` at a time, so the
  date comes from the query and is pinned back onto each showtime.

### Matching a Spanish-only programme: TMDB

Cineteca programmes world cinema under Spanish release titles. *Tierra de mi
padre* is *Fatherland* on Letterboxd — and `Ojczyzna` in the original Polish,
so **even a perfect scrape of Cineteca's own original-title field would not
have matched it**. Roughly a third of its films publish no original title at
all.

What bridges the two is the full alternate-title set, so `tmdb.py` fetches it
once per film and caches it beside the scraped titles. `best_match` then tries
every name a film is known by.

This is **optional**. Without a key nothing breaks: matching falls back to the
titles the two chains publish themselves, and the run logs that it is doing so.
To turn it on, put a free key from themoviedb.org (Settings → API) in `.env`:

```sh
TMDB_API_KEY=...
# optional, defaults to es-MX — the language Cineteca's titles are in
TMDB_LANGUAGE=es-MX
```

The first run after that looks up every film in the window, so expect it to
take a minute and to surface films that were silently unmatched before. A film
TMDB genuinely does not have is marked `tmdbDone` and never asked about again;
a network failure is not marked, so it retries.

Cinépolis has the same problem from the other side: it sometimes publishes a
film **only** under its Mexican title. Dune 3 is "Duna: Parte Tres" in both its
`name` and its `originalName`, which scores 0.80 against Letterboxd's "Dune:
Part Three" — under the threshold, so it went unwatched through its whole
presale. Letterboxd entries carry an IMDb id, so `tmdb.local_title()` asks TMDB
for the Mexican title by that id (an exact lookup, not a search) and the
watchlist is matched under both names. The answers are cached in
`state/letterboxd-titles.json`; an upcoming film is asked again weekly, since
its local title can still change before release.

### Why the original titles are scraped

The cartelera JSON carries only the Spanish `titulo`, which a Letterboxd
watchlist will almost never match. The detail page shows
`Título (ORIGINAL TITLE, País, Año)`, so that one line is scraped per film and
cached in `state/cineteca-titles.json` — a film's original title never changes,
so each id is fetched exactly once. The year it yields also feeds `best_match`'s
remake guard.

### One film, two targets

A film booked by both chains resolves to **two targets** (`cinepolis:la-odisea`
and `cineteca:HO00010075`), matched independently against each chain's cartelera.
They share the film's preferences but are polled and remembered separately —
which is why a film can appear under both headings in one alert.

Preferences carry **one mixed list of cinemas**. Each target is polled only at
the venues of its own chain, so a `/cine` entry that chose Perisur alone has no
Cineteca venue and its Cineteca target is skipped with a line in the log. Use
`/cine` → ✏️ to add a sede to an existing entry.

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

### 5. The `/cine` listener

The cron only pushes. Answering `/cine` needs a process that stays up, so
`talleyrand_bot.py` runs as a systemd **user** service:

```bash
cp talleyrand-bot.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now talleyrand-bot
loginctl enable-linger "$USER"      # so it survives logout
```

It takes `TELEGRAM_BOT_TOKEN` from the same `.env` as the cron. `ALLOWED_CHAT_IDS`
restricts who may add films; left unset it falls back to `TELEGRAM_CHAT_ID`, so
the bot answers only its owner rather than anyone who finds it.

```bash
systemctl --user status talleyrand-bot
journalctl --user -u talleyrand-bot -f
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

  "cinemaChoices": [
    { "id": "cinepolis-perisur-cdmx",          "name": "Perisur" },
    { "id": "cinepolis-universidad-cdmx",      "name": "Universidad" },
    { "id": "cinepolis-satelite-cdmx",         "name": "Satélite" },
    { "id": "cinepolis-forum-buenavista-cdmx", "name": "Fórum Buenavista" }
  ],

  "letterboxd": { "enabled": true, "bridgeUrl": "http://127.0.0.1:5000",
                  "user": "seldon_hr", "list": "watchlist", "timeout": 180 },

  "extrasFile": "state/cine-watchlist.json",
  "movies": ["la-odisea"],

  "defaults": {
    "experiences": [],
    "cinemas": ["cinepolis-perisur-cdmx"],
    "minHour": null,
    "weekdays": null
  },

  "rules": [
    {
      "match": ["odisea", "odyssey", "dune", "duna"],
      "experiences": ["IMAX"],
      "cinemas": ["cinepolis-perisur-cdmx", "cinepolis-universidad-cdmx"],
      "minHour": 17
    }
  ],

  "matchThreshold": 0.87
}
```

- `movies` — slugs from the movie page URL, e.g.
  `cinepolis.com/mx/pelicula/la-odisea` → `la-odisea`. Always watched.
- `letterboxd` — see below. Set `enabled: false` to watch only pins and `/cine`.
- `list` — `watchlist`, or `list/<list-slug>` for a named Letterboxd list.
- `extrasFile` — where `/cine` writes. Relative to this directory.
- `cinemaChoices` mixes both chains; a venue's chain is read from its id,
  so Cineteca ids must keep the `cineteca-` prefix.
  These notifications are *sent* by the token in `.env`, which is a different bot
  from the one that *listens*, so the footer says where commands go. Set it to
  `null` if you ever put both on one bot.
- `cinemaChoices` — the shortlist `/cine` offers in its wizard. **Only a menu**:
  listing a cinema here does not watch it, so add freely. The bot filters it to
  cinemas that actually have the chosen experience.
- `defaults` and `rules` — preference layers 3 and 2. Both take the same fields:
  - `experiences` — **any-of** list matched against `experience` + `format`, e.g.
    `["IMAX", "4DX"]` reports either. `[]` means any format at all.
  - `cinemas` — where this movie is worth seeing.
  - `minHour` — local hour, `null` to disable.
  - `weekdays` — Python weekday numbers (Mon=0 … Sun=6), e.g. `[5, 6]` for
    weekends only. `null` means every day.
- `rules[].match` — **title patterns**, not slugs. The rule applies if any
  pattern appears in the movie's slug or either of its titles. Patterns rather
  than slugs because an unreleased film has no slug yet: `"dune"` will match Dune
  3 the day Cinépolis books it, and `"duna"` covers a Spanish-only booking.
- `matchThreshold` — 0–1 similarity needed to call a title a match. Raise it if
  you get false positives, lower it if a film you expected was missed. Check the
  effect with `--resolve`.

Fields merge one at a time, so a `/cine` entry that sets only an hour still picks
up its rule's formats. A value counts as *set* when it is present and not null —
which is why `cinemas: null` on an entry means "use the default" while
`experiences: []` means "any format was chosen deliberately".

The cartelera is fetched for the union of every cinema any layer names, so a film
is still *discovered* somewhere only one rule will act on. `cinemaChoices` is
deliberately excluded from that union — being on the menu is not the same as
being watched.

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

`/cine <title>` walks a short wizard and appends the result to
`state/cine-watchlist.json`, which this script reads every run:

| Step | Asks | Notes |
|---|---|---|
| 1 | which film | Cinépolis search, plus "track it until it opens" |
| 2 | which chains | Cinépolis, Cineteca, or both |
| 3 | which formats | **skipped unless Cinépolis was chosen** — formats are its vocabulary |
| 4 | which sedes | one screen per chosen chain, in turn |
| 5 | earliest showtime | |

Step 4 only offers the sedes of the chain it is asking about, and for Cinépolis
only those that can screen the formats picked in step 3.

Picking a chain but no sede inside it means **all of that chain's sedes** — the
chain was chosen deliberately a step earlier. Picking no chain at all is what
falls back to `defaults.cinemas`. `/cine` with no argument lists what is tracked, with an ✏️ button that
reopens the wizard on that entry and a 🗑 that drops it. An edit keeps the film's
`slug` and `query`, which is what makes it rewrite the entry in place instead of
appending a second one; `addedAt` survives. Entries with no `slug` are matched by title against the cartelera on
every run, so a film that has not opened yet waits there until it does.

The wizard lives in `talleyrand_bot.py`, a long-lived process kept up by
`talleyrand-bot.service` (see **Running**). It reads `cinemaChoices` from this
same `config.json` to build its buttons, and reaches Cinépolis through
`cinepolis.py` — one client, shared with the cron.

It shares the bot token in `.env` with the cron, which is safe because **only the
listener ever calls `getUpdates`**; the cron only sends. Two readers of the same
token fight and drop each other's messages, so never run a second one — note that
`check_tickets.py --find-chat-id` also calls `getUpdates`, so stop the service
before using it.

### `/refresh` — don't wait for the tick

Changing what a film tracks and then waiting up to ten minutes to see whether
it caught anything is the common case, so `/refresh` polls both carteleras
immediately. The same button appears right after the wizard saves an entry.

It takes the **same lock as `run.sh`**, so a manual check and the cron can
never both run and both report the same showtimes as new; if the cron already
holds it, the bot says so rather than queueing. The poll sends the normal alert
itself — the reply only reports whether there was anything.

The button the wizard leaves behind means something different from `/refresh`,
deliberately. `/refresh` is a manual tick: *what changed?* The button asks
**what is on for this film**, and answers whether or not those showtimes have
been reported before — having just changed what a film tracks, "nothing new
since last time" is not the question being asked.

That runs `check_tickets.py --show-entry <key>`, where the key identifies one
`/cine` entry. `resolve` tags each target with the entry that asked for it, so
one button covers a film at **both** chains. It leaves `state/seen.json` alone:
it is a view of what is on, not a report of what changed, and must not suppress
the next real alert.

### Every showtime is reported

Alerts used to cap each film at twelve showtimes and say "… y N más", then
truncate the whole message at 4000 characters if it was still too long. Now
nothing is dropped: the alert is split across as many messages as it takes,
and a split that interrupts a film repeats the chain, film and cinema headings
so the continuation still says what it is listing.

### `/watching` — what is actually being checked

`/cine` lists only what you added by Telegram. `/watching` lists every target
the last run resolved — pins, Letterboxd matches and Telegram entries alike —
grouped by chain, each with a 🗑.

It reads `state/seen.json`'s `watching` key, which the cron writes at the end of
every run, rather than resolving again: resolving means fetching both carteleras
and is far too slow for a Telegram handler. So the list is at most one tick
(10 min) stale.

Each line describes the target using **only its own chain's venues**, since
preferences carry one mixed list. A target with no venue in its own chain is
flagged — that is the same case the log reports as `no cinema selected,
skipped`, and ✏️ in `/cine` is the fix.

🗑 cannot *delete* a pin or a Letterboxd film: one lives in `config.json` and
the other on letterboxd.com. It records the target in
`state/cine-ignored.json` instead, which `watchlist.resolve` drops at the very
end — after every source has been merged, so a title ignored once stays ignored
no matter which source claims it next. ↩️ in the same view puts it back.

### Why a JSON file and not a database

The scale is a few dozen entries, one writer (the listener) and one reader (the cron),
and writes are already atomic via tmp+rename. A file also stays diffable next to
the config it extends. A database would earn its place once several people track
their own lists, or once notification history is worth keeping — and the answer
then is SQLite, not a server. That migration stays cheap because every read and
write already goes through `watchlist.py` here and `cine.py` in the bot.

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
check_tickets.py           cron entrypoint: filtering, state, Telegram (uv PEP 723 deps)
talleyrand_bot.py          long-lived Telegram listener: the /cine wizard
cine.py                    the watchlist file /cine writes and the cron reads
cinepolis.py               the four Cinépolis GraphQL endpoints (both halves use it)
cineteca.py                Cineteca Nacional: cartelera JSON + original-title scrape
tmdb.py                    alternate titles, so Spanish-only programmes match
watchlist.py               pins + Letterboxd + /cine → resolved slugs
config.json                what to watch
run.sh                     cron entrypoint: PATH + .env + logging
.env                       Telegram secrets (gitignored)
state/seen.json            sessionIds already reported (gitignored, auto-pruned)
state/cine-watchlist.json  written by /cine (gitignored)
state/cineteca-titles.json original titles by film_id, fetched once (gitignored)
state/cine-ignored.json    targets /watching was told to skip (gitignored)
logs/                      cron output (gitignored, rotated at 1 MB)
```

Runs on the Arch VPS and on macOS unchanged — `run.sh` probes `~/.local/bin`,
`/usr/bin` and `/opt/homebrew/bin` for `uv`.
