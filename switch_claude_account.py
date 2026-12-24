#!/usr/bin/env python3
"""Switch Claude Desktop to another of your own accounts, with the same Code chats.

Each account gets its own Claude data folder, opened with Claude's --user-data-dir option, so each stays signed in. You
sign in to each one once, in Claude's own window. A switch asks Claude to quit the normal way, brings the other account's
chat list up to date (sync_claude_chats.py does the copying), and opens Claude on that account's folder.

It never uses, copies or stores a sign-in, uses the network, needs administrator rights, or force-closes Claude. Once
opened, it opens again by itself when you sign in to the computer, so a restart brings Claude and your work back. It reads which account a folder belongs to from Claude's
config.json, where Claude also keeps its sign-in, encrypted; it takes only the two ids. Usage comes from what Claude has
already written on this computer: its plan-usage-history.json, and the usage-limit stops in your chats.

Run it with no arguments for the window, or with --list, --switch NAME or --add NAME. --try checks on this computer, with
two throwaway accounts, that switching works; your own Claude stays open and your own chats are not involved.
"""
import argparse
import calendar
import json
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
LIMITS = "usage-limits.json"
DAY = 86400
WEEK = 7 * DAY
TAIL = 8 * 1024 * 1024  # How much of the end of each chat is searched for limit stops and unfinished work.
JOB_ENDED = re.compile(r"<task-id>([^<]+)</task-id>(?:(?!</task-notification>).)*?<status>(\w+)")
LOCK_WAIT = 3 * 60  # How long a switch waits for a scheduled chat copy to finish.
OPEN_WAIT = 180  # How long the tryout gives Claude to open.
START_WAIT = 20  # After a restart: time for the desktop, and a Claude that starts by itself, to come up.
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

Usage = namedtuple("Usage", "out_until percent seen")  # Times in seconds; None where Claude has recorded nothing.


def account_name(profile):
    return profile.root.name.removeprefix("Claude-").replace("-", " ") if profile.added else "Main"


def folder_name(name):
    folder = "-".join(name.split())
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,39}", folder) or folder.lower() in ("main", "3p"):
        raise sync.Unsure("Use letters, numbers and spaces for the name, up to 40, and not \"Main\".")
    return folder


def find(system, name):
    for profile in system.data_folders():
        if account_name(profile).lower() == " ".join(name.replace("-", " ").split()).lower():
            return profile
    raise sync.Unsure(f"There is no account named {name}.")


def signed_in(profile):
    return bool(profile.account and profile.org)


def chat_list(profile):
    return profile.root / "claude-code-sessions" / profile.account / profile.org


def last_open(profiles, sign_ins):
    """The account that is open, or was open last: its chat list is the newest."""
    for profile in profiles:
        if profile.running and signed_in(profile):
            return profile
    latest = sign_ins[-1][1:] if sign_ins else None
    return next((p for p in profiles if signed_in(p) and (p.account, p.org) == latest), None)


# Usage ---------------------------------------------------------------------------------------------------------------

def recent_lines(profile, since):
    """(chat, the last lines of its history) for each of this account's chats used since then."""
    for path in chat_list(profile).glob("local_*.json"):
        chat = sync.read(path)
        if (chat.get("lastActivityAt") or 0) / 1000 < since or not (chat.get("cliSessionId") and chat.get("cwd")):
            continue
        project = re.sub(r"[^A-Za-z0-9]", "-", chat["cwd"])
        history = Path.home() / ".claude" / "projects" / project / (chat["cliSessionId"] + ".jsonl")
        if not history.is_file():
            continue  # The chat ran on another computer, or has not started.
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
    """(time, reset time or None) for each recent answer in this account's chats; a reset time marks a usage-limit stop."""
    for _, lines in recent_lines(profile, since):
        for at, entry in entries(lines, b'"type":"assistant"'):
            if entry["type"] == "assistant" and (limit_reset(entry) or not entry.get("isApiErrorMessage")):
                yield at, limit_reset(entry)


def read_usage(system, state_dir):
    """{account: Usage}. An account is out if its latest answer was a usage-limit stop that has not reset yet."""
    now, profiles = time.time(), system.data_folders()
    sign_ins, _ = sync.read_log(system.logs())
    starts = [time.mktime(time.strptime(at, "%Y-%m-%d %H:%M:%S")) for at, *_ in sign_ins if at]
    accounts = [account for at, account, _ in sign_ins if at]
    saved = state_dir / LIMITS
    limits = {account: tuple(row) for account, row in sync.read(saved).items()} if saved.exists() else {}
    answered = {}
    source = last_open(profiles, sign_ins)
    for at, resets in recent_turns(source, now - WEEK) if source else ():
        index = bisect_right(starts, at) - 1
        if index < 0:
            continue  # Before the oldest sign-in still in Claude's log.
        account = accounts[index]
        if resets is None:
            answered[account] = max(at, answered.get(account, 0))
        elif at > limits.get(account, (0, 0))[0]:
            limits[account] = (at, resets)
    limits = {a: row for a, row in limits.items() if row[1] > now and row[0] > answered.get(a, 0)}
    sync.save(saved, limits)

    percent = {}
    for profile in profiles:
        history = profile.root / "plan-usage-history.json"
        for sample in sync.read(history).get("samples", []) if history.exists() else ():
            seen, week = sample["t"] / 1000, sample["u"].get("sd")
            if week is not None and seen > max(now - WEEK, percent.get(sample.get("org"), (0, 0))[0]):
                percent[sample.get("org")] = (seen, week)
    return {p.account: Usage(limits.get(p.account, (0, None))[1], *reversed(percent.get(p.org, (None, None))))
            for p in profiles if p.account}


def clock(at):
    """5:20 PM today, or Fri 3:00 PM."""
    then = time.localtime(at)
    text = time.strftime("%I:%M %p", then).lstrip("0")
    return text if time.strftime("%x", then) == time.strftime("%x") else time.strftime("%a ", then) + text


def status(profile, usage):
    if not profile.account:
        return "Not signed in yet"
    use = usage.get(profile.account, Usage(None, None, None))
    text = f"Out of usage until {clock(use.out_until)}" if use.out_until else "No usage limit seen"
    if profile.running:
        text = "Open now. " + text if use.out_until else "Open now"
    if use.percent is not None:
        text += f"  ·  {use.percent:g}% of the week used at {clock(use.seen)}"
    return text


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
    open turn, a limit stop as the last answer, or a background job that was running, or was killed and the chat has not
    answered since. Claude writes that a job was killed as it closes, or when it opens the chat again."""
    since = time.time() - DAY
    found = {chat for chat, began in running.items() if began > since}  # One of these may have no history yet.
    for chat, lines in recent_lines(profile, since):
        row = sync.read(chat_list(profile) / f"{chat}.json")
        crashed = row.get("interruptedByQuitAt") if row.get("interruptedByAppCrash") else None
        began = max(running.get(chat, 0), (row.get("turnOpenAt") or crashed or 0) / 1000)
        finished, limited, jobs, killed = 0, False, set(), set()
        for at, entry in entries(lines, b'"type":"assistant"', b'"toolUseResult"', b"<task-notification>"):
            result = entry.get("toolUseResult")
            if entry["type"] == "assistant" and not entry.get("isSidechain"):
                failed = entry.get("isApiErrorMessage")
                if entry["message"].get("model") == "<synthetic>" and not failed:
                    continue  # Claude Code's own filler, not an answer.
                limited = bool(limit_reset(entry)) and at > since
                if not failed:
                    killed.clear()  # The chat has been told.
                    finished = at if entry["message"].get("stop_reason") not in (None, "tool_use") else finished
            elif isinstance(result, dict) and at > since:
                jobs.add(result.get("backgroundTaskId"))
                jobs.add(result.get("agentId") if result.get("status") == "async_launched" else None)
                jobs.discard(result.get("task_id"))  # Stopped on purpose.
                killed.discard(result.get("task_id"))
            if result is None:
                for job, how in JOB_ENDED.findall(json.dumps(entry)):
                    if job in jobs and how in ("killed", "stopped"):
                        killed.add(job)
                    jobs.discard(job)
        found.discard(chat)
        if limited or killed or jobs - {None} or began > max(since, finished):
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


def newest(system):
    """The account whose chat list is the newest, or None."""
    return last_open(system.data_folders(), sync.read_log(system.logs())[0])


def switch(system, state_dir, target, source, say):
    """Close Claude, bring the target's chats up to date, and open Claude on it. source: the account just on screen."""
    with no_other_copy(system, state_dir, say):
        running = running_since()
        for profile in system.data_folders():
            if profile.running:
                say(f"Closing Claude on {account_name(profile)}…{system.QUIT_TIP}")
                if not system.quit(profile):
                    raise sync.Unsure("Claude is still open. Quit it yourself, then switch again.")
        try:
            bring_chats(system, state_dir, source, target, running, say)
        except Exception:
            system.open(source or target)  # Never leave the person with Claude closed.
            raise
        say(f"Opening Claude on {account_name(target)}…")
        system.open(target)


def add(system, name):
    """Make the data folder for another account, with your app settings but no sign-in."""
    root = system.new_folder(folder_name(name))
    if not root.exists():
        root.mkdir(mode=0o700, parents=True)
        main = next((p.root for p in system.data_folders() if not p.added and (p.root / SETTINGS).exists()), None)
        if main:
            settings = sync.read(main / SETTINGS)
            # Skipping permission prompts is a safety choice, so Claude asks for it again in the new folder.
            settings["preferences"] = {k: v for k, v in settings.get("preferences", {}).items()
                                       if not k.startswith("bypassPermissions")}
            sync.save(root / SETTINGS, settings, new=True)
    return find(system, name)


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
    while not signed_in(target := find(system, name)):
        if time.monotonic() > deadline:
            raise sync.Unsure(f"Still not signed in to {name}. Press Sign in to try again.")
        time.sleep(2)
    say(f"Signed in to {name}. Claude is getting ready there; its window closes by itself in a few minutes.")
    time.sleep(SAVE_WAIT)
    deadline = time.monotonic() + system.FIRST_RUN_WAIT
    while not ran_once(target) and time.monotonic() < deadline:
        time.sleep(3)  # Closed before this is done, Claude would freeze on it in the middle of the first switch.
    if not system.quit(find(system, name)):
        raise sync.Unsure(f"You are signed in to {name}. Close its window yourself.")
    say(f"{name} is ready. Press Switch when you want to move to it.")


def settle(system, name, say):
    """Wait until Claude has started and stopped freezing, so the person knows when to click in it. True if it did."""
    say(f"Claude is starting on {name}. " + system.SETTLE_TIP)
    opened = calm = time.monotonic()
    while time.monotonic() < opened + OPEN_WAIT + system.SETTLE:
        time.sleep(3)
        profile = find(system, name)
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


def go(system, state_dir, name, say):
    target = find(system, name)
    if not signed_in(target):
        sign_in(system, target, say)
        return
    begun = time.strftime("%Y-%m-%d %H:%M:%S")
    switch(system, state_dir, target, newest(system), say)
    if not settle(system, name, say):
        raise sync.Unsure(f"Claude is not settling on {name}. If it has closed, press Switch to open it again.")
    say(f"Claude is ready on {name}. Chats that were working, or had stopped at a usage limit, carry on by themselves "
        "within a few minutes. If one does not, open it and type: continue")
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
        switch(system, base, system.data_folders()[1], newest(system), lambda text: say("   " + text))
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
    if {p.root: p.pid for p in system.data_folders() if p.running} != own:
        raise sync.Unsure("Your own Claude did not stay open as it was.")
    time.sleep(5)  # The last of Claude's processes let go of the folder a moment after it quits.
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
    last = newest(system)
    if last:
        go(system, state_dir, account_name(last), say)


def survive_restarts(system):
    """Have the switcher open when the person signs in to this computer, so that a restart brings everything back."""
    python = Path(sys.executable)
    quiet = python.with_name("pythonw.exe")  # Windows: the Python without a console window.
    system.start_at_sign_in([str(quiet if quiet.exists() else python), "-I", str(Path(__file__).resolve()),
                             "--after-restart"])


class Window:
    def __init__(self, system, state_dir, after_restart):
        import tkinter
        from tkinter import simpledialog, ttk
        self.system, self.state_dir, self.ttk = system, state_dir, ttk
        self.simpledialog = simpledialog
        self.done, self.working, self.usage = queue.Queue(), False, {}
        self.top = tkinter.Tk()
        self.top.title("Switch Claude Account")
        self.top.resizable(False, False)
        self.top.protocol("WM_DELETE_WINDOW", self.close)
        page = ttk.Frame(self.top, padding=20)
        page.grid()
        ttk.Label(page, text="Switching closes Claude and opens it on the other account, with the same Code chats. "
                  "Chats that are working carry on there by themselves.",
                  wraplength=460).grid(sticky="w", pady=(0, 14))
        self.rows = ttk.Frame(page)
        self.rows.grid(sticky="ew")
        self.rows.columnconfigure(0, weight=1, minsize=360)
        self.add_button = ttk.Button(page, text="Add account…", command=self.add)
        self.add_button.grid(sticky="w", pady=(14, 0))
        self.note = tkinter.StringVar(value="Checking usage…")
        ttk.Label(page, textvariable=self.note, wraplength=460).grid(sticky="w", pady=(14, 0))
        self.draw()
        self.work(self.come_back if after_restart else self.check_usage)
        self.top.after(100, self.poll)

    def draw(self):
        for child in self.rows.winfo_children():
            child.destroy()
        state = "disabled" if self.working else "normal"
        for index, profile in enumerate(self.system.data_folders()):
            name = account_name(profile)
            text = self.ttk.Frame(self.rows)
            text.grid(row=index, column=0, sticky="w", pady=6)
            self.ttk.Label(text, text=name, font=("TkDefaultFont", 14, "bold")).grid(sticky="w")
            self.ttk.Label(text, text=status(profile, self.usage)).grid(sticky="w")
            label = "Sign in" if not profile.account else "Refresh chats" if profile.running else "Switch"
            self.ttk.Button(self.rows, text=label, width=14, state=state, command=lambda n=name: self.go(n)).grid(
                row=index, column=1, padx=(16, 0))
        self.add_button.configure(state=state)

    def work(self, job):
        """Run a job off the window's thread; what it says comes back through the queue."""
        def run():
            try:
                job(lambda text: self.done.put(("say", text)))
            except sync.Unsure as e:
                self.done.put(("say", str(e)))
            except Exception as e:
                self.done.put(("say", f"Something went wrong: {type(e).__name__}: {e}"))
            finally:
                self.done.put(("end", ""))
        self.working = True
        self.top.attributes("-topmost", True)  # What it says matters most while Claude is starting.
        self.draw()
        threading.Thread(target=run, daemon=True).start()

    def poll(self):
        while not self.done.empty():
            kind, text = self.done.get()
            if kind == "say":
                self.note.set(text)
            else:
                self.working = False
                self.top.attributes("-topmost", False)
                self.draw()
        self.top.after(100, self.poll)

    def check_usage(self, say):
        self.usage = read_usage(self.system, self.state_dir)
        say("")

    def come_back(self, say):
        self.check_usage(say)
        come_back(self.system, self.state_dir, say)

    def go(self, name):
        def job(say):
            self.check_usage(say)  # Before leaving: this is when the limit is freshest.
            go(self.system, self.state_dir, name, say)
        self.work(job)

    def add(self):
        name = self.simpledialog.askstring("Add account", "Name for this account, such as Work:", parent=self.top)
        if not name:
            return
        try:
            profile = add(self.system, name)
        except sync.Unsure as e:
            self.note.set(str(e))
            return
        self.go(account_name(profile))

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
    choice.add_argument("--add", metavar="NAME", help="add an account and open it beside this one to sign in")
    choice.add_argument("--try", dest="try_out", action="store_true",
                        help="check with two throwaway accounts that switching works here; your own Claude stays open")
    choice.add_argument("--after-restart", action="store_true", help=argparse.SUPPRESS)  # At sign-in.
    args = parser.parse_args()
    state_dir = system.state_dir
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        if args.try_out:
            try_out(system, lambda text: print(text, flush=True))
        elif args.list:
            usage = read_usage(system, state_dir)
            for profile in system.data_folders():
                print(f"{account_name(profile)}: {status(profile, usage)}")
        elif args.switch or args.add:
            read_usage(system, state_dir)
            go(system, state_dir, args.switch or account_name(add(system, args.add)), print)
        else:
            survive_restarts(system)
            Window(system, state_dir, args.after_restart).top.mainloop()
    except sync.Unsure as e:
        sys.exit(f"FAILED: {e}" if args.try_out else str(e))


if __name__ == "__main__":
    main()
