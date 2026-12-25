#!/usr/bin/env python3
"""Switch Claude Desktop to another of your own accounts, with the same Code chats: by a click, or by itself when an
account runs out of usage.

Each account gets its own Claude data folder, opened with Claude's --user-data-dir option, so each stays signed in. You
sign in to each one once, in Claude's own window. A switch asks Claude to quit the normal way, brings the other account's
chat list up to date (sync_claude_chats.py does the copying), and opens Claude on that account's folder.

It never uses, copies or stores a sign-in, uses the network, needs administrator rights, or force-closes Claude. Once
opened, it opens again by itself when you sign in to the computer, so a restart brings Claude and your work back. It reads
which account a folder belongs to from Claude's config.json, where Claude also keeps its sign-in, encrypted; it takes only
the two ids. Usage comes from what Claude has already written on this computer: its plan-usage-history.json, and the
usage-limit stops in your chats.

An account in reserve is left alone, on all of your linked computers: nothing opens it until you press Use on it.

Run it with no arguments for the window, or with --list, --switch NAME, --add NAME or --reserve NAME. A chat inside
Claude uses --ask NAME, which has the open window do the switch. --try checks on this computer, with two throwaway
accounts, that switching works; your own Claude stays open and your own chats are not involved.
"""
import argparse
import calendar
import json
import math
import os
import platform
import queue
import re
import shutil
import sys
import threading
import time
import uuid
from bisect import bisect_right
from collections import namedtuple
from contextlib import contextmanager
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
import sync_claude_chats as sync  # noqa: E402

SETTINGS = "claude_desktop_config.json"
USAGE = "usage.json"
ADDED = "added.json"  # When "Add account" had a second Claude open.
SHOWN_NAME = "switcher-name.txt"  # In an account's folder: the name it is shown under, and on a second line its account id.
UNNAMED = "Unnamed account"  # Until its email address is known.
NAMES = "names.json"  # {account id: [at, the name the person gave it, or ""]}
EMAILS = "emails.json"  # {account id: [at, its email address]}
ASKED = "asked.json"  # What --ask leaves for the open window.
ASK_AGE = 10 * 60  # A switch in progress can keep the window from answering for a few minutes.
STARTUP = "startup.json"  # {"stopped": why this computer gets no startup entry any more, or None; "notice": True}
SWITCHED = "switched.json"  # When the switcher last opened Claude, for the notice to the chats: {"at", "from", "to"}.
HOLD = "hold.json"  # What --hold leaves for it.
RESERVE = "reserve.json"  # {account id: [at, whether it is in reserve]}
TRAVELS = {"reserved": RESERVE, "names": NAMES, "emails": EMAILS}  # What linked computers share about each account.
HOLD_LONGEST = 240  # Minutes. A forgotten hold must not keep the chats stopped all night.
SHARED = "Claude Accounts"  # The folder in a cloud drive through which the person's computers see each other.
DAY = 86400
WEEK = 7 * DAY
TAIL = 8 * 1024 * 1024  # How much of the end of each chat is searched for limit stops and unfinished work.
JOB_ENDED = re.compile(r"<task-id>([^<]+)</task-id>(?=(?:(?!</task-notification>).)*?<status>)")  # One notice can list several.
LOCK_WAIT = 6 * 60  # How long a switch waits for a scheduled chat copy, which Windows ends after five minutes.
OPEN_WAIT = 180  # How long the tryout gives Claude to open.
START_WAIT = 20  # After a restart: time for the desktop, and a Claude that starts by itself, to come up.
LOOK = 60  # How often the open window looks whether to switch by itself.
LATE_ANSWERS = 60
RECENT = 15 * 60  # What each look reads: the chats used in the last while. The first one reads a week.
COUNTDOWN = 60  # How long the person can still say "Not now".
TRIES = 3  # How often a switch by itself may go wrong for one limit stop before it is left to the person.
REST = 5 * 60  # Between two switches by itself, so that trouble never turns into a burst of restarts.
SIGN_IN_WAIT = 15 * 60  # How long an added account gets to be signed in before the switcher stops waiting.

# Claude's own marks on a chat it was still working on when it quit, and what would hold a resume back. It resumes the
# marked chats by itself the next time it opens; REMOTE asks it the same way to reconnect Remote Control.
CUT_OFF = """interruptedByQuitAt interruptedUnseenResume interruptedAwaitingPerson interruptedByQuitFor interruptedAgentsOnly
interruptedAtPermissionsCard interruptedInMadeFolder interruptedByAppCrash quitCutOthersTurn turnOpenAt turnOpenFor
lastTurnCutShort stoppedUntilPersonSends""".split()
REMOTE = "remoteControlLiveAtUpdateQuit"

SAVE_WAIT = 45  # Chromium saves new cookies, the sign-in among them, every 30 seconds.
REMOTE_TRY = re.compile(r"^\[?(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d).*?"
                        r"(Enabling|Failed to toggle) remote control for (?:session )?(local_[0-9a-f-]+)", re.M)

# Times in seconds; None where Claude has recorded nothing. week: when the account's week next resets.
Usage = namedtuple("Usage", "out_until percent seen week", defaults=(None,) * 4)


class Blocked(sync.Unsure):
    """Claude could not be opened, or did not stay open. Nothing is tried again by itself after this: a program that keeps
    trying what a computer stops looks like an attack, and gets the computer cut off."""


def account_name(profile):
    """The name an account is shown under. name_accounts() keeps it in the account's folder."""
    file = profile.root / SHOWN_NAME
    name, _, account = file.read_text(encoding="utf-8").partition("\n") if file.exists() else ("", "", "")
    if name and account in ("", profile.account):
        return name
    # Without the file it is a folder from before; with another account's name in it, somebody signed in by hand.
    return profile.root.name.removeprefix("Claude-").replace("-", " ") if profile.added and not name else UNNAMED


def known_name(state_dir, account):
    """The name the person gave an account, else its email address, else ""."""
    return marks(state_dir, NAMES).get(account, [0, ""])[1] or marks(state_dir, EMAILS).get(account, [0, ""])[1]


def name_accounts(system, state_dir):
    """Have each account shown under the same name on all linked computers, whatever folder it is in."""
    profiles, taken = system.data_folders(), set()
    for profile in profiles:
        file = profile.root / SHOWN_NAME
        typed = file.read_text(encoding="utf-8") if file.exists() else ""
        if profile.account and typed and "\n" not in typed:  # What the person typed at "Add account".
            kind = EMAILS if "@" in typed else NAMES
            if profile.account not in marks(state_dir, kind):
                set_mark(state_dir, kind, profile.account, typed)
    learn_emails(state_dir, {p.account for p in profiles if p.account})
    for profile in profiles:
        shown = name = known_name(state_dir, profile.account) or account_name(profile)
        while shown.lower() in taken:  # The same account in two folders, for example.
            shown = f"{name} ({len(taken) + 1})"
        taken.add(shown.lower())
        if profile.account and shown != account_name(profile):
            (profile.root / SHOWN_NAME).write_text(f"{shown}\n{profile.account}", encoding="utf-8")


def learn_emails(state_dir, accounts):
    """Claude Code notes the email address of the account it last signed in to, and keeps older copies of that note."""
    missing, home = accounts - set(marks(state_dir, EMAILS)), Path.home()
    if missing:
        for file in (home / ".claude.json", home / ".claude.json.backup", *(home / ".claude/backups").glob(".claude.json.*")):
            try:
                signed_in_as = sync.read(file).get("oauthAccount") or {}
            except (OSError, ValueError, sync.Unsure):
                continue  # Not there, or being written.
            learn_email(state_dir, signed_in_as.get("accountUuid"), signed_in_as.get("emailAddress"))


def learn_email(state_dir, account, email):
    if account and email and marks(state_dir, EMAILS).get(account, [0, ""])[1] != email:
        set_mark(state_dir, EMAILS, account, email)


def folder_name(name):
    folder = "-".join(re.findall(r"[A-Za-z0-9]+", name))[:40].strip("-")
    if not folder or folder.lower() == "3p":
        raise sync.Unsure("Type the account's email address, or any name with letters or numbers.")
    return folder


def find(system, name):
    """The account with this name. A part of the name will do if only one account has it."""
    asked, profiles = " ".join(name.split()).lower(), system.data_folders()
    found = ([p for p in profiles if account_name(p).lower() == asked]
             or [p for p in profiles if asked and asked in account_name(p).lower()])
    if len(found) != 1:
        raise sync.Unsure(f"There {'is no account' if not found else 'are several accounts'} named {name}.")
    return found[0]


def again(system, profile):
    """The same account as it is now."""
    return next(p for p in system.data_folders() if p.root == profile.root)


def rename(system, state_dir, name, new):
    """Show an account under another name, on all linked computers; with new="" under its email address."""
    profile, new = find(system, name), " ".join(new.split())[:60]
    if not profile.account:
        raise sync.Unsure(f"Nobody has signed in to {name} yet.")
    if any(account_name(p).lower() == new.lower() and p.account != profile.account for p in system.data_folders()):
        raise sync.Unsure(f"There already is an account named {new}.")
    if not new and profile.account not in marks(state_dir, EMAILS):
        raise sync.Unsure("Its email address is not known yet. It is learned when a chat is opened on that account.")
    set_mark(state_dir, NAMES, profile.account, new)
    name_accounts(system, state_dir)
    return account_name(again(system, profile))


def marks(state_dir, kind):
    """What the person chose for each account, or what is known about it: {account id: [at, value]}."""
    file = state_dir / kind
    return sync.read(file) if file.exists() else {}


def set_mark(state_dir, kind, account, value):
    """The later mark counts, also over one from another computer whose clock is ahead."""
    known = marks(state_dir, kind)
    sync.save(state_dir / kind, known | {account: [max(time.time(), known.get(account, [0])[0] + 1), value]})


def in_reserve(state_dir):
    """The ids of the accounts in reserve."""
    return {account for account, (_, reserved) in marks(state_dir, RESERVE).items() if reserved}


def reserve(system, state_dir, name):
    """Put an account in reserve. One that only another computer has can be given by its id."""
    account = name.lower() if re.fullmatch(sync.UUID, name.lower()) else find(system, name).account
    if not account:
        raise sync.Unsure(f"Nobody has signed in to {name} yet.")
    left_alone = in_reserve(state_dir) | {account}
    if all(p.account in left_alone for p in system.data_folders() if signed_in(p)):
        raise sync.Unsure("This is the only account left to use here. Add another one, or press Use on one, first.")
    set_mark(state_dir, RESERVE, account, True)


def refuse_reserved(system, state_dir, name):
    """For everything but the person's own press on Use."""
    if find(system, name).account in in_reserve(state_dir):
        raise sync.Unsure(f"{name} is in reserve. Choose another account, or press Use on it in the switcher's window.")


def signed_in(profile):
    return bool(profile.account and profile.org)


def chat_list(profile):
    return profile.root / "claude-code-sessions" / profile.account / profile.org


def switches(system, state_dir):
    """(time, account, organization) of each time Claude opened an account to work on it, oldest first. The sign-ins of
    "Add account" are left out: the person went on working in the Claude beside it."""
    file, found = state_dir / ADDED, []
    spans = sync.read(file) if file.exists() else []
    for at, account, org in sync.read_log(system.logs())[0]:
        when = time.mktime(time.strptime(at, "%Y-%m-%d %H:%M:%S")) if at else 0
        if not any(start <= when <= end for start, end in spans):
            found.append((when, account, org))
    return found


@contextmanager
def signing_in_beside(state_dir):
    """Remember when "Add account" had a second Claude open. The end is a guess until it is known."""
    file, start = state_dir / ADDED, time.time() - 5
    spans = sync.read(file) if file.exists() else []
    sync.save(file, spans + [[start, start + SIGN_IN_WAIT + 10 * 60]])
    try:
        yield
    finally:
        sync.save(file, spans + [[start, time.time() + 5]])


def no_longer_beside(state_dir):
    """Before a switch: an "Add account" that was cut short has only a guessed end, which must not cover this switch."""
    file, latest = state_dir / ADDED, time.time() - 1  # Claude's log has whole seconds only.
    if file.exists():
        sync.save(file, [[start, min(end, latest)] for start, end in sync.read(file)])


def last_open(profiles, sign_ins):
    """The account that is open, or was open last: its chat list is the newest."""
    for profile in profiles:
        if profile.running and signed_in(profile):
            return profile
    latest = sign_ins[-1][1:] if sign_ins else None
    return next((p for p in profiles if signed_in(p) and (p.account, p.org) == latest), None)


# Usage ---------------------------------------------------------------------------------------------------------------

def histories():
    """{Claude Code's id of a chat: its history files}. They are looked up by that id and not by the chat's folder, because
    Claude shortens long folder names, and a chat whose folder moved can still have its history under the old name."""
    found, projects = {}, Path.home() / ".claude" / "projects"
    if projects.is_dir():
        long_paths = "\\\\?\\" if os.name == "nt" else ""  # Lets Windows open paths of 260 characters and more.
        for folder in os.scandir(long_paths + str(projects)):
            for file in os.scandir(folder.path) if folder.is_dir() else ():
                if file.name.endswith(".jsonl"):
                    found.setdefault(file.name.removesuffix(".jsonl"), []).append(Path(file.path))
    return found


def recent_lines(profile, since):
    """(chat, the last lines of its history) for each of this account's chats used since then."""
    files = histories()
    for path in chat_list(profile).glob("local_*.json"):
        chat = sync.read(path)
        used = [(file.stat().st_mtime, file) for file in files.get(chat.get("cliSessionId"), ()) if file.is_file()]
        if not used or max(used)[0] < since:
            continue  # The chat ran on another computer, has not started, or was not used since.
        history = max(used)[1]
        with sync.open_source(history) as source:
            source.seek(max(0, history.stat().st_size - TAIL))
            yield chat["sessionId"], source.read().split(b"\n")[1:]


def entries(lines, *signs):
    """(time, entry) for each line that holds one of these signs."""
    for line in lines:
        if any(sign in line for sign in signs):
            try:
                entry = json.loads(line)
            except ValueError:
                continue  # Claude is still writing this line.
            if entry.get("timestamp"):
                yield calendar.timegm(time.strptime(entry["timestamp"][:19], "%Y-%m-%dT%H:%M:%S")), entry


def limit_reset(answer):
    """When the usage limit resets, if this answer is a usage-limit stop."""
    if answer.get("error") == "rate_limit":
        limit = (answer.get("apiErrorParams") or {}).get("rate_limit_info") or answer.get("quotaLimits") or {}
        return limit.get("resetsAt")
    return None


def recent_turns(profile, since):
    """(time, reset time or None) for each recent answer in this account's chats. With a reset time it is a usage-limit
    stop; without one, the account still answered something that was asked at that time."""
    for _, lines in recent_lines(profile, since):
        asked = 0  # An answer already under way when the limit came says nothing about the usage left since.
        for at, entry in entries(lines, b'"type":"assistant"', b'"type":"user"'):
            if entry["type"] == "user":
                asked = at
            elif entry["type"] == "assistant":
                if limit_reset(entry):
                    yield at, limit_reset(entry)
                elif not entry.get("isApiErrorMessage") and entry["message"].get("model") != "<synthetic>":
                    yield asked, None


def together(one, other):
    """Two records of usage as one: for each account and each kind of record, the later one."""
    return {account: {kind: max(row[kind] for row in (one.get(account, {}), other.get(account, {})) if kind in row)
                      for kind in one.get(account, {}) | other.get(account, {})} for account in one | other}


def record_usage(system, state_dir, since):
    """What Claude has recorded about each account: {account: {"stopped": [at, resets], "answered": at, "week": a weekly
    reset, "used": [at, percent of the week]}}, brought up to date from the chats used since then."""
    profiles, found = system.data_folders(), {}
    sign_ins = switches(system, state_dir)
    starts, accounts = [at for at, *_ in sign_ins if at], [account for at, account, _ in sign_ins if at]
    source = last_open(profiles, sign_ins)
    for at, resets in recent_turns(source, since) if source else ():
        index = bisect_right(starts, at) - 1
        if index < 0:
            continue  # Before the oldest sign-in still in Claude's log.
        news = {"answered": at} if resets is None else {"stopped": [at, resets]}
        if resets and resets - at > 5 * 3600:
            news["week"] = resets  # The other limit is the five-hour one.
        found = together(found, {accounts[index]: news})
    owners = {p.org: p.account for p in profiles if signed_in(p)}
    for history in (p.root / "plan-usage-history.json" for p in profiles):
        for sample in sync.read(history).get("samples", []) if history.exists() else ():
            if sample.get("org") in owners and "sd" in sample["u"]:
                found = together(found, {owners[sample["org"]]: {"used": [sample["t"] / 1000, sample["u"]["sd"]]}})
    saved = state_dir / USAGE
    found = together(sync.read(saved) if saved.exists() else {}, found)
    sync.save(saved, found)
    return found


def read_usage(records):
    """{account: Usage}. An account is out if its latest answer was a usage-limit stop that has not reset yet."""
    now, usage = time.time(), {}
    for account, row in records.items():
        stopped, resets = row.get("stopped", (0, 0))
        week = row.get("week")
        if week and week <= now:
            week += math.ceil((now - week) / WEEK) * WEEK  # It resets at the same time every week.
        seen, percent = row.get("used", (None, None))
        if seen and seen < max(now - WEEK, (week or 0) - WEEK):
            seen = percent = None  # From an earlier week.
        # For a moment after a limit stop, Claude may still answer another chat.
        out = resets > now and stopped > row.get("answered", 0) - LATE_ANSWERS
        usage[account] = Usage(resets if out else None, percent, seen, week)
    return usage


def clock(at):
    """5:20 PM today, Fri 3:00 PM, or Dec 31, 5:00 AM when the weekday could be taken for another week's."""
    then = time.localtime(at)
    text = time.strftime("%I:%M %p", then).lstrip("0")
    if time.strftime("%x", then) == time.strftime("%x"):
        return text
    return time.strftime("%a " if abs(at - time.time()) < 6 * DAY else "%b %d, ", then) + text


def with_email(profile, state_dir, text):
    """The email address goes first, unless the account is shown under it anyway."""
    email = marks(state_dir, EMAILS).get(profile.account, [0, ""])[1]
    return f"{email}  ·  {text}" if email and email.lower() not in account_name(profile).lower() else text


def status(profile, usage, reserved=()):
    if not signed_in(profile):
        return "Not signed in yet"
    use = usage.get(profile.account, Usage())
    text = f"Out of usage until {clock(use.out_until)}" if use.out_until else "No usage limit seen"
    if profile.running:
        text = "Open now. " + text if use.out_until else "Open now"
    if profile.account in reserved:
        text = "In reserve. " + text if use.out_until or profile.running else "In reserve"
    if use.percent is not None:
        text += f"  ·  {use.percent:g}% of the week used at {clock(use.seen)}"
    if use.week and use.week != use.out_until:
        text += f"  ·  week resets {clock(use.week)}"
    return text


# Switching by itself, and the person's other computers ---------------------------------------------------------------

def next_account(profiles, current, usage, failed, reserved=()):
    """The account to go on with: the one with usage left whose week resets soonest, so that no usage expires unused. One
    that was almost used up when Claude last recorded it comes last, and so does one where a switch went wrong (failed:
    {name: how often}). Never one in reserve."""
    def order(profile):
        use = usage.get(profile.account, Usage())
        return (failed.get(account_name(profile), 0), (use.percent or 0) >= 97, use.week or math.inf, use.percent or 0,
                profile.account)
    return min((p for p in profiles if signed_in(p) and p.account != current.account and p.account not in reserved
                and not usage.get(p.account, Usage()).out_until), key=order, default=None)


def standstill(profiles, usage, reserved=()):
    """Why nothing is switched by itself although it may be needed, or None."""
    now_open = [p for p in profiles if p.running and p.pid and signed_in(p)]
    if len(now_open) > 1:
        return (f"Two Claudes are open, on {' and '.join(map(account_name, now_open))}, so nothing is switched by itself. "
                "Close the one you do not need.")
    out_until = now_open and usage.get(now_open[0].account, Usage()).out_until
    if not out_until or next_account(profiles, now_open[0], usage, {}, reserved):
        return None
    waiting = [account_name(p) for p in profiles if not signed_in(p) and p.account not in reserved]
    return (f"{account_name(now_open[0])} is out of usage until {clock(out_until)}, and no other account can take over yet."
            + (f" Press Sign in for: {', '.join(waiting)}." if waiting else ""))


def sign_in_due(system, profiles):
    """What to tell the person if Claude has noted that the open account's sign-in is too old, or None. It goes on
    working, but Remote Control needs a new one."""
    for profile in profiles:
        if profile.running and signed_in(profile):
            due = False
            for folder in system.logs():
                with sync.open_source(folder / "main.log") as log:
                    log.seek(max(0, (folder / "main.log").stat().st_size - TAIL // 4))
                    for line in log.read().decode("utf-8", "replace").split("\n"):
                        if f"latched session_stale_relogin for cacheKey=acct:{profile.account}|" in line:
                            due = True
                        elif "[signin] cookie sessionKey set" in line:
                            due = False
            if due:
                return (f"Claude wants you to sign in again on {account_name(profile)}. Until you do, your phone and your "
                        "other computers may not reach the chats here.")
    return None


def own_disks():
    """Windows: the disks of this computer, network disks left out. Google Drive appears as one, under any free letter."""
    if os.name != "nt":
        return []
    import ctypes
    return [Path(f"{letter}:/") for letter in "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
            if ctypes.windll.kernel32.GetDriveTypeW(f"{letter}:\\") == 3]


def shared_folder():
    """The folder "Claude Accounts" in a cloud drive on this computer, if the person made one, or None."""
    home = Path.home()
    drives = [Path(os.environ[name]) for name in ("OneDriveCommercial", "OneDriveConsumer", "OneDrive") if os.environ.get(name)]
    drives += [home / "Library" / "Mobile Documents" / "com~apple~CloudDocs", home / "iCloudDrive", home / "Dropbox",
               home / "My Drive"] + [disk / "My Drive" for disk in own_disks()]
    stored = home / "Library" / "CloudStorage"
    drives += [place for drive in (sorted(stored.iterdir()) if stored.is_dir() else ()) for place in (drive, drive / "My Drive")]
    return next((drive / SHARED for drive in drives if (drive / SHARED).is_dir()), None)


class Computers:
    """What each of the person's computers tells the others, in a file of its own: the account it is on, the last choice of
    an account as [at, account], what it knows about usage, and what TRAVELS names. This computer keeps its own copy, so
    that trouble with the shared folder only means that the others are not seen for a while."""

    def __init__(self, state_dir):
        self.state_dir = state_dir
        self.name, self.file = platform.node().split(".")[0] or "This computer", state_dir / "this-computer.json"
        self.mine = sync.read(self.file) if self.file.exists() else {"computer": self.name, "chosen": [0, ""]}
        self.others, self.trouble, self.folder, notes = [], None, None, []
        try:
            self.folder = shared_folder()
            notes = sorted(self.folder.glob("computer-*.json")) if self.folder else []
        except OSError as e:
            self.trouble = str(e)
        for path in notes:
            try:
                other = sync.read(path)
                at, account = other["chosen"]
                read_usage(together(other["usage"], {}))  # Damaged numbers show here.
                for key in TRAVELS:
                    other[key] = {account: [float(when), value] for account, (when, value) in other.get(key, {}).items()
                                  if isinstance(value, bool if key == "reserved" else str)}
                if other["computer"] != self.name and max(at, other["at"]) < time.time() + DAY:
                    self.others.append(other)
            except Exception:  # Half synced, or damaged: that computer is seen again with its next note.
                continue
        # Kept here too: an account stays in reserve while the computer that said so cannot be reached.
        for key, kind in TRAVELS.items():
            mine = marks(state_dir, kind)
            newest = dict(mine)
            for other in self.others:
                for account, mark in other[key].items():
                    newest[account] = max(mark, newest.get(account, [0]))
            if newest != mine:
                sync.save(state_dir / kind, newest)

    def usage(self, records):
        for other in self.others:
            records = together(records, other["usage"])
        return records

    def tell(self, current, records, chosen=None):
        """Write this computer's note, if it says something new or is ten minutes old."""
        news = self.mine | {"usage": records, "chosen": chosen or self.mine["chosen"],
                            **{key: marks(self.state_dir, kind) for key, kind in TRAVELS.items()}}
        if current:
            news |= {"account": current.account, "name": account_name(current)}
        if news != self.mine or time.time() - self.mine.get("at", 0) > 600:
            self.mine = news | {"at": time.time()}
            sync.save(self.file, self.mine)
        if self.folder:
            note = self.folder / f"computer-{re.sub(r'[^A-Za-z0-9-]', '-', self.name)}.json"
            try:
                if not note.exists() or sync.source_bytes(note) != self.file.read_bytes():
                    sync.save(note, self.mine)
            except (OSError, sync.Unsure) as e:
                self.trouble = str(e)

    def choice(self, account):
        """A choice made now: newer than every one known, even if another computer's clock is ahead."""
        return [max(time.time(), *(note["chosen"][0] + 1 for note in (self.mine, *self.others))), account]

    def newer_choice(self):
        """The computer with the newest choice of an account, if that is another one."""
        last = max(self.others, key=lambda other: other["chosen"], default=None)
        return last if last and last["chosen"] > self.mine["chosen"] else None

    def lines(self, profiles):
        """What the window says about the other computers, with each account by the name it has here."""
        names = {p.account: account_name(p) for p in profiles if p.account}
        for other in self.others:
            account = other.get("account")
            name = names.get(account) or known_name(self.state_dir, account) or other.get("name", "no account")
            yield (f"{other['computer']}: on {name}"
                   f"{'' if account in names or not account else ' (not signed in here)'}, seen {clock(other['at'])}")
        if self.trouble:
            yield f"The folder that links your computers cannot be used right now: {self.trouble}"
        elif not self.folder:
            yield "Not linked with your other computers."
        elif not self.others:
            yield "Linked. No other computer has left its note yet."


Move = namedtuple("Move", "name why chosen key")  # key: what "Not now" is remembered by.


def next_move(system, state_dir, since, held=(), failed=None):
    """(the switch to make now without being asked, or None; usage; the other computers). held: the switches the person
    said "Not now" to, and those that went wrong too often."""
    computers = Computers(state_dir)
    name_accounts(system, state_dir)
    records = computers.usage(record_usage(system, state_dir, since))
    usage, profiles = read_usage(records), system.data_folders()
    running = [p for p in profiles if p.running and signed_in(p)]
    computers.tell(running[0] if len(running) == 1 else None, records)
    if len(running) != 1:
        return None, usage, computers  # Claude is closed, or the person has two open: theirs to decide.
    current, other, reserved = running[0], computers.newer_choice(), in_reserve(state_dir)
    there = next((p for p in profiles if other and signed_in(p) and p.account == other["chosen"][1]), None)
    if there and there.account not in {current.account, *reserved} and not usage.get(there.account, Usage()).out_until:
        name = account_name(there)
        follow = Move(name, f"{other['computer']} moved to {name}.", other["chosen"], tuple(other["chosen"]))
        if follow.key not in held:
            return follow, usage, computers
    out_until = usage.get(current.account, Usage()).out_until
    leave = current.account in reserved  # Put in reserve while it was open, here or on another computer.
    following = next_account(profiles, current, usage, failed or {}, reserved) if out_until or leave else None
    key = (current.account, "reserve" if leave else out_until)
    if not following or key in held:
        return None, usage, computers
    why = "is in reserve" if leave else f"is out of usage until {clock(out_until)}"
    return Move(account_name(following), f"{account_name(current)} {why}.", None, key), usage, computers


def ask(state_dir, name):
    """Leave word for the open window: switch to this account, or without a name, come to the front."""
    sync.save(state_dir / ASKED, {"name": name, "at": time.time()})


def hold(state_dir, minutes):
    """Have the window make no switch by itself for this long; returns until when. An earlier, longer hold stays."""
    if minutes < 1:
        raise sync.Unsure("Give the number of minutes, 1 or more. A hold ends by itself.")
    until = max(held_until(state_dir), time.time() + 60 * min(minutes, HOLD_LONGEST))
    sync.save(state_dir / HOLD, {"until": until})
    return until


def held_until(state_dir):
    file = state_dir / HOLD
    return sync.read(file)["until"] if file.exists() else 0


@contextmanager
def only_window(system, state_dir):
    """True for the one switcher window of this computer; two could switch against each other."""
    with (state_dir / "window.lock").open("a+b") as held:
        yield system.lock(held)


# Switching -----------------------------------------------------------------------------------------------------------

@contextmanager
def no_other_copy(system, state_dir, say):
    """Hold both locks of sync_claude_chats.py, so a scheduled copy cannot run during a switch."""
    with (state_dir / "sync.lock").open("a+b") as copy, (state_dir / "sidebar-plan.lock").open("a+b") as plan:
        deadline = time.monotonic() + LOCK_WAIT
        for lock in (copy, plan):
            while not system.lock(lock):
                say("Waiting for a chat copy to finish…")
                if time.monotonic() > deadline:
                    raise sync.Unsure("Another chat copy is still running. Try again in a few minutes.")
                time.sleep(0.5)
        yield


def written(profile):
    return {path.name: path.stat().st_mtime_ns for path in chat_list(profile).glob("local_*.json")}


def running_since():
    """{chat: when its turn began} for the chats Claude is working on now, from Claude Code's own list of its sessions."""
    found = {}
    for path in (Path.home() / ".claude" / "sessions").glob("*.json"):
        try:
            run = sync.read(path)
        except (FileNotFoundError, ValueError):
            continue  # It ended, or is being written this moment.
        if run.get("entrypoint") == "claude-desktop" and run.get("status") == "busy":
            found[run.get("hostSessionId")] = (run.get("statusUpdatedAt") or 0) / 1000
    return found


def left_undone(profile, running):
    """The chats that a switch, a restart, a crash or a usage limit stopped in the past day, going by their histories: an
    open turn, a limit stop as the last answer, or a background job that was running, or ended without an answer from the
    chat since. As Claude closes, it writes that its jobs were killed or failed, and nobody hears it."""
    since = time.time() - DAY
    found = {chat for chat, began in running.items() if began > since}  # One of these may have no history yet.
    for chat, lines in recent_lines(profile, since):
        row = sync.read(chat_list(profile) / f"{chat}.json")
        crashed = row.get("interruptedByQuitAt") if row.get("interruptedByAppCrash") else None
        began = max(running.get(chat, 0), (row.get("turnOpenAt") or crashed or 0) / 1000)
        finished, limited, jobs, unheard = 0, False, set(), set()
        for at, entry in entries(lines, b'"type":"assistant"', b'"toolUseResult"', b"<task-notification>"):
            result = entry.get("toolUseResult")
            if entry["type"] == "assistant" and not entry.get("isSidechain"):
                failed = entry.get("isApiErrorMessage")
                if entry["message"].get("model") == "<synthetic>" and not failed:
                    continue  # Claude Code's own filler, not an answer.
                limited = bool(limit_reset(entry)) and at > since
                if not failed:
                    unheard.clear()
                    finished = at if entry["message"].get("stop_reason") not in (None, "tool_use") else finished
            elif isinstance(result, dict) and at > since:
                jobs.add(result.get("backgroundTaskId"))
                jobs.add(result.get("agentId") if result.get("status") == "async_launched" else None)
                jobs.discard(result.get("task_id"))  # Stopped on purpose.
                unheard.discard(result.get("task_id"))
            if result is None:
                ended = jobs & set(JOB_ENDED.findall(json.dumps(entry)))
                unheard |= ended
                jobs -= ended
        found.discard(chat)
        if limited or unheard or jobs - {None} or began > max(since, finished):
            found.add(chat)
    return found


def carry_chats(state, leaving, target):
    """Bring one account's closed chat list up to date from another's. What is set on a chat, such as archived, comes from
    the account where Claude wrote it last."""
    folders = {str(chat_list(p)): (chat_list(p), p, p is leaving, p is leaving) for p in (leaving, target)}
    theirs, ours = written(leaving), written(target)
    own = {name for name in theirs.keys() & ours.keys() if ours[name] > theirs[name]}
    actions, state["seen"], _, _ = sync.plan(folders, {**state, "stamps": None}, own)
    sync.write(actions)
    state.pop("stamps", None)  # The next full pass looks at every account again.
    hand_over_work(leaving, target)


def mark_work(profile, undone):
    """Put Claude's own marks on the chats left undone, and on those with Remote Control on, where it did not get to them
    itself. Claude picks up every chat marked as undone; whether Remote Control is allowed it still checks."""
    now = int(time.time() * 1000)
    for path in chat_list(profile).glob("local_*.json"):
        row, marks = sync.read(path), {}
        if row.get("interruptedByAppCrash"):  # Claude opened after a crash and left this chat for the person.
            row = {k: v for k, v in row.items() if k not in ("interruptedByAppCrash", "interruptedByQuitAt")}
        if path.stem in undone and not row.get("interruptedByQuitAt"):
            marks = {"interruptedByQuitAt": now, "interruptedAwaitingPerson": False}
        if row.get("interruptedUnseenResume"):  # Cut off again before anyone looked; with this set, Claude resumes only once.
            marks["interruptedUnseenResume"] = None
        if sync.remote_on(row) and (row.get("lastActivityAt") or 0) > now - WEEK * 1000:
            marks[REMOTE] = {"at": now, "accountId": profile.account}
        if marks and not row.get("isArchived"):
            sync.save(path, row | marks)


def cut_off_at(row):
    return row.get("interruptedByQuitAt") or row.get("turnOpenAt") or 0


def hand_over_work(leaving, target):
    """Move the marks to the account that opens next, so Claude resumes and reconnects those chats there, by its own
    rules, and not a second time in the account it left. Of two marks on one chat the later one counts: a crash can leave
    an old one behind."""
    for path in chat_list(leaving).glob("local_*.json"):
        row, there = sync.read(path), chat_list(target) / path.name
        if row.get("isArchived") or not (cut_off_at(row) or row.get(REMOTE)) or not there.is_file():
            continue
        chat = sync.read(there)
        if cut_off_at(row) > cut_off_at(chat):  # With a mark missing, Claude waits for the person; so take each as it is, null included.
            chat = {k: v for k, v in chat.items() if k not in CUT_OFF} | {k: row[k] for k in CUT_OFF if k in row}
        if row.get(REMOTE):
            chat |= {k: row[k] for k in sync.REMOTE_CHOICE if k in row}
            chat[REMOTE] = {"at": int(time.time() * 1000), "accountId": target.account}
        sync.save(there, chat)
        sync.save(path, {k: v for k, v in row.items() if k not in ("interruptedByQuitAt", "turnOpenAt", REMOTE)})


def follow_moved_folders(target, profiles):
    """Chats started without a folder live in Claude's data folder, which Claude on Windows has moved. Only the account
    whose folder it was knows that; correct the paths for the others, or they could not open those chats."""
    for path in chat_list(target).glob("local_*.json"):
        row, moved = sync.read(path), {}
        for key in ("cwd", "originCwd"):
            old = row.get(key) or ""
            inside = re.split(r"[\\/]scratch-workspaces[\\/]", old, maxsplit=1)[1:]
            if inside and not Path(old).is_dir():
                places = (p.root / "scratch-workspaces" / inside[0] for p in profiles)
                moved |= {key: str(place) for place in places if place.is_dir()}
        if moved:
            sync.save(path, row | moved)


def bring_chats(system, state_dir, source, target, running, say):
    """With Claude closed, bring the target's chat list up to date. After a restart Claude opens on Main by itself, so the
    account opened by the last switch (before any switch, Main) can hold newer chats than the one just on screen; its
    list comes over first. running: the chats Claude was working on when it was closed."""
    state_file = state_dir / "state.json"
    state = sync.read(state_file) if state_file.exists() else {"logins": [], "seen": {}}
    profiles = system.data_folders()
    sync.upgrade(state, profiles)
    last = next((p for p in profiles if str(p.root) == state.get("switched_to")),
                next((p for p in profiles if not p.added), None))
    stops = [p for p in (last, source, target) if p and signed_in(p)]
    # A refresh, or an account not copied before: look in every account, not only in these.
    recent = stops[-2:]
    everywhere = len({p.root for p in recent}) == 1 or not {str(chat_list(p)) for p in recent} <= set(state["seen"])
    say("Copying your chats. The first time takes longer…" if everywhere else "Bringing your chats over…")
    for profile in stops:
        chat_list(profile).mkdir(mode=0o700, parents=True, exist_ok=True)
    if source in stops:
        mark_work(source, left_undone(source, running))
    if last in stops and (source is None or last.root != source.root):
        marked = {path.stem for path in chat_list(source).glob("local_*.json") if cut_off_at(sync.read(path))} \
            if source in stops else set()
        mark_work(last, left_undone(last, running) - marked)
    for leaving, following in zip(stops, stops[1:]):
        if leaving.root != following.root:
            carry_chats(state, leaving, following)
    state["switched_to"] = str(target.root)
    sync.save(state_file, state)
    if everywhere:
        sync.run(system, state_dir, True, False, sidebar=False)
    if target.added:
        follow_moved_folders(target, profiles)


def newest(system, state_dir):
    """The account whose chat list is the newest, or None."""
    return last_open(system.data_folders(), switches(system, state_dir))


def switch(system, state_dir, target, source, say):
    """Close Claude, bring the target's chats up to date, and open Claude on it. source: the account just on screen."""
    with no_other_copy(system, state_dir, say):
        running = running_since()
        left = source or target
        for profile in system.data_folders():
            if profile.running:
                left = profile
                say(f"Closing Claude on {account_name(profile)}…")
                if not system.quit(profile):
                    raise sync.Unsure("Claude is still open. Quit it yourself, then switch again.")
        try:
            bring_chats(system, state_dir, source, target, running, say)
        except Exception:
            system.open(source or target)  # Never leave the person with Claude closed.
            raise
        say(f"Opening Claude on {account_name(target)}…")
        sync.save(state_dir / SWITCHED, {"at": time.time(), "from": account_name(left), "to": account_name(target)})
        try:
            system.open(target)
        except OSError as e:
            raise Blocked(f"This computer did not let Claude open ({e}).") from e


def add(system, typed):
    """Make the data folder for another account, with your app settings but no sign-in. typed: its email address, or a
    name for it."""
    typed = " ".join(typed.split())[:60]
    known = next((p for p in system.data_folders() if account_name(p).lower() == typed.lower()), None)
    if known:
        return known
    root = system.new_folder(folder_name(typed))
    if not root.exists():
        root.mkdir(mode=0o700, parents=True)
        main = next((p.root for p in system.data_folders() if not p.added and (p.root / SETTINGS).exists()), None)
        if main:
            settings = sync.read(main / SETTINGS)
            # Skipping permission prompts is a safety choice, so Claude asks for it again in the new folder.
            settings["preferences"] = {k: v for k, v in settings.get("preferences", {}).items()
                                       if not k.startswith("bypassPermissions")}
            sync.save(root / SETTINGS, settings, new=True)
    profile = next(p for p in system.data_folders() if p.root == root)
    if not profile.account:
        (root / SHOWN_NAME).write_text(typed, encoding="utf-8")
    return profile


def ran_once(profile):
    """Whether this account's Claude has logged the first run of the Claude Code it downloaded (Windows)."""
    log = profile.root / "logs" / "main.log"
    return log.is_file() and b"First run after download" in sync.source_bytes(log)


def sign_in(system, target, say):
    """Open an account that has no sign-in yet beside the Claude that is open, wait for the person to sign in, and close
    it again. The chats come over at the first switch."""
    name = account_name(target)
    system.open(target)
    say(f"Sign in to {name} in the new Claude window. " + system.SIGN_IN_TIP
        + " Your other Claude keeps working. The new window closes by itself once you are signed in.")
    deadline = time.monotonic() + SIGN_IN_WAIT
    while not signed_in(target := again(system, target)):
        if time.monotonic() > deadline:
            raise sync.Unsure(f"Still not signed in to {name}. Press Sign in to try again.")
        time.sleep(2)
    say(f"Signed in to {name}. Claude is getting ready there; its window closes by itself in a few minutes.")
    time.sleep(SAVE_WAIT)
    deadline = time.monotonic() + system.FIRST_RUN_WAIT
    while not ran_once(target) and time.monotonic() < deadline:
        time.sleep(3)  # Closed before this is done, Claude would freeze on it in the middle of the first switch.
    if not system.quit(again(system, target)):
        raise sync.Unsure(f"You are signed in to {name}. Close its window yourself.")
    say(f"{name} is ready. Press Switch when you want to move to it.")


def settle(system, target, say):
    """Wait until Claude has started and stopped freezing, so the person knows when to click in it. True if it did."""
    say(f"Claude is starting on {account_name(target)}. " + system.SETTLE_TIP)
    opened = calm = time.monotonic()
    while time.monotonic() < opened + OPEN_WAIT + system.SETTLE:
        time.sleep(3)
        profile = again(system, target)
        if not profile.pid or system.frozen(profile.pid):
            calm = time.monotonic()
        elif time.monotonic() > max(opened + system.SETTLE, calm + 30):
            return True
    return False


def remote_missing(system, target, since):
    """Titles of the chats whose Remote Control Claude tried to bring back since this time, without success."""
    last = {}
    for folder in system.logs():
        for at, step, chat in REMOTE_TRY.findall(sync.source_bytes(folder / "main.log").decode("utf-8", "replace")):
            if at >= since:
                last[chat] = step
    files = [chat_list(target) / f"{chat}.json" for chat, step in last.items() if step != "Enabling"]
    return [sync.read(file).get("title") or "an untitled chat" for file in files if file.is_file()]


def will_ask_again(profile):
    """What to tell the person if chats that skip permission prompts will ask on this account. The switcher brings each
    chat's mode along, but skipping prompts has to be allowed once on each account, and only the person does that."""
    settings = profile.root / SETTINGS
    allowed = sync.read(settings).get("preferences", {}).get("bypassPermissionsOptInByAccount", {}) if settings.exists() else {}
    chats = [sync.read(path) for path in chat_list(profile).glob("local_*.json")]
    count = sum(chat.get("permissionMode") == "bypassPermissions" and not chat.get("isArchived") for chat in chats)
    if not count or allowed.get(profile.account):
        return ""
    return (f" Chats set to skip permission prompts ({count}) will ask on {account_name(profile)}, and wait for you, until "
            "you allow it there: in one of them, choose Bypass permissions in the mode menu.")


def go(system, state_dir, name, say, chosen=None):
    """chosen: the choice of another computer, [at, account], if this one only follows it."""
    target = find(system, name)
    name = account_name(target)
    if not signed_in(target):
        with signing_in_beside(state_dir):
            sign_in(system, target, say)
        return
    begun = time.strftime("%Y-%m-%d %H:%M:%S")
    no_longer_beside(state_dir)
    switch(system, state_dir, target, newest(system, state_dir), say)
    computers = Computers(state_dir)
    computers.tell(target, computers.mine.get("usage", {}), chosen or computers.choice(target.account))
    if not settle(system, target, say):
        raise sync.Unsure(f"Claude is not settling on {name}. If it has closed, press Switch to open it again.")
    say(f"Claude is ready on {name}. Chats that were working, or had stopped at a usage limit, carry on by themselves "
        "within a few minutes. If one does not, open it and type: continue" + will_ask_again(target))
    missing = remote_missing(system, target, begun)
    if missing:
        say(f"Claude is ready on {name}, but Remote Control did not come back on for: {', '.join(missing)}. Turn it on in "
            "that chat; a second try works.")


# Tryout --------------------------------------------------------------------------------------------------------------

def wait_open(system, root):
    """The profile once Claude has this folder open, given a moment to settle."""
    deadline = time.monotonic() + OPEN_WAIT
    while time.monotonic() < deadline:
        time.sleep(3)
        profile = next(p for p in system.data_folders() if p.root == root)
        if profile.running and profile.pid:
            time.sleep(8)
            return profile
    raise sync.Unsure(f"Claude did not open on {root.name} within {OPEN_WAIT} seconds.")


def titles(profile):
    return sorted(sync.read(path)["title"] for path in chat_list(profile).glob("local_*.json"))


def throwaway(root, chats):
    """A made-up account that nobody is signed in to, so Claude opens on its sign-in page."""
    ids = {"lastKnownAccountUuid": str(uuid.uuid4()), "lastActiveOrgUuid": str(uuid.uuid4())}
    folder = root / "claude-code-sessions" / ids["lastKnownAccountUuid"] / ids["lastActiveOrgUuid"]
    folder.mkdir(parents=True)
    sync.save(root / "config.json", ids, new=True)
    for title in chats:
        chat = "local_" + str(uuid.uuid4())
        sync.save(folder / f"{chat}.json", {"sessionId": chat, "title": title, "lastActivityAt": 1000}, new=True)


def try_out(system, say):
    """Open, switch and close Claude on two throwaway accounts beside the person's own Claude."""
    base = system.state_dir / "tryout"
    roots = [base / "accounts" / "Claude-Try-A", base / "accounts" / "Claude-Try-B"]
    if base.exists():
        shutil.rmtree(base)
    own = {p.root: p.pid for p in system.data_folders() if p.running}
    say(f"Your own Claude: {'open, and it stays open' if own else 'closed'}")
    throwaway(roots[0], ["first", "second"])
    throwaway(roots[1], [])
    system.only = roots
    try:
        say("1. Opening a second Claude on throwaway account Try A")
        system.open(system.data_folders()[0])
        wait_open(system, roots[0])
        say("2. Switching from Try A to Try B")
        switch(system, base, system.data_folders()[1], newest(system, base), lambda text: say("   " + text))
        second = wait_open(system, roots[1])
        if system.data_folders()[0].running:
            raise sync.Unsure("Try A is still open after the switch.")
        say("3. Checking that the chats came over")
        if titles(second) != ["first", "second"]:
            raise sync.Unsure(f"Try B has these chats instead of both: {titles(second)}")
        say("4. Closing Try B")
        if not system.quit(second):
            raise sync.Unsure("Try B did not close.")
    finally:
        for profile in system.data_folders():
            if profile.running and profile.pid:
                system.quit(profile)
        system.only = None
    time.sleep(5)  # The last of Claude's processes end, and let go of the folder, a moment after it quits.
    if {p.root: p.pid for p in system.data_folders() if p.running} != own:
        raise sync.Unsure("Your own Claude did not stay open as it was.")
    shutil.rmtree(base, ignore_errors=True)  # After a failure it stays for a look, until the next tryout.
    say("PASSED. Switching works on this computer. " + (
        f"Something still has a throwaway file open, so delete {base} later." if base.exists()
        else "The throwaway accounts are deleted."))


# Window --------------------------------------------------------------------------------------------------------------

def come_back(system, state_dir, say):
    """After a restart: open Claude on the account it was on, with the work that the restart cut off."""
    say("Waiting a moment for the computer to finish starting…")
    time.sleep(START_WAIT)
    if any(p.running for p in system.data_folders()):
        say("Claude is already open. If a chat that was working does not carry on, press Refresh chats.")
        return
    last, reserved = newest(system, state_dir), in_reserve(state_dir)
    if last and last.account in reserved:
        usage = read_usage(record_usage(system, state_dir, time.time() - WEEK))
        name, last = account_name(last), next_account(system.data_folders(), last, usage, {}, reserved)
        if not last:
            say(f"{name} is in reserve, and no other account has usage left, so Claude stays closed.")
    if last:
        go(system, state_dir, account_name(last), say)


def survive_restarts(system, state_dir):
    """Have the switcher open when the person signs in to this computer, so that a restart brings everything back. If the
    computer refuses that, or something takes the entry away again, that is final. Returns what to tell the person then."""
    file = state_dir / STARTUP
    known = sync.read(file) if file.exists() else {}
    if known.get("stopped"):
        return [known["stopped"]]
    python = Path(sys.executable)
    quiet = python.with_name("pythonw.exe")  # Windows: the Python without a console window.
    stopped = None
    try:
        if known and not system.starts_at_sign_in():
            stopped = "The switcher's startup entry was removed from this computer, so it is not added again."
        else:
            system.start_at_sign_in([str(quiet if quiet.exists() else python), "-I", str(Path(__file__).resolve()),
                                     "--after-restart"])
    except OSError as e:
        stopped = f"This computer refused the switcher's startup entry ({e}), so it is not tried again."
    if stopped:
        stopped += " After a restart, open the switcher yourself."
    sync.save(file, known | {"stopped": stopped})
    return [stopped] if stopped else []


# What the chats are told ---------------------------------------------------------------------------------------------

def tell_chats(state_dir):
    """Have Claude Code run --woken when it opens a chat again: a SessionStart hook in the person's own settings, which is
    Claude's documented way to give a chat a note. Added once; if the person takes it out, it stays out."""
    file, settings_file = state_dir / STARTUP, Path.home() / ".claude" / "settings.json"
    known = sync.read(file) if file.exists() else {}
    python = Path(sys.executable)
    if python.name.lower() == "pythonw.exe":
        python = python.with_name("python.exe")  # The other one cannot answer.
    hook = {"type": "command", "command": str(python), "args": ["-I", str(Path(__file__).resolve()), "--woken"],
            "timeout": 20}
    settings = sync.read(settings_file) if settings_file.exists() else {}
    groups = settings.setdefault("hooks", {}).setdefault("SessionStart", [])
    ours = [g for g in groups if any("--woken" in h.get("args", ()) for h in g.get("hooks", ()))]
    if known.get("notice") and not ours or ours == [{"matcher": "resume", "hooks": [hook]}]:
        return
    groups[:] = [g for g in groups if g not in ours] + [{"matcher": "resume", "hooks": [hook]}]
    settings_file.parent.mkdir(exist_ok=True)
    sync.save(settings_file, settings, indent=2)
    sync.save(file, known | {"notice": True})


def answered_since(history, at):
    """Whether Claude has answered in this chat since then."""
    with sync.open_source(history) as source:
        source.seek(max(0, history.stat().st_size - TAIL))
        lines = source.read().split(b"\n")
    return any(when > at and entry["type"] == "assistant" and entry["message"].get("model") != "<synthetic>"
               for when, entry in entries(lines, b'"type":"assistant"'))


def woken(state_dir, chat):
    """What a chat needs to know when Claude opens it for the first time since the switcher closed it, or None."""
    file = state_dir / SWITCHED
    if not file.exists():
        return None
    switched, history = sync.read(file), Path(chat["transcript_path"])
    if history.is_file() and answered_since(history, switched["at"]):
        return None
    moved = (f"on the account {switched['to']}" if switched["from"] == switched["to"] else
             f"and moved it from the account {switched['from']} to {switched['to']}")
    title = f'"{chat["session_title"]}", ' if chat.get("session_title") else ""
    return (f"The account switcher closed Claude on this computer and opened it again at {clock(switched['at'])}, {moved}. "
            "This chat goes on as before, but commands and agents it had running in the background have ended.\n"
            "Were you working with other chats? Their names and addresses may have changed, and so may yours, even on the "
            "same account. Several chats can show the same name. So:\n"
            "- Before you write to one, list the chats again; do not use an address from before.\n"
            "- Ask it who it is and what you were working on together, and rely on it only once that fits. Do the same "
            "when a chat you do not recognize writes to you.\n"
            "- Write to those who expect something from you, so that they have your new address. Say who you are: "
            f"{title}chat id {chat['session_id'][:8]} on {platform.node().split('.')[0]}. That id does not change.\n"
            "- A chat on this same computer keeps its local_ id, which goes on working.\n"
            "- A message to a chat in another permission mode can be held back unseen. If one does not answer, tell the "
            "person instead of waiting.")


def count_down(plan, held, say):
    """Give the person time to say "Not now". True if they did not."""
    for left in range(COUNTDOWN, 0, -1):
        if plan.key in held:
            say("Staying on this account. Press Switch whenever you want to move.")
            return False
        say(f"{plan.why} Switching to {plan.name} in {left} seconds…")
        time.sleep(1)
    return plan.key not in held


def move(system, state_dir, plan, say, held=(), failed=None):
    """Do a switch that nobody asked for just now, unless the usage says something else by now."""
    now = next_move(system, state_dir, time.time() - RECENT, held, failed)[0]
    if not now or now.name != plan.name or held_until(state_dir) > time.time():
        say("")
        return  # A chat got an answer meanwhile, or another account came first.
    try:
        go(system, state_dir, plan.name, say, plan.chosen)
    except Blocked:
        raise
    except sync.Unsure:
        if any(p.running for p in system.data_folders()):
            raise
        try:  # Claude closed while starting, and maybe nobody is here to see it. Once more, and then never by itself.
            go(system, state_dir, plan.name, say, plan.chosen)
        except sync.Unsure as e:
            raise Blocked(str(e)) from e


class Window:
    def __init__(self, system, state_dir, after_restart, trouble):
        import tkinter
        from tkinter import simpledialog, ttk
        self.system, self.state_dir, self.ttk = system, state_dir, ttk
        self.simpledialog = simpledialog
        self.done, self.working, self.looking, self.usage, self.lines = queue.Queue(), False, False, {}, []
        self.plan, self.looked, self.rest_until = None, 0, 0  # plan: while it is counting down.
        self.trouble = trouble  # Lines that stay in the window.
        self.why = None  # Why nothing is switched by itself, if the window says so.
        self.shown = None  # What the rows were last drawn from.
        self.blocked = False  # Whether this computer stopped Claude from opening. Only the person tries again then.
        self.held, self.failed, self.tries, self.reserved = set(), {}, {}, set()
        self.read_until = time.time() - WEEK  # The chats have been read for limit stops up to here.
        self.top = tkinter.Tk()
        self.top.title("Switch Claude Account")
        self.top.resizable(False, False)
        self.top.protocol("WM_DELETE_WINDOW", self.close)
        page = ttk.Frame(self.top, padding=20)
        page.grid()
        ttk.Label(page, text="Keep this window open. When an account runs out of usage, Claude moves by itself to the "
                  "account whose week resets soonest, with the same Code chats, and they carry on there. Switch does "
                  "the same whenever you like. An account in reserve is left alone until you press Use on it. "
                  "Click an account's name to change it.",
                  wraplength=560).grid(sticky="w", pady=(0, 14))
        self.rows = ttk.Frame(page)
        self.rows.grid(sticky="ew")
        self.rows.columnconfigure(0, weight=1, minsize=360)
        self.add_button = ttk.Button(page, text="Add account…", command=self.add)
        self.add_button.grid(sticky="w", pady=(14, 0))
        self.elsewhere = tkinter.StringVar()
        ttk.Label(page, textvariable=self.elsewhere, wraplength=460).grid(sticky="w", pady=(14, 0))
        self.note = tkinter.StringVar(value="Checking usage…")
        ttk.Label(page, textvariable=self.note, wraplength=460).grid(sticky="w", pady=(14, 0))
        self.hold_button = ttk.Button(page, text="Not now", command=self.hold)
        self.hold_button.grid(sticky="w", pady=(8, 0))
        self.draw()
        self.work(self.come_back if after_restart else self.check_usage)
        self.top.after(100, self.poll)

    def draw(self):
        for child in self.rows.winfo_children():
            child.destroy()
        state = "disabled" if self.working else "normal"
        profiles, self.reserved = self.system.data_folders(), in_reserve(self.state_dir)
        for index, profile in enumerate(profiles):
            name = account_name(profile)
            text = self.ttk.Frame(self.rows)
            text.grid(row=index, column=0, sticky="w", pady=6)
            title = self.ttk.Label(text, text=name, font=("TkDefaultFont", 14, "bold"))
            title.grid(sticky="w")
            if profile.account and not self.working:
                title.configure(cursor="hand2")
                title.bind("<Button-1>", lambda _, p=profile: self.rename(p))
            self.ttk.Label(text, text=with_email(profile, self.state_dir, status(profile, self.usage, self.reserved))).grid(
                sticky="w")
            aside = profile.account in self.reserved
            label = ("Use" if aside else "Sign in" if not signed_in(profile) else
                     "Refresh chats" if profile.running else "Switch")
            press = self.use if aside else self.go
            self.ttk.Button(self.rows, text=label, width=14, state=state, command=lambda n=name, do=press: do(n)).grid(
                row=index, column=1, padx=(16, 0))
            if profile.account and not aside:
                self.ttk.Button(self.rows, text="Reserve", width=8, state=state,
                                command=lambda n=name: self.reserve(n)).grid(row=index, column=2, padx=(8, 0))
        self.add_button.configure(state=state)
        self.elsewhere.set("\n".join(self.lines + self.trouble))
        if self.plan:
            self.hold_button.grid()
        else:
            self.hold_button.grid_remove()

    def work(self, job):
        """Run a job off the window's thread; what it says comes back through the queue."""
        self.working = True
        self.run(job, "end")  # First, because its end is what frees the buttons again, whatever happens below.
        self.top.attributes("-topmost", True)  # What it says matters most while Claude is starting.
        self.draw()

    def run(self, job, end):
        def run():
            try:
                job(lambda text: self.done.put(("say", text)))
            except sync.Unsure as e:
                self.done.put(("say", str(e)))
            except Exception as e:
                self.done.put(("say", f"Something went wrong: {type(e).__name__}: {e}"))
            finally:
                self.done.put((end, None))
        threading.Thread(target=run, daemon=True).start()

    def poll(self):
        """Twice a second, for as long as the window is open, whatever goes wrong in between."""
        try:
            self.step()
        except Exception as e:
            self.note.set(f"Something went wrong: {type(e).__name__}: {e}")
        finally:
            self.top.after(500, self.poll)

    def step(self):
        while not self.done.empty():
            kind, what = self.done.get()
            if kind == "say":
                self.note.set(what)
            elif kind == "looked":
                self.looking = False
            elif kind == "draw":
                self.draw()
            elif kind == "counted":
                self.plan, self.rest_until = None, math.inf
                self.draw()
            elif kind == "end":
                self.working, self.plan, self.looked = False, None, 0
                if self.rest_until == math.inf:
                    self.rest_until = time.time() + REST
                self.top.attributes("-topmost", False)
                self.draw()
            elif not self.working:  # "move": the last look found an account to go on with.
                self.plan = what
                self.work(lambda say: self.move(what, say))
        if not (self.working or self.looking):
            self.answer_ask()
        if not (self.working or self.looking) and time.time() - self.looked > LOOK:
            self.looking, self.looked = True, time.time()
            self.run(self.look, "looked")

    def answer_ask(self):
        """Do what --ask left for this window."""
        file = self.state_dir / ASKED
        if file.exists():
            try:
                asked = sync.read(file)
            finally:
                file.unlink()
            if time.time() - asked["at"] > ASK_AGE:
                return  # Meant for a window that has closed since.
            self.top.deiconify()
            self.top.lift()
            if asked["name"]:
                try:
                    refuse_reserved(self.system, self.state_dir, asked["name"])
                except sync.Unsure as e:
                    self.note.set(str(e))
                else:
                    self.go(asked["name"])

    def read(self):
        """The plan by the newest usage. It reads on from the last time that worked, however long ago that was."""
        now = time.time()
        plan, usage, computers = next_move(self.system, self.state_dir, min(now - RECENT, self.read_until - 60),
                                           self.held, self.failed)
        self.read_until = now
        lines = list(computers.lines(self.system.data_folders()))
        shown = usage, lines, in_reserve(self.state_dir), [account_name(p) for p in self.system.data_folders()]
        if shown != self.shown:
            self.shown, self.usage, self.lines = shown, usage, lines
            self.done.put(("draw", None))
        return plan

    def look(self, say):
        plan = self.read()
        if plan and not self.blocked and time.time() > self.rest_until:
            wait = held_until(self.state_dir)
            if wait > time.time():
                say(f"{plan.why} A chat is doing something that must not be cut off, so Claude moves to {plan.name} at "
                    f"{clock(wait)}. Press Switch to move now.")
            else:
                self.done.put(("move", plan))
        profiles = self.system.data_folders()
        why = None if plan else (standstill(profiles, self.usage, in_reserve(self.state_dir))
                                 or sign_in_due(self.system, profiles))
        if why != self.why:
            self.why = why
            say(why or "")

    def move(self, plan, say):
        if not count_down(plan, self.held, say):
            return
        self.done.put(("counted", None))
        try:
            move(self.system, self.state_dir, plan, say, self.held, self.failed)
        except Blocked as e:
            self.blocked = True
            raise sync.Unsure(f"{e} The switcher does nothing more by itself now. Press Switch to try again.") from e
        except Exception as e:
            self.failed[plan.name] = self.failed.get(plan.name, 0) + 1
            self.tries[plan.key] = self.tries.get(plan.key, 0) + 1
            if self.tries[plan.key] < TRIES:
                raise
            self.held.add(plan.key)  # No more restarts of Claude for this one; something needs a look.
            raise sync.Unsure(f"Claude could not switch by itself and has stopped trying: {e} Press Switch to try again.") from e

    def hold(self):
        if self.plan:  # A second press finds nothing left to hold.
            self.held.add(self.plan.key)
        self.plan = None
        self.hold_button.grid_remove()

    def reserve(self, name):
        try:
            reserve(self.system, self.state_dir, name)
            self.note.set(f"{name} is in reserve, also on your linked computers.")
        except sync.Unsure as e:
            self.note.set(str(e))
        self.looked = 0  # Tell the other computers now, and leave the account if it is open.
        self.draw()

    def use(self, name):
        """The one way out of reserve."""
        profile = find(self.system, name)
        set_mark(self.state_dir, RESERVE, profile.account, False)
        self.held.discard((profile.account, "reserve"))
        self.looked = 0
        if profile.running:
            self.draw()
        else:
            self.go(name)

    def check_usage(self, say):
        self.read()
        say("")

    def come_back(self, say):
        self.check_usage(say)
        come_back(self.system, self.state_dir, say)

    def go(self, name):
        def job(say):
            self.check_usage(say)  # Before leaving: this is when the limit is freshest.
            go(self.system, self.state_dir, name, say)
            self.blocked = False
        self.work(job)

    def add(self):
        name = self.simpledialog.askstring("Add account", "Email address of the account:", parent=self.top)
        if not name:
            return
        try:
            profile = add(self.system, name)
        except sync.Unsure as e:
            self.note.set(str(e))
            return
        self.go(account_name(profile))

    def rename(self, profile):
        name = account_name(profile)
        new = self.simpledialog.askstring("Name of this account", "Name to show on all your linked computers. Leave it empty "
                                          "to show the email address.", initialvalue=name, parent=self.top)
        if new is None or new == name:
            return
        try:
            rename(self.system, self.state_dir, name, new)
        except sync.Unsure as e:
            self.note.set(str(e))
        self.looked = 0  # Tell the other computers now.
        self.draw()

    def close(self):
        if self.working:
            self.note.set("Still switching. You can close this window when it is done.")
        else:
            self.top.destroy()


def main():
    system = sync.this_system()
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    choice = parser.add_mutually_exclusive_group()
    choice.add_argument("--list", action="store_true", help="show each account and its usage")
    choice.add_argument("--switch", metavar="NAME", help="switch to this account")
    choice.add_argument("--add", metavar="EMAIL", help="add an account and open it beside this one to sign in")
    choice.add_argument("--rename", metavar=("NAME", "NEW"), nargs=2, help="show an account under another name on "
                        "all your linked computers; NEW \"\" shows its email address")
    choice.add_argument("--reserve", metavar="NAME", help="leave this account alone on all your linked computers, "
                        "until you press Use on it in the window; an account that is only on another computer goes by its id")
    choice.add_argument("--ask", metavar="NAME", help="have the open window switch to this account; for a chat in Claude")
    choice.add_argument("--hold", metavar="MINUTES", type=int, help="make no switch by itself for this long (at most "
                        f"{HOLD_LONGEST}); for a chat running something that must not be cut off, such as an install")
    choice.add_argument("--share", metavar="DRIVE", help="make the folder in this cloud drive that links your computers")
    choice.add_argument("--try", dest="try_out", action="store_true",
                        help="check with two throwaway accounts that switching works here; your own Claude stays open")
    choice.add_argument("--after-restart", action="store_true", help=argparse.SUPPRESS)  # At sign-in.
    choice.add_argument("--woken", action="store_true", help=argparse.SUPPRESS)  # Claude Code runs it for each chat.
    args = parser.parse_args()
    state_dir = system.state_dir
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        # A chat that runs this knows the account it is on.
        learn_email(state_dir, os.environ.get("CLAUDE_CODE_ACCOUNT_UUID"), os.environ.get("CLAUDE_CODE_USER_EMAIL"))
        if args.woken:
            note = woken(state_dir, json.loads(sys.stdin.buffer.read()))
            if note:
                print(json.dumps({"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": note}}))
            return
        if args.try_out:
            try_out(system, lambda text: print(text, flush=True))
            return
        name_accounts(system, state_dir)
        if args.list:
            _, usage, computers = next_move(system, state_dir, time.time() - WEEK)
            for profile in system.data_folders():
                print(f"{account_name(profile)}: "
                      + with_email(profile, state_dir, status(profile, usage, in_reserve(state_dir))))
            print(*computers.lines(system.data_folders()), sep="\n")
        elif args.reserve:
            reserve(system, state_dir, args.reserve)
            next_move(system, state_dir, time.time() - RECENT)  # Tells the other computers.
            print(f"{args.reserve} is in reserve. To use it again, press Use on it in the switcher's window.")
        elif args.ask:
            name = account_name(find(system, args.ask))
            refuse_reserved(system, state_dir, name)
            with only_window(system, state_dir) as free:
                if free:
                    raise sync.Unsure("The switcher is not open on this computer. Open Switch Claude Account first.")
            ask(state_dir, name)
            print(f"Asked. The switcher closes Claude and opens it on {name} within a minute.")
        elif args.rename:
            print(f"{args.rename[0]} is now shown as {rename(system, state_dir, *args.rename)}.")
        elif args.hold is not None:
            print(f"No switch by itself before {clock(hold(state_dir, args.hold))}. The person can still press Switch.")
        elif args.share:
            (Path(args.share).expanduser().resolve(strict=True) / SHARED).mkdir(exist_ok=True)
            print(f"Your computers now see each other through {shared_folder()}." if shared_folder() else
                  "Made, but this is not a cloud drive the switcher knows, so it will not use it.")
        elif args.switch or args.add:
            if args.switch:
                refuse_reserved(system, state_dir, args.switch)
            record_usage(system, state_dir, time.time() - WEEK)
            go(system, state_dir, args.switch or account_name(add(system, args.add)), print)
        else:
            with only_window(system, state_dir) as first:
                if not first:
                    ask(state_dir, None)  # It is open already; that one comes to the front.
                    return
                trouble = survive_restarts(system, state_dir)
                try:
                    tell_chats(state_dir)
                except (OSError, ValueError, sync.Unsure) as e:
                    trouble.append(f"Chats are not told about a switch: Claude's settings.json could not be changed ({e}).")
                Window(system, state_dir, args.after_restart, trouble).top.mainloop()
    except sync.Unsure as e:
        sys.exit(f"FAILED: {e}" if args.try_out else str(e))


if __name__ == "__main__":
    main()
