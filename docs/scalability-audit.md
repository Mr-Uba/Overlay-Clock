# Scalability Audit — Overlay Clock (Track B, Phase 1B)

Date: 2026-12-16
Scope: `overlay_clock.py` (764 lines), `install.sh`, `README.md`, `tests/test_overlay_clock.py`.
Method: static analysis of all timers, I/O, process-lifecycle and allocation paths,
plus small offscreen micro-benchmarks of `load_config` / `save_config` /
`format_time` in a temporary directory (numbers below exclude Qt timer-dispatch
overhead and are from one machine; no multi-monitor/HiDPI hardware test and no
24 h+ soak run were performed).

## Scaling readiness: 7/10

**Justification.** Steady-state scaling is genuinely good for the intended
envelope (one user, one login session, one config file, a handful of outputs):
everything is O(1) — 2 processes, 2 timers, 7 clamped config keys, 1 reused
Settings dialog, 1 lock file, no in-memory history, and repaints are guarded so
they happen at most once per displayed second. Measured per-call costs are
microseconds. The score is held back by (a) one unbounded process-respawn loop
in the supervisor, (b) an unbounded 1 s `execve` retry in the clock, (c) no
debouncing of Settings writes/restarts, and (d) single-output, no-resize/no-clamp
display handling. None of these degrade during normal long uptime; all bite
under failure or multi-display use.

Severity counts: **Critical 0 · High 1 · Medium 3 · Low 6.**

## Quantitative baseline (from timer constants + micro-benchmarks)

| Mechanism | Rate | Per day | Measured cost | Extrapolated |
|---|---|---|---|---|
| Config poll (`LiveConfig.poll` → `load_config`, `overlay_clock.py:232-247,103-119`, timer at `:284`) | 1/s | 86,400 polls | 73 µs/call (135-byte config) | ~6.3 CPU-s/day ≈ 0.007 % of one core |
| Time tick (`:279-281`, `format_time` `:143-150`) | 4/s | 345,600 ticks | 3.0 µs/call | ~1.0 CPU-s/day (excl. dispatch) |
| Combined timer wakeups | 5/s | 432,000 | — | Main cost is idle-residency/battery, not CPU |
| Repaints | ≤1/s with seconds, ≤1/60 s without | 86,400 / 1,440 | Guarded by `ClockState:202-205` and `X11Clock:421-424` | Bounded by displayed value, not timer rate |
| `save_config` (parse+write+`fsync`+rename, `:122-140`) | per Settings signal | — | 0.09 ms/call on benchmark FS (lower bound; journaling FS will vary) | Cheap per call; volume is the issue (M3) |
| Supervisor slow-crash respawn (`:636-653`) | ≥1 per ~7 s worst case | ~12,300 spawns/day | Full Python+Qt process start each cycle | Unbounded (H1) |
| `execve` failure retry (`:240-245,250-259`) | 1/s | 86,400 attempts + log lines/day | 1 syscall + 1 stderr line each | Unbounded (M1) |
| Opacity slider drag (`:487,538-539`) | ≤91 distinct values (10–100) | — | 1 load+save+fsync per step | ≤91 writes per drag (M3) |

## Findings

### High

**H1 — Supervisor respawn loop is unbounded for slow crashes.**
Evidence: `overlay_clock.py:636-653`. If the clock child survives ≥5 s before
exiting, `state["failures"]` is reset to 0 (`:639-640`), so the
3-fast-failures-then-stop bound (`:641-650`, the good part) never engages; the
child is restarted after a fixed 2 s (`:653`) forever — no rolling budget, no
backoff, no tray notification on this path. A child that reliably dies at, say,
6 s (compositor/layer-surface churn is a plausible trigger on the target
platform) yields ~10,800 full process spawns/day and a permanently flickering
overlay, indefinitely. Resources are reclaimed per exit by the OS, so this is
churn/CPU/log waste rather than a leak, but it is a true unbounded loop.
Fix: keep a rolling-window restart budget (e.g. max 10 restarts/hour regardless
of runtime, reset only after a long stable run or via the existing manual
Restart, `:669-670`), add exponential backoff (2 s → 60 s cap), and show the
existing tray critical message (`:646-649`) when the budget is exhausted.

### Medium

**M1 — Failed `execve` restart retries every second, forever, with log spam.**
Evidence: `overlay_clock.py:240-245` reverts `current` when `restart_self`
returns, so the next 1 s poll re-emits `restartRequested`; `:254-259` prints a
flushed stderr line per attempt. ≈86,400 attempts and log lines/day, no backoff,
no give-up, no notification (contrast the supervisor's bounded path, H1-positive
part). Trigger is narrow (executable/python removed or replaced mid-run, e.g.
re-running `install.sh` over a live install), but the loop itself is unbounded.
Fix: count consecutive exec failures in `LiveConfig`; retry with back-off
(1 s, 2 s, 4 s … cap 60 s), stop after ~3 attempts until the config changes
again, and print the failure once per back-off step.

**M2 — No debouncing: slider/spin signals write (with `fsync`) and can restart the clock per step.**
Evidence: every `valueChanged` on the opacity slider, margin spin (0–500) and
font spin (12–200) calls `_apply` (`:537-548`), which re-reads and rewrites the
whole config atomically with `fsync` (`:550-556`, `:130-139`). Opacity is
harmless-ish (≤91 writes per drag, live-applied), but margin/font are
*structural* (`:40`): each settled value within a poll interval triggers an
`execve` process restart (`:255`) — slow step-by-step spinbox adjustment makes
the overlay repeatedly vanish/reappear for a full Qt startup each step.
Fix: coalesce with a 150–250 ms single-shot debounce timer in `_apply` (persist
the final value once; a short delay is imperceptible for a config poller), or
write on `sliderReleased`/`editingFinished` for structural keys. Keep the
atomic write; drop `fsync` for intermediate values (debounce makes it moot).

**M3 — Display scaling stops at one output; no resize/re-clamp on screen or DPI change.**
Evidence: the layer surface carries no output selection (`:305-311`) — the
compositor picks one output (documented, `README.md:84-85`); the X11 backend
uses `primaryScreen()` only (`:407-415`). Window size is computed once at
startup from clamped font size (12–200 px, `:90`; illustrative mono-advance
estimate ≈1,370×236 px ≈0.32 MP at 200 px vs ≈325×78 px at 42 px — trivial to
render, but larger than some outputs once margin ≤500 px, `:89`, is added).
Nothing connects `screenAdded/screenRemoved`, `geometryChanged` or
`devicePixelRatioChanged`, and `_place_at_corner` never clamps, so large
font+margin can place the X11 window partly/fully off-screen (negative x/y),
and a hot-plugged/rotated/re-scaled primary can leave the clock invisible until
manual restart. Cost stays O(1) — this is coverage, not load, scaling.
Fix: on screen/geometry/DPR change, trigger the existing restart path
(supervisor `restart_clock` or clock `execve`) to recompute placement; clamp
requested size to `availableGeometry` minus margins in `_window_size_for`
(`:269-271`) and clamp x/y into the geometry in `_place_at_corner`
(`:411-415`). Per-output windows are future work; document the one-output
limit (already in README) until the layer-shell plugin's output binding is
verified.

### Low

**L1 — Poll re-parses the whole config every second even when unchanged.**
Evidence: `poll` → `load_config` unconditionally (`:232-234`, `:103-119`);
86,400 open+parse+close/day at 73 µs measured ≈6.3 CPU-s/day, plus a 1 Hz
wakeup that exists largely to discover nothing changed. File size is bounded
(normally; `save_config` rewrites only the 7 validated keys, `:132-133`), but a
hand-edited oversized INI would be fully parsed 1×/s. Fix: `stat` first
(mtime_ns+size+inode — inode catches the atomic-replace path at `:139`) and
parse only on change; optionally a `QFileSystemWatcher` on the config *dir*
with the stat poll as fallback removes the wakeup entirely.

**L2 — Tick timer runs at 4 Hz regardless of display mode and is unaligned.**
Evidence: `tick_timer.start(250)` (`:281`) always; with seconds shown 3 of 4
ticks produce the same string (guarded, `:202-205`), without seconds 239 of
240 do. Absolute CPU is ~1 s/day (`format_time` measured), but 4 Hz wakeups
limit CPU deep-idle residency on battery for a process whose visible value
changes at most 1 Hz (or 1/min). Fix: single-shot chain aligned to the next
wall-clock boundary — 1 s when seconds are shown, 60 s otherwise — recomputed
after each tick from `live.current`.

**L3 — Singleton lock covers only the supervisor; standalone modes can multiply processes.**
Evidence: `QLockFile` is taken in `run_supervisor` (`:601-605`), but `clock`
and `settings` modes return before it (`:744-760`). Each manual
`overlay_clock.py clock` adds its own 2 timers + 1 Hz polling with no cap;
the supervisor↔clock pair itself is correctly single-instance. Fix: a second,
separate clock lock file (e.g. `overlayclock-clock.lock`) acquired in clock
mode — it must differ from the supervisor lock since the supervisor spawns the
child — or explicitly document manual multi-launch as unsupported.

**L4 — Fixed temp-file name in `save_config`: orphan on crash, race between concurrent dialogs.**
Evidence: `tmp_path = path.name + ".tmp"` (`:134`), then write/`fsync`/replace
(`:135-139`). A crash mid-save orphans one ~135-byte `.tmp` (bounded, overwritten
next save); two Settings processes (tray + standalone) writing concurrently
share the same temp path. Impact is tiny (single user, `_apply` re-reads first,
`:554`), but the fix is trivial: unique temp name (`{name}.{pid}.tmp`) and
best-effort cleanup of stale `*.tmp` siblings at supervisor startup. Note
`:138` fsyncs the file but not the directory, so rename durability across power
loss is not guaranteed — acceptable for this config, worth a comment.

**L5 — Unthrottled stderr printing on repeated-warning/restart paths.**
Evidence: flushed `print` per QML warning (`:373-375`), per child start
(`:624-625`), per restart/exit (`:251,259,651-652`). The app keeps no log file
of its own (good — no in-app growth; OS journal rotation bounds it), but under
H1/M1-style failure loops this is tens of thousands of lines/day into the
journal. Fix: rate-limit repeats (first N, then one summary line per minute)
on the warning and restart-failure paths.

**L6 — Shutdown blocks the GUI thread for up to ~5 s on a hung child.**
Evidence: `stop_child` calls `waitForFinished(3000)` then `kill()` +
`waitForFinished(2000)` (`:688-691`) from `quit_app`/`aboutToQuit`
(`:693-695,721`). Bounded and correct, but a wedged clock freezes the tray UI
for the full wait; `restart_clock` already demonstrates the async
terminate→singleShot-escalate pattern (`:677-683`). Fix: reuse that async
pattern for quit (terminate, escalate after 3 s, then `app.quit()` in the
finished handler).

## Checked and bounded (no action needed)

- **No accumulation over uptime.** Timers: exactly 2 per clock process,
  parented to `LiveConfig` for process lifetime (`:279-284`); supervisor and
  Settings own zero periodic timers. `singleShot` timers are created only in
  proportion to crash/restart events and are self-discarding (`:653,683`).
  Settings dialog is created once and reused via `dialog_holder` (`:657-667`).
  No list/history/cache anywhere grows; `state` dict has 4 fixed keys (`:607`).
- **File descriptors.** `load_config`/`save_config` close via `ConfigParser` /
  `with` (`:109,135`); per-poll churn is 86,400 open/closes/day with no leak.
  Child output uses `ForwardedChannels` (`:609`), so the supervisor never
  buffers child stdout/stderr in memory. `QLockFile` (`:601-605`) is held for
  the supervisor's lifetime and Qt detects stale locks from dead PIDs.
- **Process lifecycle (fast-crash path).** 3-fast-failure bound with tray
  notification (`:637-650`), terminate→kill escalation on manual restart and
  quit (`:677-691`), and `execve` restarts keep the same PID so the
  supervisor's `QProcess` (`:608`) stays valid and its failure accounting
  remains meaningful for startup crashes. Only the slow-crash accounting gap
  (H1) and exec-failure retry (M1) are open-ended.
- **Rendering cost.** Painting is value-guarded (≤1/s, or ≤1/min without
  seconds) in both backends; the layer QML repaints only on `timeText`/
  `opacity` change (bindings `:316-327`, guard `:202-218`). Window area is
  bounded by the 200 px font clamp. X11 `paintEvent` allocates fresh
  `QFont`/pens per repaint (`:431-436`) — at ≤1 Hz this is negligible.
- **Config bounds.** All keys clamped/validated (`:77-100`): opacity 10–100,
  margin 0–500, font 12–200, corner from a fixed 4-tuple; malformed files fall
  back to defaults (`:108-119`). Atomic temp+rename writes (`:139`) mean the
  1 s poller can never observe a torn file.
- **Virtual desktops / outputs cost.** Exactly one window exists regardless of
  desktop or output count (layer-overlay is above all desktops; X11 stays on
  its starting desktop, `README.md:86-88`) — O(1) load, coverage caveat is M3.
- **Install footprint.** `install.sh:46-77` copies one file and overwrites two
  desktop entries — idempotent, O(1), no services/daemons accumulate on
  re-install.

## Not applicable (deliberately not invented)

There is no database, API, network, auth, multi-tenancy, queue, or cache tier
in this app: persistence is a single local INI file via `configparser`
(`:22,103-140`), imports contain no networking/DB modules (`:21-32`), and
`install.sh` is a per-user file copy. Server-side scale axes (query load,
connection pools, N+1, replicas, request throughput, retention) therefore do
not apply. The desktop equivalents assessed instead are: wakeups/s, polls/day,
writes per Settings drag, process spawns/day under failure, repaint area, and
per-output coverage.

## Suggested fix order

1. H1 rolling restart budget + backoff (small, contained in `run_supervisor`).
2. M1 bounded exec retry with backoff (small, contained in `LiveConfig`).
3. M2 debounce `_apply` (small; also reduces L1/L4 pressure).
4. L1 stat-gated poll + L2 boundary-aligned tick (idle/battery; do together).
5. M3 screen-change restart + geometry clamping (needs a multi-output test pass).
6. L3–L6 as opportunistic cleanups.

After fixes, a 24–72 h soak with wakeup counting (`/proc/<pid>/status` or
turbostat/`powertop`) and a hotplug/DPR-change test would close the gaps that
static analysis cannot.
