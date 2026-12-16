#!/usr/bin/env python3
"""Overlay clock for Fedora KDE Plasma (Wayland).

A time-only digital clock drawn in the wlr-layer-shell Overlay layer,
so it stays above normal windows and above fullscreen windows, with
per-pixel transparency (default 50 percent, adjustable in Settings).

Processes (layer-shell integration is process-global in Qt, so the
clock must be its own process):
  run       Supervisor: tray icon, Settings dialog, clock child process.
  clock     The overlay itself. --backend layer (default on KDE
            Wayland) or x11 (XWayland keep-above fallback).
  settings  Settings dialog only, e.g. `overlay_clock.py settings`.

Config lives in $XDG_CONFIG_HOME/overlayclock/overlayclock.conf and
is polled by the clock once per second. Opacity and time format apply
live; corner, margin, font size and click-through restart the clock
process automatically when changed.
"""

import argparse
import configparser
import math
import os
import sys
import time
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QLibraryInfo, QLockFile, QObject, Property, QProcess, QProcessEnvironment, Qt, QTimer, Signal, Slot
from PySide6.QtGui import QFont, QFontMetrics, QGuiApplication, QIcon, QPainter, QPen, QColor
from PySide6.QtQml import QQmlApplicationEngine
from PySide6.QtWidgets import QApplication, QCheckBox, QComboBox, QFormLayout, QHBoxLayout, QLabel, QMenu, QMessageBox, QPushButton, QSlider, QSpinBox, QSystemTrayIcon, QVBoxLayout, QWidget

# --------------------------------------------------------------------------
# Pure configuration logic (no running Qt application required)
# --------------------------------------------------------------------------

SECTION = "overlay"
CORNERS = ("top-right", "top-left", "bottom-right", "bottom-left")
STRUCTURAL_KEYS = ("corner", "margin", "font_size", "click_through",
                   "position_mode", "position_x", "position_y")
POSITION_MODES = ("corner", "custom")

DEFAULT_CONFIG = {
    "opacity_percent": 50,
    "corner": "top-right",
    "margin": 12,
    "font_size": 42,
    "use_24h": True,
    "show_seconds": True,
    "click_through": True,
    "show_background": True,
    "position_mode": "corner",
    "position_x": 24,
    "position_y": 24,
    "reminders_enabled": False,
    "reminder_minutes": 25,
}

# Corner name -> (QML anchor flag expression, anchored edge names)
CORNER_QML = {
    "top-right": ("LayerShell.Window.AnchorTop | LayerShell.Window.AnchorRight", ("top", "right")),
    "top-left": ("LayerShell.Window.AnchorTop | LayerShell.Window.AnchorLeft", ("top", "left")),
    "bottom-right": ("LayerShell.Window.AnchorBottom | LayerShell.Window.AnchorRight", ("bottom", "right")),
    "bottom-left": ("LayerShell.Window.AnchorBottom | LayerShell.Window.AnchorLeft", ("bottom", "left")),
}


def config_dir():
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "overlayclock"


def config_path():
    return config_dir() / "overlayclock.conf"


def _clamp_int(value, low, high, fallback):
    try:
        return max(low, min(high, int(value)))
    except (TypeError, ValueError):
        return fallback


def clamp_opacity_percent(value):
    return _clamp_int(value, 10, 100, DEFAULT_CONFIG["opacity_percent"])


def validate_config(raw):
    """Merge `raw` over the defaults, clamping and type-checking every key."""
    cfg = dict(DEFAULT_CONFIG)
    if not isinstance(raw, dict):
        return cfg
    cfg["opacity_percent"] = clamp_opacity_percent(raw.get("opacity_percent", cfg["opacity_percent"]))
    if raw.get("corner") in CORNERS:
        cfg["corner"] = raw["corner"]
    if raw.get("position_mode") in POSITION_MODES:
        cfg["position_mode"] = raw["position_mode"]
    cfg["position_x"] = _clamp_int(raw.get("position_x", cfg["position_x"]),
                                   0, 10000, DEFAULT_CONFIG["position_x"])
    cfg["position_y"] = _clamp_int(raw.get("position_y", cfg["position_y"]),
                                   0, 10000, DEFAULT_CONFIG["position_y"])
    cfg["reminder_minutes"] = _clamp_int(
        raw.get("reminder_minutes", cfg["reminder_minutes"]),
        1, 240, DEFAULT_CONFIG["reminder_minutes"])
    cfg["margin"] = _clamp_int(raw.get("margin", cfg["margin"]), 0, 500, DEFAULT_CONFIG["margin"])
    cfg["font_size"] = _clamp_int(raw.get("font_size", cfg["font_size"]), 12, 200, DEFAULT_CONFIG["font_size"])
    for key in ("use_24h", "show_seconds", "click_through", "show_background",
                "reminders_enabled"):
        if key in raw:
            value = raw[key]
            if isinstance(value, bool):
                cfg[key] = value
            elif isinstance(value, str):
                cfg[key] = value.strip().lower() in ("1", "true", "yes", "on")
            elif isinstance(value, int):
                cfg[key] = bool(value)
    return cfg


def load_config(path=None):
    """Load config from INI file. Missing or invalid file yields defaults."""
    path = Path(path) if path else config_path()
    # interpolation=None: a hand-edited "%(x)s" value must not raise here.
    parser = configparser.ConfigParser(interpolation=None)
    try:
        parser.read(path, encoding="utf-8")
    except (OSError, configparser.Error):
        return dict(DEFAULT_CONFIG)
    if not parser.has_section(SECTION):
        return dict(DEFAULT_CONFIG)
    raw = {}
    section = parser[SECTION]
    for key in DEFAULT_CONFIG:
        if key in section:
            raw[key] = section[key]
    return validate_config(raw)


def save_config(cfg, path=None):
    """Write config atomically (temp file + rename in the same directory).

    The clock polls this file every second; atomic replacement means a
    poll can never observe a truncated or half-written file.
    """
    path = Path(path) if path else config_path()
    cfg = validate_config(cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    parser = configparser.ConfigParser(interpolation=None)
    parser[SECTION] = {key: str(value).lower() if isinstance(value, bool) else str(value)
                       for key, value in cfg.items()}
    # Unique per process: two Settings dialogs (tray + standalone)
    # saving at once must not share one temp file.
    tmp_path = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    with open(tmp_path, "w", encoding="utf-8") as handle:
        parser.write(handle)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp_path, path)
    return cfg


def format_time(moment, use_24h=True, show_seconds=True):
    if use_24h:
        fmt = "%H:%M:%S" if show_seconds else "%H:%M"
        return moment.strftime(fmt)
    # Do not use %p: it is empty in locales without AM/PM names (e.g. C).
    suffix = "AM" if moment.hour < 12 else "PM"
    fmt = "%I:%M:%S" if show_seconds else "%I:%M"
    return f"{moment.strftime(fmt).lstrip('0')} {suffix}"


def changed_keys(old, new):
    return [key for key in DEFAULT_CONFIG if old.get(key) != new.get(key)]


def estimate_clock_size(font_size, measure):
    """Window size that fits either time format at this font size.

    `measure(text) -> pixel width` is injected so this stays testable
    without a running application.
    """
    worst = max(measure("23:59:59"), measure("12:59:59 PM"))
    width = int(worst) + 48
    height = int(font_size) + 36
    return width, height


def clamp_position(x, y, width, height, avail_width, avail_height):
    """Clamp a custom (x, y) placement so the window fits the output."""
    max_x = max(0, avail_width - width)
    max_y = max(0, avail_height - height)
    return max(0, min(int(x), max_x)), max(0, min(int(y), max_y))


def absolute_position(cfg, width, height, avail_width, avail_height):
    """On-screen top-left position of the clock for the given config."""
    if cfg.get("position_mode") == "custom":
        return clamp_position(cfg["position_x"], cfg["position_y"],
                              width, height, avail_width, avail_height)
    sides = CORNER_QML[cfg["corner"]][1]
    margin = int(cfg["margin"])
    x = avail_width - margin - width if "right" in sides else margin
    y = avail_height - margin - height if "bottom" in sides else margin
    return clamp_position(x, y, width, height, avail_width, avail_height)


PULSE_SECONDS = 10.0
PULSE_PERIOD_SECONDS = 1.6


def pulse_factor(elapsed, duration=PULSE_SECONDS, period=PULSE_PERIOD_SECONDS):
    """0 at pulse start/end, 1 at each period peak (smooth sine)."""
    if elapsed < 0 or elapsed >= duration:
        return 0.0
    phase = 2 * math.pi * (elapsed / period) - math.pi / 2
    return 0.5 + 0.5 * math.sin(phase)


def effective_opacity(base, pulse):
    """Brightness during a pulse: oscillates from base up to full."""
    base = max(0.0, min(1.0, float(base)))
    pulse = max(0.0, min(1.0, float(pulse)))
    return base + (1.0 - base) * pulse


def pulse_text_color(pulse):
    """White text warming toward amber (255,191,64) at full pulse."""
    p = max(0.0, min(1.0, float(pulse)))
    return (255, int(round(255 - 64 * p)), int(round(255 - 191 * p)))


class ReminderScheduler:
    """Schedules periodic reminder pulses from a monotonic clock.

    Plain (Qt-free) so the timing logic is unit-testable with fake
    timestamps. The countdown resets when the interval changes.
    """

    def __init__(self, pulse_seconds=PULSE_SECONDS, period_seconds=PULSE_PERIOD_SECONDS):
        self.pulse_seconds = pulse_seconds
        self.period_seconds = period_seconds
        self._next_due = None
        self._pulse_start = None
        self._interval = None

    @property
    def pulsing(self):
        return self._pulse_start is not None

    def poll(self, now, enabled, interval_seconds):
        """Return pulse level 0..1 for time `now` (monotonic seconds)."""
        if not enabled or interval_seconds <= 0:
            self._pulse_start = None
            self._next_due = None
            self._interval = None
            return 0.0
        if self._interval != interval_seconds:
            self._interval = interval_seconds
            self._next_due = now + interval_seconds
            self._pulse_start = None
        if self._pulse_start is not None:
            if now < self._pulse_start + self.pulse_seconds:
                return pulse_factor(now - self._pulse_start,
                                    self.pulse_seconds, self.period_seconds)
            self._pulse_start = None
            due = self._next_due if self._next_due is not None else now + interval_seconds
            while due <= now:
                due += interval_seconds
            self._next_due = due
        if self._next_due is None:
            self._next_due = now + interval_seconds
            return 0.0
        if now >= self._next_due:
            self._pulse_start = now
            return 0.0
        return 0.0


def layer_shell_plugin_path():
    plugins = QLibraryInfo.path(QLibraryInfo.LibraryPath.PluginsPath)
    return Path(plugins) / "wayland-shell-integration" / "liblayer-shell.so"


def choose_backend(preference="auto", environ=None, plugin_exists=None):
    """Pick 'layer' (wlr-layer-shell) or 'x11' (XWayland keep-above)."""
    if preference in ("layer", "x11"):
        return preference
    environ = os.environ if environ is None else environ
    if plugin_exists is None:
        plugin_exists = lambda: layer_shell_plugin_path().exists()  # noqa: E731
    if environ.get("WAYLAND_DISPLAY") and plugin_exists():
        return "layer"
    return "x11"


# --------------------------------------------------------------------------
# Clock state shared by the QML and Widgets clocks
# --------------------------------------------------------------------------

class ClockState(QObject):
    timeTextChanged = Signal()
    opacityChanged = Signal()
    showBackgroundChanged = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._time_text = "--:--"
        self._opacity = DEFAULT_CONFIG["opacity_percent"] / 100.0
        self._pulse_level = 0.0
        self._show_background = DEFAULT_CONFIG["show_background"]
        # Mouse-drag state (layer backend). Dragging needs pointer
        # events, so it only works with click-through off.
        self._drag_start = (0, 0)
        self._drag_moved = False
        self._drag_offset_x = 0
        self._drag_offset_y = 0
        self._pending_dx = 0.0
        self._pending_dy = 0.0
        self._cfg_provider = None
        self._drag_bounds = None  # (avail_w, avail_h, width, height)
        self._config_path = None
        # Coalesce pointer-motion events to one visual update per
        # frame instead of applying (and notifying) on every event.
        self._drag_timer = QTimer(self)
        self._drag_timer.setSingleShot(True)
        self._drag_timer.setInterval(16)
        self._drag_timer.timeout.connect(self._apply_pending_drag)

    def get_time_text(self):
        return self._time_text

    def set_time_text(self, value):
        if value != self._time_text:
            self._time_text = value
            self.timeTextChanged.emit()

    timeText = Property(str, get_time_text, set_time_text, notify=timeTextChanged)

    def get_opacity(self):
        return self._opacity

    def set_opacity(self, value):
        value = max(0.0, min(1.0, float(value)))
        if value != self._opacity:
            self._opacity = value
            self.opacityChanged.emit()

    opacity = Property(float, get_opacity, set_opacity, notify=opacityChanged)

    pulseLevelChanged = Signal()

    def get_pulse_level(self):
        return self._pulse_level

    def set_pulse_level(self, value):
        value = max(0.0, min(1.0, float(value)))
        if value != self._pulse_level:
            self._pulse_level = value
            self.pulseLevelChanged.emit()

    pulseLevel = Property(float, get_pulse_level, set_pulse_level,
                          notify=pulseLevelChanged)

    def get_show_background(self):
        return self._show_background

    def set_show_background(self, value):
        value = bool(value)
        if value != self._show_background:
            self._show_background = value
            self.showBackgroundChanged.emit()

    showBackground = Property(bool, get_show_background, set_show_background,
                              notify=showBackgroundChanged)

    # --- drag support -------------------------------------------------
    # KWin does not reliably reposition an existing layer surface when
    # anchors/margins change at runtime (verified live), and updating
    # both margins and content offset double-applies the movement.
    # So during a drag only the pill content translates inside the
    # (stationary) surface as visual feedback, coalesced to one
    # update per frame; on release the saved coordinates recreate
    # the surface at the dropped position via the usual restart.
    dragOffsetXChanged = Signal()
    dragOffsetYChanged = Signal()

    def get_drag_offset_x(self):
        return self._drag_offset_x

    def set_drag_offset_x(self, value):
        value = int(round(value))
        if value != self._drag_offset_x:
            self._drag_offset_x = value
            self.dragOffsetXChanged.emit()

    dragOffsetX = Property(int, get_drag_offset_x, set_drag_offset_x,
                           notify=dragOffsetXChanged)

    def get_drag_offset_y(self):
        return self._drag_offset_y

    def set_drag_offset_y(self, value):
        value = int(round(value))
        if value != self._drag_offset_y:
            self._drag_offset_y = value
            self.dragOffsetYChanged.emit()

    dragOffsetY = Property(int, get_drag_offset_y, set_drag_offset_y,
                           notify=dragOffsetYChanged)

    def set_drag_context(self, cfg_provider, avail_width, avail_height,
                         width, height):
        """Wire drag handling to the live config and output geometry."""
        self._cfg_provider = cfg_provider
        self._drag_bounds = (avail_width, avail_height, width, height)

    @Slot()
    def dragStarted(self):
        if self._cfg_provider is None or self._drag_bounds is None:
            return
        avail_w, avail_h, width, height = self._drag_bounds
        self._drag_start = absolute_position(
            self._cfg_provider(), width, height, avail_w, avail_h)
        self._drag_moved = False
        self._pending_dx = 0.0
        self._pending_dy = 0.0

    @Slot(float, float)
    def dragMoved(self, dx, dy):
        if self._cfg_provider is None:
            return
        if not self._drag_moved and max(abs(dx), abs(dy)) <= 4:
            return  # treat as a click, not a drag
        self._drag_moved = True
        self._pending_dx = float(dx)
        self._pending_dy = float(dy)
        if not self._drag_timer.isActive():
            self._drag_timer.start()

    def _apply_pending_drag(self):
        self.set_drag_offset_x(self._pending_dx)
        self.set_drag_offset_y(self._pending_dy)

    @Slot()
    def dragEnded(self):
        if self._cfg_provider is None:
            return
        self._apply_pending_drag()
        self._drag_timer.stop()
        moved = self._drag_moved
        self._drag_moved = False
        self.set_drag_offset_x(0)
        self.set_drag_offset_y(0)
        if not moved:
            return
        x = self._drag_start[0] + self._pending_dx
        y = self._drag_start[1] + self._pending_dy
        if self._drag_bounds is not None:
            avail_w, avail_h, width, height = self._drag_bounds
            x, y = clamp_position(x, y, width, height, avail_w, avail_h)
        cfg = load_config(self._config_path)
        if (cfg.get("position_mode") == "custom"
                and cfg.get("position_x") == x
                and cfg.get("position_y") == y):
            return
        cfg["position_mode"] = "custom"
        cfg["position_x"] = int(round(x))
        cfg["position_y"] = int(round(y))
        # Saving triggers the structural-change restart, which
        # recreates the surface at the dropped position.
        save_config(cfg, self._config_path)


class RestartBudget:
    """Rolling-window bound on automatic clock restarts, with backoff.

    Separate from the immediate-crash counter in the supervisor: this
    bound also catches slow crashes (running longer than the fast-fail
    threshold before dying), which would otherwise respawn forever.
    """

    def __init__(self, max_restarts=10, window_seconds=3600):
        self.max_restarts = max_restarts
        self.window_seconds = window_seconds
        self._times = []

    def _prune(self, now):
        cutoff = now - self.window_seconds
        self._times = [t for t in self._times if t > cutoff]

    def allow(self, now):
        self._prune(now)
        return len(self._times) < self.max_restarts

    def record(self, now):
        self._prune(now)
        self._times.append(now)

    def reset(self):
        self._times.clear()

    def delay_for(self, now):
        """Backoff before the next restart: 2 s doubling to a 60 s cap."""
        recent = sum(1 for t in self._times if t > now - 60)
        return min(60, 2 * (2 ** min(recent, 5)))


def _stat_signature(path):
    try:
        st = Path(path).stat()
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size, st.st_ino)


class LiveConfig(QObject):
    """Polls the config file; distinguishes live vs. restart changes."""

    liveChanged = Signal()
    restartRequested = Signal()

    def __init__(self, initial, path=None, parent=None):
        super().__init__(parent)
        self.current = dict(initial)
        self._path = Path(path) if path else config_path()
        self._signature = _stat_signature(self._path)
        self._last_seen = dict(initial)
        self._restart_failures = 0
        self._next_restart_at = 0.0

    @Slot()
    def poll(self, now=None):
        # Stat-gate: re-parse only when the file actually changed
        # (atomic saves change inode/mtime, so this catches them).
        # Exception: a pending structural retry (current reverted
        # after a failed restart) must fall through even when the
        # file is unchanged, or the backoff retry could never fire.
        signature = _stat_signature(self._path)
        if signature == self._signature and self.current == self._last_seen:
            return
        self._signature = signature
        new = load_config(self._path)
        self._last_seen = dict(new)
        keys = changed_keys(self.current, new)
        if not keys:
            self._restart_failures = 0
            self._next_restart_at = 0.0
            return
        if not any(key in STRUCTURAL_KEYS for key in keys):
            self.current = new
            self.liveChanged.emit()
            return
        # Structural change: restart the process to apply it.
        if now is None:
            now = time.monotonic()
        if now < self._next_restart_at:
            return  # backing off after a failed restart; retry later
        old = self.current
        self.current = new
        self.restartRequested.emit()
        # A successful restart (execve) never returns here. If it
        # returned, the restart failed: count it, back off, and give
        # up after 3 attempts (accepting the new values as current so
        # the NEXT distinct change gets fresh attempts). Without this
        # bound the 1 s poll would retry execve forever.
        self._restart_failures += 1
        if self._restart_failures >= 3:
            print("overlay-clock: restart failed 3 times; giving up until "
                  "the configuration changes again", file=sys.stderr, flush=True)
            self._restart_failures = 0
            self._next_restart_at = 0.0
        else:
            self.current = old
            backoff = min(60, 2 ** (self._restart_failures - 1))
            self._next_restart_at = now + backoff


class PulseController(QObject):
    """Drives reminder pulses from the live config.

    `apply_pulse(effective_opacity, pulse_level)` is backend-specific
    (QML state vs X11 widget). The 1 Hz clock tick calls `tick()` to
    notice due reminders; during a pulse a 50 ms timer animates.
    """

    def __init__(self, live, apply_pulse, parent=None):
        super().__init__(parent)
        self._live = live
        self._apply = apply_pulse
        self._scheduler = ReminderScheduler()
        self._timer = QTimer(self)
        self._timer.setInterval(50)
        self._timer.timeout.connect(lambda: self._update())

    def tick(self):
        self._update()

    def _update(self, now=None):
        if now is None:
            now = time.monotonic()
        cfg = self._live.current
        pulse = self._scheduler.poll(
            now, cfg.get("reminders_enabled", False),
            cfg.get("reminder_minutes", 25) * 60)
        base = cfg["opacity_percent"] / 100.0
        self._apply(effective_opacity(base, pulse), pulse)
        if self._scheduler.pulsing:
            if not self._timer.isActive():
                self._timer.start()
        else:
            self._timer.stop()


_CLOCK_LOCK = None  # QLockFile held by clock mode, see main()


def _release_clock_lock():
    global _CLOCK_LOCK
    if _CLOCK_LOCK is not None:
        try:
            _CLOCK_LOCK.unlock()
        except Exception:  # noqa: BLE001 - best effort before execve
            pass
        _CLOCK_LOCK = None


def restart_self():
    print("overlay-clock: configuration change requires restart, restarting", flush=True)
    sys.stdout.flush()
    sys.stderr.flush()
    # The lock file descriptor survives execve, so the fresh main()
    # would see its own lock as held by a rival process and exit.
    # Release explicitly; the new process image re-acquires it.
    _release_clock_lock()
    try:
        os.execve(sys.executable, [sys.executable, os.path.abspath(__file__), *sys.argv[1:]], os.environ)
    except OSError as exc:
        # Returning (instead of raising into a Qt slot) lets
        # LiveConfig.poll revert and retry on the next tick.
        print(f"overlay-clock: restart failed: {exc}", file=sys.stderr, flush=True)


def _font_for(font_size):
    font = QFont("monospace")
    font.setPixelSize(int(font_size))
    font.setBold(True)
    return font


def _clock_background_alpha(opacity):
    """Background-pill alpha for a given clock opacity.

    The pill stays much darker than the white text even at the default
    50% opacity, where a proportional background would wash out over
    bright wallpapers (about 1.4:1 contrast, versus about 3.2:1 here
    for the large default text). Keep in sync with LAYER_QML_TEMPLATE.
    """
    return min(0.85, 0.30 + 0.80 * opacity)


def _window_size_for(cfg):
    metrics = QFontMetrics(_font_for(cfg["font_size"]))
    width, height = estimate_clock_size(
        cfg["font_size"], lambda text: metrics.horizontalAdvance(text))
    # Never request a surface larger than the output minus the margin:
    # an oversized font/margin combination would otherwise be clipped
    # or placed partly off-screen (screen changes restart us, above).
    screen = QGuiApplication.primaryScreen()
    if screen is not None:
        avail = screen.availableGeometry()
        margin = int(cfg["margin"])
        if avail.width() - margin > 0:
            width = min(width, avail.width() - margin)
        if avail.height() - margin > 0:
            height = min(height, avail.height() - margin)
    return width, height


def _next_tick_delay_ms(moment, show_seconds):
    """Milliseconds until the next displayed-value boundary.

    Aligned to wall-clock boundaries (next second, or next minute when
    seconds are hidden) instead of a fixed 4 Hz wakeup, so the idle
    clock process barely wakes the CPU.
    """
    if show_seconds:
        return max(1, 1000 - moment.microsecond // 1000)
    return max(1, (60 - moment.second) * 1000 - moment.microsecond // 1000)


def _start_clock_timers(live, on_tick, on_live):
    """Wire config polling and the time tick shared by both clock backends."""
    live.liveChanged.connect(on_live)
    live.restartRequested.connect(restart_self)

    def tick_and_reschedule():
        on_tick()
        tick_timer.start(_next_tick_delay_ms(datetime.now(),
                                             live.current["show_seconds"]))

    on_tick()
    tick_timer = QTimer(live)
    tick_timer.setSingleShot(True)
    tick_timer.timeout.connect(tick_and_reschedule)
    tick_timer.start(_next_tick_delay_ms(datetime.now(),
                                         live.current["show_seconds"]))

    poll_timer = QTimer(live)
    poll_timer.timeout.connect(live.poll)
    poll_timer.start(1000)

    # Output added/removed or resized: restart so placement and size
    # are recomputed for the new geometry (execve keeps the same PID,
    # so the supervisor's process handle stays valid).
    app = QGuiApplication.instance()
    if app is not None:
        app.screenAdded.connect(lambda *_args: restart_self())
        app.screenRemoved.connect(lambda *_args: restart_self())
        screen = app.primaryScreen()
        if screen is not None:
            screen.geometryChanged.connect(lambda *_args: restart_self())

    return tick_timer, poll_timer


# --------------------------------------------------------------------------
# Layer-shell clock (primary backend, QML)
# --------------------------------------------------------------------------

LAYER_QML_TEMPLATE = """
import QtQuick
import QtQuick.Window
import org.kde.layershell 1.0 as LayerShell

Window {
    id: root
    flags: __FLAGS__
    visible: true
    title: "Overlay Clock"
    color: "transparent"
    width: __WIDTH__
    height: __HEIGHT__

    LayerShell.Window.scope: "overlay-clock"
    LayerShell.Window.layer: LayerShell.Window.LayerOverlay
    LayerShell.Window.anchors: __ANCHORS__
__MARGINS__
    LayerShell.Window.exclusionZone: 0
    LayerShell.Window.keyboardInteractivity: LayerShell.Window.KeyboardInteractivityNone
    LayerShell.Window.activateOnShow: false

    Item {
        anchors.fill: parent
        transform: Translate {
            x: clock.dragOffsetX
            y: clock.dragOffsetY
        }

        Rectangle {
            anchors.fill: parent
            radius: 12
            visible: clock.showBackground
            color: Qt.rgba(0.05, 0.05, 0.08, Math.min(0.85, 0.30 + 0.80 * clock.opacity))
            border.color: Qt.rgba(1, 1, 1, 0.35 * clock.opacity)
            border.width: 1
        }

        Text {
            anchors.centerIn: parent
            text: clock.timeText
            color: Qt.rgba(1.0, 1.0 - 0.25 * clock.pulseLevel,
                           1.0 - 0.75 * clock.pulseLevel, clock.opacity)
            font.family: "monospace"
            font.pixelSize: __FONT_SIZE__
            font.bold: true
        }
    }

    MouseArea {
        anchors.fill: parent
        cursorShape: Qt.SizeAllCursor
        property real pressX: 0
        property real pressY: 0
        onPressed: (mouse) => { pressX = mouse.x; pressY = mouse.y; clock.dragStarted() }
        onPositionChanged: (mouse) => { if (pressed) clock.dragMoved(mouse.x - pressX, mouse.y - pressY) }
        onReleased: clock.dragEnded()
    }
}
"""


def _layer_qml(cfg):
    width, height = _window_size_for(cfg)
    if cfg.get("position_mode") == "custom":
        # Free placement: anchor top-left and use margins as the
        # absolute position, clamped so the surface fits the output.
        anchors_expr = "LayerShell.Window.AnchorTop | LayerShell.Window.AnchorLeft"
        x, y = cfg["position_x"], cfg["position_y"]
        screen = QGuiApplication.primaryScreen()
        if screen is not None:
            avail = screen.availableGeometry()
            x, y = clamp_position(x, y, width, height, avail.width(), avail.height())
        margins = {"top": y, "bottom": 0, "left": x, "right": 0}
    else:
        anchors_expr, sides = CORNER_QML[cfg["corner"]]
        margins = {side: (cfg["margin"] if side in sides else 0)
                   for side in ("top", "bottom", "left", "right")}
    margin_lines = "\n".join(
        f"    LayerShell.Window.margins.{side}: {margins[side]}"
        for side in ("top", "bottom", "left", "right")
    )
    flags = "Qt.FramelessWindowHint | Qt.WindowDoesNotAcceptFocus"
    if cfg["click_through"]:
        flags += " | Qt.WindowTransparentForInput"
    return (LAYER_QML_TEMPLATE
            .replace("__FLAGS__", flags)
            .replace("__ANCHORS__", anchors_expr)
            .replace("__MARGINS__", margin_lines)
            .replace("__WIDTH__", str(width))
            .replace("__HEIGHT__", str(height))
            .replace("__FONT_SIZE__", str(int(cfg["font_size"]))))


def run_clock_layer(cfg):
    app = QGuiApplication([sys.argv[0]])
    live = LiveConfig(cfg)
    state = ClockState()
    state.set_opacity(live.current["opacity_percent"] / 100.0)
    state.set_show_background(live.current["show_background"])
    screen = QGuiApplication.primaryScreen()
    if screen is not None:
        avail = screen.availableGeometry()
        win_w, win_h = _window_size_for(cfg)
        state.set_drag_context(lambda: live.current,
                               avail.width(), avail.height(), win_w, win_h)

    pulse = PulseController(
        live, lambda eff, level: (state.set_opacity(eff),
                                  state.set_pulse_level(level)))

    def tick():
        state.set_time_text(format_time(datetime.now(), live.current["use_24h"],
                                        live.current["show_seconds"]))
        pulse.tick()

    def apply_live():
        state.set_opacity(live.current["opacity_percent"] / 100.0)
        state.set_show_background(live.current["show_background"])
        tick()

    # Click-through is baked into the QML flags at startup; changes to
    # it are structural and restart the process (see LiveConfig.poll).
    _start_clock_timers(live, tick, apply_live)

    engine = QQmlApplicationEngine()
    engine.rootContext().setContextProperty("clock", state)

    def on_warnings(warnings):
        for warning in warnings:
            print(f"QML warning: {warning.toString()}", file=sys.stderr, flush=True)

    engine.warnings.connect(on_warnings)
    engine.loadData(_layer_qml(cfg).encode("utf-8"))
    if not engine.rootObjects():
        print("overlay-clock: failed to create QML window", file=sys.stderr, flush=True)
        return 2
    print("overlay-clock: layer-shell clock running", flush=True)
    return app.exec()


# --------------------------------------------------------------------------
# XWayland clock (fallback backend, Widgets)
# --------------------------------------------------------------------------

class X11Clock(QWidget):
    def __init__(self, cfg):
        super().__init__()
        self._cfg = dict(cfg)
        self._text = "--:--"
        self._pulse_opacity = None
        self._pulse_level = 0.0
        self._drag_offset = None
        self._drag_start = None
        self.on_position_changed = None  # callable(global_top_left) after a drag
        flags = Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint | Qt.WindowType.WindowDoesNotAcceptFocus
        if cfg["click_through"]:
            flags |= Qt.WindowType.WindowTransparentForInput
        self.setWindowFlags(flags)
        self.setWindowTitle("Overlay Clock")
        self.setAccessibleName("Overlay Clock")
        if not cfg["click_through"]:
            # This fallback window can be dragged (the anchored
            # layer-shell clock cannot); signal that with the cursor.
            self.setCursor(Qt.CursorShape.SizeAllCursor)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        width, height = _window_size_for(cfg)
        self.resize(width, height)
        self._place_at_corner()

    def _place_at_corner(self):
        screen = QGuiApplication.primaryScreen()
        if screen is None:
            return
        geo = screen.availableGeometry()
        if self._cfg.get("position_mode") == "custom":
            x = geo.left() + int(self._cfg["position_x"])
            y = geo.top() + int(self._cfg["position_y"])
        else:
            margin = int(self._cfg["margin"])
            sides = CORNER_QML[self._cfg["corner"]][1]
            x = geo.right() - self.width() - margin if "right" in sides else geo.left() + margin
            y = geo.bottom() - self.height() - margin if "bottom" in sides else geo.top() + margin
        # Clamp fully inside the available geometry (also when the
        # window is wider/taller than the output: pin to its origin).
        x = min(max(x, geo.left()), max(geo.left(), geo.right() - self.width() + 1))
        y = min(max(y, geo.top()), max(geo.top(), geo.bottom() - self.height() + 1))
        self.move(x, y)

    def set_live_config(self, cfg):
        self._cfg = dict(cfg)
        self.update()

    def set_pulse(self, effective_opacity, pulse_level):
        self._pulse_opacity = effective_opacity
        self._pulse_level = pulse_level
        self.update()

    def set_time_text(self, text):
        if text != self._text:
            self._text = text
            self.update()

    def paintEvent(self, event):  # noqa: N802 (Qt naming)
        opacity = (self._pulse_opacity if self._pulse_opacity is not None
                   else self._cfg["opacity_percent"] / 100.0)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = self.rect()
        if self._cfg["show_background"]:
            painter.setPen(QPen(QColor(255, 255, 255, int(255 * 0.35 * opacity))))
            painter.setBrush(QColor(13, 13, 20, int(255 * _clock_background_alpha(opacity))))
            painter.drawRoundedRect(1, 1, rect.width() - 2, rect.height() - 2, 12, 12)
        red, green, blue = pulse_text_color(self._pulse_level)
        painter.setPen(QColor(red, green, blue, int(255 * opacity)))
        painter.setFont(_font_for(self._cfg["font_size"]))
        painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, self._text)
        painter.end()

    def mousePressEvent(self, event):  # noqa: N802
        if not self._cfg["click_through"] and event.button() == Qt.MouseButton.LeftButton:
            self._drag_offset = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
            self._drag_start = self.frameGeometry().topLeft()
            event.accept()

    def mouseMoveEvent(self, event):  # noqa: N802
        if self._drag_offset is not None:
            self.move(event.globalPosition().toPoint() - self._drag_offset)
            event.accept()

    def mouseReleaseEvent(self, event):  # noqa: N802
        was_dragging = self._drag_offset is not None
        self._drag_offset = None
        # Persist a completed drag as custom coordinates; the runner
        # saves them and the config poll restarts us in place.
        if was_dragging and self.on_position_changed is not None:
            top_left = self.frameGeometry().topLeft()
            if top_left != self._drag_start:
                self.on_position_changed(top_left)
        self._drag_start = None
        super().mouseReleaseEvent(event)


def run_clock_x11(cfg):
    app = QApplication([sys.argv[0]])
    live = LiveConfig(cfg)
    widget = X11Clock(cfg)

    def persist_dragged_position(global_top_left):
        screen = QGuiApplication.primaryScreen()
        origin = screen.availableGeometry().topLeft() if screen is not None else global_top_left
        dragged = load_config()
        dragged["position_mode"] = "custom"
        dragged["position_x"] = max(0, global_top_left.x() - origin.x())
        dragged["position_y"] = max(0, global_top_left.y() - origin.y())
        save_config(dragged)

    widget.on_position_changed = persist_dragged_position

    pulse = PulseController(live, widget.set_pulse)

    def tick():
        widget.set_time_text(format_time(datetime.now(), live.current["use_24h"],
                                         live.current["show_seconds"]))
        pulse.tick()

    def apply_live():
        widget.set_live_config(live.current)
        tick()

    _start_clock_timers(live, tick, apply_live)
    widget.show()

    print("overlay-clock: XWayland keep-above clock running", flush=True)
    return app.exec()


# --------------------------------------------------------------------------
# Settings dialog (normal window, separate process from the layer clock)
# --------------------------------------------------------------------------

class SettingsDialog(QWidget):
    def __init__(self, parent=None, path=None):
        super().__init__(parent)
        self.setWindowTitle("Overlay Clock Settings")
        self.setWindowIcon(QIcon.fromTheme("clock"))
        self._path = Path(path) if path else None
        self._cfg = load_config(self._path)

        self.opacity_slider = QSlider(Qt.Orientation.Horizontal)
        self.opacity_slider.setRange(10, 100)
        self.opacity_slider.setAccessibleName("Opacity")
        self.opacity_slider.setAccessibleDescription(
            "10 percent is faintest, 100 percent is fully opaque")
        self.opacity_slider.setToolTip(
            "Clock opacity: 10% faintest, 100% fully opaque")
        self.opacity_label = QLabel()
        # Reserve the widest value's width so dragging the slider does
        # not make the row (and dialog) jump between "10 %" and "100 %".
        self.opacity_label.setMinimumWidth(
            self.opacity_label.fontMetrics().horizontalAdvance("100 %") + 4)
        self.opacity_label.setAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.corner_box = QComboBox()
        self.corner_box.addItems([corner.replace("-", " ").title() for corner in CORNERS])
        self.corner_box.setAccessibleName("Screen corner")
        self.position_box = QComboBox()
        self.position_box.addItems(["Corner", "Custom (X/Y)"])
        self.position_box.setAccessibleName("Position mode")
        self.position_box.setAccessibleDescription(
            "Corner anchors to a screen corner; Custom places the clock "
            "at exact X/Y coordinates from the screen top-left")
        self.pos_x_spin = QSpinBox()
        self.pos_x_spin.setRange(0, 10000)
        self.pos_x_spin.setSuffix(" px")
        self.pos_x_spin.setAccessibleName("X position")
        self.pos_x_spin.setKeyboardTracking(False)
        self.pos_y_spin = QSpinBox()
        self.pos_y_spin.setRange(0, 10000)
        self.pos_y_spin.setSuffix(" px")
        self.pos_y_spin.setAccessibleName("Y position")
        self.pos_y_spin.setKeyboardTracking(False)
        self.margin_spin = QSpinBox()
        self.margin_spin.setRange(0, 500)
        self.margin_spin.setSuffix(" px")
        self.margin_spin.setAccessibleName("Margin from edge")
        # Commit typed values on Enter/focus-out only: applying on every
        # keystroke would restart the clock for each intermediate digit.
        # Stepper buttons and programmatic changes still apply at once.
        self.margin_spin.setKeyboardTracking(False)
        self.font_spin = QSpinBox()
        self.font_spin.setRange(12, 200)
        self.font_spin.setSuffix(" px")
        self.font_spin.setAccessibleName("Font size")
        self.font_spin.setKeyboardTracking(False)
        self.use24_box = QCheckBox("24-&hour format")
        self.seconds_box = QCheckBox("Show s&econds")
        self.click_box = QCheckBox("&Click-through (mouse clicks pass through the clock)")
        self.background_box = QCheckBox("Show &background frame")
        self.reminder_box = QCheckBox("Pulse &reminders every")
        self.reminder_spin = QSpinBox()
        self.reminder_spin.setRange(1, 240)
        self.reminder_spin.setSuffix(" min")
        self.reminder_spin.setAccessibleName("Reminder interval")
        self.reminder_spin.setKeyboardTracking(False)

        # Explicit labels (instead of addRow text) so each label's buddy
        # is the field itself - notably the slider, not its row container -
        # giving correct accessible names and Alt+letter mnemonics.
        opacity_text = QLabel("&Opacity")
        opacity_text.setBuddy(self.opacity_slider)
        position_text = QLabel("&Position")
        position_text.setBuddy(self.position_box)
        corner_text = QLabel("&Screen corner")
        corner_text.setBuddy(self.corner_box)
        margin_text = QLabel("&Margin from edge")
        margin_text.setBuddy(self.margin_spin)
        pos_x_text = QLabel("&X position")
        pos_x_text.setBuddy(self.pos_x_spin)
        pos_y_text = QLabel("&Y position")
        pos_y_text.setBuddy(self.pos_y_spin)
        font_text = QLabel("&Font size")
        font_text.setBuddy(self.font_spin)
        interval_text = QLabel("&Interval")
        interval_text.setBuddy(self.reminder_spin)
        self._corner_label = corner_text
        self._margin_label = margin_text
        self._pos_x_label = pos_x_text
        self._pos_y_label = pos_y_text

        form = QFormLayout()
        form.addRow(opacity_text, self._opacity_row())
        form.addRow(position_text, self.position_box)
        form.addRow(corner_text, self.corner_box)
        form.addRow(margin_text, self.margin_spin)
        form.addRow(pos_x_text, self.pos_x_spin)
        form.addRow(pos_y_text, self.pos_y_spin)
        form.addRow(font_text, self.font_spin)
        form.addRow(self.use24_box)
        form.addRow(self.seconds_box)
        form.addRow(self.click_box)
        form.addRow(self.background_box)
        form.addRow(self.reminder_box)
        form.addRow(interval_text, self.reminder_spin)

        note = QLabel("Settings save automatically as you change them. "
                      "Opacity and format apply immediately. "
                      "Position, corner, margin, font size and click-through "
                      "restart the overlay automatically. "
                      "Pulse reminders brighten the clock for a few "
                      "seconds at your interval.")
        note.setWordWrap(True)

        # One-line status for save feedback; reserve its height up front
        # so the dialog does not resize when a message appears.
        self.status_label = QLabel("")
        self.status_label.setMinimumHeight(
            self.status_label.fontMetrics().lineSpacing())

        close_button = QPushButton("Close")
        close_button.clicked.connect(self.close)
        button_row = QHBoxLayout()
        button_row.addStretch()
        button_row.addWidget(close_button)

        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(note)
        layout.addWidget(self.status_label)
        layout.addLayout(button_row)

        tab_chain = [self.opacity_slider, self.position_box, self.corner_box,
                     self.margin_spin, self.pos_x_spin, self.pos_y_spin,
                     self.font_spin, self.use24_box, self.seconds_box,
                     self.click_box, self.background_box, self.reminder_box,
                     self.reminder_spin, close_button]
        for first, second in zip(tab_chain, tab_chain[1:]):
            self.setTabOrder(first, second)

        # Debounce saves: a slider drag or stepper run would otherwise
        # rewrite the config (with fsync) on every intermediate step,
        # and structural steps would restart the clock repeatedly.
        self._pending = {}
        self._save_timer = QTimer(self)
        self._save_timer.setSingleShot(True)
        self._save_timer.setInterval(200)
        self._save_timer.timeout.connect(self._flush_pending)

        self._wire_signals()
        self.refresh()

    def _opacity_row(self):
        row = QWidget()
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.opacity_slider, 1)
        layout.addWidget(self.opacity_label)
        return row

    def _wire_signals(self):
        self.opacity_slider.valueChanged.connect(
            lambda v: self._apply("opacity_percent", v))
        self.position_box.currentIndexChanged.connect(self._position_mode_changed)
        self.corner_box.currentIndexChanged.connect(
            lambda i: self._apply("corner", CORNERS[i]))
        self.margin_spin.valueChanged.connect(
            lambda v: self._apply("margin", v))
        self.pos_x_spin.valueChanged.connect(
            lambda v: self._apply("position_x", v))
        self.pos_y_spin.valueChanged.connect(
            lambda v: self._apply("position_y", v))
        self.font_spin.valueChanged.connect(
            lambda v: self._apply("font_size", v))
        self.use24_box.toggled.connect(lambda on: self._apply("use_24h", on))
        self.seconds_box.toggled.connect(lambda on: self._apply("show_seconds", on))
        self.click_box.toggled.connect(lambda on: self._apply("click_through", on))
        self.background_box.toggled.connect(
            lambda on: self._apply("show_background", on))
        self.reminder_box.toggled.connect(self._reminder_toggled)
        self.reminder_spin.valueChanged.connect(
            lambda v: self._apply("reminder_minutes", v))

    def _reminder_toggled(self, on):
        self.reminder_spin.setEnabled(on)
        self._apply("reminders_enabled", on)

    def _position_mode_changed(self, index):
        mode = POSITION_MODES[index]
        self._update_position_enabled(mode)
        self._apply("position_mode", mode)

    def _update_position_enabled(self, mode):
        custom = mode == "custom"
        self.corner_box.setEnabled(not custom)
        self.margin_spin.setEnabled(not custom)
        self._corner_label.setEnabled(not custom)
        self._margin_label.setEnabled(not custom)
        self.pos_x_spin.setEnabled(custom)
        self.pos_y_spin.setEnabled(custom)
        self._pos_x_label.setEnabled(custom)
        self._pos_y_label.setEnabled(custom)

    def _apply(self, key, value):
        # Queue the change; _flush_pending persists it after a short
        # debounce so rapid intermediate values coalesce into one save.
        # The opacity readout updates immediately for drag feedback.
        self._pending[key] = value
        if key == "opacity_percent":
            self.opacity_label.setText(f"{value} %")
        self._save_timer.start()

    def _flush_pending(self):
        if not self._pending:
            return
        pending = self._pending
        self._pending = {}
        # Re-read first: another dialog (tray or standalone) may have
        # saved different keys since this dialog was shown. Saving our
        # stale snapshot wholesale would silently revert theirs.
        self._cfg = load_config(self._path)
        self._cfg.update(pending)
        try:
            self._cfg = save_config(self._cfg, self._path)
        except OSError:
            # Never leave the dialog showing a value that was not saved.
            self.refresh()
            self.status_label.setText(
                "Could not save settings - reverted to saved values.")
            return
        if any(key in STRUCTURAL_KEYS for key in pending):
            self.status_label.setText("Saved. Overlay will restart to apply this.")
        else:
            self.status_label.setText("")

    def closeEvent(self, event):  # noqa: N802 (Qt naming)
        # Persist a change made just before closing instead of losing
        # it to the debounce window.
        self._flush_pending()
        super().closeEvent(event)

    def refresh(self):
        """Re-read config from disk without triggering write-back signals."""
        self._cfg = load_config(self._path)
        widgets = [self.opacity_slider, self.position_box, self.corner_box,
                   self.margin_spin, self.pos_x_spin, self.pos_y_spin,
                   self.font_spin, self.use24_box, self.seconds_box,
                   self.click_box, self.background_box, self.reminder_box,
                   self.reminder_spin]
        for widget in widgets:
            widget.blockSignals(True)
        try:
            self.opacity_slider.setValue(self._cfg["opacity_percent"])
            self.opacity_label.setText(f'{self._cfg["opacity_percent"]} %')
            self.position_box.setCurrentIndex(
                POSITION_MODES.index(self._cfg["position_mode"]))
            self.corner_box.setCurrentIndex(CORNERS.index(self._cfg["corner"]))
            self.margin_spin.setValue(self._cfg["margin"])
            self.pos_x_spin.setValue(self._cfg["position_x"])
            self.pos_y_spin.setValue(self._cfg["position_y"])
            self.font_spin.setValue(self._cfg["font_size"])
            self.use24_box.setChecked(self._cfg["use_24h"])
            self.seconds_box.setChecked(self._cfg["show_seconds"])
            self.click_box.setChecked(self._cfg["click_through"])
            self.background_box.setChecked(self._cfg["show_background"])
            self.reminder_box.setChecked(self._cfg["reminders_enabled"])
            self.reminder_spin.setValue(self._cfg["reminder_minutes"])
        finally:
            for widget in widgets:
                widget.blockSignals(False)
        self._update_position_enabled(self._cfg["position_mode"])
        self.reminder_spin.setEnabled(self._cfg["reminders_enabled"])
        self.status_label.setText("")

    def keyPressEvent(self, event):  # noqa: N802 (Qt naming)
        # A plain QWidget does not close on Esc like a QDialog does.
        # Unhandled Esc presses propagate here from the focused control
        # (a spin box's uncommitted typed text is simply discarded,
        # since typed values only save on Enter/focus-out).
        if event.key() == Qt.Key.Key_Escape:
            self.close()
            event.accept()
            return
        super().keyPressEvent(event)

    def showEvent(self, event):  # noqa: N802
        self.refresh()
        super().showEvent(event)


def run_settings():
    app = QApplication([sys.argv[0]])
    app.setApplicationName("Overlay Clock")
    app.setDesktopFileName("overlayclock")
    dialog = SettingsDialog()
    dialog.show()
    return app.exec()


# --------------------------------------------------------------------------
# Supervisor: tray icon + settings + clock child process
# --------------------------------------------------------------------------

def run_supervisor(backend):
    backend = choose_backend(backend)
    app = QApplication([sys.argv[0]])
    app.setApplicationName("Overlay Clock")
    app.setDesktopFileName("overlayclock")

    config_dir().mkdir(parents=True, exist_ok=True)
    lock = QLockFile(str(config_dir() / "overlayclock.lock"))
    if not lock.tryLock(100):
        QMessageBox.warning(None, "Overlay Clock",
                            "Overlay Clock is already running (see the tray icon).")
        return 1

    state = {"stopping": False, "restarting": False, "failures": 0,
             "started_at": None, "budget": RestartBudget()}
    proc = QProcess(app)
    proc.setProcessChannelMode(QProcess.ProcessChannelMode.ForwardedChannels)

    def start_clock():
        env = QProcessEnvironment.systemEnvironment()
        if backend == "layer":
            env.insert("QT_WAYLAND_SHELL_INTEGRATION", "layer-shell")
            env.remove("QT_QPA_PLATFORM")
        else:
            env.insert("QT_QPA_PLATFORM", "xcb")
            env.remove("QT_WAYLAND_SHELL_INTEGRATION")
        proc.setProcessEnvironment(env)
        proc.setProgram(sys.executable)
        proc.setArguments([os.path.abspath(__file__), "clock", "--backend", backend])
        state["started_at"] = time.monotonic()
        proc.start()
        print(f"overlay-clock: clock child started (backend={backend}, pid={proc.processId()})",
              flush=True)

    def on_clock_finished(exit_code, exit_status):
        if state["stopping"]:
            return
        if state["restarting"]:
            state["restarting"] = False
            start_clock()
            return
        # Bounded restart: a child that keeps dying immediately (e.g.
        # layer-shell plugin missing) must not respawn forever.
        runtime = time.monotonic() - (state["started_at"] or time.monotonic())
        if runtime < 5:
            state["failures"] += 1
        else:
            state["failures"] = 0
        if state["failures"] >= 3:
            print("overlay-clock: clock child failed to start 3 times in a row; "
                  "not restarting. Use the tray Restart action after fixing "
                  "the problem (see README Troubleshooting).",
                  file=sys.stderr, flush=True)
            tray.showMessage("Overlay Clock",
                             "The clock overlay failed to start. "
                             "See README Troubleshooting.",
                             QSystemTrayIcon.MessageIcon.Critical, 10000)
            return
        # Slow crashes reset the fast-failure counter above, so bound
        # them too: at most 10 automatic restarts per hour, with
        # exponential backoff (2 s doubling to 60 s).
        now = time.monotonic()
        budget = state["budget"]
        if not budget.allow(now):
            print("overlay-clock: restart budget exhausted (10 restarts/hour); "
                  "not restarting. Use the tray Restart action after fixing "
                  "the problem (see README Troubleshooting).",
                  file=sys.stderr, flush=True)
            tray.showMessage("Overlay Clock",
                             "The clock overlay keeps exiting and was stopped. "
                             "Use Restart overlay from the tray after fixing "
                             "the problem (see README Troubleshooting).",
                             QSystemTrayIcon.MessageIcon.Critical, 10000)
            return
        delay = budget.delay_for(now)
        budget.record(now)
        print(f"overlay-clock: clock child exited (code={exit_code}), "
              f"restarting in {delay:g} s", file=sys.stderr, flush=True)
        QTimer.singleShot(int(delay * 1000), start_clock)

    proc.finished.connect(on_clock_finished)

    dialog_holder = {}

    def show_settings():
        dialog = dialog_holder.get("dialog")
        if dialog is None:
            dialog = SettingsDialog()
            dialog_holder["dialog"] = dialog
        dialog.refresh()
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()

    def restart_clock():
        state["failures"] = 0
        state["budget"].reset()  # manual restart is user intent: fresh budget
        if proc.state() == QProcess.ProcessState.NotRunning:
            start_clock()
            return
        state["restarting"] = True
        proc.terminate()

        def escalate():
            # Child ignored SIGTERM: kill it so the finished handler
            # (with restarting still set) starts a fresh clock.
            if state["restarting"] and proc.state() != QProcess.ProcessState.NotRunning:
                proc.kill()

        QTimer.singleShot(3000, escalate)

    def stop_child():
        state["stopping"] = True
        if proc.state() != QProcess.ProcessState.NotRunning:
            proc.terminate()
            if not proc.waitForFinished(3000):
                proc.kill()
                proc.waitForFinished(2000)

    def quit_app():
        stop_child()
        app.quit()

    tray = QSystemTrayIcon(app)
    for icon_name in ("clock", "preferences-desktop-clock", "dialog-clock"):
        icon = QIcon.fromTheme(icon_name)
        if not icon.isNull():
            tray.setIcon(icon)
            break
    tray.setToolTip("Overlay Clock\n"
                    "Double-click for Settings, right-click for menu")
    menu = QMenu()
    settings_action = menu.addAction("&Settings...", show_settings)
    settings_action.setIcon(QIcon.fromTheme("configure"))
    restart_action = menu.addAction("&Restart overlay", restart_clock)
    restart_action.setIcon(QIcon.fromTheme("view-refresh"))
    menu.addSeparator()
    quit_action = menu.addAction("&Quit")
    quit_action.setIcon(QIcon.fromTheme("application-exit"))
    quit_action.triggered.connect(quit_app)
    tray.setContextMenu(menu)
    tray.activated.connect(
        lambda reason: show_settings()
        if reason == QSystemTrayIcon.ActivationReason.DoubleClick else None)
    if tray.isSystemTrayAvailable():
        # The tray app must outlive the Settings dialog: closing the
        # dialog must not quit the supervisor while the tray icon lives.
        app.setQuitOnLastWindowClosed(False)
        tray.show()
    else:
        print("overlay-clock: system tray unavailable; opening Settings directly. "
              "Quit with: pkill -f overlay_clock.py run", file=sys.stderr, flush=True)
        show_settings()

    app.aboutToQuit.connect(stop_child)

    start_clock()
    print("overlay-clock: supervisor running", flush=True)
    return app.exec()


# --------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------

def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="overlay-clock",
        description="Time-only transparent overlay clock for KDE Wayland.")
    parser.add_argument("mode", nargs="?", default="run",
                        choices=["run", "clock", "settings"],
                        help="run (default): tray + settings + clock; "
                             "clock: overlay only; settings: dialog only")
    parser.add_argument("--backend", default="auto", choices=["auto", "layer", "x11"],
                        help="clock backend (default: auto-detect)")
    args = parser.parse_args(argv)

    if args.mode in ("run", "settings"):
        # Normal xdg-shell windows: never inherit the layer-shell env.
        os.environ.pop("QT_WAYLAND_SHELL_INTEGRATION", None)
        os.environ.pop("QT_QPA_PLATFORM", None)
        if args.mode == "settings":
            return run_settings()
        return run_supervisor(args.backend)

    # clock mode: one clock process at a time (separate lock from the
    # supervisor's, since the supervisor spawns this process). The
    # lock object lives in this frame for the process lifetime; an
    # execve restart releases it and the fresh main() re-acquires it.
    config_dir().mkdir(parents=True, exist_ok=True)
    global _CLOCK_LOCK
    _CLOCK_LOCK = QLockFile(str(config_dir() / "overlayclock-clock.lock"))
    if not _CLOCK_LOCK.tryLock(100):
        print("overlay-clock: a clock process is already running",
              file=sys.stderr, flush=True)
        return 1
    backend = choose_backend(args.backend)
    if backend == "layer":
        os.environ["QT_WAYLAND_SHELL_INTEGRATION"] = "layer-shell"
        os.environ.pop("QT_QPA_PLATFORM", None)
        return run_clock_layer(load_config())
    os.environ["QT_QPA_PLATFORM"] = "xcb"
    os.environ.pop("QT_WAYLAND_SHELL_INTEGRATION", None)
    return run_clock_x11(load_config())


if __name__ == "__main__":
    sys.exit(main())
