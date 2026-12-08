#!/usr/bin/env python3
"""Layer-shell display popup: backlight, night light (wl-gammarelay-rs) and grayscale.

Grayscale maps a full-screen, input-less overlay per monitor in the "grayscale-filter"
namespace; a niri layer rule desaturates everything behind it (non-xray background effect).
"""
import json
import os
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Gdk", "4.0")
gi.require_version("Gtk4LayerShell", "1.0")
import cairo  # noqa: E402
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


def clear_input_region(window):
    """Give a layer-shell overlay an empty input region so pointer events pass through."""
    surface = window.get_surface()
    if surface is not None:
        surface.set_input_region(cairo.Region())


CSS = b"""
window { background: transparent; }
window#grayscale-overlay { background: rgba(0, 0, 0, 0.004); }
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
        self.overlays = {}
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
        self.sync_overlays()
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
        for overlay in self.overlays.values():
            overlay.destroy()
        self.overlays.clear()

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
        # Sit on TOP (above windows and Waybar on BOTTOM) so grayscale-filter on
        # OVERLAY consistently covers the popup whether opened before or after it.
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
        card.append(self.row("color-select-symbolic", "Grayscale", self.gray))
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

    # --- grayscale overlay -------------------------------------------------------
    def make_overlay(self, monitor):
        overlay = Gtk.Window(application=self, title="Grayscale filter")
        overlay.set_name("grayscale-overlay")
        overlay.set_decorated(False)
        # GTK skips frames for a fully transparent window, so the background is
        # rgba(0,0,0,1/255) (see CSS); niri needs a committed buffer to apply the effect.
        overlay.set_child(Gtk.Box(hexpand=True, vexpand=True, can_target=False))
        GtkLayerShell.init_for_window(overlay)
        GtkLayerShell.set_namespace(overlay, "grayscale-filter")
        GtkLayerShell.set_layer(overlay, GtkLayerShell.Layer.OVERLAY)
        GtkLayerShell.set_keyboard_mode(overlay, GtkLayerShell.KeyboardMode.NONE)
        GtkLayerShell.set_exclusive_zone(overlay, -1)
        if monitor is not None:
            GtkLayerShell.set_monitor(overlay, monitor)
        for edge in (GtkLayerShell.Edge.TOP, GtkLayerShell.Edge.BOTTOM,
                     GtkLayerShell.Edge.LEFT, GtkLayerShell.Edge.RIGHT):
            GtkLayerShell.set_anchor(overlay, edge, True)
        # Empty input region: re-apply on every realize and map so clicks always pass through.
        overlay.connect("realize", clear_input_region)
        overlay.connect("map", clear_input_region)
        overlay.connect(
            "destroy",
            lambda w, m=monitor: self.overlays.pop(m, None) if self.overlays.get(m) is w else None,
        )
        return overlay

    def current_monitors(self):
        if self.monitors is None:
            return [None]
        items = [self.monitors.get_item(i) for i in range(self.monitors.get_n_items())]
        return items or [None]

    def sync_overlays(self):
        wanted = self.current_monitors()
        wanted_set = set(wanted)
        for mon in list(self.overlays):
            if mon not in wanted_set:
                self.overlays.pop(mon).destroy()
        for mon in wanted:
            if mon not in self.overlays:
                self.overlays[mon] = self.make_overlay(mon)
        self.apply_grayscale()

    def monitors_changed(self, *_):
        self.sync_overlays()
        # Re-apply temperature shortly after hotplug in case wl-gammarelay bound a new output.
        self.cancel_timer("monitor_temp_timer")
        self.monitor_temp_timer = GLib.timeout_add(300, self.reapply_after_hotplug)

    def reapply_after_hotplug(self):
        self.monitor_temp_timer = 0
        self.apply_temperature(allow_start=False)
        return False

    def apply_grayscale(self):
        visible = self.state["grayscale"]
        if visible and not self.overlays:
            for mon in self.current_monitors():
                self.overlays[mon] = self.make_overlay(mon)
        for overlay in list(self.overlays.values()):
            overlay.set_visible(visible)


if __name__ == "__main__":
    raise SystemExit(DisplayPanel().run([]))
