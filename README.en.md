# osu!stable Score Sync

**Offline, cross-machine local score sync for osu! (stable client).**

Export your local scores into a portable score pack, move it to another PC
(USB stick, network share — anything), and **merge** it into that machine's
`scores.db` — safely, idempotently, with verified backups. Pure Python
standard library, zero third-party dependencies, no `pip install`. On the first run, choose your osu! folder. Later launches load it automatically.

[中文说明](README.md) · [设计文档（中文）](docs/DESIGN.zh.md) · [v5 changes and laptop/desktop benchmarks (Chinese)](docs/release-notes-v5.zh.md) · [v4 fixes (Chinese)](docs/release-notes-v4.zh.md) · [history](legacy/README.md)

> **Not affiliated with ppy / osu!** — "osu!" is a trademark of ppy Pty Ltd,
> used here only to describe compatibility. This is a community tool that
> reads and writes **local files** only: it never logs in, never submits
> anything, and never talks to game servers.

## Why

In osu!stable, your local scores live in `scores.db` plus `.osr` replays in
`Data/r`. Copying that file to a new PC **replaces** whatever the other
machine already had. This tool merges instead:

| Situation | What happens |
|---|---|
| Same score on both machines (same beatmap + play time) | kept once — repeated imports are idempotent |
| Score only in the pack | added |
| Same score key but different data | you choose: keep target / overwrite from pack / skip |
| Replay missing on the target | file copied; existing files are never overwritten (no-clobber `_sync1` naming) |
| Beatmap not installed on the target | Shows the available title, difficulty and mode. A beatmapset ID links to its official page. An artist or title alone links to the official search page. A map with no name is listed by md5. |

## Features

- **Merge engine as pure functions** (`merge.py`) — plan/apply split, the
  merge logic never touches the filesystem, so it is easy to review and test.
- **Byte-exact `scores.db` round-trip** — every score field is parsed and
  written back verbatim, including the notorious empty-string encodings
  (`0x00` vs `0x0B 0x00`) that follow `mods`. The self-test proves
  `serialize(parse(file)) == file`, byte for byte.
- **Safety chain before any write**: osu!.exe running? → md5-verified backup
  → atomic write (same-directory temp file + fsync + replace) → re-parse and
  count check → replays copied with no-clobber naming. Any step that fails
  before the atomic replace leaves the original `scores.db` untouched; if the
  post-write check fails, the tool names the backup to restore. Restoring a
  backup goes through the same osu!-running check.
- **Missing beatmaps become human-readable** — packs carry `beatmaps.json`
  (artist / title / difficulty / mode / beatmapset ID). A dedicated GUI tab
  sorts them by "how many imported scores depend on this map", opens the
  official download page on double-click, and exports CSV.
- **Optional online lookup, off by default** — for old packs that contain
  only md5s, one button resolves them through a community mirror. It sends
  only beatmap md5s, caches results locally, and network failure changes
  nothing else.
- **Diagnostics** — `diag.py` prints a read-only report (versions, string
  encoding distribution, hex context on failure, heuristic layout scan) that
  you can paste into a bug report when a new osu! build breaks parsing.
- **Zero dependencies** — Python 3.9+ standard library only, tkinter GUI.

## Quick start

```bat
python osu_score_sync.py                    :: launch the GUI
python selftest.py                          :: 189 assertions, temp dirs only
python selftest.py --real "D:\Games\osu!"   :: + read-only check of a real install
python diag.py "D:\Games\osu!"              :: read-only diagnostics
```

Typical flow:

1. **Export** tab → pick your osu! folder → select scores (or "all") →
   generate a pack `.zip` (~10 MB with replays, the default; ~150 KB scores-only).
2. Move the zip to the other PC — USB, cloud drive, whatever you like.
3. **Import** tab → pick the pack → **Preview** shows the full merge plan
   (nothing is written yet) → **Execute**.
4. **Missing beatmaps** tab → download what you care about, highest impact
   first. **Backups** tab → browse / restore / delete `scores.db` backups.

## Folders, search and selection across pages

Choose the osu!stable folder containing `scores.db` using Browse, or enter its path and click Read. After a successful read, the app saves the path in `cache/settings.json` next to the tool and loads it on the next launch. If the folder moved, choose it again when prompted in the status bar. Manual loading works with a read-only cache directory.

The export tab shows up to 300 scores per page, newest first. Combine All / Last 30 days / Last 7 days with a case-insensitive search for part of a player or beatmap name. Filtering starts after a 250 ms typing pause. You can select scores or turn pages while the background scanner fills in map names and missing-map indicators.

Select all and Deselect all affect **all pages** matching the current filters. Clear all selections removes every checkmark. Changing pages, dates or search terms preserves selection. When you click Generate score pack, the app checks the current folder's database again, removes selected scores that have disappeared, and reports any removals in the status bar. If any scores remain selected, the confirmation shows the actual number to export.

The parsed scores live in `cache/scores_db.pkl` and the map index in `cache/beatmap_md5.json`. The app can regenerate damaged caches. Delete `settings.json` to forget the saved folder. Cache files and logs are for local use.

## Offline by default

The whole sync works with the network cable unplugged: packs are plain zip
files you move yourself. The single optional network feature is the
"look up missing beatmaps" button for legacy packs. When pressed, it queries
`catboy.best` (an osu! API v2 compatible community mirror) with **only the
beatmap md5s** — no account data, no file contents — one request every
0.25 s, results cached locally in `cache/`. If the mirror is down you simply
see md5s again; merging is never affected.

**A note on privacy:** a score pack records your player name, machine
hostname and osu! folder path in `manifest.json`. Share packs only with
people you trust.

## The score pack format (schema 2)

```
osu-scores-<player>-<machine>-<time>.zip
├── manifest.json    schema, counts, source machine/player, scores.db sha256
├── scores.jsonl     one score per line (human-readable, for manual checks)
├── scores.db        subset of the source scores.db (v1-compatible encoding)
├── beatmaps.json    artist / title / difficulty / mode / beatmapset-id
└── replays/         optional *.osr
```

Exports default to **v1-compatible encoding**, so the frozen tools in
`legacy/` can still read packs made by the current version.

## Requirements

- Windows (osu!stable is Windows software; process detection uses `tasklist`)
- Python 3.9+ **with tkinter** (python.org installers include it)
- osu! **stable** — the legacy client. osu!lazer uses a completely different
  engine and database and is not supported.

The laptop (AMD Ryzen 7 4800H with Radeon Graphics) and desktop (12th Gen Intel(R) Core(TM) i5-12400F) both ran Windows, Python 3.14.2 and Tk 8.6. See the [v5 benchmark report (Chinese)](docs/release-notes-v5.zh.md) for startup times, beatmap scans and UI responsiveness on each machine.

## Self-test

`python selftest.py` runs 189 assertions entirely inside temp directories:
parser round-trips, mixed string encodings, Target Practice extras, error
message quality, replay naming rules, merge / conflict / idempotency,
pack export → import end-to-end, execute-import under all three conflict
policies, backup / restore, settings and cache fallback, paging and selection, a hidden-window smoke test, and parsing and rendering one page of a 50,000-score fixture. Add `--real <osu folder>`
for an extra read-only round-trip check of your actual `scores.db`.

## Project layout

| File | Role |
|---|---|
| `osu_score_sync.py` | entry point — tkinter GUI (export / import / missing beatmaps / backups) |
| `osu_db.py` | `scores.db` binary parse & serialize, byte-exact |
| `merge.py` | pure merge engine: `build_plan` / `apply_plan` |
| `pack.py` | score pack export / load (zip, schema 2) |
| `beatmaps.py` | Songs scanner: `.osu` md5 → title / difficulty / mode, with disk cache |
| `beatmap_lookup.py` | optional online md5 → title lookup (off by default) |
| `core.py` | orchestration — the only place that decides what gets written |
| `cache.py` | last-used folder settings and parsed-score cache |
| `export_view.py` | export ordering, filtering, paging and score identity selection |
| `safety.py` | process check / verified backup / atomic write / restore |
| `diag.py` | read-only diagnostics for `scores.db` |
| `selftest.py` | 189 assertions, temp dirs only |
| `legacy/v1`, `legacy/v2` | frozen pre-release versions (see [legacy/README.md](legacy/README.md)) |
| `docs/` | design notes & release notes (Chinese) |

## Known limitations

- Close osu! **completely** before importing — the game rewrites `scores.db`
  when it exits.
- osu!stable only; not lazer.
- `BeatmapSetID` is read from `.osu` metadata: unsubmitted (local-only) maps
  have no ID, so their links degrade to a search URL; ancillary files such as
  `.osg` are not synced.
- The online lookup depends on a third-party mirror and only finds maps that
  were submitted to the official site.
- The GUI text is currently Chinese-only; an English UI is on the roadmap
  (contributions welcome).

## License

[GPL-3.0](LICENSE) — Copyright (C) 2026 osu-stable-score-sync contributors.

The "osu!" name is used to describe compatibility only; this project is not
endorsed by, nor affiliated with, ppy Pty Ltd.

## Acknowledgements

- [catboy.best](https://catboy.best) — community mirror used by the optional lookup
- ppy's [legacy database file structure](https://github.com/ppy/osu/wiki/Legacy-database-file-structure)
  wiki page — the basis of the `scores.db` parser
