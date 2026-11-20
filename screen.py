#!/usr/bin/python

import argparse
import json
import logging
import os
import glob
import subprocess
import pathlib
import re
import traceback  # noqa
import locale
import sys
import gi

gi.require_version("Gtk", "3.0")
from gi.repository import Gtk, Gdk, GLib, Pango, GdkPixbuf
from importlib import import_module
from jinja2 import Environment
from signal import SIGTERM

from ks_includes import functions
from ks_includes.KlippyWebsocket import KlippyWebsocket
from ks_includes.KlippyRest import KlippyRest
from ks_includes.files import KlippyFiles
from ks_includes.KlippyGtk import KlippyGtk
from ks_includes.printer import Printer
from ks_includes.widgets.keyboard import Keyboard
from ks_includes.config import KlipperScreenConfig
from panels.base_panel import BasePanel

logging.getLogger("urllib3").setLevel(logging.WARNING)

setLocalMode = False
CAMTEST_IMAGE_SIZE = 600

PRINTER_BASE_STATUS_OBJECTS = [
    'bed_mesh',
    'configfile',
    'display_status',
    'extruder',
    'fan',
    'gcode_move',
    'heater_bed',
    'idle_timeout',
    'pause_resume',
    'print_stats',
    'toolhead',
    'virtual_sdcard',
    'webhooks',
    'motion_report',
    'firmware_retraction',
    'exclude_object',
    'manual_probe',
    'purge_sensing',
]

klipperscreendir = pathlib.Path(__file__).parent.resolve()


def set_text_direction(lang=None):
    rtl_languages = ['he']
    if lang is None:
        for lng in rtl_languages:
            if locale.getlocale()[0].startswith(lng):
                lang = lng
                break
    if lang in rtl_languages:
        Gtk.Widget.set_default_direction(Gtk.TextDirection.RTL)
        logging.debug("Enabling RTL mode")
        return False
    Gtk.Widget.set_default_direction(Gtk.TextDirection.LTR)
    return True


def state_execute(callback):
    callback()
    return False


class KlipperScreen(Gtk.Window):
    """ Class for creating a screen for Klipper via HDMI """
    CAMERA_CROP = (0.28, 0.21, 0.28, 0.50)
    _cur_panels = []
    connecting = False
    connecting_to_printer = None
    connected_printer = None
    files = None
    keyboard = None
    load_panel = {}
    panels = {}
    popup_message = None
    screensaver = None
    printers = printer = None
    subscriptions = []
    updating = False
    _ws = None
    screensaver_timeout = None
    reinit_count = 0
    max_retries = 4
    initialized = initializing = False
    popup_timeout = None

    def get_is_local_mode(self):
        return setLocalMode

    def __init__(self, args, version):
        try:
            super().__init__(title="Foodian3.0")
        except Exception as e:
            logging.exception(e)
            raise RuntimeError from e
        self.blanking_time = 600
        self.use_dpms = True
        self.apiclient = None
        self.version = version
        self.CAMTEST_IMAGE_SIZE = CAMTEST_IMAGE_SIZE
        self.dialogs = []
        self.confirm = None
        self.panels_reinit = []

        configfile = os.path.normpath(os.path.expanduser(args.configfile))

        self._config = KlipperScreenConfig(configfile, self)
        self.lang_ltr = set_text_direction(self._config.get_main_config().get("language", None))
        self.env = Environment(extensions=["jinja2.ext.i18n"], autoescape=True)
        self.env.install_gettext_translations(self._config.get_lang())

        self.connect("key-press-event", self._key_press_event)
        self.connect("configure_event", self.update_size)
        monitor = Gdk.Display.get_default().get_primary_monitor()
        if monitor is None:
            monitor = Gdk.Display.get_default().get_monitor(0)
        if monitor is None:
            raise RuntimeError("Couldn't get default monitor")
        
        if setLocalMode:
            self.width = self._config.get_main_config().getint("width", 1024)
            self.height = self._config.get_main_config().getint("height", 600)
            self.set_default_size(self.width, self.height)
            self.set_size_request(self.width, self.height)
            self.set_resizable(False)
        else:    
            self.width = self._config.get_main_config().getint("width", monitor.get_geometry().width)
            self.height = self._config.get_main_config().getint("height", monitor.get_geometry().height)
            self.set_default_size(self.width, self.height)
            self.set_size_request(self.width, self.height)
            self.set_resizable(False)
            if not (self._config.get_main_config().get("width") or self._config.get_main_config().get("height")):
                self.fullscreen()
        self.aspect_ratio = self.width / self.height
        self.vertical_mode = self.aspect_ratio < 1.0
        logging.info(f"Screen resolution: {self.width}x{self.height}")
        self.theme = self._config.get_main_config().get('theme')
        self.show_cursor = self._config.get_main_config().getboolean("show_cursor", fallback=setLocalMode)
        self.gtk = KlippyGtk(self)
        self.init_style()
        self.set_icon_from_file(os.path.join(klipperscreendir, "styles", "icon.svg"))

        self.base_panel = BasePanel(self, title="Base Panel")
        self.add(self.base_panel.main_grid)
        self.show_all()
        if self.show_cursor:
            self.get_window().set_cursor(
                Gdk.Cursor.new_for_display(Gdk.Display.get_default(), Gdk.CursorType.ARROW))
            os.system("xsetroot  -cursor_name  arrow")
        else:
            self.get_window().set_cursor(
                Gdk.Cursor.new_for_display(Gdk.Display.get_default(), Gdk.CursorType.BLANK_CURSOR))
            os.system("xsetroot  -cursor ks_includes/emptyCursor.xbm ks_includes/emptyCursor.xbm")
        # self.base_panel.activate()
        if self._config.errors:
            self.show_error_modal("Invalid config file", self._config.get_errors())
            # Prevent this dialog from being destroyed
            self.dialogs = []
        self.set_screenblanking_timeout(self._config.get_main_config().get('screen_blanking'))

        self.cam_images = []
        self.cam_current_index = 0
        self.cam_dialog = None
        self.camtest_preview_mode = False
        self.camcalib_dialog = None

        self.initial_connection()

    def initial_connection(self):
        self.printers = self._config.get_printers()
        state_callbacks = {
            "disconnected": self.state_disconnected,
            "error": self.state_error,
            "paused": self.state_printing,
            "printing": self.state_printing,
            "heating": self.state_printing,
            "print_error": self.state_print_error,
            "calibration_error": self.state_calibration_error,
            "ready": self.state_ready,
            "startup": self.state_startup,
            "shutdown": self.state_shutdown,
            "camcalib": self.state_camcalib,
        }
        for printer in self.printers:
            printer["data"] = Printer(state_execute, state_callbacks, self.process_busy_state)
        default_printer = self._config.get_main_config().get('default_printer')
        logging.debug(f"Default printer: {default_printer}")
        if [True for p in self.printers if default_printer in p]:
            logging.debug("Default printer: case1")
            self.connect_printer(default_printer)
        elif len(self.printers) == 1:
            pname = list(self.printers[0])[0]
            logging.debug(f"Default printer: case2 {pname}")
            self.connect_printer(pname)
        else:
            logging.debug("Default printer: case3")
            self.base_panel.show_printer_select(True)
            self.show_printer_select()

    def connect_printer(self, name):
        self.connecting_to_printer = name
        if self._ws is not None and self._ws.connected:
            self._ws.close()
            self.connected_printer = None
            self.printer.state = "disconnected"
            if self.files:
                self.files.reset()
                self.files = None

        self.connecting = True
        self.initialized = False

        ind = 0
        logging.info(f"Connecting to printer: {name}")
        for printer in self.printers:
            if name == list(printer)[0]:
                ind = self.printers.index(printer)
                break

        self.printer = self.printers[ind]["data"]
        self.apiclient = KlippyRest(self,
            self.printers[ind][name]["moonraker_host"],
            self.printers[ind][name]["moonraker_port"],
            self.printers[ind][name]["moonraker_api_key"],
        )

        if setLocalMode:
            self.printer.update_local_mode(setLocalMode)

        self.printer_initializing(_("Connecting to %s") % _(name), remove=True)

        self._ws = KlippyWebsocket(self,
                                   {
                                       "on_connect": self.init_printer,
                                       "on_message": self._websocket_callback,
                                       "on_close": self.websocket_disconnected
                                   },
                                   self.printers[ind][name]["moonraker_host"],
                                   self.printers[ind][name]["moonraker_port"],
                                   )

        self.files = KlippyFiles(self)
        self._ws.initial_connect()
        logging.info("Websocket thread started")

    def ws_subscribe(self):
        requested_updates = {
            "objects": {
                "bed_mesh": ["profile_name", "mesh_max", "mesh_min", "probed_matrix", "profiles"],
                "configfile": ["config"],
                "display_status": ["progress", "message"],
                "fan": ["speed"],
                "gcode_move": ["extrude_factor", "gcode_position", "homing_origin", "speed_factor", "speed"],
                "idle_timeout": ["state"],
                "pause_resume": ["is_paused"],
                "print_stats": ["print_duration", "total_duration", "filament_used", "filename", "state", "message",
                                "info", "total_time", "bed_center_calibration_active", "filament_remaining",
                                "temp", "humi", "available_camera", "available_bed_mesh", "available_input_shaper", "available_z_calibration",
                                "available_purge_sensing"],
                "toolhead": ["homed_axes", "estimated_print_time", "print_time", "position", "extruder",
                             "max_accel", "max_accel_to_decel", "max_velocity", "square_corner_velocity"],
                "virtual_sdcard": ["file_position", "is_active", "progress"],
                "webhooks": ["state", "state_message"],
                "firmware_retraction": ["retract_length", "retract_speed", "unretract_extra_length", "unretract_speed"],
                "motion_report": ["live_position", "live_velocity", "live_extruder_velocity"],
                "exclude_object": ["current_object", "objects", "excluded_objects"],
                "manual_probe": ['is_active'],
                "purge_sensing": ["is_detect", "value", "max_value", "loading_done"],
            }
        }
        for extruder in self.printer.get_tools():
            requested_updates['objects'][extruder] = [
                "target", "temperature", "pressure_advance", "smooth_time", "power"]
        for h in self.printer.get_heaters():
            requested_updates['objects'][h] = ["target", "temperature", "power"]
        for f in self.printer.get_fans():
            requested_updates['objects'][f] = ["speed"]
        for f in self.printer.get_filament_sensors():
            requested_updates['objects'][f] = ["enabled", "filament_detected"]
        for p in self.printer.get_output_pins():
            requested_updates['objects'][p] = ["value"]

        self.ws_subscription = requested_updates
        self._ws.klippy.object_subscription(requested_updates)

    def _load_panel(self, panel, *args, **kwargs):
        if panel not in self.load_panel:
            logging.debug(f"Loading panel: {panel}")
            panel_path = os.path.join(os.path.dirname(__file__), 'panels', f"{panel}.py")
            logging.info(f"Panel path: {panel_path}")
            if not os.path.exists(panel_path):
                logging.error(f"Panel {panel} does not exist")
                raise FileNotFoundError(os.strerror(2), "\n" + panel_path)

            module = import_module(f"panels.{panel}")
            if not hasattr(module, "create_panel"):
                raise ImportError(f"Cannot locate create_panel function for {panel}")
            self.load_panel[panel] = getattr(module, "create_panel")

        try:
            return self.load_panel[panel](*args, **kwargs)
        except Exception as e:
            logging.exception(e)
            raise RuntimeError(f"Unable to create panel: {panel}\n{e}") from e

    def show_panel(self, panel_name, panel_type, title, remove=None, pop=True, **kwargs):
        try:
            if remove == 2:
                self._remove_all_panels()
                self.panels_reinit = list(self.panels)
            elif remove == 1:
                self._remove_current_panel(pop)
            if panel_name not in self.panels:
                try:
                    self.panels[panel_name] = self._load_panel(panel_type, self, title, **kwargs)
                except Exception as e:

                    if panel_name in self.panels:
                        del self.panels[panel_name]
                    self.show_error_modal(f"Unable to load panel {panel_type}", f"{e}")
                    return
            elif 'extra' in kwargs:
                logging.info(f"extra: {kwargs['extra']}")
                self.panels[panel_name].__init__(self, title, **kwargs)

            self._cur_panels.append(panel_name)
            if panel_name in self.panels_reinit:
                logging.info("Reinitializing panel")
                self.panels[panel_name].__init__(self, title, **kwargs)
                self.panels_reinit.remove(panel_name)
            self.attach_panel(panel_name)
        except Exception as e:
            logging.exception(f"Error attaching panel:\n{e}")

    def attach_panel(self, panel_name):
        self.base_panel.add_content(self.panels[panel_name])
        logging.debug(f"Current panel hierarchy: {' > '.join(self._cur_panels[1:])}")
        current_hierarchy = ' > '.join(self._cur_panels[1:])
        self.base_panel.set_hierarchy(current_hierarchy)

        if len(self._cur_panels) > 1:
            self.base_panel.set_titlebar_style(self._cur_panels[1])
        else:
            self.base_panel.set_titlebar_style()

        self.base_panel.show_back(len(self._cur_panels) > 1)
        for panels in self._cur_panels:
            if "replacefoodink" in panels:
                self.base_panel.hide_side_buttons(True)
                break
        if hasattr(self.panels[panel_name], "process_update"):
            self.add_subscription(panel_name)
            self.process_update("notify_status_update", self.printer.data)
            self.process_update("notify_busy", self.printer.busy)
        if hasattr(self.panels[panel_name], "activate"):
            self.panels[panel_name].activate()
        self.show_all()

        action_bar_hide_list = ["tool", "main_panel", "splash_screen", "settings", "job_status"]
        if panel_name in action_bar_hide_list:
            self.base_panel.action_bar.hide()
        else:
            self.base_panel.action_bar.show_all()

        is_replace = self._cur_panels[-1] == "print"
        self.base_panel.replace_action_bar(is_replace)
        
    def request_refresh(self, widget=None):
        if len(self._cur_panels) > 0  and self._cur_panels[-1] == "print":
            self.panels['print']._refresh_files()

    def show_popup_message(self, message, level=3):
        self.close_screensaver()
        if self.popup_message is not None:
            self.close_popup_message()

        translateHandler = {
            "Must home extruder axis (4) first.": _("Must home extruder axis (4) first."),
            "Must home first": _("Must home first"),
            "Unknown command": _("Unknown command"),
            "Purge sensing not detected after maximum retries.": _("Purge sensing not detected after maximum retries."),
        }

        if "Move out of range" in message:
            axes = ['x', 'y', 'z', 'e']
            match = re.search(r"Move out of range:\s*(.*)", message)
            if match:
                values = re.findall(
                    r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?",
                    match.group(1))
                if len(values) >= len(axes):
                    cmd_values = [float(value) for value in values[:4]]
                    poslimits = self.printer.get_poslimits()
                    for axis, value in zip(axes, cmd_values):
                        limits = poslimits.get(axis, {})
                        min_pos, max_pos = limits.get('min'), limits.get('max')
                        if ((min_pos is not None and value < min_pos)
                                or (max_pos is not None and value > max_pos)):
                            if axis == 'e':
                                message = _(
                                    "Move out of range on extruder : "
                                    "[%(min)s %(max)s]. Cmd : %(cmd)s") % {
                                        "min": min_pos, "max": max_pos,
                                        "cmd": value}
                            else:
                                message = _(
                                    "Move out of range on axis %(axis)s : "
                                    "[%(min)s %(max)s]. Cmd : %(cmd)s") % {
                                        "axis": axis.upper(), "min": min_pos,
                                        "max": max_pos, "cmd": value}
                            break
        elif "Must home axis" in message:
            parts = message.split(" ")
            axis = parts[3]
            message = message.replace(f"Must home axis {axis} first", _("Must home axis %(axis)s first.") % {"axis": parts[3]})
        else:
            for klipperText, translatedText in translateHandler.items():
                if klipperText in message:
                    message = message.replace(klipperText, translatedText)

        msg = Gtk.Button(label=f"{message}")
        msg.set_hexpand(True)
        msg.set_vexpand(True)
        msg.get_child().set_line_wrap(True)
        msg.get_child().set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
        msg.get_child().set_max_width_chars(40)
        msg.connect("clicked", self.close_popup_message)
        msg.get_style_context().add_class("message_popup")
        if level == 1:
            msg.get_style_context().add_class("message_popup_echo")
        elif level == 2:
            msg.get_style_context().add_class("message_popup_warning")
        else:
            msg.get_style_context().add_class("message_popup_error")

        popup = Gtk.Popover.new(self.base_panel.titlebar)
        popup.get_style_context().add_class("message_popup_popover")
        popup.set_size_request(self.width * .9, -1)
        popup.set_halign(Gtk.Align.CENTER)
        popup.add(msg)
        popup.popup()

        self.popup_message = popup
        self.popup_message.show_all()

        if self._config.get_main_config().getboolean('autoclose_popups', True):
            if self.popup_timeout is not None:
                GLib.source_remove(self.popup_timeout)
                self.popup_timeout = None
            self.popup_timeout = GLib.timeout_add_seconds(10, self.close_popup_message)

        return False

    def close_popup_message(self, widget=None):
        if self.popup_message is None:
            return
        self.popup_message.popdown()
        if self.popup_timeout is not None:
            GLib.source_remove(self.popup_timeout)
        self.popup_message = self.popup_timeout = None
        return False

    def show_error_modal(self, err, e=""):
        logging.error(f"Showing error modal: {err} {e}")

        title = Gtk.Label()
        title.set_markup(f"<b>{err}</b>\n")
        title.set_line_wrap(True)
        title.set_halign(Gtk.Align.START)
        title.set_hexpand(True)
        version = Gtk.Label(label=f"{self.version}")
        version.set_halign(Gtk.Align.END)

        message = Gtk.Label(label=f"{e}")
        message.set_line_wrap(True)
        scroll = self.gtk.ScrolledWindow()
        scroll.set_vexpand(True)
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroll.add(message)

        help_msg = _("Provide KlipperScreen.log when asking for help.\n")
        help_msg += _("Foodian3.0 Screen will reboot")
        help_notice = Gtk.Label(label=help_msg)
        help_notice.set_line_wrap(True)

        grid = Gtk.Grid()
        grid.attach(title, 0, 0, 1, 1)
        grid.attach(version, 1, 0, 1, 1)
        grid.attach(Gtk.Separator(), 0, 1, 2, 1)
        grid.attach(scroll, 0, 2, 2, 1)
        grid.attach(help_notice, 0, 3, 2, 1)

        buttons = [
            {"name": _("Go Back"), "response": Gtk.ResponseType.CANCEL}
        ]
        dialog = self.gtk.Dialog(self, buttons, grid, self.error_modal_response)
        dialog.set_title(_("Error"))
        action_area = dialog.get_action_area()
        action_area.set_halign(Gtk.Align.CENTER)
        action_area.set_homogeneous(True)

    def error_modal_response(self, dialog, response_id):
        self.gtk.remove_dialog(dialog)
        self.restart_ks()

    def restart_ks(self, *args):
        logging.debug(f"Restarting {sys.executable} {' '.join(sys.argv)}")
        os.execv(sys.executable, ['python'] + sys.argv)
        self._ws.send_method("machine.services.restart", {"service": "KlipperScreen"})  # Fallback

    def init_style(self):
        settings = Gtk.Settings.get_default()
        settings.set_property("gtk-theme-name", "Adwaita")
        settings.set_property("gtk-application-prefer-dark-theme", False)
        css_data = pathlib.Path(os.path.join(klipperscreendir, "styles", "base.css")).read_text()

        with open(os.path.join(klipperscreendir, "styles", "base.conf")) as f:
            style_options = json.load(f)
        # Load custom theme
        theme = os.path.join(klipperscreendir, "styles", self.theme)
        theme_style = os.path.join(theme, "style.css")
        theme_style_conf = os.path.join(theme, "style.conf")

        if os.path.exists(theme_style):
            if setLocalMode:
                with open(theme_style, "r", encoding="utf-8") as css:
                    css_data += css.read()
            else:
                with open(theme_style) as css:
                    css_data += css.read()
        if os.path.exists(theme_style_conf):
            try:
                with open(theme_style_conf) as f:
                    style_options.update(json.load(f))
            except Exception as e:
                logging.error(f"Unable to parse custom template conf file:\n{e}")

        self.gtk.color_list = style_options['graph_colors']

        for i in range(len(style_options['graph_colors']['extruder']['colors'])):
            num = "" if i == 0 else i
            css_data += "\n.graph_label_extruder%s {border-left-color: #%s}" % (
                num,
                style_options['graph_colors']['extruder']['colors'][i]
            )
        for i in range(len(style_options['graph_colors']['bed']['colors'])):
            css_data += "\n.graph_label_heater_bed%s {border-left-color: #%s}" % (
                "" if i == 0 else i + 1,
                style_options['graph_colors']['bed']['colors'][i]
            )
        for i in range(len(style_options['graph_colors']['fan']['colors'])):
            css_data += "\n.graph_label_fan_%s {border-left-color: #%s}" % (
                i + 1,
                style_options['graph_colors']['fan']['colors'][i]
            )
        for i in range(len(style_options['graph_colors']['sensor']['colors'])):
            css_data += "\n.graph_label_sensor_%s {border-left-color: #%s}" % (
                i + 1,
                style_options['graph_colors']['sensor']['colors'][i]
            )

        css_data = css_data.replace("KS_FONT_SIZE", f"{self.gtk.font_size}")

        style_provider = Gtk.CssProvider()
        style_provider.load_from_data(css_data.encode())

        Gtk.StyleContext.add_provider_for_screen(
            Gdk.Screen.get_default(),
            style_provider,
            Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
        )

    def _go_to_submenu(self, widget, name):
        logging.info(f"#### Go to submenu {name}")
        # Find current menu item
        if "main_panel" in self._cur_panels:
            menu = "__main"
        elif "splash_screen" in self._cur_panels:
            menu = "__splashscreen"
        else:
            menu = "__print"

        logging.info(f"#### Menu {menu}")
        disname = self._config.get_menu_name(menu, name)
        menuitems = self._config.get_menu_items(menu, name)
        if len(menuitems) != 0:
            self.show_panel(name, "menu", disname, 1, False, items=menuitems)
        else:
            logging.info("No items in menu")

    def _remove_all_panels(self):
        for _ in self.base_panel.content.get_children():
            self.base_panel.content.remove(_)
        for dialog in self.dialogs:
            self.gtk.remove_dialog(dialog)
        for panel in list(self.panels):
            if hasattr(self.panels[panel], "deactivate"):
                self.panels[panel].deactivate()
        self.subscriptions.clear()
        self._cur_panels.clear()
        self.close_screensaver()

    def _remove_current_panel(self, pop=True):
        if len(self._cur_panels) < 1:
            self.reload_panels()
            return
        self.base_panel.remove(self.panels[self._cur_panels[-1]].content)
        if hasattr(self.panels[self._cur_panels[-1]], "deactivate"):
            self.panels[self._cur_panels[-1]].deactivate()
        if self._cur_panels[-1] in self.subscriptions:
            self.subscriptions.remove(self._cur_panels[-1])
        if pop:
            del self._cur_panels[-1]
            self.attach_panel(self._cur_panels[-1])

    def _menu_go_back(self, widget=None, home=False):
        logging.info(f"#### Menu go {'home' if home else 'back'}")
        self.remove_keyboard()
        if self._config.get_main_config().getboolean('autoclose_popups', True):
            self.close_popup_message()
        while len(self._cur_panels) > 1:
            self._remove_current_panel()
            if not home:
                break

    def add_subscription(self, panel_name):
        if panel_name not in self.subscriptions:
            self.subscriptions.append(panel_name)

    def reset_screensaver_timeout(self, *args):
        if self.screensaver_timeout is not None:
            GLib.source_remove(self.screensaver_timeout)
            self.screensaver_timeout = None
        if not self.use_dpms:
            self.screensaver_timeout = GLib.timeout_add_seconds(self.blanking_time, self.show_screensaver)

    def show_screensaver(self):
        logging.debug("Showing Screensaver")
        if self.screensaver is not None:
            self.close_screensaver()
        self.remove_keyboard()
        for dialog in self.dialogs:
            logging.debug("Hiding dialog")
            dialog.hide()

        close = Gtk.Button()
        close.connect("clicked", self.close_screensaver)

        box = Gtk.Box()
        box.set_size_request(self.width, self.height)
        box.pack_start(close, True, True, 0)
        box.set_halign(Gtk.Align.CENTER)
        box.get_style_context().add_class("screensaver")
        self.remove(self.base_panel.main_grid)
        self.add(box)

        # Avoid leaving a cursor-handle
        close.grab_focus()
        self.screensaver = box
        self.screensaver.show_all()
        self.power_devices(None, self._config.get_main_config().get("screen_off_devices", ""), on=False)
        if self.screensaver_timeout is not None:
            GLib.source_remove(self.screensaver_timeout)
            self.screensaver_timeout = None
        return False

    def close_screensaver(self, widget=None):
        if self.screensaver is None:
            return False
        logging.debug("Closing Screensaver")
        self.remove(self.screensaver)
        self.screensaver = None
        self.add(self.base_panel.main_grid)
        if self.use_dpms:
            self.wake_screen()
        else:
            self.reset_screensaver_timeout()
        for dialog in self.dialogs:
            logging.info(f"Restoring Dialog {dialog}")
            dialog.show()
        self.show_all()
        self.power_devices(None, self._config.get_main_config().get("screen_on_devices", ""), on=True)

    def check_dpms_state(self):
        if not self.use_dpms:
            return False
        state = functions.get_DPMS_state()
        if state == functions.DPMS_State.Fail:
            logging.info("DPMS State FAIL: Stopping DPMS Check")
            self.set_dpms(False)
            return False
        elif state != functions.DPMS_State.On:
            if self.screensaver is None:
                self.show_screensaver()
        return True

    def wake_screen(self):
        # Wake the screen (it will go to standby as configured)
        if self._config.get_main_config().get('screen_blanking') != "off":
            logging.debug("Screen wake up")
            os.system("xset -display :0 dpms force on")

    def set_dpms(self, use_dpms):
        self.use_dpms = use_dpms
        logging.info(f"DPMS set to: {self.use_dpms}")
        self.set_screenblanking_timeout(self._config.get_main_config().get('screen_blanking'))

    def set_screenblanking_timeout(self, time):
        os.system("xset -display :0 s blank")
        os.system("xset -display :0 s off")
        self.use_dpms = self._config.get_main_config().getboolean("use_dpms", fallback=True)

        if time == "off":
            logging.debug(f"Screen blanking: {time}")
            if self.screensaver_timeout is not None:
                GLib.source_remove(self.screensaver_timeout)
                self.screensaver_timeout = None
            os.system("xset -display :0 dpms 0 0 0")
            return

        self.blanking_time = abs(int(time))
        logging.debug(f"Changing screen blanking to: {self.blanking_time}")
        if self.use_dpms and functions.dpms_loaded is True:
            os.system("xset -display :0 +dpms")
            if functions.get_DPMS_state() == functions.DPMS_State.Fail:
                logging.info("DPMS State FAIL")
                self.show_popup_message("DPMS has failed to load")
                self._config.set("main", "use_dpms", "False")
            else:
                logging.debug("Using DPMS")
                os.system("xset -display :0 s off")
                os.system(f"xset -display :0 dpms 0 {self.blanking_time} 0")
                GLib.timeout_add_seconds(1, self.check_dpms_state)
                return
        # Without dpms just blank the screen
        logging.debug("Not using DPMS")
        os.system("xset -display :0 dpms 0 0 0")
        self.reset_screensaver_timeout()
        return

    def show_printer_select(self, widget=None):
        # self.base_panel.show_heaters(False)
        self.show_panel("printer_select", "printer_select", _("Printer Select"), 2)

    def process_busy_state(self, busy):
        self.process_update("notify_busy", busy)
        return False

    def websocket_disconnected(self, msg):
        self.printer_initializing(msg, remove=True)
        self.printer.state = "disconnected"
        self.connecting = True
        self.connected_printer = None
        self.files.reset()
        self.files = None
        self.initialized = False
        self.connect_printer(self.connecting_to_printer)

    def state_disconnected(self):
        logging.debug("### Going to disconnected")
        self.close_screensaver()
        self.initialized = False
        self.reinit_count = 0
        self._init_printer(_("Foodian3.0 has disconnected"), remove=True)

    def state_error(self):
        self.close_screensaver()
        msg = _("Foodian3.0 has encountered an error.") + "\n"
        state = self.printer.get_stat("webhooks", "state_message")
        if "FIRMWARE_RESTART" in state:
            msg += _("A FIRMWARE_RESTART may fix the issue.") + "\n"
        elif "micro-controller" in state:
            msg += _("Please recompile and flash the micro-controller.") + "\n"
        self.printer_initializing(msg + "\n" + state, remove=True)

    def state_printing(self):
        self.close_screensaver()
        self.base_panel_show_all()
        for dialog in self.dialogs:
            self.gtk.remove_dialog(dialog)
        self.show_panel('job_status', "job_status", _("Printing"), 2)

    def state_print_error(self):
        self.close_screensaver()
        self.base_panel_show_all()
        for dialog in list(self.dialogs):
            self.gtk.remove_dialog(dialog)
        self.camcalib_dialog = None
        if "job_status" not in self._cur_panels:
            self.show_panel('job_status', "job_status", _("Print Error"), 2)

    def state_calibration_error(self):
        self.close_screensaver()
        self.base_panel_show_all()
        for dialog in list(self.dialogs):
            self.gtk.remove_dialog(dialog)
        self.camcalib_dialog = None
        if self._cur_panels and self._cur_panels[-1] == "unstructured_preview":
            return
        self.show_panel(
            'unstructured_preview', "unstructured_preview",
            _("Unstructured Preview"), 2, pop=False)

    def state_camcalib(self):
        self.close_screensaver()
        self.base_panel_show_all()
        for dialog in self.dialogs:
            self.gtk.remove_dialog(dialog)
        
        buttons = [
            {"name": _("Cancel"), "response": Gtk.ResponseType.CANCEL}
        ]
        label = Gtk.Label()
        label.set_markup(_("Bed Center Calibration Active\n\nPlease wait until calibration is complete"))
        label.set_line_wrap(True)
        label.set_halign(Gtk.Align.CENTER)
        label.set_vexpand(True)
        dialog = self.gtk.Dialog(self, buttons, label, self.camcalib_stop)
        dialog.set_title(_("Calibration in Progress"))
        self.camcalib_dialog = dialog

    def camcalib_stop(self, dialog, response_id):
        self.gtk.remove_dialog(dialog)
        self.camcalib_dialog = None
        self._ws.klippy.print_cancel(self.camcalib_cancel_response)
        logging.info("call camcalib_stop")

    def camcalib_cancel_response(self, response, _method, _params):
        if "error" in response:
            message = response["error"].get("message", str(response["error"]))
            self.show_popup_message(message)
            logging.warning("Unable to cancel bed center calibration: %s", message)
            return
        if self.printer.state == "camcalib":
            # Klipper may leave print_stats.state at camcalib when canceling
            # before print_start_time has been set. Treat the next camcalib
            # notification as a new state entry.
            self.printer.state = "ready"

    def camtest(self, widget, preview=False):
        cam_test_path = os.path.expanduser("~/printer_data/screenshot")
        CROP_X_RATIO, CROP_Y_RATIO, CROP_WIDTH_RATIO, CROP_HEIGHT_RATIO = self.CAMERA_CROP
        
        if not preview and not os.path.exists(cam_test_path):
            self._show_error_dialog(_("Camera test folder not found at:") + f"\n{cam_test_path}")
            return
        
        image_files = self.get_cam_test_images()
        if not image_files:
            if preview:
                image_files = [None]
            else:
                self._show_error_dialog(_("No _success image files found in:") + f"\n{cam_test_path}")
            return
        
        self.cam_images = image_files
        self.cam_current_index = 0
        self.camtest_preview_mode = preview
        
        self._show_cam_image(CROP_X_RATIO, CROP_Y_RATIO, CROP_WIDTH_RATIO, CROP_HEIGHT_RATIO)
    
    @staticmethod
    def get_cam_test_images():
        cam_test_path = os.path.expanduser("~/printer_data/screenshot")
        if not os.path.exists(cam_test_path):
            return []
        return sorted(
            glob.glob(os.path.join(cam_test_path, "*_success*.png")),
            key=os.path.getmtime,
            reverse=True,
        )[:5]
    
    def _show_cam_image(self, crop_x_ratio, crop_y_ratio, crop_width_ratio, crop_height_ratio):
        """Display current camera image with navigation arrows"""
        if not self.cam_images or self.cam_current_index >= len(self.cam_images):
            return
        
        current_image = self.cam_images[self.cam_current_index]
        dialog_height = min(self.height, 460)
        # image_size = min(CAMTEST_IMAGE_SIZE, round(dialog_height * 0.62))
        
        try:
            if current_image is None:
                image = Gtk.Label(label=_("Camera image preview"))
                image.set_size_request(CAMTEST_IMAGE_SIZE, CAMTEST_IMAGE_SIZE)
            else:
                full_pixbuf = GdkPixbuf.Pixbuf.new_from_file(current_image)
            
            img_width = full_pixbuf.get_width()
            img_height = full_pixbuf.get_height()
            crop_w = max(1, min(round(img_width * crop_width_ratio), img_width))
            crop_h = max(1, min(round(img_height * crop_height_ratio), img_height))
            crop_x = max(0, min(round(img_width * crop_x_ratio), img_width - crop_w))
            crop_y = max(0, min(round(img_height * crop_y_ratio), img_height - crop_h))
            cropped_pixbuf = full_pixbuf.new_subpixbuf(crop_x, crop_y, crop_w, crop_h)
            cropped_pixbuf = cropped_pixbuf.rotate_simple(GdkPixbuf.PixbufRotation.UPSIDEDOWN)
            scaled_pixbuf = cropped_pixbuf.scale_simple(
                    CAMTEST_IMAGE_SIZE, CAMTEST_IMAGE_SIZE,
                GdkPixbuf.InterpType.BILINEAR
            )
            
            image = Gtk.Image.new_from_pixbuf(scaled_pixbuf)
            
            text_label = Gtk.Label()
            text_label.set_markup(f"<small>{os.path.basename(current_image) if current_image else _('Preview')}</small>")
            text_label.set_line_wrap(True)
            text_label.set_halign(Gtk.Align.CENTER)
            text_label.set_margin_top(15)
            text_label.set_margin_bottom(5)
            
            left_btn = self.gtk.Button("arrow_left", "", style="transparent_arrow", scale=1.3)
            left_btn.set_halign(Gtk.Align.CENTER)
            left_btn.connect("clicked", self._cam_prev_image, crop_x_ratio, crop_y_ratio, crop_width_ratio, crop_height_ratio)
            if self.cam_current_index == 0:
                left_btn.set_sensitive(False)
            
            right_btn = self.gtk.Button("arrow_right", "", style="transparent_arrow", scale=1.3)
            right_btn.connect("clicked", self._cam_next_image, crop_x_ratio, crop_y_ratio, crop_width_ratio, crop_height_ratio)
            if self.cam_current_index >= len(self.cam_images) - 1:
                right_btn.set_sensitive(False)
            
            img_hbox = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
            img_hbox.set_halign(Gtk.Align.CENTER)
            img_hbox.pack_start(left_btn, False, False, 0)
            img_hbox.pack_start(image, False, False, 0)
            img_hbox.pack_start(right_btn, False, False, 0)
            
            grid = Gtk.Grid()
            grid.set_vexpand(True)
            grid.set_hexpand(True)
            grid.set_halign(Gtk.Align.CENTER)
            grid.set_valign(Gtk.Align.FILL)
            grid.set_row_spacing(5)
            grid.attach(text_label, 0, 0, 1, 1)
            grid.attach(img_hbox, 0, 1, 1, 1)
            
            button_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
            button_row.set_halign(Gtk.Align.CENTER)
            button_width = round((self.width - 30) / 3)
            button_height = round(self.height / 5 * 0.7)
            ok_button = self.gtk.Button(None, _("OK"), "color2")
            ok_button.get_style_context().add_class("camtest-button")
            ok_button.set_size_request(button_width, button_height)
            ok_button.set_hexpand(False)
            ok_button.set_vexpand(False)
            ok_button.connect("clicked", self.camtest_button_response, Gtk.ResponseType.OK)
            button_row.pack_start(ok_button, False, False, 0)
            cancel_button = self.gtk.Button(None, _("Cancel"), "color3")
            cancel_button.get_style_context().add_class("camtest-button")
            cancel_button.set_size_request(button_width, button_height)
            cancel_button.set_hexpand(False)
            cancel_button.set_vexpand(False)
            cancel_button.connect("clicked", self.camtest_button_response, Gtk.ResponseType.CANCEL)
            button_row.pack_start(cancel_button, False, False, 0)
            upper_button_space = Gtk.Box()
            upper_button_space.set_vexpand(True)
            lower_button_space = Gtk.Box()
            lower_button_space.set_vexpand(True)
            grid.attach(upper_button_space, 0, 2, 1, 1)
            grid.attach(button_row, 0, 3, 1, 1)
            grid.attach(lower_button_space, 0, 4, 1, 1)
            
            if self.cam_dialog is not None:
                self.gtk.remove_dialog(self.cam_dialog)
            
            self.cam_dialog = self.gtk.Dialog(self, [], grid, self.camtest_response)
            self.cam_dialog.get_style_context().add_class("camtest-dialog")
            self.cam_dialog.set_title(_("Camera Test"))
            content_area = self.cam_dialog.get_content_area()
            content_area.set_margin_start(4)
            content_area.set_margin_end(4)
            content_area.set_margin_top(4)
            content_area.set_margin_bottom(4)
            self.cam_dialog.get_action_area().hide()
            self.cam_dialog.resize(self.width, dialog_height)
        except Exception as e:
            logging.error(f"Failed to load image: {e}")
            self._show_error_dialog(_("Failed to load image:") + f"\n{str(e)}")
    
    def _cam_prev_image(self, widget, crop_x_ratio, crop_y_ratio, crop_width_ratio, crop_height_ratio):
        """Show previous image"""
        if self.cam_current_index > 0:
            self.cam_current_index -= 1
            self._show_cam_image(crop_x_ratio, crop_y_ratio, crop_width_ratio, crop_height_ratio)
    
    def _cam_next_image(self, widget, crop_x_ratio, crop_y_ratio, crop_width_ratio, crop_height_ratio):
        """Show next image"""
        if self.cam_current_index < len(self.cam_images) - 1:
            self.cam_current_index += 1
            self._show_cam_image(crop_x_ratio, crop_y_ratio, crop_width_ratio, crop_height_ratio)
    
    def _show_error_dialog(self, message):
        """Show error dialog"""
        error_label = Gtk.Label()
        error_label.set_markup(message)
        error_label.set_line_wrap(True)
        error_label.set_halign(Gtk.Align.CENTER)
        error_label.set_vexpand(True)
        
        buttons = [
            {"name": _("OK"), "response": Gtk.ResponseType.OK},
        ]
        
        dialog = self.gtk.Dialog(self, buttons, error_label, self.camtest_response)
        dialog.set_title(_("Camera Test"))
    
    def camtest_response(self, dialog, response_id):
        """Handle camera test dialog response"""
        self.gtk.remove_dialog(dialog)
        if self.cam_dialog == dialog:
            self.cam_dialog = None
        if self.camtest_preview_mode:
            self.camtest_preview_mode = False
            return
        if response_id == Gtk.ResponseType.OK:
            self._ws.klippy.gcode_script("CAMCALIB_WAIT_DONE VALUE=True")
            logging.info("Camera test OK pressed")
        elif response_id == Gtk.ResponseType.CANCEL:
            self._ws.klippy.print_cancel(self.camcalib_cancel_response)
            logging.info("Camera test CANCEL pressed")

    def camtest_button_response(self, _button, response_id):
        if self.cam_dialog is not None:
            self.camtest_response(self.cam_dialog, response_id)

    def state_ready(self, wait=True):
        if self.camcalib_dialog is not None:
            self.gtk.remove_dialog(self.camcalib_dialog)
            self.camcalib_dialog = None
            if self._config.get_main_config().getint("detect_type", 0) == 1:
                self.show_panel(
                    'unstructured_preview', "unstructured_preview", _("Unstructured Preview"),
                    remove=1, pop=False,
                )
            else:
                self.camtest(None)
            return

        # Do not return to main menu if completing a job, timeouts/user input will return
        if "job_status" in self._cur_panels and wait:
            return
        
        self.show_panel('main_panel', "main_menu", None, 2, items=self._config.get_menu_items("__main"))
        self.base_panel_show_all()

    def state_startup(self):
        self.printer_initializing(_("Foodian3.0 is attempting to start"))

    def state_shutdown(self):
        self.close_screensaver()
        msg = self.printer.get_stat("webhooks", "state_message")
        msg = msg if "ready" not in msg else ""
        self.printer_initializing(_("Foodian3.0 has shutdown") + "\n\n" + msg, remove=True)

    def toggle_macro_shortcut(self, value):
        self.base_panel.show_macro_shortcut(value)

    def change_language(self, widget, lang):
        self._config.install_language(lang)
        self.lang_ltr = set_text_direction(lang)
        self.env.install_gettext_translations(self._config.get_lang())
        self._config._create_configurable_options(self)
        self._config.set('main', 'language', lang)
        self._config.save_user_config_options()
        self.reload_panels()

    def reload_panels(self, *args):
        if "printer_select" in self._cur_panels:
            self.show_printer_select()
            return
        self._remove_all_panels()
        if self.printer is not None:
            logging.info("call change state 3")
            self.printer.change_state(self.printer.state)

    def _websocket_callback(self, action, data):
        if self.connecting:
            return
        if action == "notify_klippy_disconnected":
            self.printer.process_update({'webhooks': {'state': "disconnected"}})
            return
        elif action == "notify_klippy_shutdown":
            self.printer.process_update({'webhooks': {'state': "shutdown"}})
        elif action == "notify_klippy_ready":
            self.printer.process_update({'webhooks': {'state': "ready"}})
            self._apply_saved_options()
        elif action == "notify_status_update" and self.printer.state != "shutdown":
            self.printer.process_update(data)
            if 'manual_probe' in data and data['manual_probe']['is_active'] and 'zoffset' not in self._cur_panels:
                self.show_panel('zoffset', "zcalibrate", None, 1, False)
        elif action == "notify_filelist_changed":
            if self.files is not None:
                self.files.process_update(data)
        elif action == "notify_metadata_update":
            self.files.request_metadata(data['filename'])
        elif action == "notify_update_response":
            if 'message' in data and 'Error' in data['message']:
                logging.error(f"{action}:{data['message']}")
                self.show_popup_message(data['message'], 3)
                if "KlipperScreen" in data['message']:
                    self.restart_ks()
        elif action == "notify_power_changed":
            logging.debug("Power status changed: %s", data)
            self.printer.process_power_update(data)
            self.panels['splash_screen'].check_power_status()
        elif action == "notify_gcode_response" and self.printer.state not in ["error", "shutdown"]:
            if not (data.startswith("B:") or data.startswith("T:")):
                if data.startswith("echo: "):
                    self.show_popup_message(data[6:], 1)
                elif data.startswith("!! "):
                    # Calibration/print failures are shown once from their
                    # final print_stats state, which includes the full context.
                    if self.printer.state not in (
                            "camcalib", "print_error", "calibration_error"):
                        self.show_popup_message(data[3:], 3)
                elif "unknown" in data.lower() and \
                        not ("TESTZ" in data or "MEASURE_AXES_NOISE" in data or "ACCELEROMETER_QUERY" in data):
                    self.show_popup_message(data)
                elif "SAVE_CONFIG" in data and self.printer.state == "ready":
                    script = {"script": "SAVE_CONFIG"}
                    self._confirm_send_action(
                        None,
                        _("Save configuration?") + "\n\n" + _("Foodian3.0 will reboot"),
                        "printer.gcode.script",
                        script
                    )
        self.process_update(action, data)

    def process_update(self, *args):
        GLib.idle_add(self.base_panel.process_update, *args)
        for x in self.subscriptions:
            GLib.idle_add(self.panels[x].process_update, *args)

    def _confirm_send_action(self, widget, text, method, params=None):
        buttons = [
            {"name": _("Continue"), "response": Gtk.ResponseType.OK},
            {"name": _("Cancel"), "response": Gtk.ResponseType.CANCEL}
        ]

        try:
            j2_temp = self.env.from_string(text)
            text = j2_temp.render()
        except Exception as e:
            logging.debug(f"Error parsing jinja for confirm_send_action\n{e}")

        label = Gtk.Label()
        label.set_markup(text)
        label.set_hexpand(True)
        label.set_halign(Gtk.Align.CENTER)
        label.set_vexpand(True)
        label.set_valign(Gtk.Align.CENTER)
        label.set_line_wrap(True)
        label.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)

        if self.confirm is not None:
            self.gtk.remove_dialog(self.confirm)
        self.confirm = self.gtk.Dialog(self, buttons, label, self._confirm_send_action_response, method, params)
        action_area = self.confirm.get_action_area()
        action_area.set_halign(Gtk.Align.CENTER)
        action_area.set_homogeneous(True)

    def _confirm_send_action_response(self, dialog, response_id, method, params):
        self.gtk.remove_dialog(dialog)
        if response_id == Gtk.ResponseType.OK:
            self._send_action(None, method, params)
        if method == "server.files.delete_directory":
            GLib.timeout_add_seconds(2, self.files.refresh_files)

    def _send_action(self, widget, method, params):
        logging.info(f"{method}: {params}")
        self._ws.send_method(method, params)

    def printer_initializing(self, msg, remove=False):
        if 'splash_screen' not in self.panels or remove:
            self.show_panel('splash_screen', "splash_screen", None, 2)
        self.panels['splash_screen'].update_text(msg)

    def search_power_devices(self, devices):
        found_devices = []
        if self.connected_printer is None or not devices:
            return found_devices
        devices = [str(i.strip()) for i in devices.split(',')]
        power_devices = self.printer.get_power_devices()
        if power_devices:
            found_devices = [dev for dev in devices if dev in power_devices]
            logging.info(f"Found {found_devices}", )
        return found_devices

    def power_devices(self, widget=None, devices=None, on=False):
        devs = self.search_power_devices(devices)
        for dev in devs:
            if on:
                self._ws.klippy.power_device_on(dev)
            else:
                self._ws.klippy.power_device_off(dev)

    def _initialize_unavailable_options(self, ps):
        try:
            if not ps:
                return
            bed_center_calibration_options = [
                'bed_center_calibration', 'detect_type',
                'target_height', 'target_radius',
                'target_number', 'print_sequence', 
                ]
            if ps.get('available_camera') is False:
                for opt_name in bed_center_calibration_options:
                    self._disable_unavailable_option('main', opt_name)
            
            bed_mesh_options = ['bed_mesh_on_print_start', 'mesh_point']
            if ps.get('available_bed_mesh') is False:
                for opt_name in bed_mesh_options:
                    self._disable_unavailable_option('main', opt_name)
        except Exception as e:
            logging.warning(f"Error initializing unavailable options: {e}")
    
    def _apply_feature_options(self, ps, main_config):
        features = {
            'available_camera': {
                'bool_options': ['bed_center_calibration', 'print_sequence'],
                'value_options': [
                    'detect_type',
                    'target_height', 'target_radius', 
                    'target_number', 
                    ]
            },
            'available_bed_mesh': {
                'bool_options': ['bed_mesh_on_print_start'],
                'value_options': ['mesh_point']
            }
        }
        
        for feature, options in features.items():
            if ps.get(feature) is True:
                for opt in options.get('bool_options', []):
                    if main_config.getboolean(opt, False):
                        logging.info(f"{opt} enabled.")
                        self._ws.klippy.gcode_script(f"SET_{opt.upper()} ENABLE=1")
                
                for opt in options.get('value_options', []):
                    value = main_config.getint(opt, None)
                    if value is not None:
                        logging.debug(f"{opt} changed to {value}")
                        self._ws.klippy.gcode_script(f"SET_{opt.upper()} VALUE={value}")

    def _apply_saved_options(self):
        """Reapply saved KlipperScreen options after Klipper becomes ready."""
        if self._ws is None or not self._ws.connected:
            return

        main_config = self._config.get_main_config()
        ps = self.printer.get_stat("print_stats")
        if not ps:
            return
        self._apply_feature_options(ps, main_config)

        if main_config.getboolean("purge_on_print_start", False):
            self._ws.klippy.gcode_script("SET_PURGE_ON_PRINT_START ENABLE=1")
        purge_period = main_config.get("purge_period", None)
        if purge_period is not None:
            self._ws.klippy.gcode_script(f"SET_PURGE_PERIOD VALUE={purge_period}")

    def _disable_unavailable_option(self, section, opt_name):
        try:
            logging.info(f"trying disable option: {opt_name}")
            config = self._config.get_config()
            if config.has_option(section, opt_name):
                current_value = config.get(section, opt_name)
                
                # 타입 판별: boolean, number, string
                value_lower = current_value.lower()
                is_boolean = value_lower in ('true', 'false')
                is_number = self._is_number(current_value)
                
                gcode_command = f"SET_{opt_name.upper()}"
                
                if is_boolean:
                    # Boolean 타입 처리
                    self._config.set(section, opt_name, 'False')
                    self._config.save_user_config_options()
                    logging.info(f"Disabled option {opt_name}: {current_value} -> False")
                    self._ws.klippy.gcode_script(f"{gcode_command} ENABLE=0")
                    
                # elif is_number:
                #     if opt_name == 'mesh_point':
                #         self._config.set(section, opt_name, '3')
                #         self._config.save_user_config_options()
                #         logging.info(f"Disabled option {opt_name}: {current_value} -> 3")
                #         self._ws.klippy.gcode_script(f"{gcode_command} VALUE=3")
                #     else:
                #         self._config.set(section, opt_name, '0')
                #         self._config.save_user_config_options()
                #         logging.info(f"Disabled option {opt_name}: {current_value} -> 0")
                #         self._ws.klippy.gcode_script(f"{gcode_command} VALUE=0")
                        
                # else:
                #     # String 타입 처리
                #     self._config.set(section, opt_name, '')
                #     self._config.save_user_config_options()
                #     logging.info(f"Disabled option {opt_name}: {current_value} -> ''")
                #     self._ws.klippy.gcode_script(f"{gcode_command} VALUE=''")
                    
        except Exception as e:
            logging.debug(f"Error disabling option {opt_name}: {e}")
    
    def _is_number(self, value):
        try:
            float(value)
            return True
        except ValueError:
            return False

    def _init_printer(self, msg, remove=False):
        self.printer_initializing(msg, remove)
        self.initializing = False
        GLib.timeout_add_seconds(3, self.init_printer)
        return False

    def init_printer(self):
        if setLocalMode:
            if self.initializing:
                return False
            self.initializing = True
            if self.reinit_count > self.max_retries or 'printer_select' in self._cur_panels:
                self.initializing = False
                return False
            state = self.apiclient.get_server_info()
            if state is False:
                logging.info("Moonraker not connected")
                self.initializing = False
                return False
            self.connecting = not self._ws.connected
            self.connected_printer = self.connecting_to_printer
            self.base_panel.set_ks_printer_cfg(self.connected_printer)

            # Moonraker is ready, set a loop to init the printer
            self.reinit_count += 1

            powerdevs = self.apiclient.send_request("machine/device_power/devices")
            if not setLocalMode:
                powerdevs = False

            logging.info(f"Powerdevs: {powerdevs}")
            
            if powerdevs is not False:
                self.printer.configure_power_devices(powerdevs['result'])

            if state['result']['klippy_connected'] is False:
                logging.info("Klipper not connected")
                msg = _("Moonraker: connected") + "\n\n"
                msg += f"Klipper: {state['result']['klippy_state']}" + "\n\n"
                if self.reinit_count <= self.max_retries:
                    msg += _("Retrying") + f' #{self.reinit_count}'
                return self._init_printer(msg)
            printer_info = self.apiclient.get_printer_info()
            if printer_info is False:
                return self._init_printer("Unable to get printer info from moonraker")
            config = self.apiclient.send_request("printer/objects/query?configfile")
            if config is False:
                return self._init_printer("Error getting printer configuration")
            # Reinitialize printer, in case the printer was shut down and anything has changed.
            self.printer.reinit(printer_info['result'], config['result']['status'])

            self.ws_subscribe()
            extra_items = (self.printer.get_tools()
                        + self.printer.get_heaters()
                        + self.printer.get_fans()
                        + self.printer.get_filament_sensors()
                        + self.printer.get_output_pins()
                        )

            data = self.apiclient.send_request("printer/objects/query?" + "&".join(PRINTER_BASE_STATUS_OBJECTS +
                                                                                extra_items))
            if data is False:
                return self._init_printer("Error getting printer object data with extra items")
            self.printer.process_update(data['result']['status'])
            self.init_tempstore()
            GLib.timeout_add_seconds(2, self.init_tempstore)  # If devices changed it takes a while to register

            self.files.initialize()
            self.files.refresh_files()

            options = [
                "bed_center_calibration",
                "purge_on_print_start",
                "bed_mesh_on_print_start",
                "print_sequence",
            ]
            main_config = self._config.get_main_config()
            for option in options:
                if main_config.getboolean(option, False):
                    logging.info(f"{option} enabled.")
                    gcode_cmd = f"SET_{option.upper()} ENABLE=1"
                    self._ws.klippy.gcode_script(gcode_cmd)

            valid_options_value = [
                "mesh_point",
                "purge_period",
                "target_height",
                "target_radius",
                "target_number",
            ]
            for option in valid_options_value:
                options_value = main_config.get(option, None)
                if options_value is not None:
                    value = options_value
                    logging.debug(f"{option} changed to {value}")
                    gcode_command = f"SET_{option.upper()}"
                    self._ws.klippy.gcode_script(f"{gcode_command} VALUE={value}")

            logging.info("Printer initialized")
            self.initialized = True
            self.reinit_count = 0
            self.initializing = False
            self.state_ready()
            return False


        if self.initializing:
            return False
        self.initializing = True
        if self.reinit_count > self.max_retries or 'printer_select' in self._cur_panels:
            self.initializing = False
            return False
        state = self.apiclient.get_server_info()
        if state is False:
            logging.info("Moonraker not connected")
            self.initializing = False
            return False
        self.connecting = not self._ws.connected
        self.connected_printer = self.connecting_to_printer
        self.base_panel.set_ks_printer_cfg(self.connected_printer)

        # Moonraker is ready, set a loop to init the printer
        self.reinit_count += 1

        powerdevs = self.apiclient.send_request("machine/device_power/devices")
        if not setLocalMode:
            powerdevs = False
        if powerdevs is not False:
            self.printer.configure_power_devices(powerdevs['result'])

        if state['result']['klippy_connected'] is False:
            logging.info("Klipper not connected")
            msg = _("Moonraker: connected") + "\n\n"
            msg += f"Klipper: {state['result']['klippy_state']}" + "\n\n"
            if self.reinit_count <= self.max_retries:
                msg += _("Retrying") + f' #{self.reinit_count}'
            return self._init_printer(msg)
        printer_info = self.apiclient.get_printer_info()
        if printer_info is False:
            return self._init_printer("Unable to get printer info from moonraker")
        config = self.apiclient.send_request("printer/objects/query?configfile")
        if config is False:
            return self._init_printer("Error getting printer configuration")
        # Reinitialize printer, in case the printer was shut down and anything has changed.
        self.printer.reinit(printer_info['result'], config['result']['status'])

        self.ws_subscribe()
        extra_items = (self.printer.get_tools()
                       + self.printer.get_heaters()
                       + self.printer.get_fans()
                       + self.printer.get_filament_sensors()
                       + self.printer.get_output_pins()
                       )

        data = self.apiclient.send_request("printer/objects/query?" + "&".join(PRINTER_BASE_STATUS_OBJECTS +
                                                                               extra_items))
        if data is False:
            return self._init_printer("Error getting printer object data with extra items")
        self.printer.process_update(data['result']['status'])
        self.init_tempstore()
        GLib.timeout_add_seconds(2, self.init_tempstore)  # If devices changed it takes a while to register

        self.files.initialize()
        self.files.refresh_files()

        main_config = self._config.get_main_config()
        base_option_value = ["purge_period"]
        for option in base_option_value:
            options_value = main_config.get(option, None)
            if options_value is not None:
                logging.debug(f"{option} changed to {options_value}")
                self._ws.klippy.gcode_script(f"SET_{option.upper()} VALUE={options_value}")

        base_option_bool = ["purge_on_print_start"]
        for option in base_option_bool:
            if main_config.getboolean(option, False):
                logging.info(f"{option} enabled.")
                self._ws.klippy.gcode_script(f"SET_{option.upper()} ENABLE=1")

        ps = self.printer.get_stat("print_stats")
        self._initialize_unavailable_options(ps)

        # 기능별 옵션 적용
        self._apply_feature_options(ps, main_config)

        logging.info("Printer initialized")
        self.initialized = True
        self.reinit_count = 0
        self.initializing = False
        
        return False

    def init_tempstore(self):
        self.printer.init_temp_store(self.apiclient.send_request("server/temperature_store"))
        server_config = self.apiclient.send_request("server/config")
        if server_config:
            try:
                self.printer.tempstore_size = server_config["result"]["config"]["data_store"]["temperature_store_size"]
                logging.info(f"Temperature store size: {self.printer.tempstore_size}")
            except KeyError:
                logging.error("Couldn't get the temperature store size")
        return False

    def base_panel_show_all(self):
        pass
        # self.base_panel.show_macro_shortcut(self._config.get_main_config().getboolean('side_macro_shortcut', True))
        # self.base_panel.show_heaters(True)
        # self.base_panel.show_estop(True)

    def show_keyboard(self, entry=None, event=None):
        if self.keyboard is not None:
            return

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        box.set_size_request(self.gtk.content_width, self.gtk.keyboard_height)
        box.set_vexpand(False)

        if self._config.get_main_config().getboolean("use-matchbox-keyboard", False):
            return self._show_matchbox_keyboard(box)
        if entry is None:
            logging.debug("Error: no entry provided for keyboard")
            return
        box.get_style_context().add_class("keyboard_box")
        box.add(Keyboard(self, self.remove_keyboard, entry=entry))
        self.keyboard = {"box": box}
        self.base_panel.content.pack_end(box, False, False, 0)
        self.base_panel.content.show_all()

    def _show_matchbox_keyboard(self, box):
        env = os.environ.copy()
        usrkbd = os.path.expanduser("~/.matchbox/keyboard.xml")
        if os.path.isfile(usrkbd):
            env["MB_KBD_CONFIG"] = usrkbd
        else:
            env["MB_KBD_CONFIG"] = "ks_includes/locales/keyboard.xml"
        p = subprocess.Popen(["matchbox-keyboard", "--xid"], stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, env=env)
        xid = int(p.stdout.readline())
        logging.debug(f"XID {xid}")
        logging.debug(f"PID {p.pid}")

        keyboard = Gtk.Socket()
        box.get_style_context().add_class("keyboard_matchbox")
        box.pack_start(keyboard, True, True, 0)
        self.base_panel.content.pack_end(box, False, False, 0)

        self.show_all()
        keyboard.add_id(xid)

        self.keyboard = {
            "box": box,
            "process": p,
            "socket": keyboard
        }
        return

    def remove_keyboard(self, widget=None, event=None):
        if self.keyboard is None:
            return
        if 'process' in self.keyboard:
            os.kill(self.keyboard['process'].pid, SIGTERM)
        self.base_panel.content.remove(self.keyboard['box'])
        self.keyboard = None

    def _key_press_event(self, widget, event):
        keyval_name = Gdk.keyval_name(event.keyval)
        if keyval_name == "Escape":
            self._menu_go_back(home=True)
        elif keyval_name == "BackSpace" and len(self._cur_panels) > 1 and self.keyboard is None:
            self.base_panel.back()

    def update_size(self, *args):
        width, height = self.get_size()
        if width != self.width or height != self.height:
            logging.info(f"Size changed: {self.width}x{self.height}")
        self.width, self.height = width, height
        new_ratio = self.width / self.height
        new_mode = new_ratio < 1.0
        ratio_delta = abs(self.aspect_ratio - new_ratio)
        if ratio_delta > 0.1 and self.vertical_mode != new_mode:
            self.reload_panels()
            self.vertical_mode = new_mode
            self.aspect_ratio = new_ratio

def main():
    version = functions.get_software_version()
    parser = argparse.ArgumentParser(description="KlipperScreen - A GUI for Klipper")
    homedir = os.path.expanduser("~")

    parser.add_argument(
        "-c", "--configfile", default=os.path.join(homedir, "KlipperScreen.conf"), metavar='<configfile>',
        help="Location of KlipperScreen configuration file"
    )
    logdir = os.path.join(homedir, "printer_data", "logs")
    if not os.path.exists(logdir):
        logdir = "/tmp"
    parser.add_argument(
        "-l", "--logfile", default=os.path.join(logdir, "KlipperScreen.log"), metavar='<logfile>',
        help="Location of KlipperScreen logfile output"
    )
    args = parser.parse_args()

    functions.setup_logging(
        os.path.normpath(os.path.expanduser(args.logfile)),
        version
    )

    functions.patch_threading_excepthook()

    logging.info(f"KlipperScreen version: {version}")
    if not Gtk.init_check():
        logging.critical("Failed to initialize Gtk")
        raise RuntimeError
    try:
        win = KlipperScreen(args, version)
    except Exception as e:
        logging.exception("Failed to initialize window")
        raise RuntimeError from e
    win.connect("destroy", Gtk.main_quit)
    win.show_all()
    Gtk.main()


if __name__ == "__main__":
    try:
        main()
    except Exception as ex:
        logging.exception(f"Fatal error in main loop:\n{ex}")
        sys.exit(1)
