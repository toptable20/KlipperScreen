import json
import logging
import os
import re
import shutil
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
    PRESERVED_DIRS = {".git", ".venv", "__pycache__", ".pytest_cache"}

    def __init__(self, klipperscreen_path):
        self.klipperscreen_path = os.path.realpath(klipperscreen_path)
        self.state_path = os.path.expanduser(
            "~/.config/KlipperScreen/software_update_state.json")

    @staticmethod
    def _request(url, max_bytes=None):
        request = urllib.request.Request(
            url,
            headers={"User-Agent": "KlipperScreen-Custom-Updater"},
        )
        with urllib.request.urlopen(request, timeout=20) as response:
            if max_bytes is None:
                return response.read()
            content_length = response.headers.get("Content-Length")
            if content_length and int(content_length) > max_bytes:
                raise RuntimeError("Downloaded update archive exceeds the size limit")
            data = response.read(max_bytes + 1)
            if len(data) > max_bytes:
                raise RuntimeError("Downloaded update archive exceeds the size limit")
            return data

    @staticmethod
    def _version_tuple(value):
        if not isinstance(value, str) or not re.fullmatch(r"v?\d+(?:\.\d+)*", value):
            raise ValueError("Unsupported software version: %s" % value)
        parts = [int(part) for part in value.lstrip("v").split(".")]
        return tuple((parts + [0, 0, 0])[:3])

    def check_updates(self, local_versions):
        payload = self._request(self.VERSION_URL)
        remote_versions = json.loads(payload.decode("utf-8"))
        state = self._load_state()
        results = {}
        for component, repository in self.REPOSITORIES.items():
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
                "remote_commit": remote_commit,
            }
        return results

    def _load_state(self):
        try:
            with open(self.state_path, encoding="utf-8") as state_file:
                state = json.load(state_file)
            return state if isinstance(state, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save_component_state(self, component, version, commit):
        state = self._load_state()
        state[component] = {"version": version, "commit": commit}
        os.makedirs(os.path.dirname(self.state_path), exist_ok=True)
        temporary_path = self.state_path + ".tmp"
        with open(temporary_path, "w", encoding="utf-8") as state_file:
            json.dump(state, state_file, indent=2)
            state_file.write("\n")
        os.replace(temporary_path, self.state_path)

    @staticmethod
    def _safe_destination(root, relative_path):
        destination = os.path.realpath(os.path.join(root, *relative_path))
        if os.path.commonpath((root, destination)) != root:
            raise RuntimeError("Update archive contains a path outside the install directory")
        return destination

    def _download_archive(self, component):
        repository = self.REPOSITORIES.get(component)
        if repository is None:
            raise ValueError("Unknown software component: %s" % component)
        url = "https://api.github.com/repos/%s/%s/zipball/%s" % (
            self.OWNER, repository, self.BRANCH)
        return self._request(url, self.MAX_ARCHIVE_SIZE)

    def install_update(self, component, install_path, expected_version):
        repository = self.REPOSITORIES.get(component)
        if repository is None:
            raise ValueError("Unknown software component: %s" % component)
        install_path = os.path.realpath(install_path)
        if not os.path.isdir(install_path):
            raise RuntimeError("Install directory does not exist: %s" % install_path)
        if component == "klipperscreen" and install_path != self.klipperscreen_path:
            raise RuntimeError("KlipperScreen install path changed; refusing to update")

        archive_data = self._download_archive(component)
        with tempfile.TemporaryDirectory(prefix="ks-update-") as temp_dir:
            archive_path = os.path.join(temp_dir, "source.zip")
            with open(archive_path, "wb") as archive_file:
                archive_file.write(archive_data)
            stage_path = os.path.join(temp_dir, "stage")
            os.makedirs(stage_path)

            files = []
            expected_marker = "screen.py" if component == "klipperscreen" else os.path.join("klippy", "klippy.py")
            marker_found = False
            archive_commit = None
            with zipfile.ZipFile(archive_path) as archive:
                for member in archive.infolist():
                    parts = member.filename.replace("\\", "/").split("/")
                    if len(parts) < 2 or ".." in parts or member.is_dir():
                        continue
                    if archive_commit is None:
                        root_match = re.search(r"-([0-9a-fA-F]{40})$", parts[0])
                        if root_match:
                            archive_commit = root_match.group(1).lower()
                    relative = parts[1:]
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
                    mode = (member.external_attr >> 16) & 0o777
                    if mode:
                        os.chmod(stage_file, mode & 0o777)
                    files.append((relative, stage_file))
                    if os.path.join(*relative) == expected_marker:
                        marker_found = True

            if not marker_found:
                raise RuntimeError("Downloaded archive is not the expected %s repository" % repository)
            if archive_commit is None:
                raise RuntimeError("Could not determine the downloaded release branch commit")

            backup_dir = os.path.join(temp_dir, "backup")
            os.makedirs(backup_dir)
            applied = []
            try:
                for relative, stage_file in files:
                    destination = self._safe_destination(install_path, relative)
                    os.makedirs(os.path.dirname(destination), exist_ok=True)
                    backup_file = os.path.join(backup_dir, *relative)
                    existed = os.path.isfile(destination)
                    if existed:
                        os.makedirs(os.path.dirname(backup_file), exist_ok=True)
                        shutil.copy2(destination, backup_file)
                    applied.append((destination, backup_file if existed else None))
                    replacement = destination + ".update-tmp"
                    shutil.copy2(stage_file, replacement)
                    os.replace(replacement, destination)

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
                self._save_component_state(component, expected_version, archive_commit)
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
            "branch": self.BRANCH,
        }
