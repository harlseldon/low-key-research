# check-tickets

Polls Cinépolis for **new IMAX showtimes** of a movie at chosen cinemas and pushes them to Telegram.

Current config (`config.json`):

| Setting | Value |
|---|---|
| Movie | `la-odisea` |
| Cinemas | Perisur, Universidad (CDMX) |
| Experience | IMAX |
| Time filter | showtimes starting 17:00 or later |

Only **newly appeared** showtimes are reported. Every showtime already seen is
recorded in `state/seen.json` by its `sessionId`, so a normal run is silent.

## How it works

Cinépolis' web app is a Next.js client that talks to a GraphQL gateway at
`api-g.cinepolis.com`. The script calls two of its endpoints:

- `v1/billboards/graphql` → `billboard(countryId, movieId, cinemas, timezone)`
  returns ~5 days of showtimes across all requested cinemas in a single request.
  Each showtime carries `experience { name }` — that is where `IMAX` shows up.
- `shared-services/locations/graphql` → `cinemasById(...)` just to turn cinema
  ids into display names for the message.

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
  "movies": ["la-odisea"],
  "cinemas": ["cinepolis-perisur-cdmx", "cinepolis-universidad-cdmx"],
  "experience": "IMAX",
  "minHour": 17,
  "weekdays": null
}
```

- `movies` — slugs from the movie page URL, e.g.
  `cinepolis.com/mx/pelicula/la-odisea` → `la-odisea`. Multiple allowed.
- `experience` — substring matched against `experience` + `format`, so `"4DX"`,
  `"2D"`, or `""` (no filter) also work.
- `minHour` — local hour, `null` to disable.
- `weekdays` — list of Python weekday numbers (Mon=0 … Sun=6), e.g. `[5, 6]` for
  weekends only. `null` means every day.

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
check_tickets.py   the script (uv PEP 723 inline deps)
config.json        what to watch
run.sh             cron entrypoint: PATH + .env + logging
.env               Telegram secrets (gitignored)
state/seen.json    sessionIds already reported (gitignored, auto-pruned)
logs/              cron output (gitignored, rotated at 1 MB)
```

Runs on the Arch VPS and on macOS unchanged — `run.sh` probes `~/.local/bin`,
`/usr/bin` and `/opt/homebrew/bin` for `uv`.
