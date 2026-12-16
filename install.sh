#!/usr/bin/env bash
# Install Overlay Clock for the current user (no sudo needed).
# Usage: ./install.sh [--no-autostart]
set -euo pipefail

AUTOSTART=1
for arg in "$@"; do
    case "$arg" in
        --no-autostart) AUTOSTART=0 ;;
        *) echo "Unknown option: $arg" >&2; exit 2 ;;
    esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PYTHON_BIN="$(command -v python3 || true)"
if [ -z "$PYTHON_BIN" ]; then
    echo "python3 not found in PATH" >&2
    exit 1
fi
if ! "$PYTHON_BIN" -c "import PySide6" 2>/dev/null; then
    echo "PySide6 is not available for $PYTHON_BIN." >&2
    echo "Install it with: sudo dnf install python3-pyside6 layer-shell-qt" >&2
    exit 1
fi

# The primary (layer-shell) backend needs KDE's layer-shell integration
# plugin. Without it the app still installs but falls back to the
# XWayland backend, which sits below fullscreen windows.
QT_PLUGINS_DIR="$("$PYTHON_BIN" -c 'from PySide6.QtCore import QLibraryInfo; print(QLibraryInfo.path(QLibraryInfo.LibraryPath.PluginsPath))' 2>/dev/null || true)"
if [ -n "$QT_PLUGINS_DIR" ] && [ ! -e "$QT_PLUGINS_DIR/wayland-shell-integration/liblayer-shell.so" ]; then
    echo "Warning: layer-shell Qt plugin not found ($QT_PLUGINS_DIR/wayland-shell-integration/liblayer-shell.so)." >&2
    echo "Install it with: sudo dnf install layer-shell-qt" >&2
    echo "Continuing: the XWayland fallback backend will be used." >&2
fi

# Desktop-entry Exec values: each argument is double-quoted (paths may
# contain spaces) and "%" is escaped as "%%" per the desktop spec.
desktop_quote() {
    local value="$1"
    value="${value//\\/\\\\}"
    value="${value//\"/\\\"}"
    value="${value//\%/%%}"
    printf '"%s"' "$value"
}

DATA_HOME="${XDG_DATA_HOME:-$HOME/.local/share}"
CONFIG_HOME="${XDG_CONFIG_HOME:-$HOME/.config}"
DEST_DIR="$DATA_HOME/overlayclock"
APPS_DIR="$DATA_HOME/applications"
EXEC_LINE="$(desktop_quote "$PYTHON_BIN") $(desktop_quote "$DEST_DIR/overlay_clock.py") run"

mkdir -p "$DEST_DIR" "$APPS_DIR"
cp "$SCRIPT_DIR/overlay_clock.py" "$DEST_DIR/overlay_clock.py"
chmod +x "$DEST_DIR/overlay_clock.py"

DESKTOP_CONTENT="[Desktop Entry]
Type=Application
Name=Overlay Clock
Comment=Transparent time-only clock overlay for KDE
Exec=$EXEC_LINE
Icon=clock
Terminal=false
Categories=Clock;Utility;
StartupNotify=false"

printf '%s\n' "$DESKTOP_CONTENT" > "$APPS_DIR/overlayclock.desktop"

if [ "$AUTOSTART" -eq 1 ]; then
    mkdir -p "$CONFIG_HOME/autostart"
    {
        printf '%s\n' "$DESKTOP_CONTENT"
        cat <<'EOF'
OnlyShowIn=KDE;
Hidden=false
X-KDE-autostart-phase=2
EOF
    } > "$CONFIG_HOME/autostart/overlayclock.desktop"
    echo "Autostart entry installed."
else
    echo "Autostart skipped (--no-autostart)."
fi

echo "Installed to $DEST_DIR"
echo "Launch now with: $PYTHON_BIN $DEST_DIR/overlay_clock.py run"
echo "Or from the app menu: Overlay Clock. Settings are in the tray icon."
