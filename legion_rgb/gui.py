"""GTK panel and StatusNotifierItem. All lighting changes use the daemon socket."""
import gi
gi.require_version('Gtk', '4.0')
gi.require_version('Adw', '1')
from gi.repository import Adw, Gdk, Gio, GLib, Gtk

from .control import call

ITEM = 'org.kde.StatusNotifierItem'
WATCHER = 'org.kde.StatusNotifierWatcher'
TRAY_XML = f"""<node><interface name="{ITEM}">
<method name="Activate"><arg type="i" direction="in"/><arg type="i" direction="in"/></method>
<method name="SecondaryActivate"><arg type="i" direction="in"/><arg type="i" direction="in"/></method>
<method name="ContextMenu"><arg type="i" direction="in"/><arg type="i" direction="in"/></method>
<property name="Category" type="s" access="read"/><property name="Id" type="s" access="read"/>
<property name="Title" type="s" access="read"/><property name="Status" type="s" access="read"/>
<property name="IconName" type="s" access="read"/><property name="ItemIsMenu" type="b" access="read"/>
</interface></node>"""


class Panel(Adw.Application):
    def __init__(self):
        super().__init__(application_id='io.github.legionrgb.Panel')
        self.window = None
        self.tray = False
        self.state = None
        self.syncing = False

    def do_activate(self):
        if not self.window:
            self.build()
            self.register_tray()
        self.refresh()
        self.window.present()

    def register_tray(self):
        conn = self.get_dbus_connection()
        props = dict(Category='Hardware', Id='legion-rgb', Title='Legion RGB',
                     Status='Active', IconName='input-keyboard', ItemIsMenu=False)

        def activate(bus, sender, path, iface, method, args, invocation):
            self.activate()
            invocation.return_value(None)

        def prop(bus, sender, path, iface, name):
            value = props[name]
            return GLib.Variant('b' if type(value) is bool else 's', value)

        spec = Gio.DBusNodeInfo.new_for_xml(TRAY_XML)
        conn.register_object('/StatusNotifierItem', spec.interfaces[0], activate, prop, None)

        def appeared(bus, name, owner):
            try:
                bus.call_sync(WATCHER, '/StatusNotifierWatcher', WATCHER, 'RegisterStatusNotifierItem',
                              GLib.Variant('(s)', ('/StatusNotifierItem',)), None,
                              Gio.DBusCallFlags.NONE, 2000, None)
                self.tray = True
            except GLib.Error:
                self.tray = False

        def vanished(*_):
            self.tray = False
            if not self.window.get_visible():
                self.quit()

        Gio.bus_watch_name_on_connection(conn, WATCHER, Gio.BusNameWatcherFlags.NONE,
                                         appeared, vanished)

    def refresh(self, *command):
        try:
            args = ('status',) if command == ('poll',) else command or ('status',)
            state = call(*args)
            self.state = state
            self.syncing = True
            try:
                ambient = state['enabled'] and state['mode'] == 'ambient'
                if ambient or command != ('poll',) or not self.brightness.get_sensitive():
                    self.brightness.set_value(state['brightness'])
                self.brightness.set_sensitive(not ambient)
                self.set_brightness_button.set_sensitive(not ambient)
                mode = state['mode'] if state['enabled'] else 'off'
                selected = 'static' if mode == 'custom' else mode
                for name, widget in self.modes.items():
                    active = name == selected
                    widget.set_active(active)
                    if active:
                        widget.add_css_class('suggested-action')
                    else:
                        widget.remove_css_class('suggested-action')
                self.color_row.set_visible(selected == 'static')
                self.show_zone_color()
            finally:
                self.syncing = False
            message = f"{mode.title()} · {state['backend']}"
            if mode == 'ambient':
                message = ('Ambient · matching screen color' if state['capture_active']
                           else 'Ambient · connecting to video' if state.get('source_selected')
                           else 'Ambient · select a monitor')
            self.status.set_label(state['error'] or message)
        except (OSError, ValueError, KeyError) as exc:
            self.status.set_label(f'Lighting controls · {exc}')

    def show_zone_color(self, *_):
        if not self.state:
            return
        index = max(0, self.zone.get_selected() - 1)
        rgba = Gdk.RGBA()
        rgba.parse('#' + self.state['colors'][index])
        if not self.picker.get_rgba().equal(rgba):
            syncing = self.syncing
            self.syncing = True
            try:
                self.picker.set_rgba(rgba)
            finally:
                self.syncing = syncing

    def choose_mode(self, mode):
        if self.syncing:
            return
        if mode == 'static':
            self.apply_color()
        elif mode == 'ambient':
            self.refresh('ambient')
        else:
            self.refresh('effect', mode)

    def apply_color(self, *_):
        rgb = self.picker_hex()
        zone = self.zone.get_selected()
        if zone:
            self.refresh('zone', zone, rgb)
        else:
            self.refresh('static', rgb)

    def color_changed(self, *_):
        if self.syncing or not self.state or not self.state['enabled']:
            return
        if self.state['mode'] not in ('static', 'custom'):
            return
        self.apply_color()

    def picker_hex(self):
        color = self.picker.get_rgba()
        return ''.join(f'{round(v * 255):02x}' for v in (color.red, color.green, color.blue))

    def build(self):
        self.window = Adw.ApplicationWindow(application=self, title='Legion RGB')
        self.window.set_default_size(430, 340)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        for edge in ('top', 'bottom', 'start', 'end'):
            getattr(box, f'set_margin_{edge}')(16)
        self.window.set_content(box)
        header = Adw.HeaderBar()
        box.append(header)
        self.status = Gtk.Label(wrap=True)
        box.append(self.status)

        def row():
            widget = Gtk.Box(spacing=8, halign=Gtk.Align.CENTER)
            box.append(widget)
            return widget

        def button(parent, label, action):
            b = Gtk.Button(label=label)
            b.connect('clicked', lambda *_: action())
            parent.append(b)
            return b

        controls = row()
        self.modes = {}
        for name in ('static', 'breathe', 'wave', 'ambient'):
            toggle = Gtk.ToggleButton(label=name.title())
            if self.modes:
                toggle.set_group(self.modes['static'])
            toggle.connect('clicked', lambda _, mode=name: self.choose_mode(mode))
            self.modes[name] = toggle
            controls.append(toggle)

        self.color_row = row()
        rgba = Gdk.RGBA()
        rgba.parse('#ffffff')
        self.picker = Gtk.ColorDialogButton(dialog=Gtk.ColorDialog(with_alpha=False), rgba=rgba)
        self.color_row.append(self.picker)
        self.zone = Gtk.DropDown.new_from_strings(['All zones'] + [f'Zone {i}' for i in range(1, 25)])
        self.color_row.append(self.zone)
        self.zone.connect('notify::selected', self.show_zone_color)
        # Only a user-confirmed color change should write a static frame.
        self.picker.connect('notify::rgba', self.color_changed)
        box.append(Gtk.Label(label='Brightness (%)'))
        self.brightness = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, 100, 1)
        self.brightness.set_draw_value(True)
        self.brightness.set_digits(0)
        box.append(self.brightness)
        controls = row()
        self.set_brightness_button = button(controls, 'Set brightness', lambda: self.refresh('brightness', round(self.brightness.get_value())))
        button(controls, 'Off', lambda: self.refresh('off'))
        button(controls, 'Restore', lambda: self.refresh('restore'))
        button(controls, 'Quit panel', self.quit)

        def closing(window):
            if self.tray:
                window.hide()
            return self.tray

        self.window.connect('close-request', closing)

        def update_status():
            if self.window.get_visible():
                self.refresh('poll')
            return True

        GLib.timeout_add_seconds(2, update_status)


def main():
    return Panel().run(None)
