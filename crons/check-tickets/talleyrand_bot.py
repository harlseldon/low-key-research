#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["pyTelegramBotAPI>=4.21", "curl_cffi>=0.7"]
# ///
"""Talleyrand — the Telegram side of check-tickets.

The cron (`check_tickets.py`) watches Cinépolis and pushes new showtimes. This
process is the other direction: it listens for `/cine` and writes what you want
watched into `state/cine-watchlist.json`, which the cron reads on its next run.

The two share one bot token, which is safe because only this process ever calls
getUpdates — the cron only ever sends. Never run two of these.

Long-lived; meant to be kept up by talleyrand-bot.service.
"""

import fcntl
import html
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
from pathlib import Path

import telebot
from telebot import types

import cine

BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]

# Who may drive the bot. Unset means "whoever the cron already reports to",
# which is the owner by definition — open-by-default would be wrong here.
_allowed_raw = os.environ.get("ALLOWED_CHAT_IDS") or os.environ.get("TELEGRAM_CHAT_ID", "")
ALLOWED = {int(x) for x in _allowed_raw.replace(" ", "").split(",") if x}

bot = telebot.TeleBot(BOT_TOKEN, parse_mode="HTML")

HERE = Path(__file__).resolve().parent
# The very lock run.sh takes, so a manual check and the cron cannot both run
# and both report the same showtimes as new.
RUN_LOCK = HERE / ".run.lock"
UV = shutil.which("uv") or "/usr/bin/uv"


def _check_now(entry_key: str | None = None) -> str:
    """Poll once, right now. Returns a line describing what happened.

    With an `entry_key` this asks for one film's showtimes outright, reported
    whether or not they have been seen before — pressing "check now" just after
    changing what a film tracks is asking what it has, not what changed. The
    periodic run keeps the opposite meaning, and this does not disturb it: the
    one-film listing leaves seen.json alone.
    """
    cmd = [UV, "run", "--quiet", str(HERE / "check_tickets.py")]
    if entry_key:
        cmd += ["--show-entry", entry_key]

    with open(RUN_LOCK, "w") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return "⏳ A check was already running — its results are on their way."
        try:
            proc = subprocess.run(cmd, cwd=HERE, capture_output=True,
                                  text=True, timeout=600)
        except subprocess.TimeoutExpired:
            return "⚠️ The check took too long and was stopped."

    out = (proc.stderr or "") + (proc.stdout or "")
    if proc.returncode != 0:
        last = [l for l in out.strip().splitlines() if l.strip()]
        detail = html.escape(last[-1][:200]) if last else f"exit {proc.returncode}"
        return f"⚠️ The check failed:\n<code>{detail}</code>"

    sent = re.search(r"show-entry .*: sent (\d+) showtime", out)
    if sent:
        return f"✅ {sent.group(1)} función(es) — listed above."
    if "show-entry" in out:
        return "✅ Checked — nothing on for that film right now."

    hit = re.search(r"notified (\d+) new showtime", out)
    if hit:
        return f"✅ Found {hit.group(1)} new showtime(s) — sent above."
    if "no new showtimes" in out:
        return "✅ Checked. Nothing new since last time."
    watching = re.search(r"watching (\d+) target", out)
    return f"✅ Checked {watching.group(1)} target(s)." if watching else "✅ Checked."


def _check_in_background(chat, message_id, entry_key=None):
    def work():
        result = _check_now(entry_key)
        try:
            bot.edit_message_text(result, chat, message_id)
        except Exception as exc:
            print(f"[refresh] could not report: {exc}", flush=True)
    threading.Thread(target=work, daemon=True).start()


def _start_check(chat, entry_key=None):
    sent = bot.send_message(
        chat, "🔄 Looking up its showtimes…" if entry_key
        else "🔄 Checking both carteleras now…")
    _check_in_background(chat, sent.message_id, entry_key)


def allowed(chat_id):
    return not ALLOWED or chat_id in ALLOWED


def deny(m):
    bot.reply_to(m, f"Not authorized. Your chat id is <code>{m.chat.id}</code> — "
                    f"add it to ALLOWED_CHAT_IDS.")


# ---- the wizard's scratch space ---------------------------------------------
# Callback data is capped at 64 bytes and slugs are long, so buttons carry a
# token into this map instead of the payload itself. A token holds the draft
# being built across the wizard's three steps. It is memory-only: a restart
# mid-wizard just means running /cine again.
_drafts = {}
_seq = 0


def _token(draft):
    global _seq
    _seq += 1
    key = str(_seq)
    _drafts[key] = draft
    for stale in list(_drafts)[:-64]:  # bounded over the bot's lifetime
        _drafts.pop(stale, None)
    return key


def _tick(on):
    return "✅" if on else "▫️"


# ---- handlers ---------------------------------------------------------------
@bot.message_handler(commands=["start", "help"])
def cmd_start(m):
    print(f"[start] chat={m.chat.id}", flush=True)
    if not allowed(m.chat.id):
        return deny(m)
    bot.reply_to(m,
        "🎬 <b>Cinema watch</b>\n\n"
        "I watch Cinépolis and message you when new showtimes appear for the "
        "films you care about.\n\n"
        "• <code>/cine &lt;title&gt;</code> — watch for it in cinemas\n"
        "• <code>/cine</code> — show the watchlist, with buttons to edit or remove\n"
        "• <code>/watching</code> — everything being watched, with 🗑 to stop one\n"
        "• <code>/refresh</code> — check both carteleras right now\n"
        "• just type a title — same as /cine\n\n"
        "<i>Your Letterboxd watchlist is already checked automatically; this "
        "list is for anything extra.</i>")


# The wizard walks: film → chains → formats → sedes of each chain → time.
# Every step edits the same message, so the whole thing is one card.

# --- step 2: which chains ----------------------------------------------------
def _chain_step(chat, message_id, key):
    d = _drafts[key]
    kb = types.InlineKeyboardMarkup(row_width=1)
    kb.add(*[types.InlineKeyboardButton(f"{_tick(name in d['chains'])} {label}",
                                        callback_data=f"cg:{key}:{i}")
             for i, (name, label) in enumerate(cine.CHAINS)])
    kb.add(types.InlineKeyboardButton(
        "▶️ Default cinemas" if not d["chains"] else "▶️ Next",
        callback_data=f"cgd:{key}"))
    bot.edit_message_text(
        f"🍿 <b>{html.escape(d['title'])}</b>\n\nWhere should I watch for it? "
        f"Pick one or both — I'll ask which sedes next.\n"
        f"<i>Or continue for the default cinemas.</i>",
        chat, message_id, reply_markup=kb)


# --- step 3: formats (Cinépolis only) ----------------------------------------
def _format_step(chat, message_id, key):
    d = _drafts[key]
    kb = types.InlineKeyboardMarkup(row_width=3)
    kb.add(*[types.InlineKeyboardButton(f"{_tick(e in d['experiences'])} {e}",
                                        callback_data=f"cf:{key}:{i}")
             for i, e in enumerate(cine.EXPERIENCES)])
    kb.add(types.InlineKeyboardButton(
        "▶️ Any format" if not d["experiences"] else "▶️ Next: sedes",
        callback_data=f"cfd:{key}"))
    bot.edit_message_text(
        f"🍿 <b>{html.escape(d['title'])}</b> · {html.escape(cine.CHAIN_LABEL['cinepolis'])}"
        f"\n\nWhich format(s)? Pick any number, or just continue for "
        f"<i>any format</i>.",
        chat, message_id, reply_markup=kb)


# --- step 4: the sedes of each chosen chain, one screen at a time ------------
def _begin_cinemas(chat, message_id, key):
    """Queue up the chains to ask sedes for, then show the first."""
    d = _drafts[key]
    d["_queue"] = list(d["chains"])
    d["_at"] = 0
    if not d["_queue"]:
        return _hour_step(chat, message_id, key)
    return _cinema_step(chat, message_id, key)


def _cinema_step(chat, message_id, key):
    d = _drafts[key]
    chain = d["_queue"][d["_at"]]
    label = cine.CHAIN_LABEL[chain]
    options = cine.cinemas_in(chain, d["experiences"])

    if not options:
        # Only reachable for Cinépolis, where a format can rule every cinema
        # out. Say so rather than offering sedes that cannot screen it.
        fmt = "/".join(d["experiences"])
        kb = types.InlineKeyboardMarkup()
        kb.add(types.InlineKeyboardButton("◀️ Pick another format",
                                          callback_data=f"cfb:{key}"))
        return bot.edit_message_text(
            f"🍿 <b>{html.escape(d['title'])}</b>\n\n"
            f"No {html.escape(label)} sede screens <b>{html.escape(fmt)}</b>.\n"
            f"<i>Add one to cinemaChoices in config.json, or pick another format.</i>",
            chat, message_id, reply_markup=kb)

    d["_cinemas"] = [c["id"] for c in options]
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.add(*[types.InlineKeyboardButton(f"{_tick(c['id'] in d['cinemas'])} {c['name']}",
                                        callback_data=f"cc:{key}:{i}")
             for i, c in enumerate(options)])
    more = d["_at"] + 1 < len(d["_queue"])
    picked_here = [c for c in d["cinemas"] if cine.chain_of(c) == chain]
    # Picking none means all of this chain's sedes, not none of them — the
    # chain was chosen deliberately on the step before.
    nxt = "▶️ Next chain" if more else "▶️ Next: earliest time"
    kb.add(types.InlineKeyboardButton(
        nxt if picked_here else f"▶️ All sedes · {nxt[2:].strip()}",
        callback_data=f"ccd:{key}"))

    step = f" ({d['_at'] + 1}/{len(d['_queue'])})" if len(d["_queue"]) > 1 else ""
    narrowed = ("\n<i>Only sedes that screen it.</i>"
                if chain == "cinepolis" and d["experiences"] else "")
    bot.edit_message_text(
        f"🍿 <b>{html.escape(d['title'])}</b>\n\n"
        f"Which {html.escape(label)} sede{step}?{narrowed}",
        chat, message_id, reply_markup=kb)


# --- step 5: earliest time ---------------------------------------------------
def _hour_step(chat, message_id, key):
    d = _drafts[key]
    kb = types.InlineKeyboardMarkup(row_width=3)
    kb.add(*[types.InlineKeyboardButton(label, callback_data=f"ct:{key}:{i}")
             for i, (_, label) in enumerate(cine.HOUR_CHOICES)])
    bot.edit_message_text(
        f"🍿 <b>{html.escape(d['title'])}</b>\n\nEarliest showtime you would go to?",
        chat, message_id, reply_markup=kb)


def _render_cine(chat):
    entries = cine.load().get("movies") or []
    if not entries:
        return bot.send_message(chat,
            "🍿 <b>Cinema watchlist</b> is empty.\n\n"
            "Your Letterboxd watchlist is already being checked automatically — "
            "this list is for anything <i>extra</i>.\n\n"
            "<code>/cine dune</code> to add one.")
    kb = types.InlineKeyboardMarkup()
    lines = ["🍿 <b>Cinema watchlist</b> (extra to Letterboxd)\n"]
    for i, e in enumerate(entries, 1):
        waiting = "  ⏳ <i>not in cartelera yet</i>" if not e.get("slug") else ""
        lines.append(f"{i}. <b>{html.escape(e.get('title') or e['query'])}</b>{waiting}\n"
                     f"    <i>{html.escape(cine.describe(e))}</i>")
        label = (e.get("title") or e.get("query") or "")[:22]
        kb.row(
            types.InlineKeyboardButton(
                f"✏️ {i}. {label}", callback_data="ce:" + _token({"key": cine._key(e)})),
            types.InlineKeyboardButton(
                "🗑", callback_data="cx:" + _token({"key": cine._key(e)})),
        )
    bot.send_message(chat, "\n".join(lines), reply_markup=kb)


def _offer(m, term):
    """Search Cinépolis for `term` and offer the matches as buttons."""
    try:
        results = cine.search(term)[:6]
    except Exception as e:
        return bot.reply_to(m, f"⚠️ Cinépolis error: {html.escape(str(e))}")

    kb = types.InlineKeyboardMarkup()
    for r in results:
        kb.add(types.InlineKeyboardButton(r["name"][:60], callback_data="cn:" + _token(
            {"slug": r["id"], "title": r["name"], "query": term,
             "chains": [], "experiences": [], "cinemas": [], "minHour": None})))
    # Cinépolis only knows films it has already booked, so an unreleased title
    # finds nothing. Keeping the raw query lets the cron pick it up on release.
    kb.add(types.InlineKeyboardButton(
        f"⏳ Track “{term}” until it opens"[:60], callback_data="cn:" + _token(
            {"slug": None, "title": term, "query": term,
             "chains": [], "experiences": [], "cinemas": [], "minHour": None})))

    head = ("Pick the one to track:" if results else
            f"Nothing in the cartelera matches <b>{html.escape(term)}</b> yet — "
            f"it may not have opened.")
    bot.reply_to(m, head, reply_markup=kb)


SOURCE_ICON = {"pinned": "📌", "letterboxd": "🟠", "telegram": "💬"}


def _target_prefs(target):
    """Describe a target using only its own chain's venues.

    Preferences carry one mixed list, so a Cinépolis target would otherwise
    claim the Cineteca sedes it will never be polled at.
    """
    prefs = dict(target["prefs"])
    mine = [c for c in (prefs.get("cinemas") or [])
            if cine.chain_of(c) == target["chain"]]
    if not mine:
        # Exactly the case the cron logs as "no cinema selected, skipped".
        return "⚠️ no sede chosen here — not being checked"
    prefs["cinemas"] = mine
    return cine.describe(prefs)


def _render_watching(chat):
    """Everything the last cron run resolved, grouped by chain, each removable."""
    ignored = cine.load_ignored()
    # Filtered here as well as in the cron: the list is the *last* run's work,
    # so without this a title stays on screen for up to ten minutes after you
    # tap 🗑 and the button appears to have done nothing.
    targets = [t for t in cine.watching() if t["key"] not in ignored]

    if not targets and not ignored:
        return bot.send_message(chat,
            "🎬 Nothing resolved yet.\n\n"
            "<i>This lists what the last run actually watched — wait for the "
            "next tick (every 10 min), then ask again.</i>")

    kb = types.InlineKeyboardMarkup()
    lines = [f"🎬 <b>Watching now</b> ({len(targets)})"]

    by_chain = {}
    for t in targets:
        by_chain.setdefault(t["chain"], []).append(t)

    for chain, label in cine.CHAINS:
        group = by_chain.get(chain) or []
        if not group:
            continue
        lines.append(f"\n{label}")
        for t in sorted(group, key=lambda x: x["title"].lower()):
            icon = SOURCE_ICON.get(t["source"], "🎞")
            lines.append(f"  {icon} <b>{html.escape(t['title'])}</b>\n"
                         f"      <i>{html.escape(_target_prefs(t))}</i>")
            kb.row(types.InlineKeyboardButton(
                f"🗑 {t['title']}"[:58],
                callback_data="cw:" + _token({"key": t["key"], "title": t["title"]})))

    if ignored:
        lines.append("\n🚫 <b>Ignored</b>")
        for key, info in sorted(ignored.items(), key=lambda kv: kv[1].get("title", "")):
            lines.append(f"  <s>{html.escape(info.get('title') or key)}</s>")
            kb.row(types.InlineKeyboardButton(
                f"↩️ {info.get('title') or key}"[:58],
                callback_data="cu:" + _token({"key": key})))

    lines.append("\n<i>🗑 stops reporting a title without touching your "
                 "Letterboxd watchlist or the pins in config.</i>")
    bot.send_message(chat, "\n".join(lines), reply_markup=kb)


@bot.message_handler(commands=["refresh"])
def cmd_refresh(m):
    print(f"[refresh] chat={m.chat.id}", flush=True)
    if not allowed(m.chat.id):
        return deny(m)
    _start_check(m.chat.id)


@bot.message_handler(commands=["watching"])
def cmd_watching(m):
    print(f"[watching] chat={m.chat.id}", flush=True)
    if not allowed(m.chat.id):
        return deny(m)
    _render_watching(m.chat.id)


@bot.message_handler(commands=["cine"])
def cmd_cine(m):
    print(f"[cine] chat={m.chat.id} text={m.text!r}", flush=True)
    if not allowed(m.chat.id):
        return deny(m)
    parts = (m.text or "").split(maxsplit=1)
    if len(parts) < 2:
        return _render_cine(m.chat.id)
    _offer(m, parts[1].strip())


@bot.callback_query_handler(
    func=lambda c: c.data.split(":")[0] in (
        "cn", "cg", "cgd", "cf", "cfd", "cfb", "cc", "ccd", "ct", "cx", "ce",
        "cw", "cu", "cr"))
def on_cine_cb(c):
    chat = c.message.chat.id
    if not allowed(chat):
        return bot.answer_callback_query(c.id, "Not authorized")

    parts = c.data.split(":")
    kind, key = parts[0], parts[1]
    arg = parts[2] if len(parts) > 2 else None

    draft = _drafts.get(key)
    if draft is None:
        return bot.answer_callback_query(c.id, "That button expired — run /cine again")

    if kind == "cr":                                    # check right now
        bot.answer_callback_query(c.id, "Checking…")
        return _start_check(chat, draft.get("entry"))

    if kind == "cw":                                    # stop watching a target
        cine.ignore(draft["key"], draft.get("title") or draft["key"], chat_id=chat)
        bot.answer_callback_query(c.id, "Ignored")
        print(f"[watching] chat={chat} ignored {draft['key']}", flush=True)
        return _render_watching(chat)

    if kind == "cu":                                    # watch it again
        gone = cine.unignore(draft["key"])
        bot.answer_callback_query(c.id, "Back on" if gone else "Already back")
        print(f"[watching] chat={chat} un-ignored {draft['key']}", flush=True)
        return _render_watching(chat)

    if kind == "cx":
        entries = cine.load().get("movies") or []
        index = next((i for i, e in enumerate(entries) if cine._key(e) == draft["key"]), None)
        gone = cine.remove(index)
        bot.answer_callback_query(c.id, "Removed" if gone else "Already gone")
        print(f"[cine] chat={chat} removed {(gone or {}).get('title')!r}", flush=True)
        return _render_cine(chat)

    mid = c.message.message_id
    if kind == "ce":                                    # edit an existing entry
        entry = next((e for e in (cine.load().get("movies") or [])
                      if cine._key(e) == draft["key"]), None)
        if entry is None:
            return bot.answer_callback_query(c.id, "That entry is gone — run /cine again")
        # Keeping slug and query identical is what makes the save update this
        # entry in place rather than appending a second one.
        chosen = list(entry.get("cinemas") or [])
        fresh = _token({
            "slug": entry.get("slug"),
            "title": entry.get("title") or entry["query"],
            "query": entry["query"],
            # Which chains it already covers, so the first step opens ticked.
            "chains": [name for name, _ in cine.CHAINS
                       if any(cine.chain_of(c) == name for c in chosen)],
            "experiences": list(entry.get("experiences") or []),
            "cinemas": chosen,
            "minHour": entry.get("minHour"),
        })
        bot.answer_callback_query(c.id)
        # The list message is not the wizard's; give the wizard its own to edit.
        sent = bot.send_message(
            chat, f"✏️ Editing <b>{html.escape(entry.get('title') or entry['query'])}</b>…")
        return _chain_step(chat, sent.message_id, fresh)

    if kind == "cn":                                    # movie picked → chains
        bot.answer_callback_query(c.id)
        return _chain_step(chat, mid, key)

    if kind == "cg":                                    # toggle one chain
        name = cine.CHAINS[int(arg)][0]
        draft["chains"] = ([x for x in draft["chains"] if x != name]
                           if name in draft["chains"] else draft["chains"] + [name])
        # Dropping a chain drops the sedes already picked inside it.
        draft["cinemas"] = [c for c in draft["cinemas"]
                            if cine.chain_of(c) in draft["chains"]]
        bot.answer_callback_query(c.id)
        return _chain_step(chat, mid, key)

    if kind == "cgd":
        bot.answer_callback_query(c.id)
        # Formats only mean anything to Cinépolis, so a Cineteca-only request
        # is never asked about them.
        if "cinepolis" in draft["chains"]:
            return _format_step(chat, mid, key)
        draft["experiences"] = []
        return _begin_cinemas(chat, mid, key)

    if kind == "cfb":                                   # back to formats
        bot.answer_callback_query(c.id)
        return _format_step(chat, mid, key)

    if kind == "cf":                                    # toggle one format
        exp = cine.EXPERIENCES[int(arg)]
        draft["experiences"] = ([e for e in draft["experiences"] if e != exp]
                               if exp in draft["experiences"]
                               else draft["experiences"] + [exp])
        # Narrowing the format can drop a Cinépolis cinema that cannot screen
        # it; Cineteca sedes are unaffected, having no formats to fail.
        allowed_ids = {x["id"] for x in cine.cinemas_in("cinepolis", draft["experiences"])}
        draft["cinemas"] = [x for x in draft["cinemas"]
                            if cine.chain_of(x) != "cinepolis" or x in allowed_ids]
        bot.answer_callback_query(c.id)
        return _format_step(chat, mid, key)

    if kind == "cfd":
        bot.answer_callback_query(c.id)
        return _begin_cinemas(chat, mid, key)

    if kind == "cc":                                    # toggle one cinema
        cid = draft["_cinemas"][int(arg)]
        draft["cinemas"] = ([x for x in draft["cinemas"] if x != cid]
                            if cid in draft["cinemas"] else draft["cinemas"] + [cid])
        bot.answer_callback_query(c.id)
        return _cinema_step(chat, mid, key)

    if kind == "ccd":                                   # done with this chain
        bot.answer_callback_query(c.id)
        chain = draft["_queue"][draft["_at"]]
        if not any(cine.chain_of(x) == chain for x in draft["cinemas"]):
            # Chose the chain but no sede inside it: take all of them, which is
            # what selecting the chain asked for.
            draft["cinemas"] += list(draft.get("_cinemas") or [])
        draft["_at"] += 1
        if draft["_at"] < len(draft["_queue"]):
            return _cinema_step(chat, mid, key)
        return _hour_step(chat, mid, key)

    # kind == "ct": last step, save it
    draft["minHour"] = cine.HOUR_CHOICES[int(arg)][0]
    entry, created = cine.add(
        draft["query"], slug=draft["slug"], title=draft["title"],
        experiences=draft["experiences"], cinemas=draft["cinemas"],
        min_hour=draft["minHour"], chat_id=chat)
    bot.answer_callback_query(c.id, "Tracking" if created else "Updated")
    print(f"[cine] chat={chat} {'added' if created else 'updated'} {entry['title']!r} "
          f"slug={entry['slug']} {cine.describe(entry)}", flush=True)

    waiting = "" if entry["slug"] else "\n⏳ Not in the cartelera yet — I'll keep checking."
    kb = types.InlineKeyboardMarkup()
    kb.add(types.InlineKeyboardButton(
        "🔄 Show its showtimes",
        callback_data="cr:" + _token({"entry": cine.entry_key(entry)})))
    bot.edit_message_text(
        f"🍿 Tracking <b>{html.escape(entry['title'])}</b>\n"
        f"<i>{html.escape(cine.describe(entry))}</i>{waiting}\n\n"
        f"You'll get a message when new showtimes appear, or check straight away.",
        chat, c.message.message_id, reply_markup=kb)


@bot.message_handler(func=lambda m: True, content_types=["text"])
def on_text(m):
    """This bot has one job, so a bare title means the same as /cine <title>."""
    print(f"[text] chat={m.chat.id} text={m.text!r}", flush=True)
    if not allowed(m.chat.id):
        return deny(m)
    term = (m.text or "").strip()
    if term:
        _offer(m, term)


def _shutdown(signum, _frame):
    # systemd stops us with SIGTERM on every restart. Without this the process
    # dies mid-poll with a non-zero status and the journal reports a failure
    # that never happened.
    print(f"[talleyrand] signal {signum}; stopping", flush=True)
    bot.stop_polling()
    sys.exit(0)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)
    try:
        # Puts the commands in Telegram's menu; without it /watching is only
        # discoverable by reading /help.
        bot.set_my_commands([
            types.BotCommand("cine", "Add a film, or list what you added"),
            types.BotCommand("watching", "Everything being watched, with 🗑"),
            types.BotCommand("refresh", "Check both carteleras right now"),
            types.BotCommand("help", "What this bot does"),
        ])
    except Exception as exc:  # cosmetic; never keep the bot from starting
        print(f"[talleyrand] could not set command menu: {exc}", flush=True)
    print(f"[talleyrand] listening; allowed={sorted(ALLOWED) or 'ANY'}", flush=True)
    bot.infinity_polling(timeout=30, long_polling_timeout=30)
