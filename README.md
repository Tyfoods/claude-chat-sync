# claude-chat-sync

Keeps your Claude Desktop **Code** chats visible on every Claude account you sign in to on the same computer, on macOS and Windows. Not affiliated with or endorsed by Anthropic. It reads and writes Claude Desktop's own local chat-list files, which are undocumented, so an app update can break it. Back up `claude-code-sessions` first (see below for where it is), and follow the terms of your Claude plan.

It copies the chat *index* files (titles, model, activity, where the chat lives), not transcripts. Claude Desktop itself keeps the transcripts, sign-ins, permissions and bridges. Custom sidebar group names and which chats are filed in each group are collected in a plan. After switching accounts, run the installed sidebar skill to apply that plan through Desktop tools (see below).

## Switch accounts without signing out

`switch_claude_account.py` keeps each of your accounts signed in and moves you between them, with the same Code chats. Open **Switch Claude Account** (macOS: `~/Applications`; Windows: Start menu). It lists your accounts with what Claude has recorded about their usage, such as `Out of usage until 5:20 PM`.

- **Switch** closes Claude, brings that account's chat list up to date, and opens Claude on it. To carry on in a chat that stopped at a limit, open it and type `continue`. Switching is always your click; nothing switches by itself.
- **Add account…** opens Claude on a new data folder. Sign in there once. Claude then closes and reopens once with your chats. On Windows, sign in with your email address and a code: a Google, Apple or company sign-in finishes in the browser, which hands it to Claude's usual folder instead.
- The account you already use is **Main**. Each other account has its own data folder, opened with Claude's `--user-data-dir` option: `~/Library/Application Support/Claude-<name>` on macOS, `%USERPROFILE%\.claude-chat-index\accounts\<name>` on Windows. A new folder starts with a copy of your app settings (`claude_desktop_config.json`, which includes local connectors), except the choice to skip permission prompts, which Claude asks for again.
- Without the window: `python3 -I switch_claude_account.py --list`, `--switch NAME`, `--add NAME`.

**Try it first.** `python3 -I switch_claude_account.py --try` (Windows: `python -I .\switch_claude_account.py --try`) opens a second Claude on a throwaway account, switches it to another, checks the chats came over, closes it and deletes both. It needs no sign-in, installs nothing, and leaves your own Claude and chats alone. It ends with `PASSED` or says what failed.

**What it does not do**, so you or an IT team can check: it never reads, copies or stores a password, cookie or token; it makes no network requests; it needs no administrator rights; it does not start at sign-in, hide a window, or run encoded or downloaded code; and it never force-closes Claude. It is two readable Python files. Usage comes from files Claude already keeps on the computer (`plan-usage-history.json` and the usage-limit stops in your own chats), so an account shows `No usage limit seen` until Claude has recorded something.

Use it only with accounts that are your own, and follow Anthropic's terms: plan limits [assume ordinary, individual usage](https://code.claude.com/docs/en/legal-and-compliance). Chats are shared between every account you add, so do not add a work account whose chats must stay in that organization.

## How it works
One script, `sync_claude_chats.py`, does the same thing on both systems. Only where Claude keeps its files and how Claude is quit and reopened differ.
- Claude Desktop keeps one chat list per account and organization: `claude-code-sessions/<account>/<org>/local_*.json` in its data folder.
- With the background copy installed, the script runs every 60 seconds; the switcher runs the same copy itself. For each chat it finds the newest copy across those folders and writes it into the others. For the account that's currently open, it never overwrites a chat entry already there, but it does add chats that are missing. It never brings back a chat you deleted from that account's list.
- What you set on a chat in the open account follows it to every other account: archived (with Claude's `archived-sessions.idx` kept equal), moved to top level, and its permission mode. So the next account you sign in to shows each chat as you left it. Claude reads these only at sign-in, so a change reaches the other accounts on the next pass and shows at the next switch.
- It also discovers existing account/org directories across supported profiles, so rotated logs do not hide a source.
- It learns each new sign-in by reading `[LocalSessionManager] Initialization succeeded` lines in Claude's `main.log`, and only for the account Claude has open. If Claude is running and its config and log disagree on which account is open (for example mid-switch), it copies no chats that pass and marks the sidebar plan unavailable.
- Claude Desktop reads a sign-in's chat list once, when that sign-in opens. So whenever the script adds to the list on screen a chat that the same Claude already held under another sign-in, as right after you switch accounts, it asks Claude to quit the normal way and reopens it. Even one such chat is missing from the screen until then. A chat that only another running Claude profile holds may be newer than this sign-in, so it never causes a reopen. The script waits while a Code turn is running (Claude logs that). If a turn keeps running for 30 minutes, it asks you to reopen Claude yourself instead. It never force-closes Claude.
  - macOS: a normal quit, as with Cmd-Q, so Claude still asks before stopping running work.
  - Windows: the request Windows sends when an installer needs an app closed. Claude answers it with its own orderly quit.
- Chat-index writes require `--apply`. Every pass, including a dry run, publishes `sidebar-plan.json` in the sync state folder. `--root` points it at a copy of Claude's data folder, `--no-reopen` leaves a due reopen to a later pass.
- State and log (`state.json`, `sync.log`): `~/Library/Application Support/Claude Chat Index/` on macOS, `%USERPROFILE%\.claude-chat-index\` on Windows. Not under AppData there: Windows redirects AppData writes made from inside the Store app, such as a Claude Code session running this script, into the app's private storage, where the scheduled task never sees them.

## Sidebar groups after switching accounts

The script copies Chromium local-storage files into private temporary scratch, then reads group names and explicit chat-to-group assignments from every profile's account/org scopes. It never opens the live LevelDB `LOCK`, loads a database library, or writes a sidebar database. Config, logs and chat JSON are read into memory. On Windows every source is read through a read-only `CreateFileW` handle with `FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE`, closed immediately after reading, without deletion semantics. Source-stamp checks reject files changed while being read; no source handle denies Desktop rename/delete access. Copies are removed after reading; use `TMPDIR` (Windows: `TEMP`) to choose the scratch location.

One private version-3 `sidebar-plan.json` in the state folder holds the desired union of groups by exact name, each known chat's filing (`group` name or null), destinations and observation clocks. A known removal has `apply: true`; an unknown empty baseline has `apply: false` and imposes no filing constraint. This file contains local account/session references and group names; keep it private. Stdout/logs print counts only. A missing/unsupported/changing sidebar or malformed observation state attempts to publish an unavailable plan, retains previous compatible observations and leaves ordinary chat sync running. Failed publication or invalidation can leave an old ready file on disk. The skill therefore requires its own fresh plan-mode command to succeed with zero unavailable counts and the published `request` to match a new per-invocation `--sidebar-request` nonce. Neither a recent timestamp nor `ready: true` alone authorizes application. A lock-busy/skipped/failed command or failed replacement cannot authenticate the old plan; no partial union is applied. A plan-mode run takes its own lock (`sidebar-plan.lock`) and reads no chat contents beyond the plan's own, so the scheduled copy never makes it wait. If another plan run is publishing, it prints `WAITING`, waits up to 15 minutes, then exits `SKIPPED`. A scheduled `--apply` pass that finds `sync.lock` taken prints `SKIPPED` and leaves the work to the next pass.

Both installers install `skills/claude-sync-sidebar/SKILL.md` into `~/.claude/skills/claude-sync-sidebar/`. After switching accounts, open a Claude Code chat **inside Claude Desktop** and run:

    /claude-sync-sidebar

The skill refreshes the plan for its own invocation, then reads current groups and chat memberships through the exposed sidebar tools. It reuses exact-name groups, creates missing groups with `create_group` and files chats with `move_sessions`, reading back affected memberships. Missing chats await chat sync; duplicate groups are retained. Unsupported or unreadable requirements remain unresolved. A fully settled plan makes zero mutation calls. For a custom `--state-dir`, tell the skill that location. You can also refresh the observation plan without applying chat sync:

    python3 -I sync_claude_chats.py

Use `python -I .\sync_claude_chats.py` on Windows. A dry run writes only sync-owned state (the plan and sync lock), never Desktop data. The skill performs its own fresh refresh with `--sidebar-request <fresh UUID hex>`; a manually refreshed or scheduled plan alone is not application authority. Installing the skill does not grant tool availability.

**The account open before the switch decides.** When Claude's log names the account open before this sign-in and that account has sections, every chat it lists gets exactly its filing (or none), and the plan's groups are its sections. The rules below only fill in chats it does not list. Filings use the most recently **observed semantic change**, independently of chat activity. Retained database versions can order assignment transitions within one profile; delivered values inherit the previous winner's clock. Desktop stores no per-filing timestamp: conflicting edits predating observation, compacted transitions, or edits on different profiles between polls cannot always be ordered chronologically. Ties prefer a nonempty filing then stable source order (retained transitions rank within one database). A known later removal can win; an untouched empty scope does not erase explicit state. Group deletion is not propagated. Version 3 resets the unlanded version-1/2 observation baselines because their fingerprints differ.

**Carried:** group names, in the section order of the account open before the switch (sections can only be ordered when they are created), and which chats are filed in each group; and, from the account open before the switch (read from Claude's log), chats it had archived and chats it had at top level. The plan lists those as `archive` (only chats not used since this sign-in) and `detach`; the skill re-archives them with `archive_session` and detaches the ones its own session started with `detach_session`, counting the rest for the person. `mode_differs` counts chats in use whose permission mode differs; the chat copy mirrors modes, so after a pass it reads 0. **Not carried:** unarchiving, nesting the person chose, filing exceptions (`filedApart` / `filingStars`), group order or order within a group. Desktop 7.37095.0's exposed sidebar tools can create groups and move chats, but cannot set and completely read back the excluded organization state. Every sidebar change stays with the app's tools; the script never writes Desktop's database to fill those gaps. A move can affect family members according to Desktop's existing behavior, so the skill checks affected memberships and reports unresolved differences rather than changing parentage or exception flags.

**Remote Control after a switch.** Claude Desktop keeps one claude.ai Remote Control session per account for each chat (`bridgeSessionIds` in that account's copy of the chat), so a switch moves every chat to a new Remote Control address. The addresses a chat had in the new account before stay listed there, offline, under the name they had then: the person's phone, claude.ai, or a chat on another computer messaging by name sees two rows with one name and cannot tell which is the chat. The plan's `remote` list gives each chat's address in the account open before the switch (`old`), its newest address in this one (`new`) and its other addresses here (`stale`), with counts `remote_moved`, `remote_waiting` (Remote Control was on before and is off here), `remote_new` and `remote_stale`. The skill matches them by name to the live and offline rows of the agent list and reports one line per chat: old → new address, the live row's `name [ref]`, and the offline rows that share its name. This is a report only: Desktop's tools cannot move or retire a claude.ai address, and turning Remote Control on is the person's. The chat copy never carries these fields between accounts. Plan-mode reads retry a file that Claude writes while it is being copied (its log and running chats' files change every few seconds) up to five times before skipping.

General pins (`set_pinned`), unread state, layout, icons/colors and legacy mirror storage remain Desktop-owned. The chat-index history allowlist is unchanged from the base: it carries native `spawnedFrom` / `forkedFromSessionId` metadata, with no added manual-parent, detach or fork-point fields. App schema changes or concurrent compaction can defer observation; Windows source-handle/ACL behavior and in-app delivery need separate verification.

There is no LevelDB writer, write journal, sidebar backup/restore command, startup gate, maintenance callback or rollout switch. The chat-index reopen after an account switch remains; applying sidebar groups is a person-invoked tool operation after switching accounts.

## Install (macOS)
Needs Python 3 and Claude Desktop in /Applications. Back up `~/Library/Application Support/Claude*/claude-code-sessions`. From this folder:

    ./install.sh

This installs the switcher and the sidebar skill. Add `--background` to also copy chats every 60 seconds with a launch agent, which you need only if you sign out and in inside Claude. It's safe to run again and keeps the existing state. Check the background copy with `launchctl list | grep claude-chat` and `sync.log`.

## Install (Windows)
Needs Python 3 and Claude Desktop. Back up `claude-code-sessions` (Store install: `%LOCALAPPDATA%\Packages\Claude_*\LocalCache\Roaming\Claude`, or `%LOCALAPPDATA%\Claude-Data\claude_*` on newer builds). Keep this folder outside AppData, such as `%USERPROFILE%\claude-chat-sync`. Do a dry run, then install. In PowerShell, from this folder:

    python -I -B .\sync_claude_chats.py
    .\install.ps1

This installs the switcher and the sidebar skill. Add `-Background` to also copy chats every 60 seconds with a scheduled task, which you need only if you sign out and in inside Claude. It's safe to run again and keeps the existing state. Check the background copy with `Get-ScheduledTaskInfo claude-chat-sync` and `sync.log`. Remove it with `Unregister-ScheduledTask -TaskName claude-chat-sync`.

The original chat-index sync was tested on Windows 10 with the Store (MSIX) install and Python 3.11; the sidebar workflow and the account switcher have not been verified on Windows.

## License
MIT. See LICENSE.
