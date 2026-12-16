"""Offscreen tests for overlay_clock.

Run with:  QT_QPA_PLATFORM=offscreen python3 -m unittest discover -s tests -v
"""

import os
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import overlay_clock as oc  # noqa: E402
from PySide6.QtGui import QGuiApplication  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

_app = None


def setUpModule():
    global _app
    _app = QApplication.instance() or QApplication([sys.argv[0]])


class ConfigTests(unittest.TestCase):
    def test_missing_file_yields_defaults(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = oc.load_config(Path(tmp) / "does-not-exist.conf")
        self.assertEqual(cfg, oc.DEFAULT_CONFIG)
        self.assertEqual(cfg["opacity_percent"], 50)  # half-transparent default

    def test_save_load_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sub" / "overlayclock.conf"
            wanted = dict(oc.DEFAULT_CONFIG, opacity_percent=80, corner="bottom-left",
                          margin=24, font_size=64, use_24h=False,
                          show_seconds=False, click_through=True,
                          position_mode="custom", position_x=300, position_y=150)
            oc.save_config(wanted, path)
            self.assertEqual(oc.load_config(path), wanted)

    def test_opacity_is_clamped(self):
        self.assertEqual(oc.clamp_opacity_percent(5), 10)
        self.assertEqual(oc.clamp_opacity_percent(250), 100)
        self.assertEqual(oc.clamp_opacity_percent("abc"), 50)
        self.assertEqual(oc.clamp_opacity_percent(None), 50)

    def test_invalid_values_fall_back_per_key(self):
        cfg = oc.validate_config({"corner": "middle", "margin": "lots",
                                  "font_size": -3, "use_24h": "false",
                                  "show_seconds": 0, "opacity_percent": 33,
                                  "show_background": "false",
                                  "position_mode": "middle",
                                  "position_x": "abc", "position_y": -5})
        self.assertEqual(cfg["corner"], "top-right")
        self.assertEqual(cfg["margin"], oc.DEFAULT_CONFIG["margin"])
        self.assertEqual(cfg["font_size"], 12)  # clamped, not defaulted
        self.assertFalse(cfg["use_24h"])
        self.assertFalse(cfg["show_seconds"])
        self.assertFalse(cfg["show_background"])
        self.assertEqual(cfg["opacity_percent"], 33)
        self.assertEqual(cfg["position_mode"], "corner")
        self.assertEqual(cfg["position_x"], 24)
        self.assertEqual(cfg["position_y"], 0)  # clamped, not defaulted

    def test_malformed_ini_yields_defaults(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bad.conf"
            path.write_text("this is not an ini file [[[", encoding="utf-8")
            self.assertEqual(oc.load_config(path), oc.DEFAULT_CONFIG)

    def test_atomic_save_leaves_no_tmp_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "overlayclock.conf"
            oc.save_config(dict(oc.DEFAULT_CONFIG, opacity_percent=33), path)
            self.assertEqual([p.name for p in Path(tmp).iterdir()], ["overlayclock.conf"])
            self.assertEqual(oc.load_config(path)["opacity_percent"], 33)

    def test_load_config_tolerates_percent_syntax(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "overlayclock.conf"
            path.write_text("[overlay]\nopacity_percent = %(bogus)s\n", encoding="utf-8")
            self.assertEqual(oc.load_config(path)["opacity_percent"], 50)


class FormatTimeTests(unittest.TestCase):
    def test_24h_with_and_without_seconds(self):
        moment = datetime(2026, 12, 16, 17, 39, 4)
        self.assertEqual(oc.format_time(moment, True, True), "17:39:04")
        self.assertEqual(oc.format_time(moment, True, False), "17:39")

    def test_12h_strips_leading_zero(self):
        moment = datetime(2026, 12, 16, 7, 5, 9)
        self.assertEqual(oc.format_time(moment, False, True), "7:05:09 AM")
        self.assertEqual(oc.format_time(moment, False, False), "7:05 AM")

    def test_12h_midnight_and_noon(self):
        self.assertEqual(oc.format_time(datetime(2026, 1, 1, 0, 5), False, False), "12:05 AM")
        self.assertEqual(oc.format_time(datetime(2026, 1, 1, 12, 5), False, False), "12:05 PM")


class BackendTests(unittest.TestCase):
    def test_explicit_preference_wins(self):
        self.assertEqual(oc.choose_backend("x11", environ={}, plugin_exists=lambda: True), "x11")
        self.assertEqual(oc.choose_backend("layer", environ={}, plugin_exists=lambda: False), "layer")

    def test_auto_on_wayland_with_plugin_uses_layer(self):
        env = {"WAYLAND_DISPLAY": "wayland-1"}
        self.assertEqual(oc.choose_backend("auto", env, lambda: True), "layer")

    def test_auto_falls_back_to_x11(self):
        self.assertEqual(oc.choose_backend("auto", {"WAYLAND_DISPLAY": "wayland-1"}, lambda: False), "x11")
        self.assertEqual(oc.choose_backend("auto", {}, lambda: True), "x11")


class CornerQmlTests(unittest.TestCase):
    def test_every_corner_maps_to_two_edges(self):
        expected = {
            "top-right": ("AnchorTop", "AnchorRight"),
            "top-left": ("AnchorTop", "AnchorLeft"),
            "bottom-right": ("AnchorBottom", "AnchorRight"),
            "bottom-left": ("AnchorBottom", "AnchorLeft"),
        }
        for corner, (v_flag, h_flag) in expected.items():
            expr, sides = oc.CORNER_QML[corner]
            self.assertIn(v_flag, expr, corner)
            self.assertIn(h_flag, expr, corner)
            self.assertEqual(len(sides), 2, corner)

    def test_layer_qml_for_bottom_left_click_through(self):
        cfg = dict(oc.DEFAULT_CONFIG, corner="bottom-left", margin=20, click_through=True)
        qml = oc._layer_qml(cfg)
        self.assertIn("LayerOverlay", qml)
        self.assertIn("AnchorBottom", qml)
        self.assertIn("AnchorLeft", qml)
        self.assertIn("margins.bottom: 20", qml)
        self.assertIn("margins.left: 20", qml)
        self.assertIn("margins.top: 0", qml)
        self.assertIn("WindowTransparentForInput", qml)
        self.assertIn("KeyboardInteractivityNone", qml)
        self.assertIn('"overlay-clock"', qml)

    def test_layer_qml_default_is_click_through(self):
        qml = oc._layer_qml(dict(oc.DEFAULT_CONFIG))
        self.assertIn("WindowTransparentForInput", qml)
        self.assertIn("margins.top: 12", qml)
        self.assertIn("margins.right: 12", qml)
        self.assertIn("MouseArea", qml)
        self.assertIn("clock.dragMoved", qml)
        self.assertIn("x: clock.dragOffsetX", qml)

    def test_layer_qml_custom_position(self):
        cfg = dict(oc.DEFAULT_CONFIG, position_mode="custom",
                   position_x=300, position_y=150)
        qml = oc._layer_qml(cfg)
        self.assertIn("AnchorTop", qml)
        self.assertIn("AnchorLeft", qml)
        self.assertNotIn("AnchorRight", qml)
        width, height = oc._window_size_for(cfg)
        avail = QGuiApplication.primaryScreen().availableGeometry()
        expect_x, expect_y = oc.clamp_position(
            300, 150, width, height, avail.width(), avail.height())
        self.assertIn(f"margins.left: {expect_x}", qml)
        self.assertIn(f"margins.top: {expect_y}", qml)
        self.assertIn("margins.right: 0", qml)
        self.assertIn("margins.bottom: 0", qml)

    def test_clamp_position(self):
        self.assertEqual(oc.clamp_position(300, 150, 325, 78, 1920, 1080), (300, 150))
        self.assertEqual(oc.clamp_position(99999, 99999, 325, 78, 1920, 1080),
                         (1920 - 325, 1080 - 78))
        self.assertEqual(oc.clamp_position(-5, -5, 325, 78, 1920, 1080), (0, 0))

    def test_layer_qml_click_through_can_be_disabled(self):
        cfg = dict(oc.DEFAULT_CONFIG, click_through=False)
        qml = oc._layer_qml(cfg)
        self.assertNotIn("WindowTransparentForInput", qml)


class EstimateSizeTests(unittest.TestCase):
    def test_size_fits_longest_format(self):
        width, height = oc.estimate_clock_size(42, lambda text: len(text) * 10)
        self.assertEqual(width, len("12:59:59 PM") * 10 + 48)
        self.assertEqual(height, 42 + 36)


class AbsolutePositionTests(unittest.TestCase):
    def test_corner_positions(self):
        cfg = oc.validate_config(dict(oc.DEFAULT_CONFIG, corner="top-right", margin=12))
        self.assertEqual(oc.absolute_position(cfg, 340, 78, 1920, 1080),
                         (1920 - 12 - 340, 12))
        cfg = oc.validate_config(dict(oc.DEFAULT_CONFIG, corner="bottom-left", margin=12))
        self.assertEqual(oc.absolute_position(cfg, 340, 78, 1920, 1080),
                         (12, 1080 - 12 - 78))

    def test_custom_position_clamped(self):
        cfg = oc.validate_config(dict(oc.DEFAULT_CONFIG, position_mode="custom",
                                      position_x=99999, position_y=50))
        self.assertEqual(oc.absolute_position(cfg, 340, 78, 1920, 1080),
                         (1920 - 340, 50))


class ClockDragTests(unittest.TestCase):
    def _state(self, tmp, cfg):
        path = Path(tmp) / "overlayclock.conf"
        oc.save_config(cfg, path)
        state = oc.ClockState()
        state._config_path = path
        state.set_drag_context(lambda: cfg, 1920, 1080, 340, 78)
        return state, path

    def test_drag_from_corner_saves_custom_on_release(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = oc.validate_config(dict(oc.DEFAULT_CONFIG, corner="top-right", margin=12))
            state, path = self._state(tmp, cfg)
            state.dragStarted()
            state.dragMoved(-100.0, 50.0)
            # Offsets coalesce: nothing applies until the frame timer
            # (or an explicit flush) runs.
            self.assertEqual(state.dragOffsetX, 0)
            state._apply_pending_drag()
            self.assertEqual(state.dragOffsetX, -100)
            self.assertEqual(state.dragOffsetY, 50)
            state.dragEnded()
            self.assertEqual(state.dragOffsetX, 0)
            self.assertEqual(state.dragOffsetY, 0)
            saved = oc.load_config(path)
            self.assertEqual(saved["position_mode"], "custom")
            self.assertEqual(saved["position_x"], 1920 - 12 - 340 - 100)
            self.assertEqual(saved["position_y"], 62)

    def test_click_without_move_saves_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = oc.validate_config(dict(oc.DEFAULT_CONFIG, corner="top-right", margin=12))
            state, path = self._state(tmp, cfg)
            state.dragStarted()
            state.dragMoved(2.0, 1.0)  # below drag threshold
            state.dragEnded()
            saved = oc.load_config(path)
            self.assertEqual(saved["position_mode"], "corner")
            self.assertEqual(state.dragOffsetX, 0)

    def test_drag_clamped_to_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = oc.validate_config(dict(oc.DEFAULT_CONFIG, corner="top-left", margin=12))
            state, path = self._state(tmp, cfg)
            state.dragStarted()
            state.dragMoved(99999.0, 99999.0)
            state.dragEnded()
            saved = oc.load_config(path)
            self.assertEqual(saved["position_x"], 1920 - 340)
            self.assertEqual(saved["position_y"], 1080 - 78)


class ClockStateTests(unittest.TestCase):
    def test_opacity_is_clamped_and_notifies(self):
        state = oc.ClockState()
        seen = []
        state.opacityChanged.connect(lambda: seen.append(state.opacity))
        state.set_opacity(2.0)
        state.set_opacity(-1.0)
        self.assertEqual(seen, [1.0, 0.0])

    def test_show_background_notifies_on_change_only(self):
        state = oc.ClockState()
        self.assertTrue(state.showBackground)  # default on
        seen = []
        state.showBackgroundChanged.connect(lambda: seen.append(state.showBackground))
        state.set_show_background(False)
        state.set_show_background(False)
        state.set_show_background(True)
        self.assertEqual(seen, [False, True])

    def test_time_text_notifies_on_change_only(self):
        state = oc.ClockState()
        seen = []
        state.timeTextChanged.connect(lambda: seen.append(state.timeText))
        state.set_time_text("17:39:04")
        state.set_time_text("17:39:04")
        self.assertEqual(seen, ["17:39:04"])


class LiveConfigTests(unittest.TestCase):
    def _watcher(self, tmp):
        path = Path(tmp) / "overlayclock.conf"
        oc.save_config(dict(oc.DEFAULT_CONFIG), path)
        watcher = oc.LiveConfig(oc.load_config(path), path=path)
        events = {"live": [], "restart": []}
        watcher.liveChanged.connect(lambda: events["live"].append(True))
        watcher.restartRequested.connect(lambda: events["restart"].append(True))
        return watcher, path, events

    def test_opacity_only_change_is_live(self):
        with tempfile.TemporaryDirectory() as tmp:
            watcher, path, events = self._watcher(tmp)
            cfg = oc.load_config(path)
            cfg["opacity_percent"] = 15
            oc.save_config(cfg, path)
            watcher.poll()
            self.assertEqual(events["live"], [True])
            self.assertEqual(events["restart"], [])
            self.assertEqual(watcher.current["opacity_percent"], 15)

    def test_background_toggle_is_live_not_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            watcher, path, events = self._watcher(tmp)
            cfg = oc.load_config(path)
            cfg["show_background"] = False
            oc.save_config(cfg, path)
            watcher.poll()
            self.assertEqual(events["live"], [True])
            self.assertEqual(events["restart"], [])
            self.assertFalse(watcher.current["show_background"])

    def test_custom_position_change_requests_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            watcher, path, events = self._watcher(tmp)
            cfg = oc.load_config(path)
            cfg["position_mode"] = "custom"
            cfg["position_x"] = 500
            oc.save_config(cfg, path)
            watcher.poll()
            self.assertEqual(events["restart"], [True])
            self.assertEqual(events["live"], [])

    def test_corner_change_requests_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            watcher, path, events = self._watcher(tmp)
            cfg = oc.load_config(path)
            cfg["corner"] = "bottom-right"
            oc.save_config(cfg, path)
            watcher.poll(now=1000.0)
            self.assertEqual(events["restart"], [True])
            self.assertEqual(events["live"], [])
            # A successful restart (execve) never returns from poll();
            # the in-process test path returns, simulating a failed
            # restart: current reverts and the retry is backed off
            # (next attempt no earlier than now + 1 s).
            self.assertEqual(watcher.current["corner"], "top-right")
            watcher.poll(now=1000.5)
            self.assertEqual(events["restart"], [True])
            watcher.poll(now=1002.0)
            self.assertEqual(events["restart"], [True, True])

    def test_restart_gives_up_after_3_failures(self):
        with tempfile.TemporaryDirectory() as tmp:
            watcher, path, events = self._watcher(tmp)
            cfg = oc.load_config(path)
            cfg["corner"] = "bottom-right"
            oc.save_config(cfg, path)
            watcher.poll(now=1000.0)   # attempt 1, backoff +1 s
            watcher.poll(now=1001.0)   # attempt 2, backoff +2 s
            watcher.poll(now=1003.0)   # attempt 3: give up, accept new
            self.assertEqual(len(events["restart"]), 3)
            self.assertEqual(watcher.current["corner"], "bottom-right")
            watcher.poll(now=2000.0)   # no further attempts for same config
            self.assertEqual(len(events["restart"]), 3)

    def test_no_change_emits_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            watcher, path, events = self._watcher(tmp)
            watcher.poll()
            self.assertEqual(events, {"live": [], "restart": []})


class ClockLockReleaseTests(unittest.TestCase):
    def test_release_clock_lock_unlocks_and_clears(self):
        calls = []

        class FakeLock:
            def unlock(self):
                calls.append(True)

        oc._CLOCK_LOCK = FakeLock()
        try:
            oc._release_clock_lock()
            oc._release_clock_lock()  # second call is a no-op
        finally:
            oc._CLOCK_LOCK = None
        self.assertEqual(calls, [True])


class RestartBudgetTests(unittest.TestCase):
    def test_window_budget(self):
        budget = oc.RestartBudget(max_restarts=10, window_seconds=3600)
        for i in range(10):
            self.assertTrue(budget.allow(1000.0 + i))
            budget.record(1000.0 + i)
        self.assertFalse(budget.allow(2000.0))
        self.assertTrue(budget.allow(1000.0 + 3601))  # oldest pruned

    def test_backoff_doubles_to_cap(self):
        budget = oc.RestartBudget()
        self.assertEqual(budget.delay_for(1000.0), 2)
        budget.record(1000.0)
        self.assertEqual(budget.delay_for(1001.0), 4)
        budget.record(1001.0)
        self.assertEqual(budget.delay_for(1002.0), 8)
        for t in (1002.0, 1003.0, 1004.0):
            budget.record(t)
        self.assertEqual(budget.delay_for(1005.0), 60)

    def test_reset_clears(self):
        budget = oc.RestartBudget(max_restarts=1)
        budget.record(0.0)
        self.assertFalse(budget.allow(1.0))
        budget.reset()
        self.assertTrue(budget.allow(1.0))


class TickDelayTests(unittest.TestCase):
    def test_seconds_align_to_next_second(self):
        moment = datetime(2026, 12, 16, 17, 39, 4, 250000)
        self.assertEqual(oc._next_tick_delay_ms(moment, True), 750)
        moment = datetime(2026, 12, 16, 17, 39, 4, 0)
        self.assertEqual(oc._next_tick_delay_ms(moment, True), 1000)

    def test_no_seconds_align_to_next_minute(self):
        moment = datetime(2026, 12, 16, 17, 39, 4, 250000)
        self.assertEqual(oc._next_tick_delay_ms(moment, False), 55750)


class ReminderTests(unittest.TestCase):
    def test_pulse_factor_curve(self):
        self.assertEqual(oc.pulse_factor(-1), 0.0)
        self.assertAlmostEqual(oc.pulse_factor(0.0), 0.0)
        self.assertAlmostEqual(oc.pulse_factor(0.8), 1.0)   # first peak
        self.assertAlmostEqual(oc.pulse_factor(1.6), 0.0)   # back to base
        self.assertEqual(oc.pulse_factor(10.0), 0.0)        # pulse over

    def test_effective_opacity_and_color(self):
        self.assertAlmostEqual(oc.effective_opacity(0.35, 0.0), 0.35)
        self.assertAlmostEqual(oc.effective_opacity(0.35, 1.0), 1.0)
        self.assertAlmostEqual(oc.effective_opacity(0.35, 0.5), 0.675)
        self.assertEqual(oc.pulse_text_color(0.0), (255, 255, 255))
        self.assertEqual(oc.pulse_text_color(1.0), (255, 191, 64))

    def test_scheduler_disabled_never_pulses(self):
        sched = oc.ReminderScheduler()
        self.assertEqual(sched.poll(1000.0, False, 60), 0.0)
        self.assertFalse(sched.pulsing)

    def test_scheduler_pulse_lifecycle(self):
        sched = oc.ReminderScheduler(pulse_seconds=10, period_seconds=1.6)
        self.assertEqual(sched.poll(1000.0, True, 60), 0.0)   # due at 1060
        self.assertEqual(sched.poll(1059.0, True, 60), 0.0)
        sched.poll(1060.0, True, 60)                            # pulse starts
        self.assertTrue(sched.pulsing)
        self.assertAlmostEqual(sched.poll(1060.8, True, 60), 1.0)
        self.assertEqual(sched.poll(1071.0, True, 60), 0.0)    # pulse over
        self.assertFalse(sched.pulsing)
        self.assertEqual(sched.poll(1119.0, True, 60), 0.0)    # next due 1120
        sched.poll(1120.0, True, 60)
        self.assertTrue(sched.pulsing)

    def test_scheduler_interval_change_resets_countdown(self):
        sched = oc.ReminderScheduler()
        sched.poll(1000.0, True, 60)
        sched.poll(1030.0, True, 120)  # reset: due at 1150, not 1060
        self.assertEqual(sched.poll(1060.0, True, 120), 0.0)
        self.assertFalse(sched.pulsing)

    def test_reminder_config_validation(self):
        self.assertEqual(oc.validate_config({})["reminder_minutes"], 25)
        self.assertFalse(oc.validate_config({})["reminders_enabled"])
        self.assertEqual(oc.validate_config({"reminder_minutes": "abc"})["reminder_minutes"], 25)
        self.assertEqual(oc.validate_config({"reminder_minutes": 0})["reminder_minutes"], 1)
        self.assertEqual(oc.validate_config({"reminder_minutes": 999})["reminder_minutes"], 240)
        self.assertTrue(oc.validate_config({"reminders_enabled": "true"})["reminders_enabled"])

    def test_pulse_controller_drives_apply(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "overlayclock.conf"
            cfg = oc.validate_config(dict(oc.DEFAULT_CONFIG, opacity_percent=35,
                                          reminders_enabled=True, reminder_minutes=1))
            oc.save_config(cfg, path)
            live = oc.LiveConfig(cfg, path=path)
            applied = []
            controller = oc.PulseController(
                live, lambda eff, level: applied.append((eff, level)))
            controller._update(now=1000.0)
            self.assertEqual(applied[-1], (0.35, 0.0))
            controller._update(now=1060.0)   # pulse starts (factor 0)
            self.assertTrue(controller._scheduler.pulsing)
            controller._update(now=1060.8)   # peak
            self.assertEqual(applied[-1], (1.0, 1.0))
            controller._update(now=1075.0)   # pulse over, back to base
            self.assertEqual(applied[-1], (0.35, 0.0))
            self.assertFalse(controller._scheduler.pulsing)


class BackgroundAlphaTests(unittest.TestCase):
    def test_alpha_curve(self):
        self.assertAlmostEqual(oc._clock_background_alpha(0.0), 0.30)
        self.assertAlmostEqual(oc._clock_background_alpha(0.5), 0.70)
        self.assertAlmostEqual(oc._clock_background_alpha(1.0), 0.85)

    def test_qml_uses_same_formula(self):
        qml = oc._layer_qml(dict(oc.DEFAULT_CONFIG))
        self.assertIn("Math.min(0.85, 0.30 + 0.80 * clock.opacity)", qml)
        self.assertIn("visible: clock.showBackground", qml)
        self.assertIn("clock.pulseLevel", qml)


class X11PlacementTests(unittest.TestCase):
    def test_custom_position_places_window(self):
        cfg = oc.validate_config(dict(oc.DEFAULT_CONFIG, position_mode="custom",
                                      position_x=10, position_y=20))
        widget = oc.X11Clock(cfg)
        geo = QGuiApplication.primaryScreen().availableGeometry()
        self.assertEqual(widget.x(), geo.left() + 10)
        self.assertEqual(widget.y(), geo.top() + 20)

    def test_custom_position_is_clamped_on_screen(self):
        cfg = oc.validate_config(dict(oc.DEFAULT_CONFIG, position_mode="custom",
                                      position_x=99999, position_y=99999))
        widget = oc.X11Clock(cfg)
        geo = QGuiApplication.primaryScreen().availableGeometry()
        self.assertLessEqual(widget.x() + widget.width(), geo.right() + 1)
        self.assertLessEqual(widget.y() + widget.height(), geo.bottom() + 1)


class SettingsDialogPathTests(unittest.TestCase):
    def test_dialog_writes_to_injected_config_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "overlayclock.conf"
            dialog = oc.SettingsDialog(path=str(path))
            dialog.opacity_slider.setValue(70)
            # Label updates immediately; the save is debounced.
            self.assertEqual(dialog.opacity_label.text(), "70 %")
            dialog._flush_pending()
            self.assertEqual(oc.load_config(path)["opacity_percent"], 70)

    def test_dialog_debounce_coalesces_to_final_value(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "overlayclock.conf"
            dialog = oc.SettingsDialog(path=str(path))
            dialog.opacity_slider.setValue(60)
            dialog.opacity_slider.setValue(80)
            dialog._flush_pending()
            self.assertEqual(oc.load_config(path)["opacity_percent"], 80)

    def test_dialog_background_checkbox_writes_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "overlayclock.conf"
            dialog = oc.SettingsDialog(path=str(path))
            self.assertTrue(dialog.background_box.isChecked())  # default on
            dialog.background_box.setChecked(False)
            dialog._flush_pending()
            self.assertFalse(oc.load_config(path)["show_background"])

    def test_dialog_custom_position_writes_config_and_enables_xy(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "overlayclock.conf"
            dialog = oc.SettingsDialog(path=str(path))
            self.assertFalse(dialog.pos_x_spin.isEnabled())
            dialog.position_box.setCurrentIndex(
                oc.POSITION_MODES.index("custom"))
            dialog.pos_x_spin.setValue(300)
            dialog.pos_y_spin.setValue(150)
            dialog._flush_pending()
            saved = oc.load_config(path)
            self.assertEqual(saved["position_mode"], "custom")
            self.assertEqual(saved["position_x"], 300)
            self.assertEqual(saved["position_y"], 150)
            self.assertTrue(dialog.pos_x_spin.isEnabled())
            self.assertFalse(dialog.corner_box.isEnabled())

    def test_dialog_reminder_controls_write_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "overlayclock.conf"
            dialog = oc.SettingsDialog(path=str(path))
            self.assertFalse(dialog.reminder_box.isChecked())  # default off
            self.assertFalse(dialog.reminder_spin.isEnabled())
            dialog.reminder_box.setChecked(True)
            dialog.reminder_spin.setValue(45)
            dialog._flush_pending()
            saved = oc.load_config(path)
            self.assertTrue(saved["reminders_enabled"])
            self.assertEqual(saved["reminder_minutes"], 45)

    def test_dialog_apply_preserves_externally_saved_keys(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "overlayclock.conf"
            dialog = oc.SettingsDialog(path=str(path))
            oc.save_config(dict(oc.DEFAULT_CONFIG, opacity_percent=25), path)
            dialog.margin_spin.setValue(33)
            dialog._flush_pending()
            saved = oc.load_config(path)
            self.assertEqual(saved["margin"], 33)
            self.assertEqual(saved["opacity_percent"], 25)

    def test_dialog_refresh_re_reads_external_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "overlayclock.conf"
            dialog = oc.SettingsDialog(path=str(path))
            wanted = dict(oc.DEFAULT_CONFIG, opacity_percent=25, corner="top-left")
            oc.save_config(wanted, path)
            dialog.refresh()
            self.assertEqual(dialog.opacity_slider.value(), 25)
            self.assertEqual(dialog.corner_box.currentIndex(),
                             oc.CORNERS.index("top-left"))


if __name__ == "__main__":
    unittest.main()
