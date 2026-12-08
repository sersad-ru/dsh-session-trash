**[Русская версия ↓](#russian)**

<a id="english" name="english"></a>

# dsh-session-trash — deleting DeepSeek Harness sessions

In DSH a session can only be **archived**: there is no deletion API, neither in the
UI nor in the log backend. The path expected by the developers is to delete archived
sessions from the outside, with DSH switched off. This project provides two tools for
that:

* **`scripts/dsh-session-prune.py`** — a script (Python 3.9+, standard library only).
  Self-contained: it works without the plugin as well.
* **The `dsh-session-trash` plugin** — lets you mark an archived session "for
  deletion" in the UI, shows the mark and suggests the command to run. It does not
  delete anything itself. Installation is described in the "Installation" section
  above.

Key properties of the script:

* only **archived** sessions are deleted; the source of truth is `storages/workspace.json`
  at the moment of the run, not the marks file;
* by default the data is **moved to quarantine** inside `DSH_HOME` instead of being
  erased: the final deletion is a separate action (`purge`);
* whenever in doubt the script **changes nothing** and explains the reason;
* the script **refuses to work** if DSH is running — including the case when it is
  started from inside DSH itself (for example, from an agent shell).

**Contents**

* [Installation](#installation) — ways to install the plugin, requirements, updating
* [1. Workflow](#1-workflow)
* [2. Commands](#2-commands) — including `gc-attachments`, `plugins`, `usage`
* [3. What exactly changes on disk](#3-what-exactly-changes-on-disk)
* [4. Restoring](#4-restoring)
* [5. The "DSH is off" check](#5-the-dsh-is-off-check)
* [6. Tests](#6-tests)
* [7. Residual risks and limitations](#7-residual-risks-and-limitations)
* [8. Development](#8-development)
* [9. Divergences from the original requirements found during implementation](#9-divergences-from-the-original-requirements-found-during-implementation)
* [10. Answered questions about DSH behaviour](#10-answered-questions-about-dsh-behaviour)
* [11. The `dsh-session-trash` plugin](#11-the-dsh-session-trash-plugin)
* [License](#license)

---

## Installation

### Requirements

| What | Requirement | Why |
|---|---|---|
| DeepSeek Harness | **0.2.2-rc.5** or newer | declared in the package's `engines.dsh`; on older versions the slot and registry APIs may differ |
| Python | **3.9+**, standard library only | for the `dsh-session-prune.py` script |
| Reading compressed logs | `compression.zstd` (Python 3.14+), the `zstandard` module, or the `zstd` utility in `PATH` | session logs are stored in `.jsonl.zstd`; without a decompressor some commands refuse |
| pnpm | available in `PATH` | needed by the DSH plugin installer |

The script also works **without the plugin** — the plugin only adds session marking in
the UI. If you need only the script, copy `scripts/dsh-session-prune.py`.

### Method 1: from GitHub (recommended)

1. Open DSH, select **Plugins** in the sidebar.
2. Click **Add plugin**.
3. Paste the repository address:

   ```
   https://github.com/sersad-ru/dsh-session-trash
   ```

4. Click **Install**. The installer downloads the package via pnpm and **enables the
   bundle** automatically; the installation window shows the pnpm output, and
   **Cancel install** is next to it.
5. Done: a **"Session deletion"** section appears in Settings, and the context menu of
   an archived session gets a **"Mark for deletion"** item.

Installing over HTTPS requires access to `github.com`. On a network error or timeout
DSH offers **Use mainland China mirror** — note that the mirror only substitutes the
npm registry, not the GitHub repository itself.

### Method 2: from a local directory

This is convenient for installing your own copy or working on the plugin:

1. Download the repository and go to its directory.
2. **Plugins → Add plugin** → specify the **absolute path** to the directory
   (for example, `D:\src\dsh-session-trash`) → **Install**.

With this method DSH installs a **link to the directory**: edits to `index.js` and
`client.js` are picked up by reloading the bundle (Plugins → disable → enable) without
reinstalling. A DSH restart is needed only when `package.json` changes.

### Method 3: from an agent session

If the `plugin_manager` tool is available in your preset:

```
plugin_manager  action: install_bundle  target: https://github.com/sersad-ru/dsh-session-trash
```

For a local directory, specify the absolute path instead of the address.

### Where the script ends up

The plugin computes the path to the script from the place where **the package itself**
is installed and shows a ready-to-use command on the settings page — there is no need
to copy it by hand. When installed from GitHub this is a directory inside the DSH
profile (`<DSH_PROFILE_DIR>/node_modules/dsh-session-trash/scripts/`), when installed
from a local directory it is your project path.

Python in the command is invoked by the name `python`, so it must be available in
`PATH` of the shell you run the command from.

### Updating

The repository does not publish versions to the npm registry, and the installation
spec is not pinned to a specific commit (`github:owner/repo` instead of
`...#<40 hex>`). Therefore the bundle gets **neither** a **Versions** section **nor**
an **Update** button, and DSH does not report new commits: updating is done manually.

The procedure when a fix has appeared in the repository:

1. Make sure the change is pushed to the default branch (`main`).
2. **Plugins → the `dsh-session-trash` card → Remove**.
3. **Plugins → Add plugin** → `https://github.com/sersad-ru/dsh-session-trash` →
   **Install**.
4. **Quit DSH completely** and start it again.

Step 2 is mandatory: installing on top without it is not allowed — with HMR enabled
the installer refuses with `already-installed` even before downloading the package.
Step 4 is mandatory as well: installation copies the new files and enables the bundle,
but **the running process keeps executing the old code** until it is restarted.
Verified: right after reinstallation the settings section appeared, while the command
on the page still showed the old path to the script — the correct one appeared only
after a restart.

Before updating, make sure `marks.json` holds no marks you need — installation replaces
the package files but does not touch the data in `DSH_HOME/session-trash/` (marks and
quarantine).

The plugin author should **bump `version` in `package.json`** with every change: DSH
does not rely on that, but the installed version is visible on the plugin page and makes
it easy to verify that the update has actually been applied.

### Uninstalling

**Plugins → the plugin card → Remove.** The plugin is unloaded immediately, no restart
needed: the settings page disappears and its route starts returning 404. The data in
`DSH_HOME/session-trash/` (marks, quarantine) **remains** — delete the directory
manually if you do not need it.

---

## 1. Workflow

1. In DSH open the sidebar and enable showing archived sessions:
   **View options → All conversations (show archived)** (archived sessions are hidden
   by default).
2. Archive the sessions you do not need (right click → "Archive").
3. Mark them "for deletion" — then `--marked` is enough in step 5.
4. **Quit DSH completely.** Closing the window does not do that: the application keeps
   running in the background. In Desktop choose **"Quit"** in the application menu or
   in the tray icon menu.
5. In an ordinary console (not from a terminal inside DSH) look at the plan and perform
   the deletion:

   ```console
   python scripts/dsh-session-prune.py list
   python scripts/dsh-session-prune.py list --all
   python scripts/dsh-session-prune.py delete --marked
   ```

   The script shows the plan, asks for confirmation (you need to type the word `yes`)
   and moves the data to `session-trash/runs/<runId>/`.
6. Start DSH. The deleted sessions are gone in every view mode.

The script can check by itself that DSH really is switched off — see section 5.

---

## 2. Commands

Common options are given before or after the command name:

```
--dsh-home PATH        DSH data directory (default $DSH_HOME, otherwise ~/.dsh)
--sessions-root PATH   default <dsh-home>/sessions
--storages-root PATH   default <dsh-home>/storages
--json                 machine-readable output
--assume-stopped       skip the R2–R3 heuristic checks (see section 5)
-v, --verbose
```

| Command | What it does |
|---|---|
| `list [--marked \| --archived \| --all]` | shows sessions: id, title, project, size, activity date, mark, number of children. Read-only |
| `delete (--marked \| --id ID… \| --all-archived \| --interactive) [--dry-run] [--yes] [--purge] [--ignore-schedules] [--skip-children-check]` | moves the selected archived sessions to quarantine (or erases them with `--purge`) |
| `restore RUN_ID [--id ID…] [--yes]` | returns the sessions of a run from quarantine to their previous places; also returns attachment objects moved by `gc-attachments` |
| `purge (RUN_ID \| --all \| --older-than DAYS) [--yes]` | erases run directories entirely |
| `runs` | table of runs: date, mode, status, number of sessions, occupied space |
| `usage [--deep]` | how much space the quarantine and (with `--deep`) attachments take. Read-only |
| `gc-attachments [--purge-gc] [--yes]` | removes attachment objects that nothing references: to quarantine or immediately (`--purge-gc`) |
| `plugins [--clean] [--yes]` | shows (and with `--clean` removes) records about deleted sessions in third-party plugin data |
| `doctor [--fix] [--yes]` | checks the consistency of the service files; `--fix` repairs them |

Useful examples:

```console
# change nothing, only look at the plan
python scripts/dsh-session-prune.py delete --id session-0123abcd-... --dry-run

# delete everything archived
python scripts/dsh-session-prune.py delete --all-archived

# pick from the list by hand
python scripts/dsh-session-prune.py delete --interactive

# delete without quarantine (irreversible)
python scripts/dsh-session-prune.py delete --marked --purge

# restore the last run
python scripts/dsh-session-prune.py runs
python scripts/dsh-session-prune.py restore 20261206-171500-ab12

# erase old quarantines for good
python scripts/dsh-session-prune.py purge --older-than 30

# see how much space the quarantine and attachments take
python scripts/dsh-session-prune.py usage --deep

# remove attachment objects that nobody references any more
python scripts/dsh-session-prune.py gc-attachments

# look for traces of deleted sessions in third-party plugin data
python scripts/dsh-session-prune.py plugins
python scripts/dsh-session-prune.py plugins --clean

# check and repair the service files
python scripts/dsh-session-prune.py doctor
python scripts/dsh-session-prune.py doctor --fix
```

### Attachment garbage collection (`gc-attachments`)

DSH attachments are content-addressed: one object is shared by all sessions and forks
and is **never deleted automatically**. The command removes only those objects whose
identifier `sha256:<64 hex>` appears **nowhere** in the remaining data — neither in
live logs, nor in quarantine, nor in the projection cache.

Safety is more important than completeness: if the `.zstd` decompressor is unavailable
or even one file with references has not been read, the command **refuses** (exit
code 4) and touches nothing. Otherwise an object that looked like garbage could be in
use in an unread log. The objects found are moved to quarantine (`restore` puts them
back), `--purge-gc` erases them immediately.

### Cleaning third-party plugin data (`plugins`)

Deletion removes the session from the DSH registry, but third-party plugins store their
data separately and know nothing about it. The command looks for records about already
deleted sessions according to the rule registry "file → how to remove the record" and
removes them only with `--clean`.

Currently there is one rule — `routerai/costs.json` (cost per session, the top-level
key = session id). By default the command **only shows** what it has found. The file is
rewritten in the same format and only if it has not changed since it was read.

### Exit codes

| Code | Meaning |
|---|---|
| 0 | Success, or nothing to do, or `--dry-run` |
| 1 | Unexpected error |
| 2 | Argument error |
| 3 | DSH is running, or that cannot be ruled out |
| 4 | Data format not supported (version, corrupted JSON, violated invariants) |
| 5 | Partially done: some sessions were skipped (reasons in the report) |
| 6 | Cancelled by the user |

In `--json` mode stdout always contains exactly one JSON document; the confirmation
prompt goes to stderr, so the output can be safely piped into another tool.

---

## 3. What exactly changes on disk

The feature directory is `<DSH_HOME>/session-trash/` (it is deliberately **not** inside
`sessions/` or `storages/`, otherwise DSH would take it for a project or for a storage
unit):

```
session-trash/
  marks.json                 # plugin marks; the script removes deleted ids
  last-run.json              # the result of the last run; read by the plugin
  runs/<runId>/
    manifest.json            # journal and inventory of the run
    backups/workspace.json   # copy of the registry before the edit
    sessions/<project>/<id>/ # moved session directories
    projcache/<name>.json    # moved projection cache files
```

`runId` looks like `YYYYMMDD-HHMMSS-<4 hex>`. All JSON files of the feature are written
as UTF-8 without BOM, LF, 2-space indentation, through a temporary file and
`os.replace`.

What `delete` does:

1. moves the session directory and its projection cache files to quarantine (order:
   subagent child sessions first, then the root one);
2. removes the id from `archivedSessionIds`, `pinnedSessionIds` and `sessionIds` in
   `storages/workspace.json`, updating `updatedAt` only for those workspaces that
   really changed; the other keys and the order are kept as they are;
3. removes the marks of deleted root sessions from `marks.json`;
4. deletes the spill directories of these sessions in the temporary directory, if any;
5. lists the files under `DSH_HOME` that still contain references to deleted ids
   (for example `routerai/costs.json`) **without modifying them**;
6. writes `manifest.json` and `last-run.json`.

The order "session files first, registry last" is deliberate: a registry reference to a
non-existent log is harmless (DSH filters it out), while the opposite situation — a log
with no registry entry — would bring the session back into the list as a non-archived
one.

`workspace.json` is protected against a race: the script remembers `(mtime, size)` when
reading and compares them right before replacing the file. If the file has changed (for
example, DSH did start after all), nothing is written and code 3 is returned.

---

## 4. Restoring

The data in quarantine is ordinary directories; nothing is compressed or encrypted.

```console
python scripts/dsh-session-prune.py runs
python scripts/dsh-session-prune.py restore 20261206-171500-ab12
```

`restore` returns the directories to their previous places, restores the projection
cache files and **merges** the entries into `workspace.json` (it does not replace it
with the backup copy: the registry may have changed after the deletion). The archived
session gets its previous number in `sessionIds` back. `--id` restores only the
specified sessions together with their children. Marks are not restored.

With `--purge` the data is erased immediately, and `restore` refuses for such a run.

---

## 5. The "DSH is off" check

It is performed by `delete`, `restore` and `doctor --fix`. The checks run in order, and
any positive one means a refusal with code 3:

* **R0 — started from inside DSH** (bypass forbidden, `--assume-stopped` has no
  effect). If the environment contains `DSH_SHELL` or `DSH_SESSION_ID` and the target
  data directory matches the one the process environment gives, the script refuses to
  work.
* **R1 — session locks** (bypass forbidden). The script checks the write lock of every
  session directory: on Windows it is a named kernel semaphore, on POSIX it is `flock`
  on the `session.lock` file. At least one held lock means DSH is running.
* **R2 — a running Desktop.** The sign is the `lockfile` in the Electron profile
  directory (`%APPDATA%\@deepseek-ai\dsh-desktop` on Windows,
  `~/Library/Application Support/@deepseek-ai/dsh-desktop` on macOS) exists **and is
  held by a process**. A file left over after the application crashed does not cause a
  refusal. On Linux/macOS the `SingletonLock` branch **has not been verified on a live
  installation**.
* **R3 — processes** (heuristic). DeepSeek Harness processes are searched for
  (`tasklist` and `Win32_Process` on Windows, `/proc/<pid>/cmdline` on Linux, `ps` on
  macOS). A failure of the polling itself is a warning, not a refusal. The process list
  **has not been verified on a live installation** (the corresponding requests are
  forbidden in the agent sandbox).

`--assume-stopped` disables only R2 and R3 (in case of a false positive) and requires
an additional confirmation with the word `yes`, even if `--yes` is given.

Before moving a directory the script takes the lock of that session itself and holds it
until the end of the operation: if that fails, the session is busy and is skipped.

---

## 6. Tests

```console
python -m unittest discover -s tests -v
```

The tests build a synthetic `DSH_HOME` in a temporary directory and run the script with
an explicit `--dsh-home`. **The real `~/.dsh` is never touched by the tests.** Covered,
among other things: deletion and the reasons for skipping, subagent children and
historical forks, `--dry-run`, `restore`, `purge`, versions and invariants of
`workspace.json`, the write format, schedules, marks, locks, starting from inside DSH,
`doctor --fix`, name encoding and unavailability of title reading.

Run status: **61 tests, all pass; 2 are skipped by platform** — `flock` (POSIX) and
creating symbolic links (needs special rights on Windows). On Linux and macOS the suite
**has not been run**.

There are also checks without Python — they need neither DSH nor a browser and run with
ordinary `node`:

```console
node tests/test_client_store.mjs     # UI logic: marks, quarantine
node tests/test_host_quarantine.mjs  # safety of erasing the quarantine
node tests/test_quarantine_e2e.mjs   # end-to-end work with the quarantine
```

Live acceptance was passed on 2026-12-06 on the real `~/.dsh`: deleting sessions,
restoring, protection against a running DSH and the work of the plugin. The protocol
and results are in [ACCEPTANCE.md](ACCEPTANCE.md).

---

## 7. Residual risks and limitations

* The "DSH is off" check **is not absolute**: an instance running under another user or
  in another logon session is not visible to checks R1–R3 (the `Local\` namespace on
  Windows spans one logon session).
* **Attachments of deleted sessions stay on disk.** The objects in `attachments/` are
  content-addressed and shared by all sessions and forks, so `gc-attachments` removes
  only those that nothing references any more, and refuses to work if even one log has
  not been read.
* **Third-party plugin data remains** until `plugins --clean` is executed: for example,
  the keys of deleted ids in `routerai/costs.json`. The rule for each plugin is defined
  manually — other people's files are not parsed automatically.
* **The quarantine takes up space** until `purge` is executed (or the erase button on
  the settings page).
* The script does not parse `cordis.patch.yml`: if the `sessions` and `storages` roots
  are overridden in the profile, set them with the `--sessions-root` and
  `--storages-root` options.
* An unsupported version of `storages/workspace.json` (version 2 is supported at the
  moment) — a refusal with code 4, not an attempt to guess the format. After a DSH
  update the format is worth re-checking.
* Attachments are removed only by the `gc-attachments` command and only those that are
  referenced no more; the script does not touch `cache/`, and third-party plugin data
  only according to the `plugins` rules.
* The Desktop browser storage may keep session orders with old ids; it is considered
  harmless.

---

## 8. Development

```
dsh-session-trash/
  index.js                       # host part of the plugin
  client.js                      # client part of the plugin (UI)
  cordis.patch.yml               # the plugin line in the DSH profile
  package.json                   # package and bundle manifest
  icon.svg                       # plugin icon
  locale/                        # titles and descriptions for the Plugin Manager
  docs/DETAIL.md                 # text on the plugin page
  scripts/dsh-session-prune.py   # the deletion script (works without the plugin too)
  tests/fixtures.py              # synthetic DSH_HOME generator
  tests/test_prune.py            # automated tests of the script
  tests/test_stage3.py           # attachments and third-party plugin data
  tests/test_client_store.mjs    # client logic without a browser
  tests/test_host_quarantine.mjs # safety of erasing the quarantine
  tests/test_quarantine_e2e.mjs  # end-to-end work with the quarantine
  ACCEPTANCE.md                  # live acceptance protocol
  LICENSE
  README.md
```

Rules for working on the project:

* never run the script in modifying mode against the real `~/.dsh` — only against a
  synthetic directory or a copy, with an explicit `--dsh-home`;
* the real deletion is performed only by the user, by hand, with DSH switched off;
* DSH and profile files (`cordis.patch.yml`, the profile's `package.json`,
  `storages/*`) are not edited by hand;
* the encoding of directory names in the fixtures is implemented as an independent port
  from DSH: if the fixture imported the script under test, an encoding error would be
  masked on both sides.

---

## 9. Divergences from the original requirements found during implementation

They are recorded here because some of the requirements turned out to be wrong for a
real DSH installation, and these divergences are worth knowing for whoever maintains
the project.

1. **Desktop has no persistent log on disk.** The requirement "look at the DSH log" is
   impossible: verified on the 0.2.2-rc.5 installation, the
   `%APPDATA%\@deepseek-ai\dsh-desktop\logs\` directory contains only crash reports
   (`crash-<time>-<source>.log`), which are written on a failure. The DSH host output is
   read as the process stdout and is not saved to disk. Therefore the "no errors" check
   is performed indirectly: no registry error dialog, no new `crash-*.log`, no
   "dangling" reference in `workspace.json`.
2. **R2 (H1): the sign of a running Desktop has been refined.** "The `lockfile` exists"
   has been replaced with "exists **and** is held by a process": it has been verified
   that with DSH running the file cannot be opened even for reading (error 5), while a
   file left after a crash does not cause a refusal. This closes H1 without an
   experiment of quitting DSH.
3. **`missing` is not a partial success.** If the session directory is absent but the
   id is in the registry, the goal has been achieved (the id is cleaned out, and
   `deleted` in `last-run.json` includes such ids), so code 0 is returned, not 5.
4. **Confirmation with `--assume-stopped`.** Clause 5.4 requires the word `yes` even
   with `--yes`; in `--json` mode the prompt is printed to stderr so that stdout stays
   exactly one JSON document.
5. **Python in an ordinary console.** Desktop ships its own Python 3.12.14
   (`resources\runtime\primary-runtime\dependencies\python`), which lacks
   `compression.zstd`. That Python is not on PATH, so an ordinary console picks the
   system Python 3.14.7 with `.zstd` support. If the script is run with DSH's embedded
   Python, reading compressed logs will be unavailable — the script reports that and
   refuses (code 4), as clause 5.5 provides.
6. **The "Quit and delete" button (clause 7.3) will not be made — by the user's
   decision.** The reasoning:

   * the plugin **has no built-in way to terminate DSH**: there is none among the Host
     services and events, and `app.quit` belongs to Electron and is not available to the
     plugin. It would have taken either killing the DSH process forcibly (the risk of
     losing unsaved data — exactly what the "DSH is off" check protects against) or
     starting a detached process that waits for the exit and only then cleans up;
   * the script **already requires** DSH to be off and can check that (section 5), so
     automation adds little: the user still has to quit;
   * the quarantine erase button covers this task differently and more safely: the
     quarantine lies in the plugin directory, DSH does not read it, so erasing works
     **straight from the UI, without quitting** (see section 11).

   Instead of the button the page has ready-to-use commands with copy-to-clipboard —
   including the deletion command and the run restoration command. That is enough: the
   "quit DSH" step remains a conscious action of the user.

---

## 10. Answered questions about DSH behaviour

Questions that were hypotheses during development and now have an answer obtained on a
live 0.2.2-rc.5 installation.

| № | Question | Answer |
|---|---|---|
| **H1** | Does `lockfile` exist only while Desktop is running | **Yes.** The sign has been refined to "exists **and** is held by a process"; confirmed live: `lockfile` is held while DSH is running, a file left after a crash does not cause a refusal |
| **H2** | DSH process names under `dsh web` | **Partially.** On Windows the process check worked and found 5 `DeepSeek Harness.exe` processes; the names on Linux/macOS have not been verified |
| **H4** | Are subagent child sessions listed in the workspace `sessionIds` | **No.** The child subagent was absent both from `sessionIds` and from `archivedSessionIds`, yet it was deleted together with the root (the title contains `origin: "subagent"` and `parentSession`) |
| **H7** | Is a fork independent of its parent's file | **Yes.** After the parent was deleted the fork (`isSeeded: true`) remained intact and contained 45 records / 105 094 bytes of unpacked log — the history is copied into the fork |
| **H8** | How DSH behaves with "dangling" ids | **Harmlessly.** After three deletions and one restoration there are no discrepancies: 14 directories, 14 ids in the registry, no "dangling" references and no `filtered session` warnings appeared |

Still open: **H3** (`schedule.json` on real data — the user has no such file, the
structure has not been verified), **H5** (titles of generations v0–v3), **H9** (the
Desktop browser storage), **H10** (future DSH versions).

---

## 11. The `dsh-session-trash` plugin

The plugin deletes nothing: it marks archived sessions and shows the command.
Installation is described above, in the **"Installation"** section.

### What the user sees

1. Sidebar → **View options → All conversations (show archived)** — archived sessions
   are hidden by default.
2. Right click on an archived session → **"Mark for deletion"**. The item exists only
   for archived sessions; a trash can icon appears in the row and the title is struck
   through.
3. Right click → "Unmark" removes it.
4. **Settings → "Session deletion"**: a table of marked sessions (title, project, size,
   mark date, number of children, unmark button), "Clear all marks", the "How to delete"
   block with the command and a copy button, the "Last run" block with the restore
   command and the **"Quarantine"** block.
5. The **"Quarantine"** block shows how much space the deleted sessions take and lets
   you erase them for good — without quitting DSH. The "Erase permanently" button asks
   for confirmation and names the volume being freed. While the quarantine is intact,
   any session from it can be returned with the `restore` command; after erasing — no.
6. **Unarchiving a marked session removes the mark for good** (the
   `workspace/session-unarchiving` event handler). If the same session is later put back
   into the archive, the mark does **not** appear — it is set anew. The meaning: a mark
   means "delete this archived session", while unarchiving means "it is still needed".
   Otherwise a session returned to work would keep an invisible deletion request and get
   the mark again without an explicit user action.

### How it is built

| Part | What it does |
|---|---|
| `index.js` | reads and writes `<DSH_HOME>/session-trash/marks.json` (schema 1) through a temporary file and `rename`; serves five routes under `webPrefix`; removes the mark on the unarchiving event; computes the volume and erases the quarantine; at start compares the marks with the registry and, with `healRegistry`, removes a "dangling" archive reference from `last-run.json` |
| `client.js` | five points: an icon for the menu (`contextMenu.icon`), a session menu item (`order: 650` — after the built-in "Archive" with `600`), an icon in the row (`sidebar.session.row.trailing`), a row in the hover card, the settings page; plus one `<style>` in `shell.overlay` for the strike-through |
| `locale/en.json`, `locale/ru.json` | only `meta.title` / `meta.description` / `meta.detail` — the Plugin Manager reads them without loading the code. The UI strings live in `client.js` and go through `ctx.locale` |

The requests are protected the same way as in built-in plugins:
`connection.requestRejection` (401/403 refusal) and an `Origin`/`Host` match check; the
request body is limited to 64 KiB. Route registration is done through `ctx.effect`, so
unloading the plugin removes the route.

### Quarantine on the settings page

The page shows how much space the quarantine takes and lets you erase it **without
quitting DSH**. That is possible because the quarantine lies in the plugin's own
directory (`session-trash/runs/`), which DSH neither reads nor caches — unlike session
deletion, which needs the logs, the projection cache and the registry.

Erasing is irreversible, so the button asks for confirmation in a second step, and the
size is fixed at the moment of the question. Run identifiers come from the client, so
they are checked twice: by shape (`YYYYMMDD-HHMMSS-<4 hex>`) and by confinement inside
the quarantine directory — `..`, an absolute path, a foreign name and a link outside are
rejected without erasing anything. No more than 500 runs are accepted per request. This
is covered by `tests/test_host_quarantine.mjs`.

### What has been verified for the plugin

Verified in this session:

* `install_bundle` → `application: applied`; after reloading the bundle again `applied`,
  no warnings;
* the route answers **401** without authorization, whereas a foreign path under the same
  host — **404**: the route is registered and the protection works;
* slot inspection confirmed all five points, all `active: true`:
  `session-trash.marker` (`sidebar.session.row.trailing`, order 100),
  `session-trash.hover`, `session-trash.mark` (`contextMenu.icon`),
  `session-trash.strike` (`shell.overlay`, order 900) and the page `session-trash`
  (`settings.section`, order 40);
* the host-side logic was run through 25 checks on stub services (marks, subagent
  descendants two levels deep, `not-found` / `not-archived` / `subagent-child`, removing
  a mark by event, a foreign `Origin` → 403, `healRegistry`, mark reconciliation, a
  foreign `schema`, an empty `webPrefix`);
* the client store logic was run through 27 checks (`tests/test_client_store.mjs`, no
  browser): the mark is visible only on an archived session, unarchiving removes the
  icon and the strike-through, a late server response does not bring the mark back to a
  non-archived session, returning a session to the archive does not resurrect a removed
  mark, before the host answers about the archive set the marks are not lost;
  separately — the quarantine block: an empty quarantine, showing the volume, the erase
  button **asks for confirmation**, cancelling erases nothing, and confirmation passes
  the correct ids;
* the safety of erasing the quarantine was run through 41 checks
  (`tests/test_host_quarantine.mjs`): `..`, an absolute path, a foreign name, an empty
  string, a nested path and a link outside are rejected without erasing anything;
  malformed request bodies and an overflowing list give 400; foreign directories in
  `runs/` are not counted as runs; a missing quarantine is not an error;
* end-to-end work with the quarantine was verified separately
  (`tests/test_quarantine_e2e.mjs`) on a synthetic quarantine: the volume matches an
  independent recalculation, erasing removes exactly the chosen run and returns the new
  state to the client;
* `client.js` has no imports of DSH packages and no literal colours in the UI — only the
  `--dsw-alias-*` tokens (the icon is drawn with `currentColor`).

**Where to find the page:** **Settings** (the gear at the bottom of the left panel) →
in the list of sections the row **"Session deletion"**, order 40 — after "Models",
"Plugins", "Agent presets" and "Proxy".

**Not verified (a live browser is needed):** how the icon and the strike-through look in
the light and dark themes, whether the hover card row is readable at the real panel
width, how the settings page behaves with a large number of marks and on a narrow
screen. Inspection and syntax do not establish that.

### Fixed defects

1. **The mark was not removed in the UI after unarchiving** (found by the user). The
   host removed the mark correctly — the `workspace/session-unarchiving` handler
   worked, and `marks.json` became empty. But the client store re-read the state only at
   start, after its own mutations and when focus returned to the window, while
   unarchiving is a DSH action, not a plugin one. Fixed: the store subscribes to the
   built-in archive source (`ctx.workspaces.list`) and shows the mark only on a session
   that is still archived.

2. **The mark came back when a session was returned to the archive** (found by the
   user). A continuation of defect 1: the filter was applied only when displaying, while
   the mark itself stayed in the client cache. Therefore after "mark → unarchive →
   archive again" the session instantly got a mark that was no longer on disk:
   the host removes the mark on unarchiving. The consequence was practical — such a
   list looked marked, while `delete --marked` would silently skip these sessions,
   because they are not in `marks.json`.
   Fixed: the mark of a non-archived session is not hidden but **forgotten**. Separately
   taken into account is that the archive set does not arrive at once: before the host
   answers (`phase: pending`) it is empty and means nothing, so in that state the marks
   are not filtered — otherwise an empty set on page load would wipe them all.
   Both halves are covered by `tests/test_client_store.mjs`, including the user's
   scenario as a whole.

3. **A literal colour in the icon.** The red cross was set as `#E05252`; replaced with
   `currentColor` so the icon follows the theme.

4. **A non-obvious path to marking.** Archived sessions are hidden by default, so a hint
   has been added to the settings page on how to enable showing them and where to look
   for the menu item, as well as an explicit statement that the plugin deletes nothing.

5. **The icon in the row was visually half the size of the built-in one** (noticed by
   the user). The cause turned out to be not the pixel size but the box fill: the
   geometry was drawn in `viewBox="0 0 36 36"`, whereas the ink occupied only 22.65
   units — 63% of the box. At `size=13` that gave ~8.2 px of drawing against ~12.5 px
   for the built-in archive icon (`size={14}`, almost full fill), and thin strokes
   (0.87 px instead of 1.4) reinforced the impression of smallness.
   Fixed: the `viewBox` was cropped to `"8 8 24 24"` — the geometry is the same, the
   fill became 94%; the sizes were brought to the built-in ones (`14` in the row and the
   context menu — like `IconArchiveOutlineRegular` and `ContextMenuApplicationIcon`,
   `12` in the hover card, where the text is 12 px). The drawing grew by **62%**
   (8.2 → 13.2 px) and reads on par with the built-in icons.
   The plugin icon for the Plugin Manager (`icon.svg`) is deliberately left with
   margins: `references/artwork.md` requires the ink to occupy 18–22 units out of 36,
   while the tile and the background are drawn by the Plugin Manager itself.

### Known limitations

* The strike-through of the title is a decorative CSS rule keyed on the row attribute
  `data-row-key="session:<id>"` and the second child `span` (verified against
  `Rows.tsx` 0.2.2-rc.5). If the row markup changes, the rule will simply stop
  applying; the main sign — the icon in the row — will remain.
* The plugin deletes nothing and cannot delete anything itself: this is a deliberate
  limitation, so that an accidental click in the UI does not lead to data loss. Deletion
  is always performed by the script, and only with DSH switched off.
* `routerai/costs.json` and similar third-party plugin files are not modified by the
  script without an explicit `plugins --clean` command; without it it only lists what it
  has found in the report.

---

## License

[MIT](LICENSE) © 2026 sersad

The project is not affiliated with DeepSeek and is distributed as is, without
warranties. Deleting sessions is irreversible after `purge` — check the plan the script
prints before every operation.

---

<a id="russian" name="russian"></a>

**↑ [English version](#english)**

# dsh-session-trash — удаление сессий DeepSeek Harness

В DSH сессию можно только **архивировать**: API удаления нет ни в интерфейсе, ни в
бэкенде логов. Ожидаемый разработчиками путь — удалить архивные сессии снаружи,
при выключенном DSH. Этот проект даёт для этого два инструмента:

* **`scripts/dsh-session-prune.py`** — скрипт (Python 3.9+, только стандартная
  библиотека). Самодостаточен: работает и без плагина.
* **Плагин `dsh-session-trash`** — позволяет в интерфейсе пометить архивную
  сессию «к удалению», показывает метку и подсказывает команду запуска.
  Сам он ничего не удаляет. Установка — в разделе «Установка» выше.

Ключевые свойства скрипта:

* удаляются **только архивные** сессии; источник истины — `storages/workspace.json`
  на момент запуска, а не файл меток;
* по умолчанию данные **переносятся в карантин** внутри `DSH_HOME`, а не
  стираются: окончательное удаление — отдельное действие (`purge`);
* при любом сомнении скрипт **ничего не меняет** и объясняет причину;
* скрипт **отказывается работать**, если DSH включён, — в том числе если его
  запустили изнутри самого DSH (например, из оболочки агента).

**Содержание**

* [Установка](#установка) — способы установки плагина, требования, обновление
* [1. Порядок работы](#1-порядок-работы)
* [2. Команды](#2-команды) — включая `gc-attachments`, `plugins`, `usage`
* [3. Что именно меняется на диске](#3-что-именно-меняется-на-диске)
* [4. Восстановление](#4-восстановление)
* [5. Проверка «DSH выключен»](#5-проверка-dsh-выключен)
* [6. Тесты](#6-тесты)
* [7. Остаточные риски и ограничения](#7-остаточные-риски-и-ограничения)
* [8. Разработка](#8-разработка)
* [9. Расхождения с исходными требованиями](#9-расхождения-с-исходными-требованиями-найденные-при-реализации)
* [10. Проверенные вопросы о поведении DSH](#10-проверенные-вопросы-о-поведении-dsh)
* [11. Плагин `dsh-session-trash`](#11-плагин-dsh-session-trash)
* [Лицензия](#лицензия)

---

## Установка

### Требования

| Что | Требование | Зачем |
|---|---|---|
| DeepSeek Harness | **0.2.2-rc.5** или новее | объявлено в `engines.dsh` пакета; на более старых API слотов и реестра могут отличаться |
| Python | **3.9+**, только стандартная библиотека | для скрипта `dsh-session-prune.py` |
| Чтение сжатых логов | `compression.zstd` (Python 3.14+), модуль `zstandard` либо утилита `zstd` в `PATH` | логи сессий лежат в `.jsonl.zstd`; без распаковщика часть команд отказывает |
| pnpm | доступен в `PATH` | нужен установщику плагинов DSH |

Скрипт работает и **без плагина** — плагин лишь добавляет пометку сессий в
интерфейсе. Если нужен только скрипт, скопируйте `scripts/dsh-session-prune.py`.

### Способ 1: из GitHub (рекомендуется)

1. Откройте DSH, выберите в боковой панели **Plugins**.
2. Нажмите **Add plugin**.
3. Вставьте адрес репозитория:

   ```
   https://github.com/sersad-ru/dsh-session-trash
   ```

4. Нажмите **Install**. Установщик скачает пакет через pnpm и **включит бандл**
   автоматически; в окне установки виден вывод pnpm, а рядом есть **Cancel install**.
5. Готово: в Настройках появится раздел **«Удаление сессий»**, а в контекстном
   меню архивной сессии — пункт **«Пометить к удалению»**.

Для установки по HTTPS нужен доступ к `github.com`. При ошибке сети или таймауте
DSH предложит **Use mainland China mirror** — учтите, что зеркало подменяет только
реестр npm, но не сам репозиторий GitHub.

### Способ 2: из локального каталога

Так удобно ставить свою копию или работать над плагином:

1. Скачайте репозиторий и перейдите в его каталог.
2. **Plugins → Add plugin** → укажите **абсолютный путь** к каталогу
   (например, `D:\src\dsh-session-trash`) → **Install**.

При таком способе DSH ставит **ссылку на каталог**: правки `index.js` и
`client.js` подхватываются перезагрузкой бандла (Plugins → выключить → включить)
без повторной установки. Перезапуск DSH нужен, только если меняется
`package.json`.

### Способ 3: из сессии агента

Если в вашем пресете доступен инструмент `plugin_manager`:

```
plugin_manager  action: install_bundle  target: https://github.com/sersad-ru/dsh-session-trash
```

Для локального каталога вместо адреса укажите абсолютный путь.

### Где оказывается скрипт

Плагин вычисляет путь к скрипту от места, куда установлен **сам пакет**, и
показывает готовую команду на странице настроек — копировать её вручную не нужно.
При установке из GitHub это каталог внутри профиля DSH
(`<DSH_PROFILE_DIR>/node_modules/dsh-session-trash/scripts/`), при установке из
локального каталога — путь вашего проекта.

Python в команде вызывается по имени `python`, поэтому он должен быть доступен в
`PATH` той оболочки, из которой вы запускаете команду.

### Обновление

Репозиторий не публикует версии в реестре npm, а спецификация установки не
закреплена на конкретный коммит (`github:owner/repo` вместо `...#<40 hex>`).
Поэтому у бандла **не появляется** ни раздел **Versions**, ни кнопка **Update**,
и DSH не сообщает о новых коммитах: обновление выполняется вручную.

Порядок, когда в репозитории появилось исправление:

1. Убедитесь, что правка запушена в ветку по умолчанию (`main`).
2. **Plugins → карточка `dsh-session-trash` → Remove**.
3. **Plugins → Add plugin** → `https://github.com/sersad-ru/dsh-session-trash` →
   **Install**.
4. **Полностью выйдите из DSH** и запустите заново.

Шаг 2 обязателен: ставить поверх без него нельзя — при включённом HMR установщик
откажет с `already-installed` ещё до загрузки пакета. Шаг 4 тоже обязателен:
установка копирует новые файлы и включает бандл, но **работающий процесс
продолжает выполнять прежний код** до перезапуска. Проверено: сразу после
переустановки раздел настроек появился, а команда на странице всё ещё показывала
старый путь к скрипту — правильный появился только после перезапуска.

Перед обновлением убедитесь, что в `marks.json` нет нужных меток, — установка
заменяет файлы пакета, но данные в `DSH_HOME/session-trash/` (метки и карантин) не
трогает.

Автору плагина стоит **поднимать `version` в `package.json`** при каждой правке:
на это решение DSH не опирается, но установленную версию видно на странице
плагина, и по ней легко проверить, что обновление действительно применилось.

### Удаление

**Plugins → карточка плагина → Remove**. Плагин выгружается сразу, перезапуск для
этого не нужен: страница настроек исчезает, а её маршрут начинает отвечать 404.
Данные в `DSH_HOME/session-trash/` (метки, карантин) при этом **остаются** —
удалите каталог вручную, если он не нужен.

---

## 1. Порядок работы

1. В DSH откройте боковую панель и включите показ архивных:
   **View options → All conversations (show archived)** (архивные по умолчанию скрыты).
2. Архивируйте ненужные сессии (правый клик → «Архивировать»).
3. Пометьте их «к удалению» — тогда в шаге 5 достаточно `--marked`.
4. **Полностью выйдите из DSH.** Закрытие окна этого не делает: приложение
   остаётся работать в фоне. В Desktop выберите **«Выйти»** в меню приложения или
   в меню значка в трее.
5. В обычной консоли (не из терминала внутри DSH) посмотрите план и выполните
   удаление:

   ```console
   python scripts/dsh-session-prune.py list
   python scripts/dsh-session-prune.py list --all
   python scripts/dsh-session-prune.py delete --marked
   ```

   Скрипт покажет план, спросит подтверждение (нужно ввести слово `yes`) и
   перенесёт данные в `session-trash/runs/<runId>/`.
6. Запустите DSH. Удалённых сессий нет ни в одном режиме показа.

Проверить, что DSH действительно выключен, скрипт умеет сам — см. раздел 5.

---

## 2. Команды

Общие опции указываются до имени команды или после него:

```
--dsh-home PATH        каталог данных DSH (по умолчанию $DSH_HOME, иначе ~/.dsh)
--sessions-root PATH   по умолчанию <dsh-home>/sessions
--storages-root PATH   по умолчанию <dsh-home>/storages
--json                 машиночитаемый вывод
--assume-stopped       не выполнять эвристические проверки R2–R3 (см. раздел 5)
-v, --verbose
```

| Команда | Что делает |
|---|---|
| `list [--marked \| --archived \| --all]` | показывает сессии: id, заголовок, проект, размер, дату активности, метку, число дочерних. Только чтение |
| `delete (--marked \| --id ID… \| --all-archived \| --interactive) [--dry-run] [--yes] [--purge] [--ignore-schedules] [--skip-children-check]` | переносит выбранные архивные сессии в карантин (или стирает при `--purge`) |
| `restore RUN_ID [--id ID…] [--yes]` | возвращает сессии запуска из карантина на прежние места; возвращает и объекты вложений, перенесённые `gc-attachments` |
| `purge (RUN_ID \| --all \| --older-than DAYS) [--yes]` | стирает каталоги запусков целиком |
| `runs` | таблица запусков: дата, режим, статус, число сессий, занятое место |
| `usage [--deep]` | сколько занимают карантин и (с `--deep`) вложения. Только чтение |
| `gc-attachments [--purge-gc] [--yes]` | убирает объекты вложений, на которые нет ссылок: в карантин или сразу (`--purge-gc`) |
| `plugins [--clean] [--yes]` | показывает (а с `--clean` убирает) записи об удалённых сессиях в данных сторонних плагинов |
| `doctor [--fix] [--yes]` | проверяет согласованность служебных файлов; `--fix` исправляет |

Полезные примеры:

```console
# ничего не менять, только посмотреть план
python scripts/dsh-session-prune.py delete --id session-0123abcd-... --dry-run

# удалить всё архивное
python scripts/dsh-session-prune.py delete --all-archived

# выбрать из списка вручную
python scripts/dsh-session-prune.py delete --interactive

# удалить без карантина (необратимо)
python scripts/dsh-session-prune.py delete --marked --purge

# восстановить последний запуск
python scripts/dsh-session-prune.py runs
python scripts/dsh-session-prune.py restore 20261206-171500-ab12

# окончательно стереть старые карантины
python scripts/dsh-session-prune.py purge --older-than 30

# посмотреть, сколько занимают карантин и вложения
python scripts/dsh-session-prune.py usage --deep

# убрать объекты вложений, на которые уже никто не ссылается
python scripts/dsh-session-prune.py gc-attachments

# посмотреть следы удалённых сессий в данных сторонних плагинов
python scripts/dsh-session-prune.py plugins
python scripts/dsh-session-prune.py plugins --clean

# проверить и починить служебные файлы
python scripts/dsh-session-prune.py doctor
python scripts/dsh-session-prune.py doctor --fix
```

### Сборка мусора вложений (`gc-attachments`)

Вложения DSH адресуются по содержимому: один объект общий для всех сессий и
форков и **автоматически не удаляется никогда**. Команда убирает только те
объекты, чей идентификатор `sha256:<64 hex>` не встречается **нигде** в
оставшихся данных — ни в живых логах, ни в карантине, ни в кэше проекций.

Безопасность важнее полноты: если распаковщик `.zstd` недоступен или хоть один
файл со ссылками не прочитан, команда **отказывает** (код 4) и ничего не трогает.
Иначе объект, который показался мусором, мог бы использоваться в непрочитанном
логе. Найденные объекты переносятся в карантин (`restore` вернёт их на место),
`--purge-gc` стирает сразу.

### Чистка данных сторонних плагинов (`plugins`)

Удаление убирает сессию из реестра DSH, но сторонние плагины хранят свои данные
отдельно и о ней не знают. Команда ищет записи об уже удалённых сессиях по
реестру правил «файл → как убрать запись» и убирает их только с `--clean`.

Сейчас правило одно — `routerai/costs.json` (стоимость по сессиям, ключ
верхнего уровня = id сессии). По умолчанию команда **только показывает**
найденное. Файл перезаписывается в том же формате и только если не изменился с
момента чтения.

### Коды возврата

| Код | Значение |
|---|---|
| 0 | Успех, либо нечего делать, либо `--dry-run` |
| 1 | Непредвиденная ошибка |
| 2 | Ошибка аргументов |
| 3 | DSH работает или это нельзя исключить |
| 4 | Формат данных не поддерживается (версия, повреждённый JSON, нарушенные инварианты) |
| 5 | Выполнено частично: часть сессий пропущена (причины в отчёте) |
| 6 | Отменено пользователем |

В режиме `--json` в stdout всегда ровно один JSON-документ; запрос подтверждения
идёт в stderr, поэтому вывод можно безопасно направлять в другой инструмент.

---

## 3. Что именно меняется на диске

Каталог функции — `<DSH_HOME>/session-trash/` (он намеренно **не** внутри
`sessions/` или `storages/`, иначе DSH принял бы его за проект или за единицу
хранения):

```
session-trash/
  marks.json                 # метки плагина; скрипт убирает удалённые id
  last-run.json              # итог последнего запуска; читает плагин
  runs/<runId>/
    manifest.json            # журнал и опись запуска
    backups/workspace.json   # копия реестра до правки
    sessions/<проект>/<id>/  # перенесённые каталоги сессий
    projcache/<имя>.json     # перенесённые файлы кэша проекций
```

`runId` имеет вид `YYYYMMDD-HHMMSS-<4 hex>`. Все JSON-файлы функции пишутся как
UTF-8 без BOM, LF, отступ 2 пробела, через временный файл и `os.replace`.

Что делает `delete`:

1. переносит каталог сессии и её файлы кэша проекций в карантин (порядок: сначала
   дочерние сессии субагентов, затем корневая);
2. убирает id из `archivedSessionIds`, `pinnedSessionIds` и `sessionIds` в
   `storages/workspace.json`, обновляя `updatedAt` только тех workspace, которые
   действительно изменились; остальные ключи и порядок сохраняются как есть;
3. убирает метки удалённых корневых сессий из `marks.json`;
4. удаляет spill-каталоги этих сессий во временном каталоге, если они есть;
5. перечисляет файлы под `DSH_HOME`, где остались ссылки на удалённые id
   (например `routerai/costs.json`), **не изменяя их**;
6. записывает `manifest.json` и `last-run.json`.

Порядок «сначала файлы сессий, реестр последним» выбран намеренно: ссылка в
реестре на несуществующий лог безвредна (DSH её отфильтрует), а обратная
ситуация — лог без записи в реестре — вернула бы сессию в список как неархивную.

`workspace.json` защищён от гонки: скрипт запоминает `(mtime, размер)` при чтении
и сверяет их непосредственно перед заменой файла. Если файл изменился (например,
DSH всё-таки запустился), ничего не записывается и возвращается код 3.

---

## 4. Восстановление

Данные в карантине — обычные каталоги, ничего не сжато и не зашифровано.

```console
python scripts/dsh-session-prune.py runs
python scripts/dsh-session-prune.py restore 20261206-171500-ab12
```

`restore` возвращает каталоги на прежние места, возвращает файлы кэша проекций и
**сливает** записи в `workspace.json` (не заменяет его резервной копией: реестр
мог измениться после удаления). Архивная сессия снова получает свой прежний номер
в `sessionIds`. `--id` возвращает только указанные сессии вместе с их дочерними.
Метки при восстановлении не возвращаются.

При `--purge` данные стираются сразу, и `restore` для такого запуска отказывает.

---

## 5. Проверка «DSH выключен»

Её выполняют `delete`, `restore` и `doctor --fix`. Проверки идут по порядку, и
любая положительная означает отказ с кодом 3:

* **R0 — запуск изнутри DSH** (обход запрещён, `--assume-stopped` не действует).
  Если в окружении есть `DSH_SHELL` или `DSH_SESSION_ID` и целевой каталог данных
  совпадает с тем, что даёт окружение процесса, скрипт отказывается работать.
* **R1 — блокировки сессий** (обход запрещён). Скрипт проверяет блокировку записи
  каждого каталога сессии: на Windows это именованный семафор ядра, на POSIX —
  `flock` на файле `session.lock`. Хотя бы одна удерживаемая блокировка означает,
  что DSH работает.
* **R2 — работающий Desktop.** Признак — файл `lockfile` в каталоге профиля
  Electron (`%APPDATA%\@deepseek-ai\dsh-desktop` на Windows,
  `~/Library/Application Support/@deepseek-ai/dsh-desktop` на macOS) существует
  **и занят процессом**. Файл, оставшийся после падения приложения, отказа не даёт.
  На Linux/macOS-ветка с `SingletonLock` **не проверена на живой установке**.
* **R3 — процессы** (эвристика). Ищутся процессы DeepSeek Harness (`tasklist` и
  `Win32_Process` на Windows, `/proc/<pid>/cmdline` на Linux, `ps` на macOS).
  Сбой самого опроса — предупреждение, а не отказ. Список процессов **не проверен
  на живой установке** (в песочнице агента соответствующие запросы запрещены).

`--assume-stopped` отключает только R2 и R3 (на случай ложного срабатывания) и
требует дополнительного подтверждения словом `yes`, даже если указан `--yes`.

Перед переносом каталога скрипт сам берёт блокировку этой сессии и держит её до
конца операции: не удалось — сессия занята и пропускается.

---

## 6. Тесты

```console
python -m unittest discover -s tests -v
```

Тесты строят синтетический `DSH_HOME` во временном каталоге и запускают скрипт с
явным `--dsh-home`. **Настоящий `~/.dsh` тестами не затрагивается никогда.**
Покрыты, среди прочего: удаление и причины пропуска, дочерние субагенты и
исторические форки, `--dry-run`, `restore`, `purge`, версии и инварианты
`workspace.json`, формат записи, расписания, метки, блокировки, запуск изнутри
DSH, `doctor --fix`, кодирование имён и недоступность чтения заголовков.

Состояние прогона: **61 тест, все проходят; 2 пропущены по платформе** —
`flock` (POSIX) и создание символических ссылок (на Windows нужны особые права).
На Linux и macOS набор **не прогонялся**.

Дополнительно есть проверки без Python — они не требуют ни DSH, ни браузера и
запускаются обычным `node`:

```console
node tests/test_client_store.mjs     # логика интерфейса: метки, карантин
node tests/test_host_quarantine.mjs  # безопасность стирания карантина
node tests/test_quarantine_e2e.mjs   # сквозная работа с карантином
```

Живая приёмка пройдена 2026-12-06 на настоящем `~/.dsh`: удаление сессий,
восстановление, защита от работающего DSH и работа плагина. Протокол и результаты
— в [ACCEPTANCE.md](ACCEPTANCE.md).

---

## 7. Остаточные риски и ограничения

* Проверка «DSH выключен» **не абсолютна**: экземпляр, запущенный под другим
  пользователем или в другом сеансе входа, проверками R1–R3 не виден (пространство
  имён `Local\` в Windows — на один сеанс входа).
* **Вложения удалённых сессий остаются на диске.** Объекты в `attachments/`
  адресуются по содержимому и общие для всех сессий и форков, поэтому
  `gc-attachments` убирает только те, на которые уже никто не ссылается, и
  отказывается работать, если хоть один лог не прочитан.
* **Данные сторонних плагинов остаются**, пока не выполнен `plugins --clean`:
  например, ключи удалённых id в `routerai/costs.json`. Правило для каждого
  плагина задаётся вручную — автоматически чужие файлы не разбираются.
* **Карантин занимает место**, пока не выполнен `purge` (или кнопка стирания на
  странице настроек).
* Скрипт не разбирает `cordis.patch.yml`: если корни `sessions` и `storages`
  переопределены в профиле, задайте их опциями `--sessions-root` и
  `--storages-root`.
* Неподдерживаемая версия `storages/workspace.json` (сейчас поддерживается
  версия 2) — отказ с кодом 4, а не попытка угадать формат. После обновления DSH
  формат стоит перепроверить.
* Вложения убираются только командой `gc-attachments` и только те, на которые
  больше нет ссылок; `cache/` скрипт не трогает, данные сторонних плагинов —
  только по правилам `plugins`.
* Браузерное хранилище Desktop может хранить порядки сессий со старыми id;
  считается безвредным.

---

## 8. Разработка

```
dsh-session-trash/
  index.js                       # Host-часть плагина
  client.js                      # клиентская часть плагина (интерфейс)
  cordis.patch.yml               # строка плагина в профиле DSH
  package.json                   # манифест пакета и бандла
  icon.svg                       # значок плагина
  locale/                        # названия и описания для Plugin Manager
  docs/DETAIL.md                 # текст на странице плагина
  scripts/dsh-session-prune.py   # скрипт удаления (работает и без плагина)
  tests/fixtures.py              # генератор синтетического DSH_HOME
  tests/test_prune.py            # автотесты скрипта
  tests/test_stage3.py           # вложения и данные сторонних плагинов
  tests/test_client_store.mjs    # клиентская логика без браузера
  tests/test_host_quarantine.mjs # безопасность стирания карантина
  tests/test_quarantine_e2e.mjs  # сквозная работа с карантином
  ACCEPTANCE.md                  # протокол живой приёмки
  LICENSE
  README.md
```

Правила работы над проектом:

* никогда не запускать скрипт в режиме изменения на настоящем `~/.dsh` — только на
  синтетическом каталоге или на копии, с явным `--dsh-home`;
* настоящее удаление выполняет только пользователь, руками, при выключенном DSH;
* файлы DSH и профиля (`cordis.patch.yml`, `package.json` профиля, `storages/*`)
  руками не правятся;
* кодирование имён каталогов в фикстурах реализовано независимым портом из DSH:
  если бы фикстура импортировала проверяемый скрипт, ошибка кодирования
  маскировалась бы с обеих сторон.

---

## 9. Расхождения с исходными требованиями, найденные при реализации

Фиксируются здесь, потому что часть требований оказалась неверна для реальной
установки DSH, и эти расхождения стоит знать тому, кто будет проект сопровождать.

1. **У Desktop нет постоянного журнала на диске.** Требование «посмотреть журнал
   DSH» невыполнимо: проверено по установке 0.2.2-rc.5, каталог
   `%APPDATA%\@deepseek-ai\dsh-desktop\logs\` содержит только отчёты о сбоях
   (`crash-<время>-<источник>.log`), которые пишутся при аварии. Вывод хоста DSH
   читается как stdout процесса и на диск не сохраняется. Поэтому проверка
   «ошибок нет» выполняется косвенно: отсутствие диалога об ошибке реестра,
   отсутствие нового `crash-*.log`, отсутствие «висячей» ссылки в `workspace.json`.
2. **R2 (Н1): признак работающего Desktop уточнён.** «Файл `lockfile`
   существует» заменено на «существует **и** занят процессом»: проверено, что
   при работающем DSH файл не открывается даже на чтение (ошибка 5), а
   оставшийся после падения файл отказа не даёт. Это закрывает Н1 без
   эксперимента с выходом из DSH.
3. **`missing` — не частичный успех.** Если каталога сессии нет, а id в реестре
   есть, цель достигнута (id вычищен, и `deleted` в `last-run.json` включает
   такие id), поэтому возвращается код 0, а не 5.
4. **Подтверждение при `--assume-stopped`.** П. 5.4 требует слова `yes` даже при
   `--yes`; в режиме `--json` приглашение выводится в stderr, чтобы stdout
   оставался ровно одним JSON-документом.
5. **Python в обычной консоли.** Desktop поставляет собственный Python 3.12.14
   (`resources\runtime\primary-runtime\dependencies\python`), в котором нет
   `compression.zstd`. Этот Python на PATH не прописан, поэтому обычная консоль
   берёт системный Python 3.14.7 с поддержкой `.zstd`. Если запускать скрипт
   именно встроенным Python от DSH, чтение сжатых логов будет недоступно —
   скрипт сообщит об этом и откажет (код 4), как предусмотрено п. 5.5.
6. **Кнопка «Выйти и удалить» (п. 7.3) сделана не будет — по решению
   пользователя.** Разбор причин:

   * у плагина **нет штатного способа завершить DSH**: среди сервисов и событий
     Host такого нет, а `app.quit` принадлежит Electron и плагину недоступен.
     Пришлось бы либо завершать процесс DSH силой (риск потерять несохранённые
     данные — ровно то, от чего защищает проверка «DSH выключен»), либо
     запускать отсоединённый процесс, который ждёт выхода и только потом чистит;
   * сам скрипт **уже требует** выключенного DSH и умеет его проверять
     (раздел 5), поэтому автоматизация даёт мало: пользователь всё равно должен
     выйти;
   * кнопка стирания карантина эту задачу закрывает иначе и безопаснее: карантин
     лежит в каталоге плагина, DSH его не читает, поэтому стирание работает
     **прямо из интерфейса, без выхода** (см. раздел 11).

   Вместо кнопки на странице есть готовые команды с копированием в буфер обмена —
   включая команду удаления и команду восстановления запуска. Этого достаточно:
   шаг «выйти из DSH» остаётся осознанным действием пользователя.

---

## 10. Проверенные вопросы о поведении DSH

Вопросы, которые при разработке были гипотезами, а теперь имеют ответ,
полученный на живой установке 0.2.2-rc.5.

| № | Вопрос | Ответ |
|---|---|---|
| **Н1** | Существует ли `lockfile` только при работающем Desktop | **Да.** Признак уточнён до «существует **и** занят процессом»; подтверждён живьём: `lockfile` занят при работающем DSH, оставшийся после падения файл отказа не даёт |
| **Н2** | Имена процессов DSH при `dsh web` | **Частично.** На Windows проверка процессов сработала и нашла 5 процессов `DeepSeek Harness.exe`; имена в Linux/macOS не проверены |
| **Н4** | Числятся ли дочерние сессии субагентов в `sessionIds` workspace | **Нет.** Дочерний субагент отсутствовал и в `sessionIds`, и в `archivedSessionIds`, при этом был удалён вместе с корнем (заголовок содержит `origin: "subagent"` и `parentSession`) |
| **Н7** | Независим ли форк от файла родителя | **Да.** После удаления родителя форк (`isSeeded: true`) цел и содержит 45 записей / 105 094 байта распакованного лога — история скопирована в форк |
| **Н8** | Как DSH ведёт себя с «висячими» id | **Безвредно.** После трёх удалений и одного восстановления расхождений нет: каталогов 14, id в реестре 14, «висячих» ссылок и предупреждений `filtered session` не появилось |

Остаются открытыми: **Н3** (`schedule.json` на реальных данных — файла у
пользователя нет, структура не проверена), **Н5** (заголовки поколений v0–v3),
**Н9** (браузерное хранилище Desktop), **Н10** (будущие версии DSH).

---

## 11. Плагин `dsh-session-trash`

Плагин ничего не удаляет: он помечает архивные сессии и показывает команду.
Установка описана выше, в разделе **«Установка»**.

### Что видит пользователь

1. Боковая панель → **View options → All conversations (show archived)** —
   архивные сессии по умолчанию скрыты.
2. Правый клик по архивной сессии → **«Пометить к удалению»**. Пункт есть только
   у архивных сессий; в строке появляется значок корзины, заголовок зачёркивается.
3. Правый клик → «Снять метку» убирает её.
4. **Настройки → «Удаление сессий»**: таблица помеченных (заголовок, проект,
   размер, дата пометки, число дочерних, кнопка снятия метки), «Снять все метки»,
   блок «Как удалить» с командой и кнопкой копирования, блок «Последний запуск»
   с командой восстановления и блок **«Карантин»**.
5. **Блок «Карантин»** показывает, сколько занято удалёнными сессиями, и даёт
   стереть их окончательно — не выходя из DSH. Кнопка «Стереть окончательно»
   спрашивает подтверждение и называет освобождаемый объём. Пока карантин цел,
   любую сессию из него можно вернуть командой `restore`; после стирания — нет.
6. **Разархивация помеченной сессии снимает метку насовсем** (обработчик события
   `workspace/session-unarchiving`). Если позже вернуть ту же сессию в архив, метка
   **не** появится — её ставят заново. Смысл: метка означает «эту архивную сессию
   удалить», а разархивация — «она ещё нужна». Иначе сессия, возвращённая в работу,
   оставалась бы с невидимой заявкой на удаление и получила бы метку снова без
   явного действия пользователя.

### Как это устроено

| Часть | Что делает |
|---|---|
| `index.js` | читает и пишет `<DSH_HOME>/session-trash/marks.json` (schema 1) через временный файл и `rename`; отдаёт пять маршрутов под `webPrefix`; снимает метку по событию разархивации; считает объём и стирает карантин; при старте сверяет метки с реестром и, при `healRegistry`, убирает «висячую» архивную ссылку из `last-run.json` |
| `client.js` | пять точек: значок для меню (`contextMenu.icon`), пункт меню сессии (`order: 650` — после штатного «Архивировать» с `600`), значок в строке (`sidebar.session.row.trailing`), строка в карточке при наведении, страница настроек; плюс один `<style>` в `shell.overlay` для зачёркивания |
| `locale/en.json`, `locale/ru.json` | только `meta.title` / `meta.description` / `meta.detail` — их читает Plugin Manager, не загружая код. Строки интерфейса лежат в `client.js` и идут через `ctx.locale` |

Запросы защищены так же, как у штатных плагинов: `connection.requestRejection`
(отказ 401/403) и проверка совпадения `Origin` с `Host`; тело запроса ограничено
64 КиБ. Регистрация маршрута оформлена через `ctx.effect`, поэтому выгрузка
плагина снимает маршрут.

### Карантин на странице настроек

Страница показывает, сколько занимает карантин, и позволяет стереть его
**не выходя из DSH**. Это возможно потому, что карантин лежит в собственном
каталоге плагина (`session-trash/runs/`), который DSH не читает и не кэширует, —
в отличие от удаления сессии, которому нужны логи, кэш проекций и реестр.

Стирание необратимо, поэтому кнопка спрашивает подтверждение вторым шагом, а
размер фиксируется на момент вопроса. Идентификаторы запусков приходят от
клиента, поэтому проверяются дважды: по форме (`YYYYMMDD-HHMMSS-<4 hex>`) и по
удержанию внутри каталога карантина — `..`, абсолютный путь, постороннее имя и
ссылка наружу отвергаются, ничего не стирая. За один запрос принимается не
больше 500 запусков. Это покрыто `tests/test_host_quarantine.mjs`.

### Что проверено у плагина

Проверено в этой сессии:

* `install_bundle` → `application: applied`; после перезагрузки бандла снова
  `applied`, предупреждений нет;
* маршрут отвечает **401** без авторизации, тогда как посторонний путь под тем же
  хостом — **404**: маршрут зарегистрирован и защита работает;
* инспекцией слотов подтверждены все пять точек, все `active: true`:
  `session-trash.marker` (`sidebar.session.row.trailing`, order 100),
  `session-trash.hover`, `session-trash.mark` (`contextMenu.icon`),
  `session-trash.strike` (`shell.overlay`, order 900) и страница
  `session-trash` (`settings.section`, order 40);
* логика Host-части прогнана 25 проверками на подставных сервисах (метки,
  потомки субагентов на два уровня, `not-found` / `not-archived` /
  `subagent-child`, снятие метки событием, чужой `Origin` → 403, `healRegistry`,
  сверка меток, чужой `schema`, пустой `webPrefix`);
* логика клиентского хранилища прогнана 27 проверками
  (`tests/test_client_store.mjs`, без браузера): метка видна только у архивной
  сессии, разархивация убирает значок и зачёркивание, поздний ответ сервера не
  возвращает метку неархивной сессии, возврат сессии в архив не воскрешает
  снятую метку, до ответа хоста о наборе архива метки не теряются; отдельно —
  блок карантина: пустой карантин, показ объёма, кнопка стирания **спрашивает
  подтверждение**, отмена ничего не стирает, а подтверждение передаёт верные id;
* безопасность стирания карантина прогнана 41 проверкой
  (`tests/test_host_quarantine.mjs`): `..`, абсолютный путь, постороннее имя,
  пустая строка, вложенный путь и ссылка наружу отвергаются, ничего не стирая;
  некорректные тела запросов и переполненный список дают 400; посторонние
  каталоги в `runs/` не считаются запусками; отсутствие карантина — не ошибка;
* сквозная работа с карантином проверена отдельно
  (`tests/test_quarantine_e2e.mjs`) на синтетическом карантине: объём совпадает
  с независимым пересчётом, стирание убирает ровно выбранный запуск и отдаёт
  клиенту новое состояние;
* в `client.js` нет импортов пакетов DSH и нет литеральных цветов в интерфейсе —
  только токены `--dsw-alias-*` (значок рисуется `currentColor`).

**Где искать страницу:** **Настройки** (шестерёнка внизу левой панели) →
в списке разделов строка **«Удаление сессий»**, порядок 40 — после «Модели»,
«Plugins», «Agent presets» и «Прокси».

**Не проверено (нужен живой браузер):** как выглядит значок и зачёркивание в
светлой и тёмной теме, читается ли строка карточки при наведении на реальной
ширине панели, как ведёт себя страница настроек при большом числе меток и на
узком экране. Инспекция и синтаксис этого не устанавливают.

### Исправленные дефекты

1. **Метка не снималась в интерфейсе после разархивации** (нашёл пользователь).
   Host снимал метку правильно — обработчик `workspace/session-unarchiving`
   отрабатывал, и `marks.json` пустел. Но клиентское хранилище перечитывало
   состояние только при старте, после своих мутаций и по возврату фокуса в окно,
   а разархивация — действие DSH, не плагина. Исправлено: хранилище подписано на
   штатный источник архива (`ctx.workspaces.list`) и показывает метку только у
   сессии, которая всё ещё в архиве.

2. **Метка воскресала при возврате сессии в архив** (нашёл пользователь).
   Продолжение дефекта 1: фильтр применялся только при показе, а сама метка
   оставалась в кэше клиента. Поэтому после «пометить → разархивировать → снова
   архивировать» сессия мгновенно получала метку, которой на диске уже не было:
   Host снимает метку при разархивации. Последствие было практическим — такой
   список выглядел помеченным, а `delete --marked` молча пропускал бы эти сессии,
   потому что в `marks.json` их нет.
   Исправлено: метка неархивной сессии не скрывается, а **забывается**. Отдельно
   учтено, что набор архива приходит не сразу: до ответа хоста (`phase: pending`)
   он пуст и ничего не значит, поэтому в этом состоянии метки не фильтруются —
   иначе пустой набор при загрузке страницы стёр бы их все.
   Обе половины покрыты `tests/test_client_store.mjs`, включая сценарий
   пользователя целиком.

3. **Литеральный цвет в значке.** Красный крестик был задан как `#E05252`;
   заменён на `currentColor`, чтобы значок следовал теме.

4. **Неочевидный путь к пометке.** Архивные сессии по умолчанию скрыты, поэтому
   на страницу настроек добавлена подсказка, как включить их показ и где искать
   пункт меню, а также явное указание, что плагин ничего не удаляет.

5. **Значок в строке был визуально вдвое мельче штатного** (заметил пользователь).
   Причина оказалась не в размере в пикселях, а в заполнении бокса: геометрия
   рисовалась в `viewBox="0 0 36 36"`, тогда как чернила занимали лишь 22,65
   единицы — 63% бокса. При `size=13` это давало ~8,2 px рисунка против ~12,5 px
   у штатной иконки архива (`size={14}`, почти полное заполнение), а тонкие штрихи
   (0,87 px вместо 1,4) усиливали ощущение мелочи.
   Исправлено: `viewBox` обрезан до `"8 8 24 24"` — геометрия та же, заполнение
   стало 94%; размеры приведены к штатным (`14` в строке и контекстном меню —
   как у `IconArchiveOutlineRegular` и `ContextMenuApplicationIcon`, `12` в
   карточке при наведении, где текст 12 px). Рисунок вырос на **62%**
   (8,2 → 13,2 px) и читается наравне со штатными иконками.
   Иконка плагина для Plugin Manager (`icon.svg`) намеренно оставлена с полями:
   `references/artwork.md` требует, чтобы чернила занимали 18–22 единицы из 36,
   а плитку и фон рисует сам Plugin Manager.

### Известные ограничения

* Зачёркивание заголовка — декоративное CSS-правило по атрибуту строки
  `data-row-key="session:<id>"` и второму дочернему `span` (проверено по
  `Rows.tsx` 0.2.2-rc.5). Если разметка строки изменится, правило просто
  перестанет действовать; основной признак — значок в строке — сохранится.
* Плагин не удаляет и не может удалить ничего сам: это осознанное ограничение,
  чтобы случайное нажатие в интерфейсе не приводило к потере данных. Удаление
  всегда выполняет скрипт, и только при выключенном DSH.
* `routerai/costs.json` и подобные файлы сторонних плагинов скрипт не изменяет без
  явной команды `plugins --clean`; без неё он только перечисляет найденное в отчёте.

---

## Лицензия

[MIT](LICENSE) © 2026 sersad

Проект не связан с DeepSeek и распространяется как есть, без гарантий. Удаление
сессий необратимо после `purge` — проверяйте план, который печатает скрипт перед
каждой операцией.

