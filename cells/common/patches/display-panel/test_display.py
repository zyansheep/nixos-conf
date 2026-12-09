import importlib.util
import json
import os
import socket
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

spec = importlib.util.spec_from_file_location("display_panel", Path(__file__).with_name("display-panel.py"))
panel = importlib.util.module_from_spec(spec)
spec.loader.exec_module(panel)


class StateTest(unittest.TestCase):
    def test_round_trip_and_defaults(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sub/state.json"
            self.assertEqual(panel.load_state(path), panel.DEFAULTS)
            panel.save_state({"night": True, "intensity": 80, "grayscale": True}, path)
            self.assertEqual(panel.load_state(path), {"night": True, "intensity": 80, "grayscale": True})

    def test_rejects_bad_values(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            path.write_text('{"night": "yes", "intensity": 900, "extra": 1}')
            self.assertEqual(panel.load_state(path), {**panel.DEFAULTS, "intensity": 100})
            path.write_text("not json")
            self.assertEqual(panel.load_state(path), panel.DEFAULTS)

    def test_temperature(self):
        self.assertEqual(panel.temperature({"night": False, "intensity": 100}), 6500)
        self.assertEqual(panel.temperature({"night": True, "intensity": 100}), 2500)
        self.assertEqual(panel.temperature({"night": True, "intensity": 50}), 4500)

    def test_brightness_percent(self):
        with tempfile.TemporaryDirectory() as tmp:
            device = Path(tmp)
            (device / "brightness").write_text("16384\n")
            (device / "max_brightness").write_text("65535\n")
            self.assertEqual(panel.brightness_percent(device), 25)
            (device / "max_brightness").write_text("0\n")
            self.assertIsNone(panel.brightness_percent(device))
            self.assertIsNone(panel.brightness_percent(device / "missing"))

    def test_ld_preload_cleared_after_import(self):
        self.assertNotIn("LD_PRELOAD", os.environ)


def make_fake_panel(**overrides):
    p = SimpleNamespace(
        state={"night": False, "intensity": 60, "grayscale": False},
        device=Path("/fake/backlight"),
        window=Mock(),
        brightness=Mock(),
        night=Mock(),
        intensity=Mock(),
        kelvin=Mock(),
        gray=Mock(),
        gray_note=Mock(),
        monitors=None,
        updating=False,
        focused_once=False,
        dragging_brightness=False,
        dragging_intensity=False,
        brightness_in_flight=False,
        pending_brightness=None,
        brightness_timer=0,
        poll_timer=0,
        temp_timer=0,
        save_timer=0,
        dismiss_timer=0,
        monitor_temp_timer=0,
        gamma_available=True,
        gamma_starting=False,
        gamma_error=None,
        gray_error=None,
        bus=None,
    )
    p.window.get_visible.return_value = True
    p.window.is_active.return_value = True
    p.brightness.get_value.return_value = 50.0
    p.night.get_active.return_value = False
    p.intensity.get_value.return_value = 60.0
    p.gray.get_active.return_value = False
    for name in (
        "cancel_timer", "busy", "sync_brightness", "update_night_ui", "update_gray_ui",
        "sync_widgets", "poll_brightness", "flush_save", "signal_waybar", "set_option",
        "intensity_changed", "flush_intensity", "flush_temperature",
        "brightness_changed", "flush_brightness", "brightness_done",
        "focus_changed", "dismiss_if_unfocused", "close", "toggle",
        "gamma_appeared", "gamma_vanished", "ensure_gamma_daemon",
        "apply_temperature", "reapply_after_hotplug", "apply_grayscale",
    ):
        setattr(p, name, getattr(panel.DisplayPanel, name).__get__(p, panel.DisplayPanel))
    p.spawn_async = Mock(return_value=Mock())
    for k, v in overrides.items():
        setattr(p, k, v)
    return p


class BehaviorTest(unittest.TestCase):
    def test_poll_brightness_never_touches_switches_or_intensity(self):
        p = make_fake_panel()
        with patch.object(panel, "brightness_percent", return_value=72):
            self.assertTrue(p.poll_brightness())
        p.brightness.set_value.assert_called_once_with(72)
        p.night.set_active.assert_not_called()
        p.gray.set_active.assert_not_called()
        p.intensity.set_value.assert_not_called()

    def test_poll_brightness_skips_while_dragging_or_in_flight(self):
        p = make_fake_panel(dragging_brightness=True)
        with patch.object(panel, "brightness_percent", return_value=80):
            p.sync_brightness()
        p.brightness.set_value.assert_not_called()

        p.dragging_brightness = False
        p.brightness_in_flight = True
        with patch.object(panel, "brightness_percent", return_value=80):
            p.sync_brightness()
        p.brightness.set_value.assert_not_called()

    def test_brightness_clamped_to_min_and_serialized(self):
        p = make_fake_panel()
        scale = Mock()
        scale.get_value.return_value = 0.0
        with patch.object(panel.GLib, "timeout_add", return_value=11):
            p.brightness_changed(scale)
        self.assertEqual(p.pending_brightness, panel.MIN_BRIGHTNESS)
        with patch.object(panel.GLib, "source_remove"):
            p.flush_brightness()
        p.spawn_async.assert_called_once_with(
            ["brightnessctl", "-q", "set", f"{panel.MIN_BRIGHTNESS}%"], p.brightness_done
        )
        self.assertTrue(p.brightness_in_flight)

        # While in flight, a newer value queues without starting a second brightnessctl.
        p.pending_brightness = 65
        p.flush_brightness()
        self.assertEqual(p.spawn_async.call_count, 1)
        # Completing the first call immediately flushes the queued value.
        p.brightness_done(True)
        self.assertEqual(p.spawn_async.call_count, 2)
        self.assertEqual(p.spawn_async.call_args.args[0], ["brightnessctl", "-q", "set", "65%"])

    def test_set_option_does_not_overwrite_other_switch_and_signals_async(self):
        p = make_fake_panel()
        p.flush_save = Mock()
        p.flush_temperature = Mock()
        p.set_option("night", True)
        self.assertTrue(p.state["night"])
        p.gray.set_active.assert_not_called()
        p.night.set_active.assert_not_called()
        p.intensity.set_sensitive.assert_called_with(True)
        p.flush_temperature.assert_called_once_with(allow_start=True)
        p.spawn_async.assert_called_once_with(
            ["pkill", f"-RTMIN+{panel.WAYBAR_SIGNAL}", "-x", ".waybar-wrapped"]
        )

    def test_intensity_drag_throttles_dbus_and_save_without_signalling_waybar(self):
        p = make_fake_panel(state={"night": True, "intensity": 40, "grayscale": False})
        scale = Mock()
        with patch.object(panel.GLib, "timeout_add", side_effect=[101, 201, 202]) as timeout_add, \
             patch.object(panel.GLib, "source_remove") as source_remove:
            scale.get_value.return_value = 50
            p.intensity_changed(scale)
            scale.get_value.return_value = 60
            p.intensity_changed(scale)
        self.assertEqual(p.state["intensity"], 60)
        # temp_timer is throttled (scheduled once, not reset), save_timer is debounced (reset).
        self.assertEqual(p.temp_timer, 101)
        self.assertEqual(p.save_timer, 202)
        self.assertEqual(timeout_add.call_count, 3)
        source_remove.assert_called_once_with(201)
        p.spawn_async.assert_not_called()

    def test_focus_loss_timer_cancelled_on_refocus_and_skipped_while_dragging(self):
        p = make_fake_panel(focused_once=True)
        p.window.is_active.return_value = False
        with patch.object(panel.GLib, "timeout_add", return_value=77):
            p.focus_changed(p.window)
        self.assertEqual(p.dismiss_timer, 77)

        # Refocus cancels pending dismiss timer.
        p.window.is_active.return_value = True
        with patch.object(panel.GLib, "source_remove") as source_remove:
            p.focus_changed(p.window)
        source_remove.assert_called_once_with(77)
        self.assertEqual(p.dismiss_timer, 0)

        # Dismiss does not close while a slider drag is active.
        p.window.is_active.return_value = False
        p.dragging_intensity = True
        p.close = Mock()
        p.dismiss_if_unfocused()
        p.close.assert_not_called()

    def test_gamma_unavailable_shows_error_and_attempts_recovery(self):
        p = make_fake_panel(
            state={"night": True, "intensity": 80, "grayscale": False},
            gamma_available=False,
        )
        p.apply_temperature(allow_start=True)
        p.spawn_async.assert_called_once()
        self.assertEqual(
            p.spawn_async.call_args.args[0],
            ["systemctl", "--user", "start", "wl-gammarelay.service"],
        )
        self.assertIn("starting daemon", p.kelvin.set_text.call_args.args[0])

    def test_niri_saturation_ipc_multi_output_and_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            sock_path = os.path.join(tmp, "niri.sock")
            received = []
            mode = {"fail_parse": False}

            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv.bind(sock_path)
            srv.listen(8)

            def serve():
                while True:
                    try:
                        conn, _ = srv.accept()
                    except OSError:
                        break
                    with conn:
                        data = b""
                        while not data.endswith(b"\n"):
                            chunk = conn.recv(4096)
                            if not chunk:
                                break
                            data += chunk
                        req = json.loads(data.decode())
                        received.append(req)
                        if req == "Outputs":
                            reply = {"Ok": {"Outputs": {"eDP-1": {}, "DP-1": {}}}}
                        elif mode["fail_parse"]:
                            reply = {"Err": "error parsing request"}
                        else:
                            reply = {"Ok": {"OutputConfigChanged": "Applied"}}
                        conn.sendall((json.dumps(reply) + "\n").encode())

            thread = threading.Thread(target=serve, daemon=True)
            thread.start()
            try:
                ok, err = panel.set_niri_saturation(0.0, socket_path=sock_path)
                self.assertTrue(ok)
                self.assertIsNone(err)
                self.assertEqual(received[0], "Outputs")
                self.assertEqual(
                    received[1:],
                    [
                        {"Output": {"output": "eDP-1", "action": {"Saturation": {"saturation": 0.0}}}},
                        {"Output": {"output": "DP-1", "action": {"Saturation": {"saturation": 0.0}}}},
                    ],
                )

                mode["fail_parse"] = True
                ok, err = panel.set_niri_saturation(0.0, socket_path=sock_path)
                self.assertFalse(ok)
                self.assertIn("restart niri", err)
            finally:
                srv.close()

        ok, err = panel.set_niri_saturation(0.0, socket_path="")
        self.assertFalse(ok)
        self.assertIn("NIRI_SOCKET", err)

    def test_apply_grayscale_updates_error_note_and_hotplug_reapplies(self):
        p = make_fake_panel(state={"night": False, "intensity": 60, "grayscale": True})
        with patch.object(panel, "set_niri_saturation", return_value=(False, "restart niri")):
            p.apply_grayscale()
        p.gray_note.set_text.assert_called_with("Grayscale unavailable (restart niri)")
        p.gray_note.set_visible.assert_called_with(True)

        # Turning grayscale off hides any error note and requests saturation 1.0.
        p.state["grayscale"] = False
        with patch.object(panel, "set_niri_saturation", return_value=(True, None)) as mock_sat:
            p.apply_grayscale()
        mock_sat.assert_called_once_with(1.0)
        p.gray_note.set_visible.assert_called_with(False)

        # Hotplug reapplies both temperature and grayscale.
        p.apply_temperature = Mock()
        p.apply_grayscale = Mock()
        p.reapply_after_hotplug()
        p.apply_temperature.assert_called_once_with(allow_start=False)
        p.apply_grayscale.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
