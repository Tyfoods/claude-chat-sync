#!/usr/bin/env python3
"""Keep Claude Desktop's Code chat list portable and plan sidebar groups on every account signed in on this computer (macOS and Windows).

Dry run unless --apply is given. One sync core for both systems; only the Mac and Windows classes at the end differ:
where Claude keeps its data and log, which account is open, and how Claude is quit and reopened.

Rules:
- Every account and organization Claude has opened gets the newest copy of every chat.
- In the open account's list, chats are only added, never overwritten.
- A chat removed from an account's list is not added back to it.
- If the open account cannot be established, no chats are copied and the sidebar plan is unavailable.
- Sidebar databases are only copied and read; the claude-sync-sidebar skill applies the plan through Desktop tools.
- Transcripts, sign-ins and settings are never touched.
- Claude reads a list when that sign-in opens. When a pass adds to the list on screen a chat the same Claude already
  held under another sign-in, Claude is asked to quit the normal way and reopened. That waits while a Code turn is
  running, and never force-closes.
"""
import argparse
import csv
import hashlib
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from collections import namedtuple
from pathlib import Path

UUID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
SIGNED_IN = re.compile(
    r"\[LocalSessionManager\] Initialization succeeded[^\r\n]*?accountId=(" + UUID + r"), orgId=(" + UUID + r")")
CODE_TURN = re.compile(r"\[keep-awake\] code session hold (taken|released)")
HISTORY = """sessionId cliSessionId cwd originCwd model effort effortInherited createdAt lastActivityAt
lastTurnEdgeAt latestUserFrameAt title titleSource titleTurn previousTitles completedTurns lastAssistantUuid
postTurnSummary postTurnSummaryFor rewindEdges priorCliSessionIds transcriptModelStates sideSessionNotes
forkedFromSessionId spawnedFrom peerReceipts peerMessaged writtenBranches scheduledTaskId""".split()
REOPEN_WAIT = 30 * 60  # How long a reopen waits for running Code turns before asking the user to reopen instead.
SIDEBAR_NOTICE = "Then run /claude-sync-sidebar in a Claude Code chat in Desktop."
REOPEN_NOTICE = "Your chats were copied. Quit and reopen Claude to see them. " + SIDEBAR_NOTICE

# One Claude data folder: the account its config says is open, and its running main process, if any.
Profile = namedtuple("Profile", "root account running pid exe")


class Unsure(Exception):
    """An operation cannot proceed; sidebar failures defer only the sidebar plan."""


READ_SCRATCH = None


@contextmanager
def private_scratch():
    """TemporaryDirectory is private on POSIX; remove inherited Windows ACLs too."""
    with tempfile.TemporaryDirectory(prefix="claude-sidebar-", dir=READ_SCRATCH) as name:
        folder = Path(name)
        if os.name == "nt" and READ_SCRATCH is None:
            # The scheduled task runs under pythonw, which has no console, so each console tool would
            # otherwise get a console window of its own that flashes up every pass.
            result = subprocess.run(["whoami", "/user", "/fo", "csv", "/nh"], capture_output=True,
                                    text=True, check=True, creationflags=subprocess.CREATE_NO_WINDOW)
            sid = next(csv.reader(result.stdout.splitlines()))[-1]
            if not re.fullmatch(r"S-1-[0-9-]+", sid):
                raise Unsure("could not establish private scratch permissions")
            subprocess.run(["icacls", str(folder), "/inheritance:r", "/grant:r", "*" + sid + ":(OI)(CI)F"],
                           capture_output=True, check=True, creationflags=subprocess.CREATE_NO_WINDOW)
        elif os.name != "nt":
            folder.chmod(0o700)
        yield folder


def copy_source(path, target):
    """Read Windows sources with rename/delete sharing, without deletion semantics."""
    if os.name != "nt":
        shutil.copyfile(path, target)
        return
    import ctypes
    import msvcrt
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                  ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    # GENERIC_READ; FILE_SHARE_READ | WRITE | DELETE; OPEN_EXISTING.
    handle = kernel.CreateFileW(str(path), 0x80000000, 0x1 | 0x2 | 0x4, None, 3, 0x80, None)
    if handle == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except BaseException:
        kernel.CloseHandle(handle)
        raise
    # open_osfhandle transfers ownership: closing source closes the handle.
    with os.fdopen(fd, "rb") as source, target.open("wb") as out:
        shutil.copyfileobj(source, out)


def source_bytes(path):
    """Copy bytes without taking any source lock; decode only the private copy."""
    with private_scratch() as folder:
        before = stamp(path)
        target = folder / "snapshot"
        copy_source(path, target)
        if stamp(path) != before:
            raise Unsure("a source file changed while being copied")
        return target.read_bytes()


def read(path):
    return json.loads(source_bytes(path).decode("utf-8"))


def save(path, record, *, new=False):
    """Publish atomically. With new=True, an entry that has appeared meanwhile is left alone (FileExistsError)."""
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=".chat-index-", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(json.dumps(record).encode("ascii"))
            out.flush()
            os.fsync(out.fileno())
        if not new:
            os.replace(temp, path)
        elif os.name == "nt":
            os.rename(temp, path)  # Fails if the target exists.
        else:
            os.link(temp, path)  # Fails if the target exists.
    finally:
        try:
            os.unlink(temp)
        except FileNotFoundError:
            pass


def revision(record):
    return tuple(record.get(k) or 0 for k in ("lastActivityAt", "lastTurnEdgeAt", "latestUserFrameAt"))


def stamp(path):
    s = path.stat()
    return [path.name, s.st_mtime_ns, s.st_size]


def read_log(folder):
    """Every (account, organization) Claude opened, oldest first, and whether a Code turn is running now."""
    pairs, turn = [], None
    for path in sorted(folder.glob("main*.log"), key=lambda p: p.stat().st_mtime_ns):
        text = source_bytes(path).decode("utf-8", "replace")
        pairs += SIGNED_IN.findall(text)
        turn = ([turn] + CODE_TURN.findall(text))[-1]
    return pairs, turn == "taken"


def upgrade(state, profiles):
    """The first Windows script keyed folders as account/org under its one data folder; keys are now full paths."""
    seen = {}
    for key, names in state["seen"].items():
        targets = [key] if os.path.isabs(key) else [str(p.root / "claude-code-sessions" / key) for p in profiles]
        # An old relative tombstone cannot be attributed to one of several roots;
        # honor it everywhere rather than silently resurrect a removed chat.
        for target in targets:
            seen[target] = sorted(set(seen.get(target, [])) | set(names))
    state["seen"] = seen
    state.pop("reopened", None)  # Reopens were once limited to one per sign-in; that record is no longer read.


def chat_folders(profiles, logins, latest):
    """Each chat folder by key: (folder, profile, whether it is open, whether it is the list on screen)."""
    folders = {}
    for profile in profiles:
        pairs = {tuple(login) for login in logins}
        # Existing native directories also prove an account/org was opened;
        # rotated logs or an older sync state must not hide its organization.
        for folder in (profile.root / "claude-code-sessions").glob("*/*"):
            if folder.is_dir() and re.fullmatch(UUID, folder.parent.name) and re.fullmatch(UUID, folder.name):
                pairs.add((folder.parent.name, folder.name))
        for account, org in sorted(pairs):
            if not (re.fullmatch(UUID, account) and re.fullmatch(UUID, org)):
                raise Unsure("the state file holds a sign-in that is not an id")
            folder = profile.root / "claude-code-sessions" / account / org
            ambiguous = profile.running and profile.pid is None
            is_open = profile.running and (account == profile.account or ambiguous)
            folders[str(folder)] = (folder, profile, is_open, is_open and (account, org) == latest)
    return folders


def plan(folders, state):
    """Work out the writes: (actions, seen, stamps, filled). actions is None when nothing changed since last time."""
    stamps = {"open": sorted(k for k, f in folders.items() if f[2]),
              "files": {k: sorted(stamp(p) for p in f[0].glob("local_*.json")) for k, f in folders.items()}}
    if stamps == state.get("stamps"):
        return None, state["seen"], stamps, []

    records, marks, newest, held = {}, {}, {}, {}
    for key, (folder, profile, *_) in folders.items():
        rows = records[key] = {}
        for path in folder.glob("local_*.json"):
            try:
                marks[path] = stamp(path)
                row = read(path)
            except FileNotFoundError:
                continue  # Claude removed this chat between the listing and the read.
            if row.get("sessionId", "") + ".json" != path.name:
                raise Unsure("a chat file's name does not match its session id")
            rows[path.name] = row
            held.setdefault(path.name, set()).add(profile.root)
            if path.name not in newest or revision(row) > revision(newest[path.name]):
                newest[path.name] = row

    actions, seen, filled = [], dict(state["seen"]), []
    for key, (folder, profile, is_open, shown) in folders.items():
        rows, known = records[key], set(state["seen"].get(key, []))
        stale = False
        for name, source in newest.items():
            old = rows.get(name)
            if old is None and name in known:
                continue  # Removed from this account by the user.
            if old is not None and (is_open or revision(old) >= revision(source)):
                continue  # The open account's own entries are left to Claude.
            row = {**(old or {}), **{k: source[k] for k in HISTORY if k in source}}
            if old is None:
                row["isArchived"] = source.get("isArchived", False)
                row["isStarred"] = source.get("isStarred", False)
            path = folder / name
            actions.append((path, row, old is None, marks.get(path)))
            # Claude read the list on screen when this sign-in opened. A chat the same Claude already held under
            # another sign-in existed then, so the screen lacks it until Claude reopens. A chat only another running
            # profile holds may be newer than this sign-in, so it never makes this one reopen.
            stale |= shown and old is None and profile.root in held[name]
        seen[key] = sorted(known | set(rows) | set(newest))
        if stale:
            filled.append(key)
    return actions, seen, stamps, filled


# Read-only Chromium local-storage / LevelDB codec. No database is opened by a DB library.
# https://github.com/google/leveldb/tree/main/doc
# Only scratch copies are parsed; the live LOCK is never opened or copied.
SIDEBAR_KEY = b"_https://claude.ai\0\1dframe-store"


def varint(data, pos=0):
    value = 0
    for shift in range(0, 70, 7):
        if pos >= len(data):
            raise Unsure("truncated sidebar database integer")
        byte = data[pos]
        pos += 1
        value |= (byte & 127) << shift
        if byte < 128:
            return value, pos
    raise Unsure("unsupported sidebar database integer")

def sized(data, pos):
    size, pos = varint(data, pos)
    if pos + size > len(data):
        raise Unsure("truncated sidebar database string")
    return data[pos:pos + size], pos + size

def crc_table():
    table = []
    for value in range(256):
        for _ in range(8):
            value = (value >> 1) ^ (0x82f63b78 if value & 1 else 0)
        table.append(value)
    return table

CRC_TABLE = crc_table()


def crc32c(data):
    crc = 0xffffffff
    for byte in data:
        crc = (crc >> 8) ^ CRC_TABLE[(crc ^ byte) & 255]
    crc ^= 0xffffffff
    return (((crc >> 15) | (crc << 17)) + 0xa282ead8) & 0xffffffff

def snappy(data):
    size, pos = varint(data)
    out = bytearray()
    if size > 64 * 1024 * 1024:
        raise Unsure("oversized sidebar database block")
    while pos < len(data):
        tag = data[pos]
        pos += 1
        kind = tag & 3
        if kind == 0:
            length = tag >> 2
            if length < 60:
                length += 1
            else:
                count = length - 59
                length = int.from_bytes(data[pos:pos + count], "little") + 1
                pos += count
            out.extend(data[pos:pos + length])
            pos += length
        else:
            if kind == 1:
                length = 4 + ((tag >> 2) & 7)
                offset = ((tag & 224) << 3) | data[pos]
                pos += 1
            else:
                length, count = 1 + (tag >> 2), 2 if kind == 2 else 4
                offset = int.from_bytes(data[pos:pos + count], "little")
                pos += count
            if not 0 < offset <= len(out):
                raise Unsure("invalid sidebar database compression")
            for _ in range(length):
                out.append(out[-offset])
        if len(out) > size:
            raise Unsure("invalid sidebar database block length")
    if len(out) != size or pos != len(data):
        raise Unsure("truncated sidebar database block")
    return bytes(out)

def block_entries(data):
    if len(data) < 4:
        raise Unsure("truncated sidebar database table")
    count = struct.unpack_from("<I", data, len(data) - 4)[0]
    end, pos, key = len(data) - 4 * (count + 1), 0, b""
    if not 0 <= end < len(data):
        raise Unsure("invalid sidebar database restart table")
    while pos < end:
        shared, pos = varint(data, pos)
        extra, pos = varint(data, pos)
        size, pos = varint(data, pos)
        if shared > len(key) or pos + extra + size > end:
            raise Unsure("invalid sidebar database table entry")
        key = key[:shared] + data[pos:pos + extra]
        pos += extra
        yield key, data[pos:pos + size]
        pos += size
    if pos != end:
        raise Unsure("invalid sidebar database table boundary")

def table_entries(path):
    data = path.read_bytes()
    if len(data) < 48 or data[-8:] != bytes.fromhex("57fb808b247547db"):
        raise Unsure("unsupported sidebar database table")
    _, pos = varint(data, len(data) - 48)
    _, pos = varint(data, pos)  # Metaindex handle.
    offset, pos = varint(data, pos)
    size, pos = varint(data, pos)

    def block(offset, size):
        if offset + size + 5 > len(data) - 48:
            raise Unsure("invalid sidebar database block handle")
        raw = data[offset:offset + size]
        kind, checksum = struct.unpack_from("<BI", data, offset + size)
        if crc32c(raw + bytes([kind])) != checksum:
            raise Unsure("sidebar database table checksum failed")
        if kind not in (0, 1):
            raise Unsure("unsupported sidebar database compression")
        return snappy(raw) if kind else raw

    for _, handle in block_entries(block(offset, size)):
        offset, pos = varint(handle)
        size, pos = varint(handle, pos)
        yield from block_entries(block(offset, size))

def log_records(path):
    data, pos, parts = path.read_bytes(), 0, None
    while pos < len(data):
        left = 32768 - pos % 32768
        if left < 7:
            if any(data[pos:pos + left]):
                raise Unsure("invalid sidebar database log trailer")
            pos += left
            continue
        if pos + 7 > len(data):
            raise Unsure("sidebar database log is still being written")
        checksum, size, kind = struct.unpack_from("<IHB", data, pos)
        if kind == size == checksum == 0:
            if any(data[pos:pos + left]) or pos + left > len(data):
                raise Unsure("invalid sidebar database padding")
            pos += left
            continue
        if size + 7 > left or pos + 7 + size > len(data):
            raise Unsure("sidebar database log is still being written")
        raw = data[pos + 7:pos + 7 + size]
        pos += 7 + size
        if crc32c(bytes([kind]) + raw) != checksum:
            raise Unsure("sidebar database log checksum failed")
        if kind == 1 and parts is None:
            yield raw
        elif kind == 2 and parts is None:
            parts = [raw]
        elif kind in (3, 4) and parts is not None:
            parts.append(raw)
            if kind == 4:
                yield b"".join(parts)
                parts = None
        else:
            raise Unsure("invalid sidebar database log fragments")
    if parts is not None:
        raise Unsure("incomplete sidebar database log record")

def db_manifest(folder):
    name = (folder / "CURRENT").read_text("ascii").strip()
    if not re.fullmatch(r"MANIFEST-\d+", name):
        raise Unsure("unsupported sidebar database manifest")
    live, log_number, previous, sequence = set(), 0, 0, 0
    for data in log_records(folder / name):
        pos = 0
        while pos < len(data):
            tag, pos = varint(data, pos)
            if tag == 1:
                comparator, pos = sized(data, pos)
                if comparator != b"leveldb.BytewiseComparator":
                    raise Unsure("unsupported sidebar database comparator")
            elif tag in (2, 3, 4, 9):
                value, pos = varint(data, pos)
                if tag == 2:
                    log_number = value
                elif tag == 4:
                    sequence = value
                elif tag == 9:
                    previous = value
            elif tag == 5:
                _, pos = varint(data, pos)
                _, pos = sized(data, pos)
            elif tag in (6, 7):
                _, pos = varint(data, pos)  # Table level.
                number, pos = varint(data, pos)
                if tag == 6:
                    live.discard(number)
                else:
                    _, pos = varint(data, pos)  # File size and internal key bounds.
                    _, pos = sized(data, pos)
                    _, pos = sized(data, pos)
                    live.add(number)
            else:
                raise Unsure("unsupported sidebar database manifest field")
    return live, log_number, previous, sequence

def db_stamp(folder):
    return sorted(stamp(p) for p in folder.iterdir()
                  if p.name == "CURRENT" or p.name.startswith("MANIFEST-") or p.suffix in (".ldb", ".sst", ".log"))

def sidebar_database(folder):
    """Parse an already private snapshot, never a live database."""
    before = db_stamp(folder)
    live, log_number, previous, sequence = db_manifest(folder)
    values, history = {}, {}

    def keep(key, value, seq, kind):
        nonlocal sequence
        sequence = max(sequence, seq)
        if kind not in (0, 1):
            raise Unsure("unsupported sidebar database value type")
        # Do not retain or decode cookies, auth values or other local-storage keys.
        if key not in (SIDEBAR_KEY, b"VERSION"):
            return
        value = value if kind else None
        if key not in values or values[key][0] < seq:
            values[key] = (seq, value)
        if key == SIDEBAR_KEY:
            history[seq] = value

    for number in sorted(live):
        path = folder / f"{number:06d}.ldb"
        if not path.exists():
            path = folder / f"{number:06d}.sst"
        for key, value in table_entries(path):
            if len(key) < 8:
                raise Unsure("invalid sidebar database internal key")
            tag = int.from_bytes(key[-8:], "little")
            keep(key[:-8], value, tag >> 8, tag & 255)
    logs = sorted((p for p in folder.glob("*.log") if p.stem.isdigit()
                   and (int(p.stem) >= log_number or int(p.stem) == previous)), key=lambda p: int(p.stem))
    for path in logs:
        for data in log_records(path):
            if len(data) < 12:
                raise Unsure("truncated sidebar database batch")
            start, count = struct.unpack_from("<QI", data)
            pos = 12
            for index in range(count):
                if pos >= len(data):
                    raise Unsure("truncated sidebar database batch")
                kind = data[pos]
                key, pos = sized(data, pos + 1)
                value = b""
                if kind == 1:
                    value, pos = sized(data, pos)
                keep(key, value, start + index, kind)
            if pos != len(data):
                raise Unsure("invalid sidebar database batch length")
    if before != db_stamp(folder):
        raise Unsure("sidebar database changed during this pass")
    if values.get(b"VERSION", (0, None))[1] != b"1":
        raise Unsure("unsupported Chromium local-storage schema")
    return values, sorted(history.items()), sequence

def object_shape(value):
    if not isinstance(value, dict):
        raise Unsure("unsupported organization object shape")
    return value

def sidebar_json(raw):
    if not raw or raw[0] not in (0, 1):
        raise Unsure("unsupported sidebar local-storage encoding")
    result = json.loads(raw[1:].decode("utf-16-le" if raw[0] == 0 else "latin1"))
    if not isinstance(result, dict) or result.get("version") != 1 or not isinstance(result.get("state"), dict):
        raise Unsure("unsupported Desktop sidebar schema")
    data = result["state"]
    if data.get("pendingLegacyGroupMigration"):
        raise Unsure("Desktop must finish its legacy sidebar migration first")
    for scope, row in object_shape(data.get("customGroupsByScope", {})).items():
        if not isinstance(scope, str) or not re.fullmatch(UUID + "/" + UUID, scope):
            raise Unsure("unsupported sidebar identity scope")
        if not isinstance(row, dict) or not all(isinstance(row.get(k, default), type(default))
                                               for k, default in (("groups", []), ("assignments", {}))):
            raise Unsure("unsupported sidebar groups schema")
        groups = row.get("groups", [])
        if any(g.get("id") in ("pinned", "routines", "sessions") for g in groups if isinstance(g, dict)):
            raise Unsure("a sidebar group id collides with a built-in section")
        if any(not isinstance(g, dict) or not isinstance(g.get("id"), str)
               or not isinstance(g.get("name"), str) for g in groups):
            raise Unsure("unsupported sidebar group definition")
        if len({g["id"] for g in groups}) != len(groups):
            raise Unsure("duplicate sidebar group id")
        if any(not isinstance(k, str) or not isinstance(v, str) for k, v in row.get("assignments", {}).items()):
            raise Unsure("unsupported sidebar filing")
    for scope, row in object_shape(data.get("codeSidebarByScope", {})).items():
        if not isinstance(scope, str) or not re.fullmatch(UUID + "/" + UUID, scope):
            raise Unsure("unsupported sidebar identity scope")
        sections = object_shape(row).get("sections", [])
        if not isinstance(sections, list):
            raise Unsure("unsupported sidebar sections")
        for section in sections:
            section = object_shape(section)
            if not all(isinstance(section.get(k), str) for k in ("id", "kind")):
                raise Unsure("unsupported sidebar section identity")
            if "show" in section:
                object_shape(section["show"])
    return result

def read_sidebar(root):
    """Optimistic file copy; concurrent writes/compaction defer organization only."""
    source = root / "Local Storage/leveldb"
    before = db_stamp(source)
    with private_scratch() as folder:
        for name, _, _ in before:
            copy_source(source / name, folder / name)
        if before != db_stamp(source):
            raise Unsure("sidebar changed while being copied")
        return sidebar_database(folder)


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()

SIDEBAR_ERRORS = (Unsure, OSError, ValueError, KeyError, TypeError, AttributeError,
                  IndexError, struct.error, subprocess.SubprocessError, StopIteration)
PLAN_NAME = "sidebar-plan.json"


def scope_filings(row):
    """Map explicit assignments to portable, exact group names."""
    names = {g["id"]: g["name"] for g in row.get("groups", [])}
    result = {}
    for ref, group in row.get("assignments", {}).items():
        if group not in names:
            raise Unsure("a sidebar filing references a missing group")
        result[ref] = names[group]
    return result


def sidebar_plan(profiles, folders, state, previous):
    """One portable desired state; observation clocks are independent of chat activity."""
    observed = json.loads(json.dumps(previous.get("observations", {})))
    object_shape(observed)
    desired = object_shape(previous.get("desired", {}))
    expected = {row["ref"]: row for row in desired.get("filings", [])}
    now = time.time_ns()
    candidates, groups, targets, differences = {}, {}, [], []
    counts = {"sidebar_databases": 0, "source_scopes": 0, "group_definitions": 0,
              "sidebar_scopes": 0, "groups": 0,
              "filed_chats": 0, "unfiled_chats": 0, "groups_add": 0, "filings_change": 0,
              "conflicts": 0, "sidebar_unavailable": 0}

    def observation(bucket, key, value, *, inherited=None):
        fingerprint = digest(value)
        old = bucket.get(key)
        if old and old["hash"] == fingerprint:
            return old["clock"]
        # Delivery of the last winner must not become a newer user edit.
        clock = inherited if inherited is not None else [now, 0] if old else [0, 0]
        bucket[key] = {"hash": fingerprint, "clock": clock}
        return clock

    # Filenames identify known chats; only ordinary chat planning decodes their history.
    known_refs = {"code:" + path.stem for folder, *_ in folders.values()
                  for path in folder.glob("local_*.json")}

    for profile in sorted(profiles, key=lambda p: str(p.root)):
        values, history, sequence = read_sidebar(profile.root)
        raw = values.get(SIDEBAR_KEY, (0, None))[1]
        if raw is None:
            raise Unsure("sidebar schema unavailable")
        data = sidebar_json(raw)["state"]
        scopes = data.get("customGroupsByScope", {})
        sections = data.get("codeSidebarByScope", {})
        root_key = str(profile.root)
        bucket = object_shape(observed.setdefault(root_key, {}))
        prior_sequence = bucket.get("sequence", 0)
        if sequence < prior_sequence:
            raise Unsure("sidebar sequence moved backwards; observations need review")
        bucket["sequence"] = sequence
        entries = object_shape(bucket.setdefault("entries", {}))
        # Retained transitions can rank edits within this database only.
        transitions, prior = {}, None
        for seq, historic in history:
            if historic is None:
                prior = None
                continue
            try:
                current = {scope: scope_filings(row) for scope, row in
                           sidebar_json(historic)["state"].get("customGroupsByScope", {}).items()}
            except SIDEBAR_ERRORS:
                prior = None
                continue
            if prior is not None:
                for scope in set(current) | set(prior):
                    left, right = prior.get(scope, {}), current.get(scope, {})
                    for ref in set(left) | set(right):
                        if left.get(ref, None) != right.get(ref, None):
                            transitions[scope + "|" + ref] = seq
            prior = current
        target_scopes = set(scopes) | set(sections)
        target_scopes.update('/'.join(login) for login in state["logins"])
        target_scopes.update(f[0].parent.name + "/" + f[0].name for f in folders.values() if f[1] == profile)
        counts["sidebar_databases"] += 1
        counts["source_scopes"] += len(scopes)
        counts["group_definitions"] += sum(len(row.get("groups", [])) for row in scopes.values())
        for scope in sorted(target_scopes):
            targets.append({"root": root_key, "scope": scope})
            differences.append(scopes.get(scope, {}))
        for scope, row in sorted(scopes.items()):
            source = root_key + "|" + scope
            for group in row.get("groups", []):
                name, mode = group["name"], group.get("mode", "code")
                if not isinstance(mode, str):
                    raise Unsure("unsupported sidebar group mode")
                groups.setdefault(name, set()).add(mode)
            present = scope_filings(row)
            prefix = scope + "|"
            known = {key[len(prefix):] for key in entries if key.startswith(prefix)}
            for ref in sorted(set(present) | known | known_refs):
                identity = prefix + ref
                value = present.get(ref, None)
                old_expected = expected.get(ref)
                inherited = old_expected["clock"] if old_expected and old_expected.get("group") == value else None
                clock = observation(entries, identity, value, inherited=inherited)
                transition = transitions.get(identity, 0)
                if inherited is None and prior_sequence and transition > prior_sequence:
                    # Includes A -> B -> A between observations.
                    clock = [now, 0]
                    entries[identity]["clock"] = clock
                candidates.setdefault(ref, []).append((clock, value, source, transition, root_key))

        # Missing slices are unknown, never evidence of unfiling.
        for scope in target_scopes - set(scopes):
            for ref in known_refs:
                entries.setdefault(scope + "|" + ref, {"hash": digest(None), "clock": [0, 0]})

    def choose(rows):
        def active(value):
            return value is not None
        counts["conflicts"] += len({digest(row[1]) for row in rows
                                    if active(row[1]) or row[0] != [0, 0] or row[3] > 0}) > 1
        per_root = {}
        for row in rows:
            rank = (row[0], row[3], active(row[1]), row[2])
            if row[4] not in per_root or rank > per_root[row[4]][0]:
                per_root[row[4]] = (rank, row)
        winner = max((entry[1] for entry in per_root.values()),
                     key=lambda row: (row[0], active(row[1]), row[2]))
        return winner, active(winner[1]) or winner[0] != [0, 0] or winner[3] > 0

    for ref in known_refs - set(candidates):
        candidates[ref] = [([0, 0], None, "", 0, "")]
    filings = []
    for ref, rows in sorted(candidates.items()):
        winner, apply = choose(rows)
        filings.append({"ref": ref, "group": winner[1], "clock": winner[0], "apply": apply})
    counts["sidebar_scopes"] = len(targets)
    counts["groups"] = len(groups)
    counts["filed_chats"] = sum(row["ref"].startswith("code:") and row["group"] is not None for row in filings)
    counts["unfiled_chats"] = sum(row["ref"].startswith("code:") and row["group"] is None for row in filings)
    for row in differences:
        counts["groups_add"] += len(set(groups) - {g["name"] for g in row.get("groups", [])})
        present = scope_filings(row)
        counts["filings_change"] += sum(item["apply"] and present.get(item["ref"], None) != item.get("group")
                                        for item in filings)
    return {"version": 3, "ready": True, "generated_at": time.time(), "targets": targets,
            "desired": {"groups": [{"name": name, "modes": sorted(groups[name])} for name in sorted(groups)],
                        "filings": filings},
            "observations": observed, "counts": counts}


def publish_sidebar_plan(profiles, folders, state, state_dir, request):
    """All-source barrier and round 3 failure isolation: no partial sidebar plan."""
    path = state_dir / PLAN_NAME
    previous = {}
    try:
        if path.exists():
            previous = object_shape(read(path))
            if previous.get("version") in (1, 2):
                previous = {}  # Reset unlanded plans with incompatible observation fingerprints.
            elif previous.get("version") != 3:
                raise Unsure("unsupported sidebar plan schema")
        result = sidebar_plan(profiles, folders, state, previous)
    except SIDEBAR_ERRORS:
        result = {"version": 3, "ready": False, "generated_at": time.time(),
                  "targets": [], "desired": previous.get("desired", {}),
                  "observations": previous.get("observations", {}),
                  "counts": {"sidebar_unavailable": len(profiles) or 1}}
    if result["ready"] and request is not None:
        result["request"] = request
    try:
        save(path, result)
    except SIDEBAR_ERRORS:
        return {"sidebar_unavailable": len(profiles) or 1, "plan_unavailable": 1}
    return result["counts"]


def invalidate_sidebar_plan(state_dir):
    """Best effort only; application requires a new request matched to a successful run."""
    try:
        path = state_dir / PLAN_NAME
        previous = object_shape(read(path)) if path.exists() else {}
        if previous.get("version") != 3:
            previous = {}  # Never retain incompatible observations after an early failure.
        save(path, {"version": 3, "ready": False, "generated_at": time.time(), "targets": [],
                    "desired": previous.get("desired", {}), "observations": previous.get("observations", {}),
                    "counts": {"sidebar_unavailable": 1}})
    except SIDEBAR_ERRORS:
        pass  # A state-folder failure must not replace the original count-only error.


def run(system, state_dir, apply, may_reopen, request=None):
    global READ_SCRATCH
    with private_scratch() as scratch:
        READ_SCRATCH = scratch
        try:
            return sync_pass(system, state_dir, apply, may_reopen, request)
        finally:
            READ_SCRATCH = None


def sync_pass(system, state_dir, apply, may_reopen, request):
    state_file = state_dir / "state.json"
    state = read(state_file) if state_file.exists() else {"logins": [], "seen": {}}
    before = json.dumps(state, sort_keys=True)
    profiles = system.profiles()
    upgrade(state, profiles)
    pairs, busy = read_log(system.logs())
    current = {p.account for p in profiles if p.running}
    if None in current:
        raise Unsure("Claude is running, but its config does not name the open account")
    for account, org in pairs:
        # Only sign-ins of an open account count: mid-switch the log briefly pairs the old account with the new org.
        if account in current and [account, org] not in state["logins"]:
            state["logins"].append([account, org])
    latest = pairs[-1] if pairs else None
    if latest and current and latest[0] not in current:
        raise Unsure("Claude is running, but its config and log do not agree on the open account")

    folders = chat_folders(profiles, state["logins"], latest)
    sidebar_counts = publish_sidebar_plan(profiles, folders, state, state_dir, request)
    actions, seen, stamps, filled = plan(folders, state)
    message = "no change"
    if actions is not None:
        result = {"folders": len(folders), "claude_open": bool(current), "add": sum(a[2] for a in actions),
                  "refresh": sum(not a[2] for a in actions), "skipped": 0, "reopen": bool(filled), **sidebar_counts}
        if not apply:
            return f"DRY RUN {result}"
        if actions and system.profiles() != profiles:
            raise Unsure("Claude opened, quit or switched accounts during this pass")
        for path, row, new, mark in actions:
            try:
                if not new and stamp(path) != mark:
                    result["skipped"] += 1  # It changed since it was read; the next pass looks again.
                    continue
                path.parent.mkdir(parents=True, exist_ok=True)
                save(path, row, new=new)
            except (FileExistsError, FileNotFoundError):
                result["skipped"] += 1
        state["seen"], state["stamps"] = seen, stamps
        for key in filled:
            profile = folders[key][1]
            state["reopen"] ={"root": str(profile.root), "pid": profile.pid, "since": time.time()}
        if actions:
            message = f"APPLIED {result}"
    elif not apply:
        return f"DRY RUN {sidebar_counts}"

    reopen = None
    pending = state.get("reopen")
    if pending:
        profile = next((p for p in profiles if str(p.root) == pending["root"]), None)
        if profile is None or not profile.running or profile.pid != pending["pid"]:
            del state["reopen"]  # Claude was reopened since, so it read the list then.
        elif may_reopen and not busy:
            del state["reopen"]
            reopen = profile
        elif time.time() - pending["since"] > REOPEN_WAIT:
            del state["reopen"]
            system.notify(REOPEN_NOTICE)
            message = "REOPEN GAVE UP: a Code turn kept running; asked the user to reopen Claude"
    if json.dumps(state, sort_keys=True) != before:
        save(state_file, state)
    if reopen:
        system.reopen(reopen)
        message = "REOPENED Claude" if message == "no change" else message + "; REOPENED Claude"
    if sidebar_counts.get("sidebar_unavailable"):
        message += "; sidebar plan unavailable"
    return message


def log(state_dir, message):
    """One line per event; a repeated message is written once. Never contains ids or titles."""
    path, last = state_dir / "sync.log", state_dir / "last-message.txt"
    if last.exists() and last.read_text("utf-8") == message:
        return
    if path.exists() and path.stat().st_size > 1_000_000:
        path.unlink()
    with path.open("a", encoding="utf-8") as out:
        out.write(time.strftime("%Y-%m-%d %H:%M:%S ") + message + "\n")
    last.write_text(message, "utf-8")


def main():
    system = Windows() if os.name == "nt" else Mac() if sys.platform == "darwin" else None
    if system is None:
        sys.exit("Only macOS and Windows are supported.")
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--apply", action="store_true", help="copy chat indexes (default: only publish sidebar plan and print counts)")
    parser.add_argument("--no-reopen", action="store_true", help="leave a due reopen of Claude to a later pass")
    parser.add_argument("--root", type=Path, help="Claude data folder to use, e.g. a copy")
    parser.add_argument("--logs", type=Path, help="folder holding Claude's main.log")
    parser.add_argument("--state-dir", type=Path, default=system.state_dir)
    parser.add_argument("--sidebar-request", help="fresh caller nonce for verifying this plan publication (plan mode only)")
    args = parser.parse_args()
    if args.sidebar_request and (args.apply or not re.fullmatch(r"[0-9a-f]{32}", args.sidebar_request)):
        parser.error("--sidebar-request requires plan mode and a fresh UUID hex nonce")
    system.root_override, system.logs_override = args.root, args.logs
    args.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (args.state_dir / "sync.lock").open("a+b") as lock:
        if not system.lock(lock):
            return 0  # Another pass is running.
        try:
            message, code = run(system, args.state_dir, args.apply, not args.no_reopen, args.sidebar_request), 0
        except Unsure as e:
            invalidate_sidebar_plan(args.state_dir)
            message, code = f"SKIPPED: {e}", 0
        except Exception as e:
            invalidate_sidebar_plan(args.state_dir)
            message, code = f"ERROR: {type(e).__name__} at line {e.__traceback__.tb_lineno}", 1
        if args.apply and message != "no change":
            log(args.state_dir, message)
        if sys.stdout:
            print(message)
        return code


class Mac:
    APP = "/Applications/Claude.app"
    SUPPORT = Path.home() / "Library/Application Support"
    state_dir = SUPPORT / "Claude Chat Index"
    root_override = logs_override = None

    def profiles(self):
        roots = [self.root_override] if self.root_override else sorted(self.SUPPORT.glob("Claude*"))
        result, mains = [], self.mains()
        for root in roots:
            if not (root / "claude-code-sessions").is_dir():
                continue
            config = read(root / "config.json")
            own = re.compile(re.escape(f"--user-data-dir={root}") + r"/?(?= -|$)")
            pids = [pid for pid, cmd in mains.items()
                    if own.search(cmd) or root.name == "Claude" and "--user-data-dir" not in cmd]
            if len(pids) > 1:
                raise Unsure("Claude is starting or quitting")
            result.append(Profile(root, config.get("lastKnownAccountUuid"), bool(pids), pids[0] if pids else None, None))
        return result

    def mains(self):
        """Command line of each Claude Desktop main process of this user, by process id. Claude's config no longer
        records its process id (gone in 19.9903.1), so the processes themselves are the only evidence that it is open."""
        import ctypes
        proc = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
        proc.proc_listpids.argtypes = [ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_int]
        proc.proc_pidpath.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
        pids = (ctypes.c_int * 65536)()
        size = proc.proc_listpids(4, os.getuid(), pids, ctypes.sizeof(pids))  # 4: PROC_UID_ONLY.
        listed = set(pids[:max(size, 0) // ctypes.sizeof(ctypes.c_int)])
        if os.getpid() not in listed:
            raise Unsure("could not list processes")  # Never guess that a denied probe means Desktop is closed.
        exe, path, found = self.APP + "/Contents/MacOS/Claude", ctypes.create_string_buffer(4096), {}
        for pid in listed - {0}:
            if proc.proc_pidpath(pid, path, len(path)) > 0 and path.value.endswith(b"/Contents/MacOS/Claude"):
                cmd = self.command(pid)
                if cmd.startswith(exe):  # Otherwise it is another app, or it exited since it was listed.
                    found[pid] = cmd
        return found

    @staticmethod
    def command(pid):
        try:
            result = subprocess.run(["ps", "-p", str(pid), "-o", "command="], capture_output=True, text=True)
            if result.returncode and result.stderr:
                raise Unsure("could not inspect Claude's process")
            return result.stdout.strip()
        except PermissionError:
            # A restricted runner can forbid executing ps while permitting the
            # same read through macOS APIs. Never guess that a denied probe means
            # Desktop is closed. Parse argc arguments only, never environment data.
            import ctypes
            proc = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
            proc.proc_pidpath.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
            proc.proc_pidpath.restype = ctypes.c_int
            path = ctypes.create_string_buffer(4096)
            if proc.proc_pidpath(pid, path, len(path)) <= 0:
                if ctypes.get_errno() == 3:  # ESRCH: process has exited.
                    return ""
                raise Unsure("could not identify Claude's process")
            executable = path.value.decode("utf-8")
            if executable != Mac.APP + "/Contents/MacOS/Claude":
                return executable
            lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
            lib.sysctl.argtypes = [ctypes.POINTER(ctypes.c_int), ctypes.c_uint, ctypes.c_void_p,
                                   ctypes.POINTER(ctypes.c_size_t), ctypes.c_void_p, ctypes.c_size_t]
            lib.sysctl.restype = ctypes.c_int
            mib = (ctypes.c_int * 3)(1, 49, pid)  # CTL_KERN, KERN_PROCARGS2, pid.
            size = ctypes.c_size_t(os.sysconf("SC_ARG_MAX"))
            buffer = ctypes.create_string_buffer(size.value)
            if lib.sysctl(mib, 3, buffer, ctypes.byref(size), None, 0):
                raise Unsure("could not inspect Claude's profile arguments")
            data = buffer.raw[:size.value]
            count = struct.unpack_from("<i", data)[0]
            if not 1 <= count <= 65536:
                raise Unsure("invalid Claude process argument count")
            pos = data.index(b"\0", 4) + 1  # Executable path, then padding.
            while pos < len(data) and data[pos] == 0:
                pos += 1
            args = []
            for _ in range(count):
                end = data.index(b"\0", pos)
                args.append(data[pos:end].decode("utf-8", "replace"))
                pos = end + 1
            return executable + " " + " ".join(args[1:])

    def logs(self):
        return self.logs_override or Path.home() / "Library/Logs/Claude"

    def lock(self, file):
        import fcntl
        try:
            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            return False

    def notify(self, message):
        subprocess.run(["osascript", "-e", f'display notification "{message}" with title "Claude chats"'])

    def reopen(self, profile):
        self.notify("Copied your chats. Reopening Claude to show them. " + SIDEBAR_NOTICE)
        # A normal quit, as with Cmd-Q: Claude still asks before stopping running work.
        subprocess.run(["osascript", "-l", "JavaScript", "-e", 'ObjC.import("AppKit");'
                        f"$.NSRunningApplication.runningApplicationWithProcessIdentifier({profile.pid}).terminate"],
                       check=True)
        deadline = time.monotonic() + 120
        while subprocess.run(["ps", "-p", str(profile.pid)], capture_output=True).returncode == 0:
            if time.monotonic() > deadline:
                return self.notify(REOPEN_NOTICE)
            time.sleep(1)
        extra = [] if profile.root.name == "Claude" else ["-n", "--args", f"--user-data-dir={profile.root}"]
        subprocess.run(["open", "-a", self.APP, *extra], check=True)


class Windows:
    # Claude Code's command line is also claude.exe, so Desktop is recognised by where it is installed.
    DESKTOP_EXE = re.compile(
        r"\\WindowsApps\\Claude_[^\\]+\\app\\claude\.exe$|\\AnthropicClaude\\(?:app-[^\\]+\\)?claude\.exe$", re.I)
    root_override = logs_override = None

    def __init__(self):
        self.local, self.roaming = Path(os.environ["LOCALAPPDATA"]), Path(os.environ["APPDATA"])
        # Not under AppData: Windows redirects AppData writes made from inside the Store app (a Claude Code session
        # running this script) into the app's private storage, which the scheduled task never sees.
        self.state_dir = Path.home() / ".claude-chat-index"

    def profiles(self):
        roots = [self.root_override] if self.root_override else self.find_roots()
        running, pid, exe = self.desktop()
        result = []
        for root in roots:
            config = read(root / "config.json") if (root / "config.json").exists() else {}
            # Protect all possible open roots when process attribution is ambiguous.
            result.append(Profile(root, config.get("lastKnownAccountUuid"), running,
                                  pid if len(roots) == 1 else None, exe))
        return result

    def find_roots(self):
        """Include conventional and Store profiles, including additional profiles."""
        candidates = list(self.local.glob("Packages/Claude_*/LocalCache/Roaming/Claude*"))
        # Newer Store builds keep their data outside the package, in %LOCALAPPDATA%\Claude-Data\<package name>.
        candidates += list(self.local.glob("Claude-Data/*"))
        candidates += list(self.roaming.glob("Claude*"))
        found = {p.resolve() for p in candidates if (p / "claude-code-sessions").is_dir()}
        if not found:
            raise Unsure("no Claude data folders found")
        return sorted(found)

    def logs(self):
        if self.logs_override:
            return self.logs_override
        for folder in [*self.local.glob("Packages/Claude_*/LocalCache/Local/Claude/logs"),
                       self.local / "Claude/logs", self.roaming / "Claude/logs"]:
            if (folder / "main.log").is_file():
                return folder
        raise Unsure("Claude's main.log was not found")

    def lock(self, file):
        import msvcrt
        file.seek(0)
        try:
            msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False

    @staticmethod
    def win32():
        import ctypes
        from ctypes import wintypes
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        u = ctypes.WinDLL("user32", use_last_error=True)
        k.CreateToolhelp32Snapshot.restype = k.OpenProcess.restype = wintypes.HANDLE
        k.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
        k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                                                 ctypes.POINTER(wintypes.DWORD)]
        k.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        k.WaitForSingleObject.restype = wintypes.DWORD
        k.CloseHandle.argtypes = [wintypes.HANDLE]
        u.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        u.SendMessageTimeoutW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM,
                                          wintypes.UINT, wintypes.UINT, ctypes.POINTER(ctypes.c_size_t)]
        return ctypes, wintypes, k, u

    def desktop(self):
        """(running, main process id, its path). A claude.exe whose path cannot be read counts as running."""
        ctypes, wintypes, k, _ = self.win32()

        class Entry(ctypes.Structure):
            _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("pid", wintypes.DWORD),
                        ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wintypes.DWORD),
                        ("cntThreads", wintypes.DWORD), ("ppid", wintypes.DWORD),
                        ("pcPriClassBase", wintypes.LONG), ("dwFlags", wintypes.DWORD),
                        ("szExeFile", wintypes.WCHAR * 260)]

        k.Process32FirstW.argtypes = k.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(Entry)]
        snapshot = k.CreateToolhelp32Snapshot(0x2, 0)
        if snapshot in (None, wintypes.HANDLE(-1).value):
            raise Unsure("could not list processes")
        found, unreadable = {}, False
        try:
            entry = Entry(dwSize=ctypes.sizeof(Entry))
            more = k.Process32FirstW(snapshot, ctypes.byref(entry))
            if not more:
                raise Unsure("could not list processes")
            while more:
                if entry.szExeFile.lower() == "claude.exe":
                    handle = k.OpenProcess(0x1000, False, entry.pid)
                    if not handle:
                        unreadable |= ctypes.get_last_error() != 87  # 87: the process has already exited.
                    else:
                        try:
                            size = wintypes.DWORD(32768)
                            name = ctypes.create_unicode_buffer(size.value)
                            if not k.QueryFullProcessImageNameW(handle, 0, name, ctypes.byref(size)):
                                unreadable = True
                            elif self.DESKTOP_EXE.search(name.value):
                                found[entry.pid] = (entry.ppid, name.value)
                        finally:
                            k.CloseHandle(handle)
                more = k.Process32NextW(snapshot, ctypes.byref(entry))
        finally:
            k.CloseHandle(snapshot)
        mains = [(pid, path) for pid, (ppid, path) in found.items() if ppid not in found]
        if len(mains) == 1:
            return (True, *mains[0])
        return bool(found) or unreadable, None, None

    def notify(self, message):
        """A message box from a separate process, so this pass does not wait for it."""
        code = f"import ctypes; ctypes.windll.user32.MessageBoxW(0, {message!r}, 'Claude chats', 0x40040)"
        subprocess.Popen([sys.executable, "-I", "-c", code], creationflags=0x8)  # DETACHED_PROCESS

    def reopen(self, profile):
        ctypes, wintypes, k, u = self.win32()
        if profile.pid is None:
            return self.notify(REOPEN_NOTICE)
        windows = []

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def collect(hwnd, _):
            owner = wintypes.DWORD()
            u.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
            if owner.value == profile.pid:
                windows.append(hwnd)
            return True

        u.EnumWindows(collect, 0)
        process = k.OpenProcess(0x00100000, False, profile.pid)  # SYNCHRONIZE
        if not process:
            return self.launch(profile.exe)
        try:
            # What Windows sends when an installer needs an app closed (ENDSESSION_CLOSEAPP). Claude answers it with
            # its own orderly quit; nothing is killed. Sent with a timeout, so a busy window cannot stall this pass.
            done = ctypes.c_size_t()
            for message, wparam in ((0x11, 0), (0x16, 1)):  # WM_QUERYENDSESSION, then WM_ENDSESSION
                for hwnd in windows:
                    u.SendMessageTimeoutW(hwnd, message, wparam, 0x1, 0x2, 5000, ctypes.byref(done))
            if k.WaitForSingleObject(process, 120_000) != 0:
                return self.notify(REOPEN_NOTICE)
        finally:
            k.CloseHandle(process)
        self.launch(profile.exe)

    def launch(self, exe):
        package = re.search(r"\\WindowsApps\\([^\\_]+)_[^\\]*__([^\\]+)\\", exe, re.I)
        if package:
            manifest = (Path(exe[:package.end()]) / "AppxManifest.xml").read_text("utf-8")
            app = re.search(r'<Application Id="([^"]+)" Executable="app\\Claude\.exe"', manifest, re.I)
            target = f"shell:AppsFolder\\{package[1]}_{package[2]}!{app[1] if app else 'Claude'}"
            subprocess.Popen(["explorer.exe", target])
        else:
            stub = Path(exe).parent.parent / "claude.exe"  # The launcher above app-<version>
            use = stub if Path(exe).parent.name.startswith("app-") and stub.is_file() else Path(exe)
            subprocess.Popen([str(use)], creationflags=0x8)


if __name__ == "__main__":
    sys.exit(main())
