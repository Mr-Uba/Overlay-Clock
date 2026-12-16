# Overlay Clock

A time-only digital clock that floats above your other windows on
Fedora KDE Plasma (Wayland). It is half-transparent by default and
the opacity (plus corner, margin, font size, 12/24-hour format,
seconds, and click-through) is adjustable in Settings.

## Requirements

- Fedora 45 KDE Plasma, Wayland session (primary backend)
- Python 3 with PySide6, and KDE's layer-shell Qt integration:

```bash
sudo dnf install python3-pyside6 layer-shell-qt
```

## Install

```bash
./install.sh               # app menu entry + autostart at login
./install.sh --no-autostart
```

To remove it later:

```bash
rm -rf ~/.local/share/overlayclock \
       ~/.local/share/applications/overlayclock.desktop \
       ~/.config/autostart/overlayclock.desktop \
       ~/.config/overlayclock
```

## Run without installing

```bash
python3 overlay_clock.py            # supervisor: tray + settings + clock
python3 overlay_clock.py settings   # settings dialog only
python3 overlay_clock.py clock      # clock overlay only (no tray)
```

Find **Overlay Clock** in the tray at the top-right of the panel:
double-click it or use its menu for Settings, Restart overlay, Quit.

## Settings

Config is stored in `~/.config/overlayclock/overlayclock.conf`.
The clock checks the file every second:

- **Opacity, 24-hour format, show seconds, background frame** apply
  immediately.
- **Position, corner, margin, font size, click-through** restart
  the clock process automatically when changed (they are baked into
  the layer-shell surface at creation).

Click-through is on by default, so mouse clicks pass through the
clock to the windows below it. Turn it off in Settings if you want
to interact with the clock surface; the tray and the `settings`
command always work either way.

Turn off **Show background frame** to hide the pill and border and
show only the time digits (with whatever transparency you set).

To limit how long you spend at the PC, enable **Pulse reminders**
and set an interval (1 to 240 minutes, default 25). At each
interval the clock brightens and warms in colour for about
10 seconds as a gentle cue to take a break. Reminders are off by
default and apply without restarting the overlay.

For free placement, set **Position** to **Custom (X/Y)** and enter
exact X/Y coordinates in pixels from the top-left of the primary
screen. Values are clamped so the clock stays fully on-screen. The
**Corner** mode (with its margin) remains the default. You can also
drag the clock itself with the mouse (in both backends): turn
click-through off, drag the clock, and on release it saves the
dropped position as custom coordinates. On Wayland the pill follows
the pointer during the drag as far as its surface allows and then
settles at the dropped position when you release. Dragging is
impossible while click-through is on, since clicks then pass
through.

## How it works

On KDE Wayland a normal window cannot stay on top: Qt's Wayland
backend does not transmit `WindowStaysOnTopHint`, and
`setWindowOpacity()` is a no-op there. Overlay Clock therefore runs
as a small dedicated process using the **wlr-layer-shell** protocol
(`overlay` layer, namespace `overlay-clock`, no keyboard focus,
frameless, per-pixel alpha from the settings value) via KDE's
`org.kde.layershell` QML integration. That layer sits above both
normal windows and fullscreen windows on KWin.

Because the layer-shell integration is process-global in Qt, the
Settings dialog and tray icon run in a separate supervisor process
that spawns and watches the clock process.

If the layer-shell plugin is unavailable, `--backend x11` (or
auto-detection fallback) runs an XWayland window with
keep-above instead. XWayland sits above normal windows but below an
active fullscreen window.

## Caveats

- The clock does not (and by design cannot) draw over the KDE lock
  screen.
- On Wayland the clock is anchored by the compositor, so it cannot
  be moved like a normal window. Dragging works with click-through
  off (the dropped position is saved as custom coordinates); the
  Corner and Custom X/Y settings always work.
- Multi-monitor: the layer-shell surface is created on one output
  chosen by the compositor (usually the primary one).
- The XWayland fallback stays on the virtual desktop where it was
  started and below fullscreen windows. Dragging it there is
  temporary: the Corner setting is what persists.

## Files

| File | Purpose |
|---|---|
| `overlay_clock.py` | The app (clock, settings, supervisor) |
| `install.sh` | User-local installer |
| `RESEARCH.md` | How the KDE/Wayland overlay mechanism was chosen |
| `prototype_overlay.py` | Throwaway proof-of-concept, kept for reference |
| `tests/test_overlay_clock.py` | Offscreen tests for config and helpers |

## Troubleshooting

- Clock not on top: check you are in a Wayland session and that
  `layer-shell-qt` is installed (`rpm -q layer-shell-qt`).
- Force the fallback backend: `python3 overlay_clock.py clock --backend x11`.
- Two clocks or "already running": quit the tray instance first;
  a lock file in the config dir prevents duplicates.
- Reset settings: delete `~/.config/overlayclock/overlayclock.conf`.
