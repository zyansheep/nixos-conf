#!/usr/bin/env python3
"""Layer-shell display popup: backlight, night light (wl-gammarelay-rs) and grayscale.

Grayscale drives niri's hardware DRM CRTC CTM (`OutputAction::Saturation`) over
`$NIRI_SOCKET` — zero shader/VRAM overhead, preserves DRM direct scanout, and
composes cleanly with `wl-gammarelay`'s `GAMMA_LUT` night light in display hardware.
"""
import json
import os
import socket
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Gdk", "4.0")
gi.require_version("Gtk4LayerShell", "1.0")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk, Gtk4LayerShell as GtkLayerShell  # noqa: E402

# GTK and the layer shell are loaded: drop LD_PRELOAD so child processes
# (brightnessctl, pkill, systemctl) do not inherit libgtk4-layer-shell.so.
os.environ.pop("LD_PRELOAD", None)

STATE = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")) / "display-panel/state.json"
DEFAULTS = {"night": False, "intensity": 60, "grayscale": False}
NEUTRAL_K, WARMEST_K = 6500, 2500
MIN_BRIGHTNESS = 1
WAYBAR_SIGNAL = 11  # Waybar's custom/display module refreshes on SIGRTMIN+11.


def load_state(path=STATE):
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        data = {}
    state = dict(DEFAULTS)
    state.update({k: v for k, v in data.items() if k in DEFAULTS and type(v) is type(DEFAULTS[k])})
    state["intensity"] = min(100, max(5, state["intensity"]))
    return state


def save_state(state, path=STATE):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state))
    tmp.replace(path)


def temperature(state):
    """Color temperature in kelvin: neutral when off, warmer as intensity rises."""
    if not state["night"]:
        return NEUTRAL_K
    return round(NEUTRAL_K - (NEUTRAL_K - WARMEST_K) * state["intensity"] / 100)


def backlight():
    devices = sorted(Path("/sys/class/backlight").glob("*"))
    return devices[0] if devices else None


def brightness_percent(device):
    try:
        current = int((device / "brightness").read_text())
        maximum = int((device / "max_brightness").read_text())
    except (OSError, ValueError, TypeError):
        return None
    return round(100 * current / maximum) if maximum > 0 else None


def niri_ipc(request, socket_path=None):
    """Send one newline-delimited JSON request to niri's IPC socket."""
    path = socket_path if socket_path is not None else os.environ.get("NIRI_SOCKET")
    if not path:
        raise OSError("NIRI_SOCKET is not set")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(1.0)
        sock.connect(path)
        sock.sendall((json.dumps(request) + "\n").encode())
        sock.shutdown(socket.SHUT_WR)
        chunks = []
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            chunks.append(chunk)
    lines = b"".join(chunks).decode().splitlines()
    if not lines:
        raise OSError("empty reply from niri")
    return json.loads(lines[0])


def set_niri_saturation(saturation, socket_path=None):
    """Apply hardware DRM CTM saturation (0.0..2.0) to all connected niri outputs."""
    try:
        reply = niri_ipc("Outputs", socket_path=socket_path)
    except (OSError, ValueError) as err:
        return False, f"niri IPC unavailable ({err})"
    if "Err" in reply:
        return False, str(reply["Err"])
    outputs = reply.get("Ok", {}).get("Outputs", {})
    if not outputs:
        return True, None
    for name in outputs:
        req = {
            "Output": {
                "output": name,
                "action": {"Saturation": {"saturation": float(saturation)}},
            }
        }
        try:
            r = niri_ipc(req, socket_path=socket_path)
        except (OSError, ValueError) as err:
            return False, f"niri IPC error ({err})"
        if "Err" in r:
            msg = str(r["Err"])
            if "error parsing request" in msg or "unknown variant" in msg:
                return False, "restart niri to enable hardware grayscale"
            return False, msg
    return True, None


CSS = b"""
window { background: transparent; }
#display-card { background: @menu_bg; color: @menu_fg; border: 1px solid @menu_border;
                border-left-color: @menu_border_strong; border-radius: 12px;
                padding: 12px; font-family: sans-serif; font-size: 14px; }
#display-card .row { background: @menu_card; border-radius: 12px; padding: 10px 12px; }
#display-card .muted { color: @menu_muted; font-size: 12px; }
#display-card button:hover { background: @menu_hover; }
"""


class DisplayPanel(Adw.Application):
    def __init__(self):
        super().__init__(application_id="org.zyansheep.DisplayPanel",
                         flags=Gio.ApplicationFlags.IS_SERVICE)
        self.state = load_state()
        self.device = backlight()
        self.window = None
        self.monitors = None
        self.updating = False
        self.focused_once = False
        self.dragging_brightness = False
        self.dragging_intensity = False
        self.brightness_in_flight = False
        self.pending_brightness = None
        self.brightness_timer = 0
        self.poll_timer = 0
        self.temp_timer = 0
        self.save_timer = 0
        self.dismiss_timer = 0
        self.monitor_temp_timer = 0
        self.gamma_available = False
        self.gamma_starting = False
        self.gamma_error = None
        self.gray_error = None
        self.bus = None
        self.bus_watch_id = 0
        self.connect("startup", self.startup)
        self.connect("activate", self.toggle)
        self.connect("shutdown", self.shutdown)

    def startup(self, *_):
        self.hold()
        Gtk.Settings.get_default().set_property("gtk-icon-theme-name", "Adwaita")
        Adw.StyleManager.get_default().set_color_scheme(Adw.ColorScheme.FORCE_DARK)
        toggle = Gio.SimpleAction.new("toggle", None)
        toggle.connect("activate", self.toggle)
        self.add_action(toggle)
        display = Gdk.Display.get_default()
        css = Gtk.CssProvider()
        palette = Path(__file__).resolve().parent.parent / "share/display-panel/menu-theme.css"
        css.load_from_data(palette.read_bytes() + CSS)
        Gtk.StyleContext.add_provider_for_display(display, css,
                                                  Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        self.build_window()
        self.monitors = display.get_monitors()
        self.monitors.connect("items-changed", self.monitors_changed)
        self.apply_grayscale()
        # Warm the renderer and layout so the first click opens instantly.
        self.window.realize()
        self.window.get_content().measure(Gtk.Orientation.VERTICAL, -1)
        # Re-apply the temperature whenever the gamma daemon (re)appears.
        self.bus_watch_id = Gio.bus_watch_name(
            Gio.BusType.SESSION, "rs.wl-gammarelay", Gio.BusNameWatcherFlags.NONE,
            self.gamma_appeared, self.gamma_vanished,
        )
        self.sync_widgets()

    def shutdown(self, *_):
        for attr in ("brightness_timer", "poll_timer", "temp_timer",
                     "save_timer", "dismiss_timer", "monitor_temp_timer"):
            self.cancel_timer(attr)
        if self.bus_watch_id:
            Gio.bus_unwatch_name(self.bus_watch_id)
            self.bus_watch_id = 0

    def cancel_timer(self, attr):
        timer_id = getattr(self, attr)
        if timer_id:
            GLib.source_remove(timer_id)
            setattr(self, attr, 0)

    def spawn_async(self, argv, on_done=None):
        """Spawn a helper without blocking the GTK main loop or leaving zombies."""
        try:
            proc = Gio.Subprocess.new(argv, Gio.SubprocessFlags.NONE)
        except GLib.Error:
            if on_done:
                on_done(False)
            return None

        def finished(subproc, result):
            ok = False
            try:
                ok = subproc.wait_check_finish(result)
            except GLib.Error:
                ok = False
            if on_done:
                on_done(ok)

        proc.wait_check_async(None, finished)
        return proc

    # --- popup -----------------------------------------------------------------
    def build_window(self):
        self.window = Adw.ApplicationWindow(application=self, title="Display")
        self.window.connect("close-request", self.close)
        self.window.connect("notify::is-active", self.focus_changed)
        self.window.set_decorated(False)
        self.window.set_default_size(1, 1)
        GtkLayerShell.init_for_window(self.window)
        GtkLayerShell.set_namespace(self.window, "display-panel")
        # Sit on TOP (above normal windows and Waybar on BOTTOM).
        GtkLayerShell.set_layer(self.window, GtkLayerShell.Layer.TOP)
        GtkLayerShell.set_keyboard_mode(self.window, GtkLayerShell.KeyboardMode.ON_DEMAND)
        GtkLayerShell.set_exclusive_zone(self.window, -1)
        GtkLayerShell.set_anchor(self.window, GtkLayerShell.Edge.TOP, True)
        GtkLayerShell.set_anchor(self.window, GtkLayerShell.Edge.RIGHT, True)
        GtkLayerShell.set_margin(self.window, GtkLayerShell.Edge.TOP, 32)
        GtkLayerShell.set_margin(self.window, GtkLayerShell.Edge.RIGHT, 8)
        keys = Gtk.EventControllerKey()
        keys.connect("key-pressed", lambda _c, keyval, *_: keyval == Gdk.KEY_Escape and self.close())
        self.window.add_controller(keys)

        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        card.set_name("display-card")
        card.set_size_request(340, -1)
        header = Gtk.Box(spacing=8)
        title = Gtk.Label(label="Display", xalign=0, hexpand=True)
        title.add_css_class("title-2")
        header.append(title)
        close = Gtk.Button.new_from_icon_name("window-close-symbolic")
        close.add_css_class("flat")
        close.update_property([Gtk.AccessibleProperty.LABEL], ["Close display settings"])
        close.connect("clicked", self.close)
        header.append(close)
        card.append(header)

        self.brightness = self.slider(MIN_BRIGHTNESS, 100, self.brightness_changed, "%")
        self.attach_drag_tracker(self.brightness, "dragging_brightness", self.flush_brightness)
        card.append(self.row("display-brightness-symbolic", "Brightness", self.brightness,
                             sensitive=self.device is not None))

        self.night = Gtk.Switch(valign=Gtk.Align.CENTER)
        self.night.connect("notify::active", lambda s, _p: self.set_option("night", s.get_active()))
        self.intensity = self.slider(5, 100, self.intensity_changed, "%")
        self.attach_drag_tracker(self.intensity, "dragging_intensity", self.flush_intensity)
        self.kelvin = Gtk.Label(xalign=0)
        self.kelvin.add_css_class("muted")
        night = self.row("night-light-symbolic", "Night light", self.night)
        night.append(self.labelled("Intensity", self.intensity))
        night.append(self.kelvin)
        card.append(night)

        self.gray = Gtk.Switch(valign=Gtk.Align.CENTER)
        self.gray.connect("notify::active", lambda s, _p: self.set_option("grayscale", s.get_active()))
        self.gray_note = Gtk.Label(xalign=0, visible=False)
        self.gray_note.add_css_class("muted")
        gray_row = self.row("color-select-symbolic", "Grayscale", self.gray)
        gray_row.append(self.gray_note)
        card.append(gray_row)
        self.window.set_content(card)
        width = card.measure(Gtk.Orientation.HORIZONTAL, -1).natural
        self.window.set_default_size(width, card.measure(Gtk.Orientation.VERTICAL, width).natural)

    def attach_drag_tracker(self, widget, attr, on_end):
        gesture = Gtk.GestureClick()
        gesture.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        gesture.connect("pressed", lambda *_: setattr(self, attr, True))

        def end(*_):
            setattr(self, attr, False)
            on_end()

        gesture.connect("released", end)
        gesture.connect("cancel", end)
        widget.add_controller(gesture)

    @staticmethod
    def slider(low, high, callback, unit):
        scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, low, high, 1)
        scale.set_digits(0)
        scale.set_hexpand(True)
        scale.set_draw_value(True)
        scale.set_value_pos(Gtk.PositionType.RIGHT)
        scale.set_format_value_func(lambda _s, value: f"{value:.0f}{unit}")
        scale.connect("value-changed", callback)
        return scale

    @staticmethod
    def labelled(text, widget):
        box = Gtk.Box(spacing=8)
        label = Gtk.Label(label=text, xalign=0)
        label.add_css_class("muted")
        box.append(label)
        box.append(widget)
        return box

    @staticmethod
    def row(icon, text, control, sensitive=True):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        box.add_css_class("row")
        line = Gtk.Box(spacing=10)
        line.append(Gtk.Image.new_from_icon_name(icon))
        line.append(Gtk.Label(label=text, xalign=0, hexpand=not isinstance(control, Gtk.Scale)))
        line.append(control)
        box.append(line)
        box.set_sensitive(sensitive)
        return box

    def busy(self):
        return self.dragging_brightness or self.dragging_intensity

    def toggle(self, *_):
        self.cancel_timer("dismiss_timer")
        if self.window.get_visible():
            self.close()
            return
        self.focused_once = False
        GtkLayerShell.set_keyboard_mode(self.window, GtkLayerShell.KeyboardMode.ON_DEMAND)
        self.sync_widgets()
        self.window.present()
        # Follow brightness keys while open (never touches the switches).
        self.poll_timer = self.poll_timer or GLib.timeout_add(500, self.poll_brightness)

    def close(self, *_):
        self.cancel_timer("dismiss_timer")
        self.cancel_timer("poll_timer")
        self.dragging_brightness = False
        self.dragging_intensity = False
        if self.brightness_timer or self.pending_brightness is not None:
            self.flush_brightness()
        if self.temp_timer:
            self.flush_temperature()
        if self.save_timer:
            self.flush_save()
        self.window.set_visible(False)
        return True

    def focus_changed(self, window, *_):
        if not window.get_visible():
            return
        if window.is_active():
            self.focused_once = True
            self.cancel_timer("dismiss_timer")
        elif self.focused_once and not self.dismiss_timer:
            self.dismiss_timer = GLib.timeout_add(120, self.dismiss_if_unfocused)

    def dismiss_if_unfocused(self):
        self.dismiss_timer = 0
        if self.window.get_visible() and not self.window.is_active() and not self.busy():
            self.close()
        return False

    # --- state -----------------------------------------------------------------
    def sync_brightness(self):
        if (not self.device or self.dragging_brightness or self.brightness_timer
                or self.brightness_in_flight or self.pending_brightness is not None):
            return
        percent = brightness_percent(self.device)
        if percent is None:
            return
        clamped = max(MIN_BRIGHTNESS, percent)
        if round(self.brightness.get_value()) == clamped:
            return
        self.updating = True
        try:
            self.brightness.set_value(clamped)
        finally:
            self.updating = False

    def update_night_ui(self):
        self.intensity.set_sensitive(self.state["night"])
        if self.gamma_error and self.state["night"]:
            self.kelvin.set_text(f"Night light unavailable ({self.gamma_error})")
        else:
            self.kelvin.set_text(f"Color temperature: {temperature(self.state)} K")

    def update_gray_ui(self):
        if self.gray_error and self.state["grayscale"]:
            self.gray_note.set_text(f"Grayscale unavailable ({self.gray_error})")
            self.gray_note.set_visible(True)
        else:
            self.gray_note.set_visible(False)

    def sync_widgets(self):
        self.sync_brightness()
        self.updating = True
        try:
            if self.night.get_active() != self.state["night"]:
                self.night.set_active(self.state["night"])
            if round(self.intensity.get_value()) != self.state["intensity"]:
                self.intensity.set_value(self.state["intensity"])
            self.update_night_ui()
            if self.gray.get_active() != self.state["grayscale"]:
                self.gray.set_active(self.state["grayscale"])
            self.update_gray_ui()
        finally:
            self.updating = False

    def poll_brightness(self):
        if not self.window.get_visible():
            self.poll_timer = 0
            return False
        self.sync_brightness()
        return True

    def flush_save(self):
        self.cancel_timer("save_timer")
        try:
            save_state(self.state)
        except OSError:
            pass
        return False

    def signal_waybar(self):
        self.spawn_async(["pkill", f"-RTMIN+{WAYBAR_SIGNAL}", "-x", ".waybar-wrapped"])

    def set_option(self, key, value):
        if self.updating or self.state[key] == value:
            return
        self.state[key] = value
        self.flush_save()
        if key == "grayscale":
            self.apply_grayscale()
        else:
            self.update_night_ui()
            self.flush_temperature(allow_start=True)
        self.signal_waybar()

    def intensity_changed(self, scale):
        if self.updating:
            return
        value = round(scale.get_value())
        if self.state["intensity"] == value:
            return
        self.state["intensity"] = value
        self.update_night_ui()
        if not self.temp_timer:
            self.temp_timer = GLib.timeout_add(40, self.flush_temperature)
        self.cancel_timer("save_timer")
        self.save_timer = GLib.timeout_add(200, self.flush_save)

    def flush_intensity(self):
        if self.temp_timer or (self.state["night"] and not self.gamma_available):
            self.flush_temperature(allow_start=True)
        if self.save_timer:
            self.flush_save()

    def flush_temperature(self, allow_start=False):
        self.cancel_timer("temp_timer")
        self.apply_temperature(allow_start=allow_start)
        return False

    def gamma_appeared(self, *_):
        self.gamma_available = True
        self.gamma_starting = False
        self.gamma_error = None
        self.update_night_ui()
        self.apply_temperature(allow_start=False)

    def gamma_vanished(self, *_):
        self.gamma_available = False
        self.gamma_error = "daemon not running"
        self.update_night_ui()
        if self.state["night"]:
            self.ensure_gamma_daemon()

    def ensure_gamma_daemon(self):
        if self.gamma_starting:
            return
        self.gamma_starting = True
        self.gamma_error = "starting daemon…"
        self.update_night_ui()

        def done(ok):
            self.gamma_starting = False
            if not ok and not self.gamma_available:
                self.gamma_error = "wl-gammarelay failed"
                self.update_night_ui()

        self.spawn_async(["systemctl", "--user", "start", "wl-gammarelay.service"], done)

    def session_bus(self):
        if self.bus is None:
            self.bus = Gio.bus_get_sync(Gio.BusType.SESSION)
        return self.bus

    def apply_temperature(self, allow_start=False):
        if not self.gamma_available:
            if allow_start and self.state["night"]:
                self.ensure_gamma_daemon()
            return
        try:
            bus = self.session_bus()
        except GLib.Error:
            self.gamma_error = "session bus unavailable"
            self.update_night_ui()
            return

        def done(conn, result):
            try:
                conn.call_finish(result)
            except GLib.Error:
                self.gamma_available = False
                if allow_start and self.state["night"]:
                    self.ensure_gamma_daemon()
                else:
                    self.gamma_error = "wl-gammarelay error"
                    self.update_night_ui()
                return
            if self.gamma_error is not None:
                self.gamma_error = None
                self.update_night_ui()

        bus.call(
            "rs.wl-gammarelay", "/",
            "org.freedesktop.DBus.Properties", "Set",
            GLib.Variant("(ssv)", ("rs.wl.gammarelay", "Temperature",
                                   GLib.Variant("q", temperature(self.state)))),
            None, Gio.DBusCallFlags.NONE, 2000, None, done)

    def brightness_changed(self, scale):
        if self.updating:
            return
        self.pending_brightness = max(MIN_BRIGHTNESS, round(scale.get_value()))
        self.cancel_timer("brightness_timer")
        self.brightness_timer = GLib.timeout_add(60, self.flush_brightness)

    def flush_brightness(self):
        self.cancel_timer("brightness_timer")
        if self.pending_brightness is None or self.brightness_in_flight:
            return False
        target = self.pending_brightness
        self.pending_brightness = None
        self.brightness_in_flight = True
        proc = self.spawn_async(["brightnessctl", "-q", "set", f"{target}%"],
                                self.brightness_done)
        if proc is None:
            self.brightness_in_flight = False
        return False

    def brightness_done(self, _ok):
        self.brightness_in_flight = False
        if self.pending_brightness is not None:
            self.flush_brightness()

    # --- hardware DRM CTM grayscale (via niri IPC) -------------------------------
    def monitors_changed(self, *_):
        # Re-apply temperature and CTM saturation shortly after hotplug so newly
        # connected outputs pick up both wl-gammarelay and grayscale state.
        self.cancel_timer("monitor_temp_timer")
        self.monitor_temp_timer = GLib.timeout_add(300, self.reapply_after_hotplug)

    def reapply_after_hotplug(self):
        self.monitor_temp_timer = 0
        self.apply_temperature(allow_start=False)
        self.apply_grayscale()
        return False

    def apply_grayscale(self):
        saturation = 0.0 if self.state["grayscale"] else 1.0
        ok, err = set_niri_saturation(saturation)
        self.gray_error = None if ok else err
        self.update_gray_ui()


if __name__ == "__main__":
    raise SystemExit(DisplayPanel().run([]))
