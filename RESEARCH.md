# Overlay clock on Fedora 45 / KDE Plasma 6.8 / KWin 6.8 — research findings

Local signals (orchestrator-verified, not re-derived): Fedora 45 KDE, Wayland,
KWin 6.8.4, Python 3.15.2, PySide6 6.12.1, Qt6 wayland-shell-integration plugins
present incl. `liblayer-shell.so`. All claims below cite primary sources only.

## Answer (yes/no + caveats)

- **Above normal windows: YES, but not via native-Wayland `WindowStaysOnTopHint`.** That hint is silently not transmitted by Qt's Wayland QPA (see §1). Two mechanisms do work: wlr-layer-shell (`top`/`overlay` layer) and XWayland/`xcb` keep-above.
- **Above a fullscreen window: only layer-shell `overlay`.** In KWin, keep-above and layer-`top` sit in `AboveLayer`, *below* `ActiveLayer` (active fullscreen); layer-`overlay` maps to `OverlayLayer`, the topmost layer. Sources: §1–§2.
- **Above the lock screen: NO (do not promise this).** No client mechanism in scope here overrides a locked session; expect the clock hidden there. KWin treats its own lockscreen-overlay surfaces specially when locked (https://github.com/KDE/kwin/blob/Plasma/6.8/src/window.cpp, `belongsToLayer`).
- **Half-transparent by default, adjustable: YES on both routes, but not via `setWindowOpacity()` on native Wayland** — that call is a no-op (warning) in Qt's Wayland platform plugin; use per-pixel alpha (§4). It works on XWayland.

## Mechanisms compared

### 1. Native Wayland (xdg-shell) + `Qt.WindowStaysOnTopHint` — does NOT work

- Qt documents the hint only as "informs the window system that the window should stay on top" — a hint to the WM, not a guarantee (https://doc.qt.io/qt-6/qt.html#WindowType-enum).
- Standard xdg-shell has no keep-above request, and Qt's Wayland QPA (qtbase 6.12 `src/plugins/platforms/wayland/`) contains no `WindowStaysOnTopHint` handling at all (source inspection): https://code.qt.io/cgit/qt/qtbase.git/tree/src/plugins/platforms/wayland/qwaylandwindow.cpp?h=6.12 KWin's xdg-toplevel keep-above comes only from session data / window rules, not from a client hint (https://github.com/KDE/kwin/blob/Plasma/6.8/src/xdgshellwindow.cpp, `initialKeepAbove`).
- Even if keep-above were set (e.g. a user window rule), KWin stacking puts it below active fullscreen: `belongsToLayer()` checks `isActiveFullScreen() → ActiveLayer` *before* `keepAbove() → AboveLayer` (https://github.com/KDE/kwin/blob/Plasma/6.8/src/window.cpp).
- `Qt.WindowAbove` is just the legacy alias direction of the same hint (https://doc.qt.io/qt-6/qt.html#WindowType-enum); same conclusion.

### 2. wlr-layer-shell (`zwlr_layer_shell_v1`) — the native-Wayland mechanism

- Protocol: layers `background < bottom < top < overlay`; "Traditional shell surfaces will typically be rendered between the bottom and top layers. Fullscreen shell surfaces are typically rendered at the top layer"; within a layer ordering is undefined. Anchors, margins, exclusive zone, namespace and `keyboard_interactivity` (`none` = never keyboard focus) are defined here: https://gitlab.freedesktop.org/wlroots/wlr-protocols/-/blob/master/unstable/wlr-layer-shell-unstable-v1.xml
- KWin 6.8 implements it: `src/layershellv1integration.cpp`, `src/layershellv1window.cpp`, `src/wayland/layershell_v1.{h,cpp}` (+ autotest) in Plasma/6.8 (https://github.com/KDE/kwin/tree/Plasma/6.8/src/wayland). Layer mapping: `Background→DesktopLayer`, `Bottom→BelowLayer`, `Top→AboveLayer`, `Overlay→OverlayLayer` (https://github.com/KDE/kwin/blob/Plasma/6.8/src/layershellv1window.cpp, `belongsToLayer`). KWin layer enum order, bottom→top: …`AboveLayer, NotificationLayer, ActiveLayer` (active fullscreen)`, PopupLayer, CriticalNotificationLayer, OnScreenDisplayLayer, OverlayLayer` (https://github.com/KDE/kwin/blob/Plasma/6.8/src/effect/globals.h). So **`top` ≈ keep-above (below fullscreen); `overlay` is above fullscreen.** Comments in `layers.cpp` likewise note notifications stay above all but the active fullscreen window (https://github.com/KDE/kwin/blob/Plasma/6.8/src/layers.cpp).
- `ext-layer-shell`: no implementation files exist in KWin Plasma/6.8's `src/wayland/` listing — do not target it.
- Qt side: KDE's LayerShellQt ships the shell-integration plugin (`liblayer-shell.so`, locally owned by Fedora package `layer-shell-qt-6.8.4-2.fc45`) plus the C++ API `LayerShellQt::Window` (`setLayer/setAnchors/setMargins/setExclusiveZone/setKeyboardInteractivity/setScope`) (https://github.com/KDE/layer-shell-qt, `src/interfaces/window.h`). `Shell::useLayerShell()` is deprecated/not needed since Qt 6.5 — it merely sets `QT_WAYLAND_SHELL_INTEGRATION=layer-shell` (https://github.com/KDE/layer-shell-qt/blob/master/src/interfaces/shell.h).
- **Critical constraints:**
  - Shell integration is *process-global*: Qt picks one integration from `QT_WAYLAND_SHELL_INTEGRATION` (`;`-separated list), defaulting to `xdg-shell` (https://code.qt.io/cgit/qt/qtbase.git/tree/src/plugins/platforms/wayland/qwaylandintegration.cpp?h=6.12). With `=layer-shell`, *every* top-level window in that process becomes a layer surface — a normal settings window therefore needs a separate process (or invocation) without that env var.
  - Unconfigured defaults (LayerShellQt `WindowPrivate`) are wrong for a clock: layer=`Top`, anchors=all four edges, keyboard=`OnDemand`, scope=`window`, exclusiveZone=0 (https://github.com/KDE/layer-shell-qt/blob/master/src/interfaces/window.cpp). All-edges anchoring makes the compositor size the surface; these must be overridden *before* show. `scope` must be set before the platform window is created (same file). KWin maps special scopes (`notification`, `dock`, `on-screen-display`, …) to special window types — use a custom namespace such as `overlay-clock` to stay a Normal window (https://github.com/KDE/kwin/blob/Plasma/6.8/src/layershellv1window.cpp, `scopeToType`).
  - PySide6 has no LayerShellQt Python bindings (local check: no such module / QtGui symbol). Python-reachable configuration paths: (a) the installed QML attached type `org.kde.layershell/Window 1.0` with `layer/anchors/margins/ keyboardInteractivity/scope` properties (local: `/usr/lib64/qt6/qml/org/kde/layershell/LayerShellQtQml.qmltypes`), driven from a PySide6 `QQuickWindow`/QML scene; (b) brittle `ctypes` calls to the exported mangled C++ setters — prototype-only option, not recommended.
  - Layer windows are per-output and not user-movable in KWin (`isMovable()=false`, `isPlaceable()=false`, skip taskbar/pager, layershellv1window.cpp) — position only via anchors+margins.

### 3. XWayland fallback (`QT_QPA_PLATFORM=xcb`) — viable, with tradeoffs

- `QT_QPA_PLATFORM=xcb` selects the XCB QPA plugin (https://doc.qt.io/qt-6/qpa.html).
- XCB maps `WindowStaysOnTopHint → _NET_WM_STATE_ABOVE + _NET_WM_STATE_STAYS_ON_TOP`, and implements `setWindowOpacity` via `_NET_WM_WINDOW_OPACITY` (https://code.qt.io/cgit/qt/qtbase.git/tree/src/plugins/platforms/xcb/qxcbwindow.cpp?h=6.12). Under KWin these become X11 keep-above → `AboveLayer`, i.e. above normal windows but **below an active fullscreen window** (window.cpp above).
- Tradeoffs: depends on XWayland running; scaling is governed by KWin's `XwaylandClientsScale` setting (defaults true → XWayland scale = max output scale, else 1), which can differ from native fractional-scale rendering (https://github.com/KDE/kwin/blob/Plasma/6.8/src/workspace.cpp, `updateXwaylandScale`). A keep-above X11 window lives on its virtual desktop unless made sticky — Qt has no cross-platform "all desktops" flag and PySide6 has no KWindowSystem, so stickiness needs an X11-atom workaround. Decorations and opacity behave as documented for a normal X11 window.

### 4. Window flags / transparency (applies to both routes)

Source for all flag semantics:
https://doc.qt.io/qt-6/qt.html#WindowType-enum and
https://doc.qt.io/qt-6/qt.html#WidgetAttribute-enum

- `FramelessWindowHint`: borderless window.
- `WA_TranslucentBackground`: set *early, before show* (toggling afterwards is "not uniformly supported"); also sets `WA_NoSystemBackground`. Per-pixel alpha then comes from painting (stylesheet `rgba()`, `QColor` alpha, `QPainter` opacity). This is the correct transparency mechanism on Wayland.
- `setWindowOpacity(level)` (`windowOpacity`, 0.0–1.0, https://doc.qt.io/qt-6/qwidget.html#windowOpacity-prop): whole-window multiplier for X11/Composite (docs note the `_NET_WM_WINDOW_OPACITY` requirement). On native Wayland the default `QPlatformWindow::setOpacity` just warns "does not support setting window opacity" (https://code.qt.io/cgit/qt/qtbase.git/tree/src/gui/kernel/qplatformwindow.cpp?h=6.12) — so the settings slider must scale painting alphas, not call this. On the XCB route both can be combined; verify they don't double-apply.
- `WindowTransparentForInput`: input passes through as if the window weren't there. Qt's Wayland plugin implements it as an empty `wl_region` input region (qwaylandwindow.cpp, `updateInputRegion`); layer-shell protocol likewise: empty input region ⇒ no pointer events (wlr protocol, above).
- Focusless-ish: `WindowDoesNotAcceptFocus` (Wayland plugin skips mouse-press activation when set, qwaylandwindow.cpp `handleMousePressActivation`) + `WA_ShowWithoutActivating` + `focusPolicy=NoFocus`. On the layer route use `keyboardInteractivity=None` instead/additionally.
- `Tool`: with a parent it stays above the parent; without one Qt itself says to consider `WindowStaysOnTopHint` (qt.html). On X11 it adds `_NET_WM_WINDOW_TYPE_UTILITY`. Optional on the XCB route; irrelevant alone on native Wayland.

## Recommendation

**Primary: dedicated clock process on native Wayland via wlr-layer-shell,
`overlay` layer.** Launch it with `QT_WAYLAND_SHELL_INTEGRATION=layer-shell`;
configure via the `org.kde.layershell` QML attached properties (PySide6 QML)
before showing: layer=`LayerOverlay`, scope/namespace=`overlay-clock`,
anchors = one corner (e.g. top+right) plus margins for offset,
`exclusiveZone=0`, `keyboardInteractivity=KeyboardInteractivityNone`,
desired size = clock size, click-through via `WindowTransparentForInput`,
transparency via `WA_TranslucentBackground` + alpha-scaled painting from the
settings value. Run settings as a separate normal-xdg-shell process/invocation
sharing a config file. This is the only route that is above normal windows
**and** above fullscreen windows on KWin 6.8, is per-output rather than
per-desktop, and avoids XWayland scaling compromises. Drop to layer `top` if
`overlay` misbehaves (still above all normal windows).

**Fallback: single-process XWayland**, `QT_QPA_PLATFORM=xcb` +
`FramelessWindowHint|WindowStaysOnTopHint` (+ `WindowTransparentForInput` when
click-through is wanted), `WA_TranslucentBackground`/per-pixel alpha (or
`setWindowOpacity`). Pure PySide6 Widgets, simplest code path, well-defined
KWin behaviour — at the cost of sitting below active fullscreen, staying on
one virtual desktop (without a stickiness workaround), and inheriting
XWayland scaling behaviour.

**Explicitly will NOT work:** native-Wayland xdg-shell +
`WindowStaysOnTopHint` (Qt never sends it); `setWindowOpacity` on native
Wayland; `ext-layer-shell` on KWin 6.8; overlaying the lock screen; freely
dragging a layer-shell clock (anchors/margins only).

## Risks / open questions for the prototype step

1. Prove `QT_WAYLAND_SHELL_INTEGRATION=layer-shell` + `org.kde.layershell` attached properties from PySide6/QML actually yields Overlay layer, corner anchors/margins and `KeyboardInteractivityNone` on KWin 6.8.4 (inspect with KWin window info / `WAYLAND_DEBUG=1`); confirm the separate settings process is unaffected by the env var.
2. Empirically check stacking vs. an active fullscreen window/video, a notification, another overlay-layer surface (within-layer order is undefined per protocol), and the lock screen (expect hidden).
3. Check visibility across virtual desktops and on multi-monitor setups — layer surfaces bind to one output; decide per-screen vs. active-screen.
4. Verify click-through doesn't break sizing/configure handling, and that the transparency setting multiplies text/background alpha while fully-transparent pixels remain transparent (no halo/input rect).
5. Verify no focus stealing: typing in other apps, alt-tab order, and that `WindowDoesNotAcceptFocus`/`WA_ShowWithoutActivating`/`None` keyboard interactivity hold on KWin.
6. Decide config plumbing clock↔settings (file watch/poll vs. signal) and corner/margin settings UI, since layer windows cannot be dragged.
7. Fallback checks: XWayland fractional-scaling sharpness/size at the user's scale factor; all-desktops stickiness workaround cost; interaction of `setWindowOpacity` with `WA_TranslucentBackground` (double-dim risk).
