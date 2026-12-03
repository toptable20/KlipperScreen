import json
import logging
import os
import re
import shutil
import stat
import subprocess
import tempfile
import urllib.request
import zipfile


class SoftwareUpdater:
    """Update the custom Klipper projects from their public GitHub branches."""

    OWNER = "toptable20"
    BRANCH = "release"
    VERSION_URL = (
        "https://raw.githubusercontent.com/toptable20/KlipperScreen/"
        "release/software_versions.json"
    )
    REPOSITORIES = {
        "klipperscreen": "KlipperScreen",
        "klipper": "Klipper",
    }
    MAX_ARCHIVE_SIZE = 256 * 1024 * 1024
    MAX_EXTRACTED_SIZE = 512 * 1024 * 1024
    MAX_MANIFEST_SIZE = 64 * 1024
    PRESERVED_DIRS = {".git", ".venv", "__pycache__", ".pytest_cache"}
    USB_SEARCH_ROOTS = ("/media", "/run/media", "/mnt")

    def __init__(self, klipperscreen_path):
        self.klipperscreen_path = os.path.realpath(klipperscreen_path)
        self.state_path = os.path.expanduser(
            "~/.config/KlipperScreen/software_update_state.json")

    @staticmethod
    def _request(url, max_bytes=None, progress_callback=None, progress_stage="download"):
        request = urllib.request.Request(
            url,
            headers={"User-Agent": "TopTable-KlipperScreen-Updater"},
        )
        with urllib.request.urlopen(request, timeout=20) as response:
            content_length = response.headers.get("Content-Length")
            total_size = int(content_length) if content_length else None
            if max_bytes is not None and total_size and total_size > max_bytes:
                raise RuntimeError("Downloaded update archive exceeds the size limit")
            chunks = []
            bytes_received = 0
            while True:
                chunk = response.read(64 * 1024)
                if not chunk:
                    break
                bytes_received += len(chunk)
                if max_bytes is not None and bytes_received > max_bytes:
                    raise RuntimeError("Downloaded update archive exceeds the size limit")
                chunks.append(chunk)
                if progress_callback is not None:
                    fraction = (min(bytes_received / total_size, 1.0)
                                if total_size else None)
                    progress_callback(progress_stage, fraction)
            return b"".join(chunks)

    @staticmethod
    def _version_tuple(value):
        if not isinstance(value, str) or not re.fullmatch(r"v?\d+(?:\.\d+)*", value):
            raise ValueError("Unsupported software version: %s" % value)
        parts = [int(part) for part in value.lstrip("v").split(".")]
        return tuple((parts + [0, 0, 0])[:3])

    def check_updates(self, local_versions, components=None):
        payload = self._request(self.VERSION_URL)
        remote_versions = json.loads(payload.decode("utf-8"))
        state = self._load_state()
        results = {}
        for component, repository in self.REPOSITORIES.items():
            if components is not None and component not in components:
                continue
            current = str(local_versions.get(component) or "?")
            remote = str(remote_versions.get(component) or "?")
            try:
                current_version = self._version_tuple(current)
                remote_version = self._version_tuple(remote)
                comparison = "ok"
            except ValueError as exc:
                current_version = remote_version = None
                comparison = str(exc)

            remote_commit = None
            if comparison == "ok":
                branch_url = "https://api.github.com/repos/%s/%s/commits/%s" % (
                    self.OWNER, repository, self.BRANCH)
                branch_info = json.loads(self._request(branch_url).decode("utf-8"))
                remote_commit = branch_info.get("sha")
                if not isinstance(remote_commit, str) or not re.fullmatch(
                        r"[0-9a-fA-F]{40}", remote_commit):
                    raise RuntimeError("GitHub did not return a valid release branch commit")

            installed = state.get(component, {})
            installed_commit = installed.get("commit") if isinstance(installed, dict) else None
            installed_version = installed.get("version") if isinstance(installed, dict) else None
            if comparison != "ok":
                available = False
                reason = "version_unknown"
            elif remote_version < current_version:
                available = False
                reason = "remote_version_older"
            elif installed_commit:
                available = (remote_commit.lower() != installed_commit.lower()
                             or remote_version > current_version)
                reason = "branch_changed" if available else "current"
            elif installed_version == current:
                available = remote_version > current_version
                reason = "version_changed" if available else "current"
            elif remote_version > current_version:
                available = True
                reason = "version_changed"
            else:
                # Existing installations without Git metadata have no reliable
                # commit baseline. Offer one sync to establish the release SHA.
                available = True
                reason = "baseline_unknown"
            results[component] = {
                "current": current,
                "remote": remote,
                "available": available,
                "comparison": comparison,
                "reason": reason,
                "installed_commit": installed_commit,
                "remote_commit": remote_commit,
            }
            logging.info(
                "Direct update comparison %s: version %s -> %s, reason=%s, "
                "available=%s, installed_commit=%s, remote_commit=%s",
                component, current, remote, reason, available,
                (installed_commit or "?")[:12], (remote_commit or "?")[:12],
            )
        return results

    def _load_state(self):
        try:
            with open(self.state_path, encoding="utf-8") as state_file:
                state = json.load(state_file)
            return state if isinstance(state, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save_component_state(self, component, version, commit, source):
        state = self._load_state()
        previous_components = sorted(state)
        state[component] = {"version": version, "commit": commit, "source": source}
        os.makedirs(os.path.dirname(self.state_path), exist_ok=True)
        temporary_path = self.state_path + ".tmp"
        with open(temporary_path, "w", encoding="utf-8") as state_file:
            json.dump(state, state_file, indent=2)
            state_file.write("\n")
        os.replace(temporary_path, self.state_path)
        logging.info(
            "Saved update baseline for %s: version=%s commit=%s; "
            "previous state components=%s",
            component, version, (commit or "?")[:12], previous_components,
        )

    def inspect_update_archive(self, archive_path, expected_component):
        """Validate a GitHub source ZIP and return its embedded update manifest."""
        if expected_component not in self.REPOSITORIES:
            raise ValueError("Unknown software component: %s" % expected_component)
        archive_path = os.path.realpath(archive_path)
        if os.path.getsize(archive_path) > self.MAX_ARCHIVE_SIZE:
            raise RuntimeError("Update archive exceeds the size limit")
        expected_marker = ("screen.py" if expected_component == "klipperscreen"
                           else os.path.join("klippy", "klippy.py"))
        with zipfile.ZipFile(archive_path) as archive:
            manifests = []
            marker_found = False
            members = archive.infolist()
            if sum(member.file_size for member in members) > self.MAX_EXTRACTED_SIZE:
                raise RuntimeError("Uncompressed update archive exceeds the size limit")
            for member in members:
                parts = member.filename.replace("\\", "/").split("/")
                while parts and parts[0] == ".":
                    parts.pop(0)
                if (not parts or ".." in parts or parts[0] == ""
                        or parts[0].startswith("/") or ":" in parts[0]):
                    raise RuntimeError("Update archive contains an unsafe path")
                if parts == ["manifest.json"] and not member.is_dir():
                    manifests.append(member)
                elif len(parts) == 2 and parts[1] == "manifest.json" and not member.is_dir():
                    manifests.append(member)
            if len(manifests) != 1:
                raise RuntimeError("Update archive must contain one root manifest.json")
            manifest_member = manifests[0]
            manifest_parts = manifest_member.filename.replace("\\", "/").split("/")
            archive_prefix = manifest_parts[:-1]
            for member in members:
                if member.is_dir():
                    continue
                parts = member.filename.replace("\\", "/").split("/")
                if archive_prefix:
                    if parts[:len(archive_prefix)] != archive_prefix:
                        raise RuntimeError("Update archive contains multiple repository roots")
                    relative = parts[len(archive_prefix):]
                else:
                    relative = parts
                if os.path.join(*relative) == expected_marker:
                    marker_found = True
            if manifest_member.file_size > self.MAX_MANIFEST_SIZE:
                raise RuntimeError("Update manifest exceeds the size limit")
            with archive.open(manifest_member) as manifest_file:
                manifest = json.loads(manifest_file.read().decode("utf-8"))
        if not isinstance(manifest, dict) or manifest.get("schema_version") != 1:
            raise RuntimeError("Unsupported update manifest")
        if manifest.get("vendor") != "TopTable":
            raise RuntimeError("This ZIP is not a TopTable software package")
        if manifest.get("component") != expected_component:
            raise RuntimeError("The selected ZIP is for a different software component")
        expected_product = ("TopTable KlipperScreen" if expected_component == "klipperscreen"
                            else "TopTable Klipper")
        if manifest.get("product_name") != expected_product:
            raise RuntimeError("Update manifest has an unexpected product name")
        version = manifest.get("version")
        self._version_tuple(version)
        if not marker_found:
            raise RuntimeError("Update archive is not the expected repository")
        return manifest

    @staticmethod
    def _is_removable_device(device):
        device_name = os.path.basename(os.path.realpath(device))
        class_path = os.path.realpath(os.path.join("/sys/class/block", device_name))
        block_root = "/sys/block"
        try:
            block_devices = os.listdir(block_root)
        except OSError:
            block_devices = []
        for block_device in block_devices:
            device_root = os.path.realpath(os.path.join(block_root, block_device))
            if class_path == device_root or class_path.startswith(device_root + os.sep):
                try:
                    with open(os.path.join(block_root, block_device, "removable"),
                              encoding="ascii") as removable_file:
                        return removable_file.read().strip() == "1"
                except OSError:
                    break
        # Common fallback for USB mass-storage devices when sysfs metadata is absent.
        return device_name.startswith(("sd", "usb"))

    def _usb_mount_points(self):
        mount_points = set()
        try:
            with open("/proc/mounts", encoding="utf-8") as mounts_file:
                for line in mounts_file:
                    fields = line.split()
                    if len(fields) < 2 or not fields[0].startswith("/dev/"):
                        continue
                    if not self._is_removable_device(fields[0]):
                        continue
                    mount_point = (fields[1].replace("\\040", " ")
                                   .replace("\\011", "\t")
                                   .replace("\\134", "\\"))
                    if os.path.isdir(mount_point):
                        mount_points.add(os.path.realpath(mount_point))
        except OSError:
            logging.exception("Unable to read mounted USB devices")
        for search_root in self.USB_SEARCH_ROOTS:
            if os.path.isdir(search_root):
                mount_points.add(os.path.realpath(search_root))
        return sorted(mount_points)

    @staticmethod
    def _removable_partitions():
        """Return partitions belonging to removable block devices."""
        partitions = []
        try:
            block_devices = os.listdir("/sys/block")
        except OSError:
            return partitions
        for block_device in block_devices:
            block_path = os.path.join("/sys/block", block_device)
            try:
                with open(os.path.join(block_path, "removable"),
                          encoding="ascii") as removable_file:
                    if removable_file.read().strip() != "1":
                        continue
            except OSError:
                continue
            try:
                children = os.listdir(block_path)
            except OSError:
                continue
            for child in children:
                if os.path.isfile(os.path.join(block_path, child, "partition")):
                    device = os.path.join("/dev", child)
                    if os.path.exists(device):
                        partitions.append(device)
        return sorted(partitions)

    def _mount_removable_partitions(self):
        """Mount detected removable partitions with UDisks when needed."""
        self.last_usb_mount_errors = []
        try:
            with open("/proc/mounts", encoding="utf-8") as mounts_file:
                mounted_sources = [line.split()[0] for line in mounts_file
                                   if line.split() and line.split()[0].startswith("/dev/")]
        except OSError:
            mounted_sources = []
        partitions = self._removable_partitions()
        if not partitions:
            logging.info("USB update scan: no removable partitions found")
            return
        unmounted_partitions = []
        for device in partitions:
            try:
                device_id = os.stat(device).st_rdev
            except OSError:
                device_id = None
            mounted = False
            for source in mounted_sources:
                if os.path.realpath(device) == os.path.realpath(source):
                    mounted = True
                    break
                try:
                    if device_id is not None and os.stat(source).st_rdev == device_id:
                        mounted = True
                        break
                except OSError:
                    continue
            if mounted:
                logging.info("Removable partition is already mounted: %s", device)
            else:
                unmounted_partitions.append(device)
        if not unmounted_partitions:
            return
        udisksctl = shutil.which("udisksctl")
        if not udisksctl:
            self.last_usb_mount_errors.append(
                "udisksctl is not installed; unmounted partitions: %s"
                % ", ".join(unmounted_partitions))
            logging.warning("Removable USB partitions are not mounted and udisksctl "
                            "is unavailable: %s", unmounted_partitions)
            return
        for device in unmounted_partitions:
            try:
                result = subprocess.run(
                    [udisksctl, "mount", "--block-device", device,
                     "--no-user-interaction"],
                    capture_output=True, text=True, timeout=20, check=False)
            except (OSError, subprocess.TimeoutExpired) as exc:
                self.last_usb_mount_errors.append("%s: %s" % (device, exc))
                logging.warning("Failed to mount removable partition %s: %s", device, exc)
                continue
            output = (result.stdout or result.stderr or "").strip()
            if result.returncode:
                reason = output or "udisksctl exited with status %s" % result.returncode
                self.last_usb_mount_errors.append("%s: %s" % (device, reason))
                logging.warning("Failed to mount removable partition %s: %s", device, reason)
            else:
                logging.info("Mounted removable partition %s: %s", device, output)

    def find_usb_update_archives(self, expected_component):
        """Find compatible update ZIPs on mounted removable storage."""
        self._mount_removable_partitions()
        found = []
        visited = set()
        mount_points = self._usb_mount_points()
        logging.info("USB update scan for %s: mount points=%s",
                     expected_component, mount_points)
        for search_root in mount_points:
            for directory, subdirectories, filenames in os.walk(
                    search_root, topdown=True, onerror=lambda _error: None):
                depth = directory[len(search_root):].count(os.sep)
                if depth >= 4:
                    subdirectories[:] = []
                subdirectories[:] = [name for name in subdirectories
                                     if not name.startswith(".")]
                for filename in filenames:
                    if not filename.lower().endswith(".zip"):
                        continue
                    archive_path = os.path.realpath(os.path.join(directory, filename))
                    if archive_path in visited:
                        continue
                    visited.add(archive_path)
                    try:
                        manifest = self.inspect_update_archive(
                            archive_path, expected_component)
                    except Exception as exc:
                        logging.info("Ignoring incompatible USB ZIP %s: %s",
                                     archive_path, exc)
                        continue
                    found.append({"path": archive_path, "manifest": manifest})
        logging.info("USB update scan found %d compatible ZIPs for %s",
                     len(found), expected_component)
        return sorted(found, key=lambda item: (item["manifest"]["version"], item["path"]))

    @staticmethod
    def _safe_destination(root, relative_path):
        destination = os.path.realpath(os.path.join(root, *relative_path))
        if os.path.commonpath((root, destination)) != root:
            raise RuntimeError("Update archive contains a path outside the install directory")
        return destination

    def _download_archive(self, component, commit, progress_callback=None):
        repository = self.REPOSITORIES.get(component)
        if repository is None:
            raise ValueError("Unknown software component: %s" % component)
        if not isinstance(commit, str) or not re.fullmatch(r"[0-9a-fA-F]{40}", commit):
            raise ValueError("A full release branch commit SHA is required")
        url = "https://api.github.com/repos/%s/%s/zipball/%s" % (
            self.OWNER, repository, commit)
        return self._request(
            url, self.MAX_ARCHIVE_SIZE, progress_callback, "download")

    def install_update(self, component, install_path, expected_version, expected_commit,
                       progress_callback=None, source_archive_path=None):
        repository = self.REPOSITORIES.get(component)
        if repository is None:
            raise ValueError("Unknown software component: %s" % component)
        if source_archive_path is None and (not isinstance(expected_commit, str) or not re.fullmatch(
                r"[0-9a-fA-F]{40}", expected_commit)):
            raise ValueError("A full release branch commit SHA is required")
        install_path = os.path.realpath(install_path)
        if not os.path.isdir(install_path):
            raise RuntimeError("Install directory does not exist: %s" % install_path)
        if component == "klipperscreen" and install_path != self.klipperscreen_path:
            raise RuntimeError("KlipperScreen install path changed; refusing to update")

        last_progress = {"stage": None, "percent": -1}

        def report_progress(stage, fraction=None):
            if progress_callback is None:
                return
            percent = int(fraction * 100) if fraction is not None else None
            if (fraction is not None and stage == last_progress["stage"]
                    and percent == last_progress["percent"]):
                return
            last_progress["stage"] = stage
            last_progress["percent"] = percent
            progress_callback(stage, fraction)

        if source_archive_path is None:
            archive_data = self._download_archive(
                component, expected_commit, report_progress)
        else:
            manifest = self.inspect_update_archive(source_archive_path, component)
            if manifest["version"] != expected_version:
                raise RuntimeError("Update manifest version changed after confirmation")
            with open(source_archive_path, "rb") as archive_file:
                archive_data = archive_file.read(self.MAX_ARCHIVE_SIZE + 1)
            if len(archive_data) > self.MAX_ARCHIVE_SIZE:
                raise RuntimeError("Update archive exceeds the size limit")
            report_progress("download", 1.0)
        report_progress("extract", 0.0)
        with tempfile.TemporaryDirectory(prefix="ks-update-") as temp_dir:
            archive_path = os.path.join(temp_dir, "source.zip")
            with open(archive_path, "wb") as archive_file:
                archive_file.write(archive_data)
            stage_path = os.path.join(temp_dir, "stage")
            os.makedirs(stage_path)

            archive_prefix = None
            if source_archive_path is not None:
                with zipfile.ZipFile(archive_path) as source_zip:
                    manifest_members = [
                        member for member in source_zip.infolist()
                        if member.filename.replace("\\", "/") == "manifest.json"
                        or member.filename.replace("\\", "/").count("/") == 1
                        and member.filename.replace("\\", "/").endswith("/manifest.json")
                    ]
                    if len(manifest_members) != 1:
                        raise RuntimeError("Update manifest changed after validation")
                    manifest_parts = manifest_members[0].filename.replace("\\", "/").split("/")
                    while manifest_parts and manifest_parts[0] == ".":
                        manifest_parts.pop(0)
                    archive_prefix = manifest_parts[:-1]

            files = []
            expected_marker = "screen.py" if component == "klipperscreen" else os.path.join("klippy", "klippy.py")
            marker_found = False
            with zipfile.ZipFile(archive_path) as archive:
                members = archive.infolist()
                if sum(member.file_size for member in members) > self.MAX_EXTRACTED_SIZE:
                    raise RuntimeError("Uncompressed update archive exceeds the size limit")
                total_members = max(len(members), 1)
                for member_index, member in enumerate(members, start=1):
                    parts = member.filename.replace("\\", "/").split("/")
                    while parts and parts[0] == ".":
                        parts.pop(0)
                    if (not parts or ".." in parts or parts[0].startswith("/")
                            or ":" in parts[0] or member.is_dir()):
                        continue
                    if archive_prefix is None:
                        if len(parts) < 2:
                            continue
                        relative = parts[1:]
                    else:
                        if archive_prefix and parts[:len(archive_prefix)] != archive_prefix:
                            continue
                        relative = parts[len(archive_prefix):]
                    if not relative or any(part in self.PRESERVED_DIRS for part in relative):
                        continue
                    if component == "klipperscreen" and relative == ["software_versions.json"]:
                        continue
                    stage_file = os.path.join(stage_path, *relative)
                    if os.path.commonpath((stage_path, os.path.realpath(stage_file))) != stage_path:
                        raise RuntimeError("Unsafe path in update archive")
                    os.makedirs(os.path.dirname(stage_file), exist_ok=True)
                    with archive.open(member) as source, open(stage_file, "wb") as destination:
                        shutil.copyfileobj(source, destination)
                    mode = stat.S_IMODE(member.external_attr >> 16)
                    if mode:
                        os.chmod(stage_file, mode)
                    files.append((relative, stage_file, mode))
                    if os.path.join(*relative) == expected_marker:
                        marker_found = True
                    report_progress("extract", member_index / total_members)

            if not marker_found:
                raise RuntimeError("Downloaded archive is not the expected %s repository" % repository)
            archive_commit = expected_commit.lower() if expected_commit else None

            backup_dir = os.path.join(temp_dir, "backup")
            os.makedirs(backup_dir)
            applied = []
            try:
                report_progress("install", 0.0)
                total_files = max(len(files), 1)
                for file_index, (relative, stage_file, archive_mode) in enumerate(files, start=1):
                    destination = self._safe_destination(install_path, relative)
                    os.makedirs(os.path.dirname(destination), exist_ok=True)
                    backup_file = os.path.join(backup_dir, *relative)
                    existed = os.path.isfile(destination)
                    existing_mode = (stat.S_IMODE(os.stat(destination).st_mode)
                                     if existed else None)
                    if existed:
                        os.makedirs(os.path.dirname(backup_file), exist_ok=True)
                        shutil.copy2(destination, backup_file)
                    applied.append((destination, backup_file if existed else None))
                    replacement = destination + ".update-tmp"
                    shutil.copy2(stage_file, replacement)
                    # Archive metadata can omit executable bits even when the
                    # installed launcher was made executable by its installer.
                    target_mode = existing_mode if existing_mode is not None else archive_mode
                    if target_mode:
                        os.chmod(replacement, target_mode)
                    os.replace(replacement, destination)
                    report_progress("install", file_index / total_files)

                if component == "klipperscreen":
                    launcher = os.path.join(
                        install_path, "scripts", "KlipperScreen-start.sh")
                    if not os.path.isfile(launcher):
                        raise RuntimeError("KlipperScreen service launcher is missing")
                    launcher_mode = stat.S_IMODE(os.stat(launcher).st_mode)
                    os.chmod(launcher, launcher_mode | stat.S_IXUSR)
                    with open(launcher, "rb") as launcher_file:
                        launcher_contents = launcher_file.read()
                    normalized_launcher = launcher_contents.replace(
                        b"\r\n", b"\n").replace(b"\r", b"\n")
                    if normalized_launcher != launcher_contents:
                        with open(launcher, "wb") as launcher_file:
                            launcher_file.write(normalized_launcher)
                        os.chmod(launcher, launcher_mode | stat.S_IXUSR)

                version_path = os.path.join(self.klipperscreen_path, "software_versions.json")
                with open(version_path, encoding="utf-8") as version_file:
                    versions = json.load(version_file)
                versions[component] = expected_version
                version_backup = os.path.join(backup_dir, "software_versions.json")
                shutil.copy2(version_path, version_backup)
                applied.append((version_path, version_backup))
                version_tmp = version_path + ".update-tmp"
                with open(version_tmp, "w", encoding="utf-8") as version_file:
                    json.dump(versions, version_file, indent=2)
                    version_file.write("\n")
                os.replace(version_tmp, version_path)
                source = "network" if archive_commit else "usb"
                self._save_component_state(
                    component, expected_version, archive_commit, source)
                report_progress("finalize", 1.0)
            except Exception:
                for destination, backup_file in reversed(applied):
                    try:
                        if backup_file and os.path.isfile(backup_file):
                            shutil.copy2(backup_file, destination)
                        elif os.path.isfile(destination):
                            os.remove(destination)
                    except OSError:
                        logging.exception("Failed to roll back update file %s", destination)
                raise

        return {
            "component": component,
            "version": expected_version,
            "commit": archive_commit,
            "repository": repository,
            "branch": self.BRANCH if archive_commit else None,
            "source": source,
        }
