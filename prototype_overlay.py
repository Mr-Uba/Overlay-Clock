#!/usr/bin/env python3
"""PROTOTYPE, throwaway. Do not ship this file as the app.

Question being answered: does a PySide6/QML window using KDE's
wlr-layer-shell integration (org.kde.layershell attached properties)
actually appear in the Overlay layer on KWin 6.8 (Fedora 45), stay
visible above other windows, and honour per-pixel alpha?

Run it with:
    QT_WAYLAND_SHELL_INTEGRATION=layer-shell python3 prototype_overlay.py
    QT_WAYLAND_SHELL_INTEGRATION=layer-shell python3 prototype_overlay.py --opacity 0.25
    QT_WAYLAND_SHELL_INTEGRATION=layer-shell python3 prototype_overlay.py --opacity 1.0 --layer top
Add WAYLAND_DEBUG=1 in front to log the layer-shell protocol requests.
"""

import os
import sys

# Must be set before QGuiApplication is created: the shell integration
# is process-global and read once at platform init.
os.environ.setdefault("QT_WAYLAND_SHELL_INTEGRATION", "layer-shell")

from PySide6.QtCore import QObject, Property, Signal, Slot, QTimer  # noqa: E402
from PySide6.QtGui import QGuiApplication  # noqa: E402
from PySide6.QtQml import QQmlApplicationEngine  # noqa: E402

QML = """
import QtQuick
import QtQuick.Window
import org.kde.layershell 1.0 as LayerShell

Window {
    id: root
    flags: __FLAGS__
    visible: true
    color: "transparent"
    width: 260
    height: 76

    LayerShell.Window.scope: "overlay-clock-prototype"
    LayerShell.Window.layer: LayerShell.Window.__LAYER__
    LayerShell.Window.anchors: LayerShell.Window.AnchorTop | LayerShell.Window.AnchorRight
    LayerShell.Window.margins.top: 12
    LayerShell.Window.margins.right: 12
    LayerShell.Window.exclusionZone: 0
    LayerShell.Window.keyboardInteractivity: LayerShell.Window.KeyboardInteractivityNone
    LayerShell.Window.activateOnShow: false

    Rectangle {
        anchors.fill: parent
        radius: 12
        color: Qt.rgba(0.05, 0.05, 0.08, 0.55 * __OPACITY__)
        border.color: Qt.rgba(1, 1, 1, 0.35 * __OPACITY__)
        border.width: 1

        Text {
            anchors.centerIn: parent
            text: clock.timeText
            color: Qt.rgba(1, 1, 1, __OPACITY__)
            font.family: "monospace"
            font.pixelSize: 42
            font.bold: true
        }
    }
}
"""


class Clock(QObject):
    timeTextChanged = Signal()

    def __init__(self):
        super().__init__()
        self._text = "--:--:--"

    def get_time_text(self):
        return self._text

    def set_time_text(self, value):
        if value != self._text:
            self._text = value
            self.timeTextChanged.emit()

    timeText = Property(str, get_time_text, set_time_text, notify=timeTextChanged)


def main(argv):
    import argparse
    from datetime import datetime

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--opacity", type=float, default=0.5,
                        help="per-pixel alpha multiplier, 0.1 to 1.0 (default 0.5)")
    parser.add_argument("--layer", choices=["overlay", "top"], default="overlay")
    parser.add_argument("--click-through", action="store_true",
                        help="add WindowTransparentForInput")
    parser.add_argument("--seconds", type=int, default=0,
                        help="exit after N seconds (0 = run until killed)")
    args = parser.parse_args(argv)

    opacity = min(1.0, max(0.05, args.opacity))
    flags = "Qt.FramelessWindowHint | Qt.WindowDoesNotAcceptFocus"
    if args.click_through:
        flags += " | Qt.WindowTransparentForInput"
    layer = "LayerOverlay" if args.layer == "overlay" else "LayerTop"

    app = QGuiApplication([sys.argv[0]])
    print(f"platform={QGuiApplication.platformName()} "
          f"shellIntegration={os.environ.get('QT_WAYLAND_SHELL_INTEGRATION')} "
          f"opacity={opacity} layer={layer} clickThrough={args.click_through}",
          flush=True)

    clock = Clock()

    def tick():
        clock.set_time_text(datetime.now().strftime("%H:%M:%S"))

    tick()
    timer = QTimer()
    timer.timeout.connect(tick)
    timer.start(250)

    engine = QQmlApplicationEngine()
    engine.rootContext().setContextProperty("clock", clock)
    errors = []

    def on_warnings(warnings):
        for w in warnings:
            errors.append(w.toString())
            print(f"QML warning: {w.toString()}", file=sys.stderr, flush=True)

    engine.warnings.connect(on_warnings)

    def on_object_created(obj, url):
        if obj is None:
            print("FAILED: QML root object is None", file=sys.stderr, flush=True)
            app.exit(2)
        else:
            print(f"window created, visible={obj.isVisible()}", flush=True)
            if args.seconds:
                QTimer.singleShot(args.seconds * 1000, app.quit)

    engine.objectCreated.connect(on_object_created)
    qml = (QML.replace("__FLAGS__", flags)
              .replace("__LAYER__", layer)
              .replace("__OPACITY__", repr(opacity)))
    engine.loadData(qml.encode("utf-8"))
    return app.exec()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
