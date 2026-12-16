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
STRUCTURAL_KEYS = ("corner", "margin", "font_size", "click_through")

DEFAULT_CONFIG = {
    "opacity_percent": 50,
    "corner": "top-right",
    "margin": 12,
    "font_size": 42,
    "use_24h": True,
    "show_seconds": True,
    "click_through": False,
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
    cfg["margin"] = _clamp_int(raw.get("margin", cfg["margin"]), 0, 500, DEFAULT_CONFIG["margin"])
    cfg["font_size"] = _clamp_int(raw.get("font_size", cfg["font_size"]), 12, 200, DEFAULT_CONFIG["font_size"])
    for key in ("use_24h", "show_seconds", "click_through"):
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
    tmp_path = path.with_name(path.name + ".tmp")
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

    def __init__(self, parent=None):
        super().__init__(parent)
        self._time_text = "--:--"
        self._opacity = DEFAULT_CONFIG["opacity_percent"] / 100.0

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


class LiveConfig(QObject):
    """Polls the config file; distinguishes live vs. restart changes."""

    liveChanged = Signal()
    restartRequested = Signal()

    def __init__(self, initial, path=None, parent=None):
        super().__init__(parent)
        self.current = dict(initial)
        self._path = Path(path) if path else config_path()

    @Slot()
    def poll(self):
        new = load_config(self._path)
        keys = changed_keys(self.current, new)
        if not keys:
            return
        old = self.current
        self.current = new
        if any(key in STRUCTURAL_KEYS for key in keys):
            self.restartRequested.emit()
            # A successful restart (execve) never returns here. If it
            # returned, the restart failed, so revert: the next poll
            # will notice the same difference and retry.
            self.current = old
        else:
            self.liveChanged.emit()


def restart_self():
    print("overlay-clock: configuration change requires restart, restarting", flush=True)
    sys.stdout.flush()
    sys.stderr.flush()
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


def _window_size_for(cfg):
    metrics = QFontMetrics(_font_for(cfg["font_size"]))
    return estimate_clock_size(cfg["font_size"], lambda text: metrics.horizontalAdvance(text))


def _start_clock_timers(live, on_tick, on_live):
    """Wire config polling and the time tick shared by both clock backends."""
    live.liveChanged.connect(on_live)
    live.restartRequested.connect(restart_self)
    on_tick()
    tick_timer = QTimer(live)
    tick_timer.timeout.connect(on_tick)
    tick_timer.start(250)
    poll_timer = QTimer(live)
    poll_timer.timeout.connect(live.poll)
    poll_timer.start(1000)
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

    Rectangle {
        anchors.fill: parent
        radius: 12
        color: Qt.rgba(0.05, 0.05, 0.08, 0.55 * clock.opacity)
        border.color: Qt.rgba(1, 1, 1, 0.35 * clock.opacity)
        border.width: 1

        Text {
            anchors.centerIn: parent
            text: clock.timeText
            color: Qt.rgba(1, 1, 1, clock.opacity)
            font.family: "monospace"
            font.pixelSize: __FONT_SIZE__
            font.bold: true
        }
    }
}
"""


def _layer_qml(cfg):
    anchors_expr, sides = CORNER_QML[cfg["corner"]]
    margin_lines = "\n".join(
        f"    LayerShell.Window.margins.{side}: {cfg['margin'] if side in sides else 0}"
        for side in ("top", "bottom", "left", "right")
    )
    flags = "Qt.FramelessWindowHint | Qt.WindowDoesNotAcceptFocus"
    if cfg["click_through"]:
        flags += " | Qt.WindowTransparentForInput"
    width, height = _window_size_for(cfg)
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

    def tick():
        state.set_time_text(format_time(datetime.now(), live.current["use_24h"],
                                        live.current["show_seconds"]))

    def apply_live():
        state.set_opacity(live.current["opacity_percent"] / 100.0)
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
        self._drag_offset = None
        flags = Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint | Qt.WindowType.WindowDoesNotAcceptFocus
        if cfg["click_through"]:
            flags |= Qt.WindowType.WindowTransparentForInput
        self.setWindowFlags(flags)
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
        margin = int(self._cfg["margin"])
        sides = CORNER_QML[self._cfg["corner"]][1]
        x = geo.right() - self.width() - margin if "right" in sides else geo.left() + margin
        y = geo.bottom() - self.height() - margin if "bottom" in sides else geo.top() + margin
        self.move(x, y)

    def set_live_config(self, cfg):
        self._cfg = dict(cfg)
        self.update()

    def set_time_text(self, text):
        if text != self._text:
            self._text = text
            self.update()

    def paintEvent(self, event):  # noqa: N802 (Qt naming)
        opacity = self._cfg["opacity_percent"] / 100.0
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = self.rect()
        painter.setPen(QPen(QColor(255, 255, 255, int(255 * 0.35 * opacity))))
        painter.setBrush(QColor(13, 13, 20, int(255 * 0.55 * opacity)))
        painter.drawRoundedRect(1, 1, rect.width() - 2, rect.height() - 2, 12, 12)
        painter.setPen(QColor(255, 255, 255, int(255 * opacity)))
        painter.setFont(_font_for(self._cfg["font_size"]))
        painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, self._text)
        painter.end()

    def mousePressEvent(self, event):  # noqa: N802
        if not self._cfg["click_through"] and event.button() == Qt.MouseButton.LeftButton:
            self._drag_offset = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
            event.accept()

    def mouseMoveEvent(self, event):  # noqa: N802
        if self._drag_offset is not None:
            self.move(event.globalPosition().toPoint() - self._drag_offset)
            event.accept()

    def mouseReleaseEvent(self, event):  # noqa: N802
        self._drag_offset = None
        super().mouseReleaseEvent(event)


def run_clock_x11(cfg):
    app = QApplication([sys.argv[0]])
    live = LiveConfig(cfg)
    widget = X11Clock(cfg)

    def tick():
        widget.set_time_text(format_time(datetime.now(), live.current["use_24h"],
                                         live.current["show_seconds"]))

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
        self.opacity_label = QLabel()
        self.corner_box = QComboBox()
        self.corner_box.addItems([corner.replace("-", " ").title() for corner in CORNERS])
        self.margin_spin = QSpinBox()
        self.margin_spin.setRange(0, 500)
        self.margin_spin.setSuffix(" px")
        self.font_spin = QSpinBox()
        self.font_spin.setRange(12, 200)
        self.font_spin.setSuffix(" px")
        self.use24_box = QCheckBox("24-hour format")
        self.seconds_box = QCheckBox("Show seconds")
        self.click_box = QCheckBox("Click-through (mouse clicks pass through the clock)")

        form = QFormLayout()
        form.addRow("Transparency", self._opacity_row())
        form.addRow("Screen corner", self.corner_box)
        form.addRow("Margin from edge", self.margin_spin)
        form.addRow("Font size", self.font_spin)
        form.addRow(self.use24_box)
        form.addRow(self.seconds_box)
        form.addRow(self.click_box)

        note = QLabel("Transparency and format apply immediately. "
                      "Corner, margin, font size and click-through restart "
                      "the overlay automatically.")
        note.setWordWrap(True)

        close_button = QPushButton("Close")
        close_button.clicked.connect(self.close)
        button_row = QHBoxLayout()
        button_row.addStretch()
        button_row.addWidget(close_button)

        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(note)
        layout.addLayout(button_row)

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
        self.corner_box.currentIndexChanged.connect(
            lambda i: self._apply("corner", CORNERS[i]))
        self.margin_spin.valueChanged.connect(
            lambda v: self._apply("margin", v))
        self.font_spin.valueChanged.connect(
            lambda v: self._apply("font_size", v))
        self.use24_box.toggled.connect(lambda on: self._apply("use_24h", on))
        self.seconds_box.toggled.connect(lambda on: self._apply("show_seconds", on))
        self.click_box.toggled.connect(lambda on: self._apply("click_through", on))

    def _apply(self, key, value):
        # Re-read first: another dialog (tray or standalone) may have
        # saved different keys since this dialog was shown. Saving our
        # stale snapshot wholesale would silently revert theirs.
        self._cfg = load_config(self._path)
        self._cfg[key] = value
        self._cfg = save_config(self._cfg, self._path)
        if key == "opacity_percent":
            self.opacity_label.setText(f"{value} %")

    def refresh(self):
        """Re-read config from disk without triggering write-back signals."""
        self._cfg = load_config(self._path)
        widgets = [self.opacity_slider, self.corner_box, self.margin_spin,
                   self.font_spin, self.use24_box, self.seconds_box, self.click_box]
        for widget in widgets:
            widget.blockSignals(True)
        try:
            self.opacity_slider.setValue(self._cfg["opacity_percent"])
            self.opacity_label.setText(f'{self._cfg["opacity_percent"]} %')
            self.corner_box.setCurrentIndex(CORNERS.index(self._cfg["corner"]))
            self.margin_spin.setValue(self._cfg["margin"])
            self.font_spin.setValue(self._cfg["font_size"])
            self.use24_box.setChecked(self._cfg["use_24h"])
            self.seconds_box.setChecked(self._cfg["show_seconds"])
            self.click_box.setChecked(self._cfg["click_through"])
        finally:
            for widget in widgets:
                widget.blockSignals(False)

    def showEvent(self, event):  # noqa: N802
        self.refresh()
        super().showEvent(event)


def run_settings():
    app = QApplication([sys.argv[0]])
    dialog = SettingsDialog()
    dialog.show()
    return app.exec()


# --------------------------------------------------------------------------
# Supervisor: tray icon + settings + clock child process
# --------------------------------------------------------------------------

def run_supervisor(backend):
    backend = choose_backend(backend)
    app = QApplication([sys.argv[0]])

    config_dir().mkdir(parents=True, exist_ok=True)
    lock = QLockFile(str(config_dir() / "overlayclock.lock"))
    if not lock.tryLock(100):
        QMessageBox.warning(None, "Overlay Clock",
                            "Overlay Clock is already running (see the tray icon).")
        return 1

    state = {"stopping": False, "restarting": False, "failures": 0, "started_at": None}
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
        print(f"overlay-clock: clock child exited (code={exit_code}), "
              "restarting in 2 s", file=sys.stderr, flush=True)
        QTimer.singleShot(2000, start_clock)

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
    tray.setToolTip("Overlay Clock")
    menu = QMenu()
    menu.addAction("Settings...", show_settings)
    menu.addAction("Restart overlay", restart_clock)
    menu.addSeparator()
    quit_action = menu.addAction("Quit")
    quit_action.triggered.connect(quit_app)
    tray.setContextMenu(menu)
    tray.activated.connect(
        lambda reason: show_settings()
        if reason == QSystemTrayIcon.ActivationReason.DoubleClick else None)
    if tray.isSystemTrayAvailable():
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

    # clock mode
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
