import gi
import logging
import os
import threading

gi.require_version("Gtk", "3.0")
from gi.repository import Gtk, Pango, GLib

from ks_includes.screen_panel import ScreenPanel
from ks_includes.widgets.keypad import Keypad
from ks_includes.widgets.keyboard import Keyboard
from ks_includes.software_update import SoftwareUpdater


class NumpadKeypad(Keypad):
    def update_entry(self, widget, digit):
        text = self.labels['entry'].get_text()
        if digit == 'B':
            if len(text) < 1:
                return
            self.labels['entry'].set_text(text[:-1])
        elif digit == 'E':
            if text is None or text is "":
                self.change_temp("0")
            else:
                self.change_temp(text)
            self.labels['entry'].set_text("")
        elif digit == 'PID':
            if self.pid_calibrate is not None:
                self.pid_calibrate(text)
            self.labels['entry'].set_text("")
        elif len(text + digit) > 3:
            return
        else:
            self.labels['entry'].set_text(text + digit)
        self.pid.set_sensitive(self.validate_temp(self.labels['entry'].get_text()) > 9)


def create_panel(*args):
    return MorePanel(*args)


class MorePanel(ScreenPanel):
    def __init__(self, screen, title):
        super().__init__(screen, title)
        self.printers = self.settings = self.langs = {}
        self.version_labels = {}
        self.update_buttons = {}
        self.update_states = {}
        self.klipper_path = None
        self.update_checking = False
        self.update_in_progress = False
        self.update_dialog = None
        self.update_message_label = None
        self.update_progress_bar = None
        self.software_updater = SoftwareUpdater(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        self.menu = ['settings_menu']
        options = [
            option for option in self._config.get_configurable_options()
            if "theme" not in option
        ]
        # options.append({"printers": {
        #     "name": _("Printer Connections"),
        #     "type": "menu",
        #     "menu": "printers"
        # }})
        options.append({"lang": {
            "name": _("Language"),
            "type": "menu",
            "menu": "lang"
        }})
        if self._screen.get_is_local_mode():
            options.append({"bed_center_preview": {
                "section": "main",
                "name": _("Unstructured Preview"),
                "type": "panel"
            }})
            options.append({"camera_test_preview": {
                "section": "main",
                "name": _("Camera Test Preview"),
                "type": "camera_preview"
            }})

        options.extend((
            {"klipperscreen_version": {
                "name": _("TopTable KlipperScreen Version"),
                "type": "version",
                "component": "klipperscreen",
                "value": getattr(self._screen, "version", None) or "?",
            }},
            {"klipper_version": {
                "name": _("TopTable Klipper Version"),
                "type": "version",
                "component": "klipper",
                "value": getattr(self._printer, "software_version", "?") or "?",
            }},
        ))

        ps = self._printer.get_stat("print_stats")
        self.remove_calibration = False
        # logging.info(f"ps: {ps}")
        if ps['available_camera'] is False:
            # logging.info("remove calibration option")
            self.remove_calibration = True
        
        detect_type = self._config.get_main_config().getint("detect_type", 0)
        
        bed_center_calibration_options = [
            'bed_center_calibration',
            'detect_type'
        ]

        # logging.info(f"detect_type: {detect_type}")
        
        if self.remove_calibration:
            bed_center_calibration_options.extend(['target_height', 'target_radius', 'target_number', 'print_sequence'])
        elif detect_type == 0:  # Circle
            bed_center_calibration_options.extend(['target_height', 'target_radius'])
        else:  # Unstructured (1)
            bed_center_calibration_options.extend(['target_height', 'target_number', 'print_sequence'])
        
        remove_bed_mesh = False
        if ps['available_bed_mesh'] is False:
            remove_bed_mesh = True

        bed_mesh_options = [
            'bed_mesh_on_print_start',
            'mesh_point'
        ]

        self.labels['settings_menu'] = self._gtk.ScrolledWindow()
        self.labels['settings_menu'].get_style_context().add_class("settings_menu")
        self.labels['settings'] = Gtk.Grid()
        self.labels['settings_menu'].add(self.labels['settings'])
        for option in options:
            name = list(option)[0]
            if self.remove_calibration and name in bed_center_calibration_options:
                # logging.info(f"pass {name}")
                continue

            if remove_bed_mesh and name in bed_mesh_options:
                # logging.info(f"pass {name}")
                continue
            
            self.add_option('settings', self.settings, name, option[name])

        self.labels['lang_menu'] = self._gtk.ScrolledWindow()
        self.labels['lang'] = Gtk.Grid()
        self.labels['lang'].get_style_context().add_class("settings_menu")
        self.labels['lang_menu'].add(self.labels['lang'])
        for lang in self._config.lang_list:
            self.langs[lang] = {
                "name": lang,
                "type": "lang",
            }
            self.add_option("lang", self.langs, lang, self.langs[lang])

        self.labels['printers_menu'] = self._gtk.ScrolledWindow()
        self.labels['printers'] = Gtk.Grid()
        self.labels['printers'].get_style_context().add_class("settings_menu")
        self.labels['printers_menu'].add(self.labels['printers'])
        for printer in self._config.get_printers():
            pname = list(printer)[0]
            self.printers[pname] = {
                "name": pname,
                "section": f"printer {pname}",
                "type": "printer",
                "moonraker_host": printer[pname]['moonraker_host'],
                "moonraker_port": printer[pname]['moonraker_port'],
            }
            self.add_option("printers", self.printers, pname, self.printers[pname])

        self.on_detect_type_changed(detect_type)

        self.content.add(self.labels['settings_menu'])

    def on_detect_type_changed(self, new_detect_type):
        """Handle detect_type changes (0=Circle, 1=Unstructured)"""
        if self.remove_calibration is False:
            logging.info("check in")
            if new_detect_type == 0:  # Circle
                for opt_name in ["target_number", "print_sequence"]:
                    if opt_name in self.settings:
                        self.labels['settings'].remove(self.settings[opt_name]['row'])
                        del self.settings[opt_name]
                if "target_radius" not in self.settings:
                    for option in self._config.get_configurable_options():
                        if "target_radius" in option:
                            self.add_option('settings', self.settings, 'target_radius', option["target_radius"])
                            break
            else:  # Unstructured (1)
                for opt_name in ["target_radius"]:
                    if opt_name in self.settings:
                        self.labels['settings'].remove(self.settings[opt_name]['row'])
                        del self.settings[opt_name]
                for option in self._config.get_configurable_options():
                    opt_name = list(option)[0]
                    if opt_name in ["target_number", "print_sequence"] and opt_name not in self.settings:
                        self.add_option('settings', self.settings, opt_name, option[opt_name])
        
            self.labels['settings'].show_all()

    def activate(self):
        while len(self.menu) > 1:
            self.unload_menu()
        self.update_software_versions()
        self.check_software_updates()

    def update_software_versions(self):
        klipper_version = getattr(self._printer, "software_version", "?") or "?"
        try:
            printer_info = self._screen.apiclient.get_printer_info()
            result = printer_info.get("result", {}) if printer_info else {}
            if isinstance(result, dict):
                self.klipper_path = result.get("klipper_path") or None
                response_version = result.get("software_version")
                if response_version:
                    klipper_version = response_version
                    self._printer.software_version = klipper_version
                    logging.info("printer.info software_version: %s", klipper_version)
                else:
                    logging.warning("printer.info has no software_version; response keys: %s",
                                    sorted(result.keys()))
            else:
                logging.warning("printer.info response has no result dictionary")
        except Exception:
            logging.exception("Unable to refresh Klipper software version from printer.info")

        versions = {
            "klipperscreen_version": getattr(self._screen, "version", None) or "?",
            "klipper_version": klipper_version,
        }
        for name, value in versions.items():
            label = self.version_labels.get(name)
            if label is not None:
                label.set_text(value)
                label.set_tooltip_text(value)

    def check_software_updates(self, _widget=None):
        if self.update_checking or self.update_in_progress:
            return
        self.update_checking = True
        for button in self.update_buttons.values():
            button.set_label(_("Checking"))
            button.set_sensitive(False)

        local_versions = {
            "klipperscreen": str(getattr(self._screen, "version", "?") or "?"),
            "klipper": str(getattr(self._printer, "software_version", "?") or "?"),
        }
        logging.info("Checking custom updates with local versions: %s", local_versions)

        def check_worker():
            try:
                result = self.software_updater.check_updates(local_versions)
                GLib.idle_add(self._software_updates_checked, result, None)
            except Exception as exc:
                logging.exception("Unable to check custom software updates")
                GLib.idle_add(self._software_updates_checked, None, str(exc))

        threading.Thread(target=check_worker, daemon=True).start()

    def _software_updates_checked(self, results, error):
        self.update_checking = False
        if error:
            logging.error("Custom update check failed: %s", error)
            for component, button in self.update_buttons.items():
                button.set_label(_("Retry"))
                button.set_sensitive(True)
                self.update_states[component] = None
            self._screen.show_popup_message(
                _("Unable to check for updates") + ": " + error, level=2)
            return False

        self.update_states = results
        for component, result in results.items():
            logging.info(
                "Custom update result %s: current=%s remote=%s reason=%s "
                "available=%s installed_commit=%s remote_commit=%s",
                component, result["current"], result["remote"], result["reason"],
                result["available"], result.get("installed_commit", "?"),
                (result.get("remote_commit") or "?")[:12],
            )
            button = self.update_buttons.get(component)
            if button is None:
                continue
            if result["comparison"] != "ok":
                button.set_label(_("Version unknown"))
                button.set_sensitive(False)
                logging.warning("Cannot compare %s versions: %s",
                                component, result["comparison"])
            elif result["available"]:
                button.set_label(_("Sync") if result["reason"] == "baseline_unknown"
                                 else _("Update"))
                button.set_sensitive(True)
                label_name = ("klipperscreen_version" if component == "klipperscreen"
                              else "klipper_version")
                label = self.version_labels.get(label_name)
                if label is not None:
                    label.set_text("%s → %s" % (result["current"], result["remote"]))
                    tooltip = "%s → %s" % (result["current"], result["remote"])
                    if result["reason"] == "baseline_unknown":
                        tooltip = _("The installed commit is unknown; sync once to establish it.")
                    elif result["reason"] == "branch_changed":
                        tooltip += "\nrelease: %s" % result["remote_commit"][:12]
                    label.set_tooltip_text(tooltip)
            elif result["reason"] == "remote_version_older":
                button.set_label(_("Local newer"))
                button.set_sensitive(False)
            else:
                button.set_label(_("Latest"))
                button.set_sensitive(True)
        return False

    def on_software_update_button(self, _widget, component):
        if self.update_checking or self.update_in_progress:
            return
        result = self.update_states.get(component)
        if result is None:
            self.check_software_updates()
            return
        if not result["available"]:
            self.check_software_updates()
            return

        if self._printer.state in ("printing", "paused", "heating", "busy") or self._printer.busy:
            self._screen.show_popup_message(
                _("Stop the print before updating software"), level=2)
            return
        if component == "klipper" and not self.klipper_path:
            self._screen.show_popup_message(
                _("TopTable Klipper installation path is unavailable"), level=2)
            return

        current = result["current"]
        remote = result["remote"]
        component_name = ("TopTable KlipperScreen" if component == "klipperscreen"
                          else "TopTable Klipper")
        if result["reason"] == "baseline_unknown":
            confirmation = _(
                "The installed Git commit is unknown. Synchronize %(component)s "
                "with the release branch at version %(version)s?") % {
                    "component": component_name, "version": remote}
        else:
            confirmation = _("Update %(component)s from %(current)s to %(remote)s?") % {
                "component": component_name, "current": current, "remote": remote}
        self._show_update_confirmation(
            component, remote, result["remote_commit"], confirmation)

    def on_usb_update_button(self, _widget, component):
        if self.update_checking or self.update_in_progress:
            return
        if self._printer.state in ("printing", "paused", "heating", "busy") or self._printer.busy:
            self._screen.show_popup_message(
                _("Stop the print before updating software"), level=2)
            return
        install_path = (self.klipper_path if component == "klipper"
                        else self.software_updater.klipperscreen_path)
        if component == "klipper" and not install_path:
            self._screen.show_popup_message(
                _("TopTable Klipper installation path is unavailable"), level=2)
            return

        packages = self.software_updater.find_usb_update_archives(component)
        if not packages:
            mount_errors = getattr(self.software_updater, "last_usb_mount_errors", [])
            if mount_errors:
                message = _("USB was detected but could not be mounted")
                message += ":\n" + mount_errors[0]
            else:
                message = _("No matching TopTable update ZIP found on USB")
            self._screen.show_popup_message(message, level=2)
            return

        dialog = Gtk.Dialog(
            title=_("Select update ZIP"), transient_for=self._screen,
            flags=Gtk.DialogFlags.MODAL)
        dialog.set_default_size(640, 380)
        dialog.add_button(_("Cancel"), Gtk.ResponseType.CANCEL)
        dialog.add_button(_("Open"), Gtk.ResponseType.OK)
        package_list = Gtk.ListBox()
        package_list.set_selection_mode(Gtk.SelectionMode.SINGLE)
        package_rows = []
        for package in packages:
            manifest = package["manifest"]
            row = Gtk.ListBoxRow()
            row.archive_path = package["path"]
            label = Gtk.Label(
                label="%s  %s" % (manifest["product_name"], manifest["version"]))
            label.set_halign(Gtk.Align.START)
            label.set_margin_start(12)
            label.set_margin_end(12)
            label.set_margin_top(10)
            label.set_margin_bottom(10)
            label.set_tooltip_text(package["path"])
            row.add(label)
            package_list.add(row)
            package_rows.append(row)
        package_list.select_row(package_rows[0])
        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroll.add(package_list)
        scroll.set_margin_start(12)
        scroll.set_margin_end(12)
        scroll.set_margin_top(12)
        scroll.set_margin_bottom(12)
        dialog.get_content_area().pack_start(scroll, True, True, 0)
        dialog.show_all()
        response = dialog.run()
        selected_row = package_list.get_selected_row()
        archive_path = (selected_row.archive_path
                        if response == Gtk.ResponseType.OK and selected_row else None)
        dialog.destroy()
        if archive_path is None:
            return

        manifest = self.software_updater.inspect_update_archive(archive_path, component)
        component_name = ("TopTable KlipperScreen" if component == "klipperscreen"
                          else "TopTable Klipper")
        confirmation = _("Install %(component)s version %(version)s from USB?") % {
            "component": component_name, "version": manifest["version"]}
        self._show_update_confirmation(
            component, manifest["version"], None, confirmation, archive_path)

    def _show_update_confirmation(self, component, version, commit, confirmation,
                                  archive_path=None):
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
        self.update_message_label = Gtk.Label(label=confirmation)
        self.update_message_label.set_line_wrap(True)
        self.update_message_label.set_margin_start(12)
        self.update_message_label.set_margin_end(12)
        self.update_progress_bar = Gtk.ProgressBar()
        self.update_progress_bar.set_show_text(True)
        self.update_progress_bar.set_text(_("Waiting"))
        content.pack_start(self.update_message_label, True, True, 0)
        content.pack_start(self.update_progress_bar, False, False, 0)
        buttons = [
            {"name": _("Update"), "response": Gtk.ResponseType.OK},
            {"name": _("Cancel"), "response": Gtk.ResponseType.CANCEL},
        ]
        self.update_dialog = self._gtk.Dialog(
            self._screen, buttons, content, self.confirm_software_update,
            component, version, commit, archive_path)
        self.update_dialog.set_title(_("TopTable Software Update"))
        self.update_dialog.connect("delete-event", self._update_dialog_delete_event)

    def _update_dialog_delete_event(self, _dialog, _event):
        return self.update_in_progress

    def _set_update_progress(self, stage, fraction):
        if self.update_progress_bar is None:
            return False
        stage_labels = {
            "download": _("Downloading update"),
            "extract": _("Preparing update files"),
            "install": _("Installing update files"),
            "finalize": _("Finishing update"),
        }
        label = stage_labels.get(stage, stage)
        if fraction is None:
            self.update_progress_bar.pulse()
            self.update_progress_bar.set_text(label)
        else:
            fraction = max(0.0, min(1.0, fraction))
            self.update_progress_bar.set_fraction(fraction)
            self.update_progress_bar.set_text("%s — %d%%" % (label, int(fraction * 100)))
        return False

    def confirm_software_update(self, dialog, response_id, component,
                                remote_version, remote_commit, archive_path=None):
        if response_id != Gtk.ResponseType.OK:
            self._gtk.remove_dialog(dialog)
            self._clear_update_dialog()
            return
        if component == "klipper":
            install_path = self.klipper_path
        else:
            install_path = self.software_updater.klipperscreen_path
        if not install_path:
            self._screen.show_popup_message(
                _("Software installation path is unavailable"), level=2)
            return

        self.update_in_progress = True
        for button in self.update_buttons.values():
            button.set_sensitive(False)
        for response in (Gtk.ResponseType.OK, Gtk.ResponseType.CANCEL):
            action_button = dialog.get_widget_for_response(response)
            if action_button is not None:
                action_button.set_sensitive(False)
        if self.update_message_label is not None:
            self.update_message_label.set_text(
                _("Updating %(component)s to %(version)s. Please wait.") % {
                    "component": ("TopTable KlipperScreen" if component == "klipperscreen"
                                  else "TopTable Klipper"),
                    "version": remote_version,
                })
        self._set_update_progress("download", 0.0)

        def update_worker():
            try:
                result = self.software_updater.install_update(
                    component, install_path, remote_version, remote_commit,
                    lambda stage, fraction: GLib.idle_add(
                        self._set_update_progress, stage, fraction),
                    source_archive_path=archive_path)
                GLib.idle_add(self._software_update_finished, result, None)
            except Exception as exc:
                logging.exception("Failed to install %s update", component)
                GLib.idle_add(self._software_update_finished, None, str(exc))

        threading.Thread(target=update_worker, daemon=True).start()

    def _software_update_finished(self, result, error):
        if error:
            self.update_in_progress = False
            logging.error("Software update failed: %s", error)
            for button in self.update_buttons.values():
                button.set_sensitive(True)
            if self.update_message_label is not None:
                self.update_message_label.set_text(
                    _("Software update failed") + ":\n" + error)
            if self.update_progress_bar is not None:
                self.update_progress_bar.set_fraction(0.0)
                self.update_progress_bar.set_text(_("Failed"))
            if self.update_dialog is not None:
                update_button = self.update_dialog.get_widget_for_response(Gtk.ResponseType.OK)
                close_button = self.update_dialog.get_widget_for_response(Gtk.ResponseType.CANCEL)
                if update_button is not None:
                    update_button.hide()
                if close_button is not None:
                    close_button.set_label(_("Close"))
                    close_button.set_sensitive(True)
            return False

        component = result["component"]
        version = result["version"]
        if self.update_message_label is not None:
            self.update_message_label.set_text(
                _("Updated %(component)s to %(version)s. Restarting...") % {
                    "component": ("TopTable KlipperScreen" if component == "klipperscreen"
                                  else "TopTable Klipper"),
                    "version": version,
                })
        self._set_update_progress("finalize", 1.0)
        if self.update_dialog is not None:
            cancel_button = self.update_dialog.get_widget_for_response(Gtk.ResponseType.CANCEL)
            update_button = self.update_dialog.get_widget_for_response(Gtk.ResponseType.OK)
            if cancel_button is not None:
                cancel_button.hide()
            if update_button is not None:
                update_button.hide()
        GLib.timeout_add_seconds(2, self._restart_after_software_update, component)
        return False

    def _clear_update_dialog(self):
        self.update_dialog = None
        self.update_message_label = None
        self.update_progress_bar = None

    def _restart_after_software_update(self, component):
        self.update_in_progress = False
        if self.update_dialog is not None:
            self._gtk.remove_dialog(self.update_dialog)
            self._clear_update_dialog()
        if component == "klipperscreen":
            self._screen.restart_ks()
        else:
            self._screen._ws.send_method(
                "machine.services.restart", {"service": "klipper"})
        return False

    def back(self):
        if len(self.menu) > 1:
            self.unload_menu()
            return True
        return False

    def add_option(self, boxname, opt_array, opt_name, option):
        if option['type'] is None:
            return
        name = Gtk.Label()
        name.set_markup(f"<big><b>{option['name']}</b></big>")
        name.set_hexpand(True)
        name.set_vexpand(True)
        name.set_halign(Gtk.Align.START)
        name.set_valign(Gtk.Align.CENTER)
        name.set_line_wrap(True)
        name.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)

        labels = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        labels.add(name)

        dev = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=5)
        dev.get_style_context().add_class("frame-item")
        dev.set_hexpand(True)
        dev.set_vexpand(False)
        dev.set_valign(Gtk.Align.CENTER)

        dev.add(labels)
        if option['type'] == "binary":
            switch = Gtk.Switch()
            is_active = self._config.get_config().getboolean(option['section'], opt_name)
            switch.set_active(is_active)
            
            if opt_name == "print_sequence":
                status_label = Gtk.Label()
                status_label.set_text(_("All at Once") if is_active else _("One at a Time"))
                # status_label.get_style_context().add_class("settings_menu")
                status_label.set_margin_start(10)
                
                def on_switch_changed(switch_widget, param):
                    status_label.set_text(_("All at Once") if switch_widget.get_active() else _("One at a Time"))
                    self.switch_config_option(switch_widget, param, option['section'], opt_name,
                                            option['callback'] if "callback" in option else None)
                
                switch.connect("notify::active", on_switch_changed)
                dev.add(status_label)
                dev.add(switch)
            else:
                switch.connect("notify::active", self.switch_config_option, option['section'], opt_name,
                               option['callback'] if "callback" in option else None)
                dev.add(switch)
        elif option['type'] == "dropdown":
            dropdown = Gtk.ComboBoxText()
            dropdown.get_style_context().add_class("custom-dropdown")
            for i, opt in enumerate(option['options']):
                dropdown.append(opt['value'], opt['name'])
                if opt['value'] == self._config.get_config()[option['section']].get(opt_name, option['value']):
                    dropdown.set_active(i)
            
            if opt_name == "detect_type":
                def on_detect_type_change(dropdown_widget):
                    new_value = dropdown_widget.get_active_id()
                    self._config.set(option['section'], opt_name, new_value)
                    self._config.save_user_config_options()
                    self.on_detect_type_changed(int(new_value))
                dropdown.connect("changed", on_detect_type_change)

            dropdown.connect("changed", self.on_dropdown_change, option['section'], opt_name,
                                option['callback'] if "callback" in option else None)
            dropdown.set_entry_text_column(0)
            dev.add(dropdown)
        elif option['type'] == "scale":
            dev.set_orientation(Gtk.Orientation.VERTICAL)
            scale = Gtk.Scale.new_with_range(orientation=Gtk.Orientation.HORIZONTAL,
                                             min=option['range'][0], max=option['range'][1], step=option['step'])
            scale.set_hexpand(True)
            scale.set_value(int(self._config.get_config().get(option['section'], opt_name, fallback=option['value'])))
            scale.set_digits(0)
            scale.connect("button-release-event", self.scale_moved, option['section'], opt_name)
            dev.add(scale)
        elif option['type'] == "version":
            version = Gtk.Label(label=option.get('value', '?'))
            version.set_halign(Gtk.Align.END)
            version.set_selectable(False)
            version.set_can_focus(False)
            version.set_max_width_chars(24)
            version.set_ellipsize(Pango.EllipsizeMode.END)
            version.set_tooltip_text(option.get('value', '?'))
            version_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            version_box.set_halign(Gtk.Align.END)
            version_box.pack_start(version, False, False, 0)
            update_button = self._gtk.Button(label=_("Check"), style="transparent")
            update_button.set_size_request(110, -1)
            update_button.set_can_focus(False)
            component = option.get("component")
            update_button.connect("clicked", self.on_software_update_button, component)
            version_box.pack_start(update_button, False, False, 0)
            usb_button = self._gtk.Button(label=_("USB Update"), style="transparent")
            usb_button.set_size_request(72, -1)
            usb_button.set_can_focus(False)
            usb_button.connect("clicked", self.on_usb_update_button, component)
            version_box.pack_start(usb_button, False, False, 0)
            dev.add(version_box)
            self.version_labels[opt_name] = version
            self.update_buttons[component] = update_button
        elif option['type'] == "printer":
            box = Gtk.Box()
            box.set_vexpand(False)
            label = Gtk.Label(f"{option['moonraker_host']}:{option['moonraker_port']}")
            box.add(label)
            dev.add(box)
        elif option['type'] == "menu":
            open_menu = self._gtk.Button("settings", style="transparent", scale=1.2, image_margin = 0)
            open_menu.connect("clicked", self.load_menu, option['menu'], option['name'])
            open_menu.set_hexpand(False)
            open_menu.set_halign(Gtk.Align.END)
            dev.add(open_menu)
        elif option['type'] == "panel":
            open_panel = self._gtk.Button("refresh", style="transparent", scale=1.2, image_margin=0)
            open_panel.connect("clicked", self.open_bed_center_preview, option['name'])
            open_panel.set_hexpand(False)
            open_panel.set_halign(Gtk.Align.END)
            dev.add(open_panel)
        elif option['type'] == "camera_preview":
            preview_button = self._gtk.Button("camera", style="transparent", scale=1.2, image_margin=0)
            preview_button.connect("clicked", self.open_camera_test_preview)
            preview_button.set_hexpand(False)
            preview_button.set_halign(Gtk.Align.END)
            dev.add(preview_button)
        elif option['type'] == "lang":
            select = self._gtk.Button("load", style="transparent", scale=1.2, image_margin = 0)
            select.connect("clicked", self._screen.change_language, option['name'])
            select.set_hexpand(False)
            select.set_halign(Gtk.Align.END)
            dev.add(select)
        elif option['type'] == "entry":
            current_value = self._config.get_config()[option['section']].get(opt_name, option.get('value', ''))
            entry_btn = self._gtk.Button(label=f"✎ {current_value}", style="transparent_more")
            entry_btn.set_halign(Gtk.Align.END)
            entry_btn.connect("clicked", self.show_numpad, option, opt_name, entry_btn)
            dev.add(entry_btn)

        opt_array[opt_name] = {
            "name": option['name'],
            "row": dev
        }

        priority_list = [
            "bed_center_calibration",
            "detect_type",
            "target_height",
            "target_radius",
            "target_number",
            "print_sequence",
            "purge_on_print_start", 
            "bed_mesh_on_print_start",
            "mesh_point",
            "purge_period"
        ]
        version_options = ["klipperscreen_version", "klipper_version"]

        opts = sorted(list(opt_array), key=lambda x: (
            priority_list.index(x) if x in priority_list
            else len(priority_list) + 1 if x in version_options
            else len(priority_list),
            version_options.index(x) if x in version_options else opt_array[x]['name']
        ))
        pos = opts.index(opt_name)

        self.labels[boxname].insert_row(pos)
        self.labels[boxname].attach(opt_array[opt_name]['row'], 0, pos, 1, 1)
        self.labels[boxname].show_all()

    def open_bed_center_preview(self, _widget, title):
        self._screen.show_panel("unstructured_preview_test", "unstructured_preview", title, 1,
                                False, preview=True)

    def open_camera_test_preview(self, _widget):
        self._screen.camtest(None, preview=True)

    def show_numpad(self, widget, option, opt_name, btn, device=None):
        current_value = self._config.get_config()[option['section']].get(opt_name, option.get('value', ''))
        menu_button = btn

        def save_and_close(text):
            if text is None or text is "":
                int_text = 0
            else:
                int_text = int(text)
            if int_text is None or int_text <= 0:
                int_text = 0
            if opt_name in ["target_height", "target_radius"]:
                if int_text > 100:
                    int_text = 100
                    self._screen.show_popup_message(_("Can't set above the maximum: %(int_text)s") % {"int_text": int_text})
            if opt_name == "target_number":
                if int_text > 10:
                    int_text = 10
                    self._screen.show_popup_message(_("Can't set above the maximum: %(int_text)s") % {"int_text": int_text})
                if int_text < 1:
                    int_text = 1
                    self._screen.show_popup_message(_("Can't set below the minimum: %(int_text)s") % {"int_text": int_text})
            text = str(int_text)
            self._config.set(option['section'], opt_name, text)
            self._config.save_user_config_options()
            menu_button.set_label(f"✎ {text}")
            # logging.info(f"Saved {opt_name}: {text}")
            self._screen.remove_keyboard()
            self._gtk.remove_dialog(dialog)

            logging.debug(f"{opt_name} changed to {text}")
            gcode_command = f"SET_{opt_name.upper()}"
            self._screen._ws.klippy.gcode_script(f"{gcode_command} VALUE={text}")

        grid = Gtk.Grid()
        grid.get_style_context().add_class('numpad')
        grid.set_vexpand(True)
        grid.set_hexpand(True)
        grid.set_halign(Gtk.Align.CENTER)
        grid.set_valign(Gtk.Align.CENTER)

        dialog = self._gtk.Dialog(self._screen, [], grid, lambda d, r: self._gtk.remove_dialog(d),
                                 option, opt_name, btn)
        dialog.set_modal(False)
        dialog.get_style_context().add_class('numpad-dialog')

        def close_dialog_callback(widget):
            self._screen.remove_keyboard()
            self._gtk.remove_dialog(dialog)

        keys = [
            ['1', 'numpad_tleft'],
            ['2', 'numpad_top'],
            ['3', 'numpad_top'],
            ['4', 'numpad_top'],
            ['5', 'numpad_top'],
            ['B', 'numpad_tright'],
            ['6', 'numpad_bleft'],
            ['7', 'numpad_bottom'],
            ['8', 'numpad_bottom'],
            ['9', 'numpad_bottom'],
            ['0', 'numpad_bottom'],
            ['E', 'numpad_bright']
        ]
        
        self.labels["keypad"] = NumpadKeypad(self._screen, save_and_close, None, close_dialog_callback, columns=6, key_pattern=keys)
        self.labels["keypad"].clear()
        self.labels["keypad"].labels['entry'].set_text(current_value)
        self.labels["keypad"].set_halign(Gtk.Align.CENTER)
        self.labels["keypad"].set_valign(Gtk.Align.CENTER)

        grid.add(self.labels["keypad"])

        dialog.set_title(option['name'])
        dialog.set_position(Gtk.WindowPosition.CENTER)
        dialog.show_all()
