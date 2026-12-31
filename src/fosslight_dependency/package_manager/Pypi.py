#!/usr/bin/env python
# -*- coding: utf-8 -*-
# Copyright (c) 2021 LG Electronics Inc.
# SPDX-License-Identifier: Apache-2.0

import os
import logging
import subprocess
import json
import shutil
import copy
import re
import shlex
import sys
import tempfile
import urllib.request
import urllib.error
import zipfile

try:
    import tomllib
except ModuleNotFoundError:
    try:
        import tomli as tomllib
    except ModuleNotFoundError:
        tomllib = None

from packaging.requirements import Requirement, InvalidRequirement
from packaging.markers import Marker

import fosslight_util.constant as constant
import fosslight_dependency.constant as const
from fosslight_dependency._package_manager import PackageManager
from fosslight_dependency._package_manager import get_url_to_purl, check_license_name
from fosslight_dependency.dependency_item import DependencyItem, change_dependson_to_purl
from fosslight_util.oss_item import OssItem

logger = logging.getLogger(constant.LOGGER_NAME)

MAX_WHEEL_SIZE = 100 * 1024 * 1024
MAX_LICENSE_MEMBER_BYTES = 1024 * 1024

# Hard cap for nested venv/pip/pipdeptree calls. Resolvers, builds, and network
# stalls must not block dependency analysis or CI indefinitely.
_VENV_SUBPROCESS_TIMEOUT = 600

# Child process output can carry credentials: a private index is configured with
# --extra-index-url/--index-url (see run_plugin), and pip echoes that URL in its error
# messages. Mask them before the text reaches a log file or CI output.
_SECRET_PATTERNS = (
    # https://user:token@host -> https://user:***@host  (keep the user for diagnosis)
    (re.compile(r'(?<=://)([^/\s:@]+):[^/\s@]+@'), r'\1:***@'),
    # https://token@host -> https://***@host
    (re.compile(r'(?<=://)[^/\s:@]+@'), '***@'),
    # token=..., api_key: ..., password=...
    (re.compile(r'((?:token|api[-_]?key|secret|password|passwd|pwd)["\']?\s*[=:]\s*)\S+',
                re.IGNORECASE), r'\1***'),
    # Authorization: Bearer <value>
    (re.compile(r'(authorization\s*:\s*(?:bearer|basic|token)?\s*)\S+', re.IGNORECASE), r'\1***'),
)

# pip 25+ may colorize `pip inspect` JSON even when stdout is not a TTY.
_ANSI_ESCAPE_RE = re.compile(r'\x1b\[[0-9;]*[A-Za-z]')


def redact_secrets(text):
    """Mask credentials in text that is about to be logged."""
    if not text:
        return text
    text = str(text)
    for pattern, replacement in _SECRET_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def _format_cmd_for_log(cmd):
    if isinstance(cmd, (list, tuple)):
        return ' '.join(str(part) for part in cmd)
    return str(cmd)


def run_venv_subprocess(cmd, *, env=None, cwd=None, shell=False,
                        timeout=_VENV_SUBPROCESS_TIMEOUT, **kwargs):
    """Run a venv-related subprocess with a shared timeout; log the cmd on expiry."""
    try:
        return subprocess.run(
            cmd,
            env=env,
            cwd=cwd,
            shell=shell,
            timeout=timeout,
            **kwargs,
        )
    except subprocess.TimeoutExpired:
        logger.error(
            f"Timed out after {timeout}s running: "
            f"{redact_secrets(_format_cmd_for_log(cmd))}"
        )
        raise


def strip_ansi(text):
    """Remove ANSI SGR sequences so colored pip JSON remains parseable."""
    if not text:
        return text
    return _ANSI_ESCAPE_RE.sub('', text)


def loads_json_text(text):
    """json.loads that tolerates ANSI-colored pip inspect output."""
    return json.loads(strip_ansi(text))


def describe_venv_failure(cmd_ret):
    stderr_text = ''
    raw = getattr(cmd_ret, 'stderr', None)
    if raw:
        stderr_text = raw.decode('utf-8', errors='replace') if isinstance(raw, bytes) else str(raw)
        stderr_text = redact_secrets(stderr_text.strip())

    if cmd_ret.returncode != 0:
        msg = f"return code({cmd_ret.returncode})"
        return False, f"{msg}\n{stderr_text}" if stderr_text else msg
    if stderr_text.lower().startswith('error:'):
        return False, stderr_text
    return True, ''


def quote_shell_path(path):
    """Quote a path that is interpolated into a shell command chain.

    On POSIX, shlex.quote() single-quotes the value, so neither $(...) command
    substitution nor $VAR expansion can happen. On Windows the command runs through
    cmd.exe, where %VAR% is expanded before parsing and there is no escape that works
    both inside and outside a batch file, so double quotes only cover whitespace there;
    removing shell=True is the real fix on that platform.
    """
    if os.name == 'nt':
        return f'"{path}"'
    return shlex.quote(path)


def venv_interpreter(fallback):
    """The interpreter used to create the temporary virtualenv.

    Resolving a bare 'python'/'python3' through PATH picks whatever comes first, which
    on Windows is often the Microsoft Store stub (it exits without creating anything)
    and elsewhere can be a version that has no wheels for the analyzed dependencies.
    sys.executable is the interpreter already running the scanner, so it is known to
    exist and to be usable.

    PyInstaller frozen builds are different: sys.executable is the bundled binary
    (cli.exe), which cannot run ``-m venv``. Fall back to a real interpreter on PATH.
    Site-packages for that venv are discovered from the venv interpreter (or by
    scanning the venv tree), not from the frozen process's sys.version_info.
    """
    if getattr(sys, 'frozen', False) or getattr(sys, '_MEIPASS', None):
        for name in (fallback, 'python', 'python3'):
            found = shutil.which(name)
            if found:
                return quote_shell_path(found)
        return fallback
    if not sys.executable:
        return fallback
    return quote_shell_path(sys.executable)


def quote_activate_cmd(activate_cmd):
    for prefix in ('source ', '. '):
        if activate_cmd.startswith(prefix):
            path = activate_cmd[len(prefix):]
            return f'{prefix}{quote_shell_path(path)}' if os.path.isabs(path) else activate_cmd
    if activate_cmd.startswith('conda '):
        return activate_cmd
    # cmd.exe does not return from a .bat invoked without CALL, so later && steps
    # (pip install, etc.) never run in the activated environment.
    if os.name == 'nt' and activate_cmd.lower().endswith(('.bat', '.cmd')):
        quoted = quote_shell_path(activate_cmd) if os.path.isabs(activate_cmd) else activate_cmd
        if not quoted.lower().lstrip().startswith('call '):
            return f'call {quoted}'
        return quoted
    return quote_shell_path(activate_cmd) if os.path.isabs(activate_cmd) else activate_cmd


class Pypi(PackageManager):
    package_manager_name = const.PYPI

    dn_url = 'https://pypi.org/project/'
    venv_tmp_dir = 'venv_osc_dep_tmp'
    tmp_file_name = "tmp_pip_license_output.json"
    tmp_deptree_file = "tmp_pipdeptree.json"
    pip_activate_cmd = ''
    pip_deactivate_cmd = ''

    def __init__(self, input_dir, output_dir, pip_activate_cmd, pip_deactivate_cmd):
        super().__init__(self.package_manager_name, self.dn_url, input_dir, output_dir)

        self.pip_activate_cmd = pip_activate_cmd
        self.pip_deactivate_cmd = pip_deactivate_cmd
        # Create the temporary virtualenv outside the analysis target. The analysis
        # chdirs into the target, so a relative name put the venv inside the user's
        # project: for a deeply nested project the venv's internal paths exceed the
        # Windows MAX_PATH limit (260) and the analysis fails, and it also leaves
        # build artifacts in the source tree.
        #
        # mkdtemp() gives an exclusive directory per instance. A shared path would be
        # unsafe: __del__() would remove a directory another instance is still using.
        self.venv_tmp_dir = tempfile.mkdtemp(prefix='fosslight_venv_')

    def __del__(self):
        for rel_name in (self.tmp_file_name, self.tmp_deptree_file, "tmp_list.txt"):
            for path in (
                rel_name,
                os.path.join(getattr(self, "input_dir", "") or "", rel_name),
            ):
                if path and os.path.isfile(path):
                    try:
                        os.remove(path)
                    except OSError:
                        pass

        shutil.rmtree(self.venv_tmp_dir, ignore_errors=True)

    def _resolve_venv_python(self, venv_path=None):
        """Return absolute python under venv_path (default: analysis temp venv)."""
        path = self.venv_tmp_dir if venv_path is None else venv_path
        if self.platform == const.WINDOWS:
            candidates = (
                os.path.join(path, "Scripts", "python.exe"),
                os.path.join(path, "Scripts", "python3.exe"),
            )
        else:
            candidates = (
                os.path.join(path, "bin", "python"),
                os.path.join(path, "bin", "python3"),
            )
        for candidate in candidates:
            if os.path.isfile(candidate):
                return candidate
        return "python"

    def set_pip_activate_cmd(self, pip_activate_cmd):
        self.pip_activate_cmd = pip_activate_cmd

    def set_pip_deactivate_cmd(self, pip_deactivate_cmd):
        self.pip_deactivate_cmd = pip_deactivate_cmd

    def _venv_site_packages_candidates(self, venv_path):
        """Discover site-packages under venv_path via venv python, then filesystem scan."""
        candidates = []
        seen = set()

        def add(path):
            if path and path not in seen and os.path.isdir(path):
                seen.add(path)
                candidates.append(path)

        venv_python = self._resolve_venv_python(venv_path)
        if os.path.isabs(venv_python) and os.path.isfile(venv_python):
            try:
                result = subprocess.run(
                    [venv_python, '-c',
                     "import sysconfig; print(sysconfig.get_path('purelib'))"],
                    capture_output=True, text=True, timeout=30, check=False,
                )
                if result.returncode == 0:
                    add(result.stdout.strip())
            except (OSError, subprocess.SubprocessError) as e:
                logger.debug(f"Failed to query venv purelib: {e}")

        add(os.path.join(venv_path, 'Lib', 'site-packages'))
        lib_dir = os.path.join(venv_path, 'lib')
        if os.path.isdir(lib_dir):
            try:
                for name in sorted(os.listdir(lib_dir)):
                    if name.startswith('python'):
                        add(os.path.join(lib_dir, name, 'site-packages'))
            except OSError as e:
                logger.debug(f"Failed to scan venv lib dir: {e}")

        return candidates

    def get_virtualenv_site_packages(self):
        """Return the site-packages directory of the analysis venv or an activated env."""
        try:
            venv_path = self.venv_tmp_dir
            if os.path.exists(venv_path):
                for candidate in self._venv_site_packages_candidates(venv_path):
                    return candidate

            if self.pip_activate_cmd:
                activate_cmd = self.pip_activate_cmd
                if activate_cmd.startswith('. '):
                    activate_cmd = activate_cmd[2:]
                elif activate_cmd.startswith('source '):
                    activate_cmd = activate_cmd[7:]

                if 'bin/activate' in activate_cmd or 'Scripts/activate' in activate_cmd:
                    venv_path = activate_cmd.replace('/bin/activate', '')
                    venv_path = venv_path.replace('\\Scripts\\activate.bat', '')
                    venv_path = venv_path.replace('\\Scripts\\activate', '')

                    if not os.path.isabs(venv_path):
                        venv_path = os.path.join(self.input_dir, venv_path)

                    if os.path.exists(venv_path):
                        for candidate in self._venv_site_packages_candidates(venv_path):
                            return candidate
        except Exception as e:
            logger.debug(f"Failed to get virtualenv site-packages: {e}")
        return ''

    def _normalize_package_name(self, package_name):
        return re.sub(r"[-_.]+", "-", package_name).strip().lower()

    def _normalize_extra_names(self, extra_names):
        """Normalize a collection of extra names, de-duplicating while preserving order."""
        normalized_names = []
        for extra_name in extra_names or []:
            if not isinstance(extra_name, str):
                continue
            normalized_extra = self._normalize_package_name(extra_name)
            if normalized_extra not in normalized_names:
                normalized_names.append(normalized_extra)
        return normalized_names

    def _remove_manifest_file(self, manifest_name):
        if manifest_name in self.manifest_file_name:
            self.set_manifest_file([
                file_name for file_name in self.manifest_file_name if file_name != manifest_name
            ])

    def _has_meaningful_pyproject_content(self, pyproject_data):
        return isinstance(pyproject_data, dict) and any(
            key in pyproject_data for key in ('project', 'tool', 'build-system')
        )

    def _read_pyproject_data(self):
        """Read and validate TOML once, without changing the manifest selection."""
        pyproject_path = os.path.join(self.input_dir, 'pyproject.toml')
        if not os.path.isfile(pyproject_path):
            logger.warning('pyproject.toml not found.')
            return {}

        if tomllib is None:
            logger.warning('Cannot parse pyproject.toml because neither tomllib nor tomli is available.')
            return {}

        try:
            with open(pyproject_path, 'rb') as fh:
                pyproject_data = tomllib.load(fh)
        except Exception as e:
            logger.warning(f'Failed to parse pyproject.toml: {e}')
            return {}

        if not self._has_meaningful_pyproject_content(pyproject_data):
            logger.warning(
                'pyproject.toml is empty or contains no project metadata; '
                'no project name or direct dependencies can be extracted.'
            )
            return {}

        return pyproject_data

    def _parse_pyproject_metadata(self):
        """Return the normalized project name and direct dependencies from one read."""
        logger.info("Parsing pyproject.toml for project name and direct dependencies")
        pyproject_data = self._read_pyproject_data()
        if not pyproject_data:
            return '', []

        project_data = pyproject_data.get('project', {})
        if not isinstance(project_data, dict):
            project_data = {}

        project_name = ''
        raw_project_name = project_data.get('name', '')
        if isinstance(raw_project_name, str) and raw_project_name.strip():
            project_name = self._normalize_package_name(raw_project_name)

        root_packages = self._parse_pep621_dependencies(project_data.get('dependencies', []))
        if not root_packages:
            root_packages = self._parse_poetry_dependencies(pyproject_data)

        root_packages = list(dict.fromkeys(root_packages))
        if project_name and root_packages:
            logger.info(f"Found project '{project_name}' with {len(root_packages)} direct dependencies")
        return project_name, root_packages

    def _parse_pep621_dependencies(self, dependencies):
        """Extract PEP 621 dependency names applicable to the current environment."""
        root_packages = []
        if not isinstance(dependencies, list):
            return root_packages

        for dependency in dependencies:
            if not isinstance(dependency, str):
                continue

            try:
                requirement = Requirement(dependency)
            except InvalidRequirement:
                # Fallback for non-PEP 508 dependency entries.
                match = re.match(r'^\s*([A-Za-z0-9_.-]+)', dependency)
                if match:
                    root_packages.append(self._normalize_package_name(match.group(1)))
                continue

            # Evaluate environment markers against the current environment.
            if requirement.marker is not None and not requirement.marker.evaluate():
                continue

            root_packages.append(self._normalize_package_name(requirement.name))

        return root_packages

    def _parse_poetry_dependencies(self, pyproject_data):
        """Extract legacy Poetry dependency names when PEP 621 yields none."""
        poetry_dependencies = pyproject_data
        for key in ('tool', 'poetry', 'dependencies'):
            if not isinstance(poetry_dependencies, dict):
                return []
            poetry_dependencies = poetry_dependencies.get(key, {})
        if not isinstance(poetry_dependencies, dict):
            return []

        root_packages = []
        for dependency_name in poetry_dependencies:
            if not isinstance(dependency_name, str):
                continue
            normalized_name = self._normalize_package_name(dependency_name)
            if normalized_name not in {'python', 'build-system'}:
                root_packages.append(normalized_name)
        return root_packages

    def _get_uv_lock_package_wheels(self, package_entry):
        """Normalize wheel entries from a uv.lock package entry."""
        wheels = package_entry.get('wheels', []) or []
        if not isinstance(wheels, list):
            return []

        normalized_wheels = []
        for wheel_entry in wheels:
            if not isinstance(wheel_entry, dict):
                continue

            wheel_url = wheel_entry.get('url', '') or ''
            if not isinstance(wheel_url, str) or not wheel_url:
                continue

            packagetype = wheel_entry.get('packagetype', '') or ''
            if not isinstance(packagetype, str):
                packagetype = ''

            normalized_wheels.append({
                'url': wheel_url,
                'packagetype': packagetype or 'bdist_wheel',
            })

        return normalized_wheels

    def _build_uv_lock_package_info(self, package_entry):
        """Create a normalized package-info entry from a uv.lock package entry."""
        package_name = self._normalize_package_name(
            package_entry.get('name', '')
        )
        if not package_name:
            return None

        source_info = package_entry.get('source', {}) or {}
        if not isinstance(source_info, dict):
            source_info = {}

        if not self.package_name and source_info.get('editable') == '.':
            self.package_name = package_name

        return {
            'name': package_name,
            'version': package_entry.get('version', ''),
            'dependencies': [],
            'optional_dependencies': {},
            'wheels': self._get_uv_lock_package_wheels(package_entry),
            'source': source_info,
        }

    def _evaluate_uv_lock_package_marker(self, package_entry):
        """Return whether a uv.lock package entry is applicable in the current environment.

        Package-level fork variants (e.g. platform/python-specific wheel builds) are
        recorded under the plural `resolution-markers` key as a list of full marker
        strings; the variant applies if any of them evaluates to true (they are OR'd
        together, mirroring uv's own fork-selection semantics). A singular `marker`
        key is also honored if present, for forward/backward compatibility.
        """
        marker_values = []

        resolution_markers = package_entry.get('resolution-markers')
        if isinstance(resolution_markers, list):
            marker_values.extend(m for m in resolution_markers if isinstance(m, str) and m.strip())
        elif isinstance(resolution_markers, str) and resolution_markers.strip():
            marker_values.append(resolution_markers)

        single_marker = package_entry.get('marker')
        if isinstance(single_marker, str) and single_marker.strip():
            marker_values.append(single_marker)

        if not marker_values:
            return True

        for marker_value in marker_values:
            marker_value = marker_value.strip()
            try:
                if Marker(marker_value).evaluate():
                    return True
            except Exception as e:
                logger.debug(f"Failed to evaluate uv.lock package marker '{marker_value}': {e}")
                # An unparsable marker is treated as a wildcard so a valid variant
                # is not silently dropped.
                return True

        return False

    def _select_uv_lock_package_entries(self, package_entries):
        """Select one package entry per normalized package name using current-environment markers."""
        grouped_entries = {}
        for package_entry in package_entries or []:
            package_name = self._normalize_package_name(package_entry.get('name', ''))
            if not package_name:
                continue
            grouped_entries.setdefault(package_name, []).append(package_entry)

        selected_entries = []
        for package_name, entries in grouped_entries.items():
            matching_entries = [entry for entry in entries if self._evaluate_uv_lock_package_marker(entry)]
            if not matching_entries:
                matching_entries = entries
            elif len(matching_entries) > 1:
                unmarked_entries = [
                    entry for entry in matching_entries
                    if not entry.get('marker') and not entry.get('resolution-markers')
                ]
                if unmarked_entries:
                    matching_entries = unmarked_entries

            if len(matching_entries) > 1:
                logger.warning(
                    "Multiple uv.lock package entries for '%s' matched the current environment; using the first entry.",
                    package_name,
                )

            selected_entries.append(matching_entries[0])

        return selected_entries

    def _build_uv_lock_package_map(self, package_entries):
        """Create a normalized package lookup table from uv.lock entries."""
        package_map = {}

        for package_entry in package_entries:
            package_info = self._build_uv_lock_package_info(package_entry)
            if not package_info:
                continue

            package_map[package_info['name']] = package_info

        return package_map

    def _parse_uv_lock_dependency(self, dependency, package_map):
        """Normalize a single uv.lock dependency entry for traversal."""
        if isinstance(dependency, dict):
            dependency_name = dependency.get('name') or dependency.get('package')

            marker_str = dependency.get('marker')
            if marker_str:
                try:
                    if not Marker(marker_str).evaluate():
                        return None
                except Exception as e:
                    logger.debug(
                        f"Failed to evaluate marker '{marker_str}': {e}"
                    )

            requested_extras = dependency.get('extra', []) or []
            if isinstance(requested_extras, str):
                requested_extras = [requested_extras]
            elif not isinstance(requested_extras, list):
                try:
                    requested_extras = list(requested_extras)
                except TypeError:
                    requested_extras = []
        else:
            dependency_name = dependency
            requested_extras = []

        if not dependency_name:
            return None

        normalized_name = self._normalize_package_name(dependency_name)
        if normalized_name not in package_map:
            return None

        return {
            'name': normalized_name,
            'extras': self._normalize_extra_names(requested_extras),
        }

    def _populate_uv_lock_package_dependencies(self, package_entries, package_map):
        """Fill dependency and optional-dependency info for each uv.lock package."""
        for package_entry in package_entries:
            package_name = self._normalize_package_name(
                package_entry.get('name', '')
            )

            if not package_name or package_name not in package_map:
                continue

            dependency_items = []
            for dependency in package_entry.get('dependencies', []) or []:
                parsed_dependency = self._parse_uv_lock_dependency(
                    dependency,
                    package_map,
                )
                if parsed_dependency:
                    dependency_items.append(parsed_dependency)

            package_map[package_name]['dependencies'] = dependency_items

            optional_dependency_map = {}
            raw_optional_dependencies = (
                package_entry.get('optional-dependencies', {}) or {}
            )

            if isinstance(raw_optional_dependencies, dict):
                for extra_name, extra_dependencies in raw_optional_dependencies.items():
                    normalized_extra_name = self._normalize_package_name(extra_name)
                    parsed_extra_dependencies = []

                    for dependency in extra_dependencies or []:
                        parsed_dependency = self._parse_uv_lock_dependency(
                            dependency,
                            package_map,
                        )
                        if parsed_dependency:
                            parsed_extra_dependencies.append(parsed_dependency)

                    optional_dependency_map[normalized_extra_name] = parsed_extra_dependencies

            package_map[package_name]['optional_dependencies'] = optional_dependency_map

        return package_map

    def _infer_uv_lock_direct_packages_from_editable_project(self, package_entries, package_map):
        """Infer direct dependencies from the editable project entry in uv.lock."""
        editable_project_candidates = []
        for package_entry in package_entries:
            package_name = self._normalize_package_name(
                package_entry.get('name', '')
            )
            if not package_name:
                continue

            source_info = package_entry.get('source', {}) or {}
            if isinstance(source_info, dict) and source_info.get('editable') == '.':
                editable_project_candidates.append(package_name)

        if self.package_name and self.package_name in package_map:
            editable_project_candidates.append(self.package_name)

        for package_name in editable_project_candidates:
            package_info = package_map.get(package_name, {})
            if not package_info:
                continue

            dependency_names = []
            for dependency_info in package_info.get('dependencies', []) or []:
                dependency_name = dependency_info.get('name', '')
                if dependency_name and dependency_name in package_map:
                    dependency_names.append(dependency_name)

            if dependency_names:
                return dependency_names

        return []

    def _infer_uv_lock_root_candidates_from_graph(self, package_map):
        """Use dependency-in-degree to infer root candidates when uv.lock is the only source."""
        incoming_dependency_counts = {
            package_name: 0
            for package_name in package_map.keys()
        }

        for package_name, package_info in package_map.items():
            for dependency_info in package_info.get('dependencies', []) or []:
                dependency_name = dependency_info.get('name', '')
                if dependency_name in incoming_dependency_counts:
                    incoming_dependency_counts[dependency_name] += 1

        return [
            package_name
            for package_name, count in incoming_dependency_counts.items()
            if count == 0
        ]

    def _infer_uv_lock_traversal_roots(self, package_entries, package_map, direct_root_packages):
        """Determine traversal roots and direct dependency candidates for uv.lock analysis."""
        effective_direct_root_packages = list(direct_root_packages)

        if not effective_direct_root_packages:
            inferred_direct_packages = self._infer_uv_lock_direct_packages_from_editable_project(
                package_entries,
                package_map,
            )
            if not inferred_direct_packages:
                inferred_direct_packages = self._infer_uv_lock_root_candidates_from_graph(
                    package_map
                )
            effective_direct_root_packages = inferred_direct_packages

        traversal_roots = list(effective_direct_root_packages)
        if (
            self.package_name
            and self.package_name in package_map
            and self.package_name not in traversal_roots
        ):
            traversal_roots.insert(0, self.package_name)

        if not traversal_roots:
            traversal_roots = list(package_map.keys())

        return traversal_roots, effective_direct_root_packages

    def _collect_uv_lock_dependencies_to_walk(self, package_info, include_base_dependencies, extras_to_activate):
        """Return the dependency entries to walk next for one traversal step.

        Includes the package's base `dependencies` when `include_base_dependencies` is
        True, plus the dependencies declared under each extra in `extras_to_activate`.
        """
        dependencies_to_walk = []

        if include_base_dependencies:
            dependencies_to_walk.extend(package_info.get('dependencies', []))

        optional_dependency_map = package_info.get('optional_dependencies', {})
        for extra_name in extras_to_activate:
            dependencies_to_walk.extend(optional_dependency_map.get(extra_name, []))

        return dependencies_to_walk

    def _traverse_uv_lock_packages(self, traversal_roots, package_map):
        """Walk the uv.lock dependency graph from the traversal roots.

        Returns (selected_packages, selected_package_set, relation_name_map) where
        relation_name_map maps a package name to the set of its direct dependency names
        that were reached during traversal.
        """
        selected_packages = []
        selected_package_set = set()
        base_dependencies_processed = set()
        processed_extras = {}
        relation_name_map = {}
        pending = [(package_name, set()) for package_name in reversed(traversal_roots)]

        while pending:
            package_name, requested_extras = pending.pop()

            if package_name not in package_map:
                continue

            requested_extras = set(self._normalize_extra_names(requested_extras))

            old_extras = processed_extras.setdefault(package_name, set())
            new_extras = requested_extras - old_extras

            process_base_dependencies = package_name not in base_dependencies_processed
            if not process_base_dependencies and not new_extras:
                continue

            if package_name not in selected_package_set:
                selected_package_set.add(package_name)
                selected_packages.append(package_name)

            package_info = package_map[package_name]
            dependencies_to_process = self._collect_uv_lock_dependencies_to_walk(
                package_info,
                process_base_dependencies,
                new_extras,
            )

            base_dependencies_processed.add(package_name)
            old_extras.update(new_extras)

            parent_dependencies = relation_name_map.setdefault(package_name, set())

            for dependency_info in dependencies_to_process:
                dependency_name = dependency_info.get('name', '')
                if dependency_name not in package_map:
                    continue

                parent_dependencies.add(dependency_name)

                dependency_extras = set(dependency_info.get('extras', []) or [])
                pending.append((dependency_name, dependency_extras))

        if not selected_packages:
            selected_packages = list(package_map.keys())
            selected_package_set = set(selected_packages)

        return selected_packages, selected_package_set, relation_name_map

    def _build_uv_lock_metadata(self, uv_lock_data):
        """Build scanner metadata from pyproject.toml and uv.lock."""
        # 1. Read the project name and direct dependencies from pyproject.toml.
        self.package_name, direct_root_packages = self._parse_pyproject_metadata()

        # 2. Build the package lookup table from uv.lock.
        package_entries = (
            uv_lock_data.get('package', [])
            if uv_lock_data
            else []
        )

        if not package_entries:
            logger.warning('No package entries found in uv.lock.')
            return {}, []

        selected_package_entries = self._select_uv_lock_package_entries(package_entries)
        package_map = self._build_uv_lock_package_map(selected_package_entries)
        package_map = self._populate_uv_lock_package_dependencies(selected_package_entries, package_map)

        # 3. Determine traversal roots.
        traversal_roots, effective_direct_root_packages = self._infer_uv_lock_traversal_roots(
            selected_package_entries,
            package_map,
            direct_root_packages,
        )

        # 4. Traverse base dependencies and activated extras.
        selected_packages, selected_package_set, relation_name_map = self._traverse_uv_lock_packages(
            traversal_roots,
            package_map,
        )

        # Retain the current selection while building the graph. The caller selects
        # only uv.lock after metadata collection and output generation succeed.
        if not self.manifest_file_name:
            self.set_manifest_file(['uv.lock'])
        elif 'uv.lock' not in self.manifest_file_name:
            self.set_manifest_file(list(self.manifest_file_name) + ['uv.lock'])
        self.total_dep_list = selected_packages
        self.direct_dep = True

        direct_dependency_candidates = list(direct_root_packages) or list(effective_direct_root_packages)
        self.direct_dep_list = self._build_uv_lock_direct_dep_list(
            package_map,
            direct_dependency_candidates,
        )
        self.relation_tree = self._build_uv_lock_relation_tree(
            package_map,
            selected_packages,
            selected_package_set,
            relation_name_map,
        )

        return package_map, selected_packages

    def _build_uv_lock_direct_dep_list(self, package_map, direct_dependency_candidates):
        """Render '<name>(<version>)' entries for the resolved direct dependencies."""
        direct_dep_list = []
        for package_name in direct_dependency_candidates:
            package_info = package_map.get(package_name)
            if not package_info:
                continue

            package_version = package_info.get('version', '')
            direct_dep_list.append(f'{package_name}({package_version})')

        return direct_dep_list

    def _build_uv_lock_relation_tree(self, package_map, selected_packages, selected_package_set, relation_name_map):
        """Render the package relation tree keyed by '<name>(<version>)'."""
        relation_tree = {}
        for package_name in selected_packages:
            package_info = package_map.get(package_name, {})
            package_version = package_info.get('version', '')
            package_key = f'{package_name}({package_version})'

            if package_name == self.package_name:
                relation_tree[package_key] = []
                continue

            dependency_keys = []
            for dependency_name in sorted(relation_name_map.get(package_name, set())):
                if dependency_name not in selected_package_set:
                    continue

                dependency_info = package_map.get(dependency_name, {})
                dependency_version = dependency_info.get('version', '')
                dependency_keys.append(f'{dependency_name}({dependency_version})')

            relation_tree[package_key] = dependency_keys

        return relation_tree

    def _get_empty_metadata(self):
        """Return the default metadata shape used by the uv.lock flow."""
        return {
            'license_expression': '',
            'classifier': [],
            'license': '',
            'license_file': [],
            'license_file_detected': [],
            'home_page': '',
            'download_url': '',
            'project_url': [],
        }

    def _is_uv_lock_registry_source(self, source_info):
        """Return whether a uv.lock package source is a package registry (e.g. PyPI).

        Only registry sources are safe to look up by name/version against the public
        PyPI JSON API: a git/url/path source can share a name with an unrelated public
        package, so querying PyPI for it would attach that unrelated package's license
        and links instead of the actual dependency's.
        """
        return isinstance(source_info, dict) and bool(source_info.get('registry'))

    def _get_uv_lock_source_url(self, source_info):
        """Best-effort URL describing a non-registry uv.lock package source."""
        if not isinstance(source_info, dict):
            return ''

        git_url = source_info.get('git')
        if isinstance(git_url, str) and git_url:
            rev = source_info.get('rev') or source_info.get('commit')
            return f'{git_url}@{rev}' if rev else git_url

        url_value = source_info.get('url')
        if isinstance(url_value, str) and url_value:
            return url_value

        local_path = source_info.get('path') or source_info.get('directory')
        if isinstance(local_path, str) and local_path:
            if not os.path.isabs(local_path):
                local_path = os.path.join(self.input_dir, local_path)
            return f'file://{os.path.abspath(local_path)}'

        return ''

    def _get_uv_lock_direct_url(self, package_name, source_info=None):
        """Return the direct-url entry for the local project or a non-registry package source."""
        if package_name == self.package_name:
            local_project_path = os.path.abspath(self.input_dir)
            return {
                'url': f'file://{local_project_path}',
                'dir_info': {
                    'editable': False,
                },
            }

        source_url = self._get_uv_lock_source_url(source_info)
        if source_url:
            return {'url': source_url}

        return {}

    def _fetch_uv_lock_local_source_metadata(self, wheel_urls):
        """Build metadata for a non-registry uv.lock package from its wheel core metadata only.

        There is no registry entry to query, so license fields come solely from the wheel
        (when one is listed); other fields are left empty and filled in by the caller from
        the recorded source URL.
        """
        metadata = self._get_empty_metadata()
        if not wheel_urls:
            return metadata

        core_metadata, wheel_path, wheel_url = self._fetch_core_metadata_from_wheel(wheel_urls)
        try:
            if not core_metadata:
                return metadata

            license_metadata = self._merge_uv_license_metadata({}, core_metadata)
            metadata['license'] = license_metadata.get('license', '')
            metadata['license_expression'] = license_metadata.get('license_expression', '')
            metadata['classifier'] = license_metadata.get('classifier', [])
            metadata['license_file'] = license_metadata.get('license_file', [])
            self._attach_license_files_from_wheel(metadata, wheel_path, wheel_url)
            return metadata
        finally:
            self._remove_temp_wheel(wheel_path)

    def _build_installed_package_entry(
        self,
        package_name,
        package_version,
        metadata,
        direct_url=None,
        installer='uv',
    ):
        metadata = metadata or {}
        default_mdata = self._get_empty_metadata()

        return {
            'metadata': {
                'name': package_name,
                'version': package_version,
                'license_expression': metadata.get('license_expression', default_mdata.get('license_expression', ''), ),
                'classifier': metadata.get('classifier', default_mdata.get('classifier', []), ),
                'license': metadata.get('license', default_mdata.get('license', ''), ),
                'license_file': metadata.get('license_file', default_mdata.get('license_file', []), ),
                'license_file_detected': metadata.get(
                    'license_file_detected', default_mdata.get('license_file_detected', []),
                ),
                'home_page': metadata.get('home_page', default_mdata.get('home_page', ''), ),
                'download_url': metadata.get('download_url', default_mdata.get('download_url', ''), ),
                'project_url': metadata.get('project_url', default_mdata.get('project_url', []), ),
            },
            'direct_url': direct_url or {},
            'installer': installer,
        }

    def _write_dependency_input_file(self, package_entries):
        if not self.tmp_file_name:
            tmp_file_path = ''
        elif os.path.isabs(self.tmp_file_name):
            tmp_file_path = self.tmp_file_name
        else:
            input_dir = self.input_dir or os.getcwd()
            tmp_file_path = os.path.join(input_dir, self.tmp_file_name)

        parent_dir = os.path.dirname(tmp_file_path)
        if parent_dir and not os.path.isdir(parent_dir):
            os.makedirs(parent_dir, exist_ok=True)

        if self.tmp_file_name not in self.input_package_list_file:
            self.append_input_package_list_file(self.tmp_file_name)

        with open(tmp_file_path, 'w', encoding='utf-8') as output_file:
            json.dump({'installed': package_entries}, output_file)

        return tmp_file_path

    def _resolve_uv_license_metadata(self, info):
        """Normalize PyPI metadata into a license-focused shape for the uv.lock flow."""
        info = info or {}

        license_expression = info.get('license_expression', '') or ''
        if isinstance(license_expression, str):
            license_expression = license_expression.strip()
        else:
            license_expression = ''

        license_info = info.get('license', '') or ''
        if not isinstance(license_info, str):
            license_info = ''

        classifiers = info.get('classifiers', []) or []
        if not isinstance(classifiers, list):
            classifiers = []

        license_classifiers = []
        for classifier in classifiers:
            if not isinstance(classifier, str):
                continue
            if not classifier.startswith('License ::'):
                continue

            parts = classifier.split(' :: ')
            if len(parts) < 2:
                continue

            classifier_license = parts[-1].strip()
            if classifier_license == '':
                continue
            if classifier_license not in license_classifiers:
                license_classifiers.append(classifier_license)

        license_files = info.get('license_files', []) or []
        if isinstance(license_files, str):
            license_files = [license_files]
        elif not isinstance(license_files, list):
            try:
                license_files = list(license_files)
            except TypeError:
                license_files = []

        return {
            'license_expression': license_expression,
            'license': license_info,
            'classifier': classifiers,
            'license_file': license_files,
            'license_classifiers': license_classifiers,
        }

    def _resolve_core_metadata_license_metadata(self, metadata_text):
        """Parse wheel core metadata into the same shape used by PyPI JSON."""
        metadata_text = metadata_text or ''
        if not isinstance(metadata_text, str):
            metadata_text = ''

        license_expression = ''
        license_info = ''
        classifiers = []
        license_classifiers = []
        license_files = []

        for line in metadata_text.splitlines():
            if line.startswith('License-Expression:'):
                value = line.split(':', 1)[1].strip()
                if value:
                    license_expression = value
            elif line.startswith('License:'):
                value = line.split(':', 1)[1].strip()
                if value:
                    license_info = value
            elif line.startswith('Classifier:'):
                value = line.split(':', 1)[1].strip()
                if value and value not in classifiers:
                    classifiers.append(value)
                if value.startswith('License ::'):
                    parts = value.split(' :: ')
                    if len(parts) >= 2:
                        classifier_license = parts[-1].strip()
                        if classifier_license != '' and classifier_license not in license_classifiers:
                            license_classifiers.append(classifier_license)
            elif line.startswith('License-File:'):
                value = line.split(':', 1)[1].strip()
                if value and value not in license_files:
                    license_files.append(value)

        return {
            'license_expression': license_expression,
            'license': license_info,
            'classifier': classifiers,
            'license_file': license_files,
            'license_classifiers': license_classifiers,
        }

    def _merge_uv_license_metadata(self, info, core_metadata=None):
        """Prefer core metadata when present, and fall back to PyPI JSON metadata otherwise."""
        merged_metadata = self._resolve_uv_license_metadata(info)
        if not core_metadata:
            return merged_metadata

        if isinstance(core_metadata, str):
            core_metadata = self._resolve_core_metadata_license_metadata(core_metadata)

        if not isinstance(core_metadata, dict):
            return merged_metadata

        for key in ['license_expression', 'license']:
            value = core_metadata.get(key, '') or ''
            if isinstance(value, str):
                value = value.strip()
            else:
                value = ''
            if value:
                merged_metadata[key] = value

        for key in ('classifier', 'license_file', 'license_classifiers', 'license_file_detected'):
            values = core_metadata.get(key, []) or []
            if isinstance(values, list):
                names = [value for value in values if isinstance(value, str) and value]
                if names:
                    merged_metadata[key] = names

        return merged_metadata

    def _fetch_core_metadata_from_wheel(self, release_urls):
        """Read wheel METADATA and return it with any wheel already downloaded.

        The returned path is set only when this call downloaded the wheel to read
        METADATA. The caller deletes that file.
        """
        max_wheel_bytes = MAX_WHEEL_SIZE

        for release in release_urls:
            if not isinstance(release, dict):
                continue

            if release.get('packagetype') != 'bdist_wheel':
                continue

            url_value = release.get('url', '') or ''
            if not isinstance(url_value, str) or not url_value:
                continue

            wheel_path = None
            try:
                # PEP 658: a `<wheel-url>.metadata` sidecar carries just the core metadata,
                # so prefer it to avoid downloading the whole wheel when it is available.
                metadata_text = self._fetch_wheel_metadata_sidecar(url_value)
                if metadata_text is None:
                    wheel_path = self._download_wheel_file(url_value, max_wheel_bytes)
                    if wheel_path:
                        metadata_text = self._read_dist_info_metadata(wheel_path)
                if metadata_text is None:
                    self._remove_temp_wheel(wheel_path)
                    continue
                parsed = self._resolve_core_metadata_license_metadata(metadata_text)
                return parsed, wheel_path, url_value
            except Exception as e:
                self._remove_temp_wheel(wheel_path)
                logger.debug(
                    f'Failed to fetch wheel core metadata from {url_value}: {e}'
                )

        return None, None, None

    def _remove_temp_wheel(self, wheel_path):
        """Delete a temporary wheel file when it is still on disk."""
        if wheel_path and os.path.exists(wheel_path):
            os.remove(wheel_path)

    def _attach_license_files_from_wheel(self, metadata, wheel_path, wheel_url):
        """Askalono License-File entries only when the merged license text is empty."""
        if not isinstance(metadata, dict) or display_pypi_license(metadata):
            return
        license_files = self._license_file_values(metadata)
        if not license_files:
            return

        path = wheel_path
        downloaded_here = False
        try:
            if not path and wheel_url:
                path = self._download_wheel_file(wheel_url, MAX_WHEEL_SIZE)
                downloaded_here = bool(path)
            if not path:
                return
            metadata['license_file_detected'] = self._detect_licenses_in_wheel(path, license_files)
        except Exception as e:
            logger.debug(f'Failed to read License-File entries from wheel: {e}')
        finally:
            if downloaded_here:
                self._remove_temp_wheel(path)

    def _fetch_wheel_metadata_sidecar(self, url_value):
        """Try the PEP 658 standalone metadata file for a wheel; return its text, or None.

        Falls back silently (returns None) on any error so the caller can still try
        downloading the full wheel.
        """
        max_metadata_bytes = 1024 * 1024
        try:
            req = urllib.request.Request(
                f'{url_value}.metadata',
                headers={
                    'User-Agent': 'fosslight-dependency',
                    'Accept': 'text/plain, application/octet-stream',
                },
            )
            with urllib.request.urlopen(req, timeout=10) as response:
                raw = response.read(max_metadata_bytes + 1)
            if len(raw) > max_metadata_bytes:
                return None
            return raw.decode('utf-8', 'ignore')
        except Exception as e:
            logger.debug(f'No PEP 658 metadata sidecar for {url_value}: {e}')
            return None

    def _download_wheel_file(self, url_value, max_wheel_bytes):
        """Download a wheel and return its temp path, or None when it is skipped."""
        req = urllib.request.Request(
            url_value,
            headers={
                'User-Agent': 'fosslight-dependency',
                'Accept': 'application/octet-stream',
            },
        )
        with urllib.request.urlopen(req, timeout=10) as response:
            content_length = response.headers.get('Content-Length')
            if content_length is not None:
                try:
                    if int(content_length) > max_wheel_bytes:
                        logger.debug(f'Skipping oversized wheel {url_value} ({content_length} bytes)')
                        return None
                except ValueError:
                    pass
            return self._save_response_to_tempfile(response, max_wheel_bytes)

    def _download_wheel_metadata_text(self, url_value, max_wheel_bytes):
        """Download a wheel file and return its dist-info METADATA text.

        Returns None if the wheel is oversized (by Content-Length) or has no METADATA member.
        """
        wheel_path = None
        try:
            wheel_path = self._download_wheel_file(url_value, max_wheel_bytes)
            if not wheel_path:
                return None
            return self._read_dist_info_metadata(wheel_path)
        finally:
            if wheel_path and os.path.exists(wheel_path):
                os.remove(wheel_path)

    def _save_response_to_tempfile(self, response, max_wheel_bytes):
        """Stream a urllib response body into a temp file, enforcing a maximum size.

        `delete=False` is required so the file survives the `with` block for the caller to
        read, so on any failure (including the size-limit check) the partial file is
        removed explicitly before the exception propagates.
        """
        temp_file = tempfile.NamedTemporaryFile(delete=False)
        wheel_path = temp_file.name
        try:
            with temp_file:
                downloaded_bytes = 0
                while True:
                    chunk = response.read(1024 * 1024)
                    if not chunk:
                        break
                    downloaded_bytes += len(chunk)
                    if downloaded_bytes > max_wheel_bytes:
                        raise ValueError('wheel exceeds size limit')
                    temp_file.write(chunk)
        except Exception:
            if os.path.exists(wheel_path):
                os.remove(wheel_path)
            raise
        return wheel_path

    def _read_dist_info_metadata(self, wheel_path):
        """Return the dist-info METADATA text from a wheel archive, or None if absent."""
        with zipfile.ZipFile(wheel_path) as wheel_archive:
            for archive_name in wheel_archive.namelist():
                if not archive_name.endswith('.dist-info/METADATA'):
                    continue
                return wheel_archive.read(archive_name).decode('utf-8', 'ignore')
        return None

    def _detect_licenses_in_wheel(self, wheel_path, license_files):
        """Askalono each License-File member inside a wheel dist-info."""
        detected = []
        with zipfile.ZipFile(wheel_path) as wheel_archive:
            names = wheel_archive.namelist()
            dist_prefix = ''
            for archive_name in names:
                if archive_name.endswith('.dist-info/METADATA'):
                    dist_prefix = archive_name[:-len('METADATA')]
                    break
            if not dist_prefix:
                return []
            name_set = set(names)
            for license_file in license_files:
                members, first_only = self._license_members(
                    names, name_set, dist_prefix, license_file,
                )
                for member in members:
                    text = self._read_bounded_zip_member(
                        wheel_archive, member, MAX_LICENSE_MEMBER_BYTES,
                    )
                    if text is None:
                        continue
                    self._append_detected_license(detected, text)
                    if first_only:
                        break
        return detected

    def _read_bounded_zip_member(self, archive, member, limit):
        """Return member text, or None when decompressed content exceeds limit."""
        if archive.getinfo(member).file_size > limit:
            logger.debug(f'Skipping oversized license member {member}')
            return None
        with archive.open(member, 'r') as src:
            data = src.read(limit + 1)
        if len(data) > limit:
            logger.debug(f'Skipping oversized license member {member}')
            return None
        return data.decode('utf-8', 'ignore')

    def _license_members(self, names, name_set, dist_prefix, license_file):
        """Return wheel members for one License-File value."""
        rel = license_file.replace('\\', '/').strip().lstrip('/')
        if not rel or '..' in rel.split('/'):
            return [], True
        direct = [
            member for member in (f'{dist_prefix}licenses/{rel}', f'{dist_prefix}{rel}')
            if member in name_set
        ]
        if direct or '/' in rel:
            return direct, True
        found = []
        for archive_name in names:
            if archive_name.endswith('/') or not archive_name.startswith(dist_prefix):
                continue
            if archive_name.rsplit('/', 1)[-1] == rel:
                found.append(archive_name)
        return found, False

    def _license_file_values(self, metadata):
        """Return License-File paths from metadata, preserving order."""
        values = []
        for key in ('license_file', 'license_files'):
            raw = metadata.get(key)
            if isinstance(raw, str):
                raw = [raw]
            if not isinstance(raw, list):
                continue
            for item in raw:
                if isinstance(item, str) and item.strip() and item.strip() not in values:
                    values.append(item.strip())
        return values

    def _detect_licenses_from_dist_info(self, metadata):
        """Askalono License-File entries under the installed dist-info directory."""
        license_files = self._license_file_values(metadata)
        if not license_files:
            return []
        package_name = metadata.get('name', '') or ''
        version = metadata.get('version', '') or ''
        if not package_name or not version:
            return []
        site_packages = self.get_virtualenv_site_packages()
        if not site_packages:
            return []
        dist_info = self._installed_dist_info(site_packages, package_name, version)
        if not dist_info:
            return []

        detected = []
        for license_file in license_files:
            paths, first_only = self._license_paths(dist_info, license_file)
            for path in paths:
                try:
                    oversized = os.path.getsize(path) > MAX_LICENSE_MEMBER_BYTES
                except OSError as e:
                    logger.debug(f'Failed to read license file for askalono: {e}')
                    continue
                if oversized:
                    logger.debug(f'Skipping oversized license file {path}')
                    continue
                self._append_detected_license(detected, path, is_filepath=True)
                if first_only:
                    break
        return detected

    def _installed_dist_info(self, site_packages, package_name, version):
        """Return the installed dist-info directory, preferring the normalized name."""
        names = []
        for name in (
            self._normalize_package_name(package_name).replace('-', '_'),
            re.sub(r'[-_.]+', '_', package_name),
        ):
            if name and name not in names:
                names.append(name)
        for name in names:
            dist_info = os.path.join(site_packages, f'{name}-{version}.dist-info')
            if os.path.isdir(dist_info):
                return dist_info
        return ''

    def _license_paths(self, dist_info, license_file):
        """Resolve one License-File value to files under dist_info."""
        rel = license_file.replace('\\', '/').strip().lstrip('/')
        if not rel or '..' in rel.split('/'):
            return [], True
        relative_parts = rel.split('/')
        root = os.path.normpath(dist_info)
        direct = []
        for parts in (['licenses', *relative_parts], relative_parts):
            path = os.path.normpath(os.path.join(dist_info, *parts))
            if os.path.commonpath([root, path]) != root:
                continue
            if os.path.isfile(path):
                direct.append(path)
        if direct or '/' in rel:
            return direct, True
        found = []
        for root, _, files in os.walk(dist_info):
            if rel in files:
                found.append(os.path.join(root, rel))
        return found, False

    def _append_detected_license(self, detected, source, is_filepath=False):
        """Append an askalono license name when it is new."""
        try:
            if is_filepath and os.path.getsize(source) > MAX_LICENSE_MEMBER_BYTES:
                logger.debug(f'Skipping oversized license file {source}')
                return
            license_name = check_license_name(source, is_filepath=is_filepath)
        except Exception as e:
            logger.debug(f'Failed to read license file for askalono: {e}')
            return
        if license_name and license_name not in detected:
            detected.append(license_name)

    def _fetch_pypi_metadata(self, package_name, package_version, wheel_urls=None):
        url = (
            f'https://pypi.org/pypi/'
            f'{package_name}/{package_version}/json'
        )

        try:
            req = urllib.request.Request(
                url,
                headers={
                    'User-Agent': 'fosslight-dependency',
                    'Accept': 'application/json',
                },
            )

            with urllib.request.urlopen(
                req,
                timeout=10,
            ) as response:
                data = json.load(response)

        except (
            urllib.error.URLError,
            urllib.error.HTTPError,
            json.JSONDecodeError,
            TimeoutError,
            Exception,
        ) as e:
            logger.debug(
                f'Failed to fetch PyPI metadata for '
                f'{package_name}({package_version}): {e}'
            )
            data = {}

        info = data.get('info', {}) or {}
        core_metadata = None
        wheel_path = None
        wheel_url = None
        try:
            if isinstance(wheel_urls, list) and wheel_urls:
                core_metadata, wheel_path, wheel_url = self._fetch_core_metadata_from_wheel(wheel_urls)

            if not core_metadata:
                self._remove_temp_wheel(wheel_path)
                wheel_path = None
                wheel_url = None
                release_urls = data.get('urls', []) or []
                if isinstance(release_urls, list) and release_urls:
                    core_metadata, wheel_path, wheel_url = self._fetch_core_metadata_from_wheel(
                        release_urls
                    )

            license_metadata = self._merge_uv_license_metadata(info, core_metadata)
            self._attach_license_files_from_wheel(license_metadata, wheel_path, wheel_url)
        finally:
            self._remove_temp_wheel(wheel_path)

        project_urls = info.get('project_urls', {}) or {}
        if not isinstance(project_urls, dict):
            project_urls = {}

        home_page = info.get('home_page', '') or ''
        download_url = info.get('download_url', '') or ''

        project_url_list = []

        for label, url_value in project_urls.items():
            if not url_value:
                continue

            project_url_list.append(
                f'{label}, {url_value}'
            )

        return {
            'license': license_metadata.get('license', ''),
            'license_expression': license_metadata.get('license_expression', ''),
            'classifier': license_metadata.get('classifier', []),
            'license_file': license_metadata.get('license_file', []),
            'license_file_detected': license_metadata.get('license_file_detected', []),
            'home_page': home_page,
            'download_url': download_url,
            'project_url': project_url_list,
        }

    def _prepare_uv_lock_direct(self):
        uv_lock_path = os.path.join(self.input_dir, 'uv.lock')

        try:
            with open(uv_lock_path, 'rb') as fh:
                uv_lock_data = tomllib.load(fh)
        except Exception as e:
            logger.warning(f'Failed to parse uv.lock: {e}')
            return False

        package_map, selected_packages = self._build_uv_lock_metadata(
            uv_lock_data
        )
        if not selected_packages:
            logger.warning('uv.lock contains no analyzable packages.')
            return False

        # Fetch metadata for each selected package and write the input file.
        # Only registry-sourced packages are looked up on PyPI; a git/url/path source is
        # resolved from its own recorded source and wheel core metadata instead,
        # so a same-named public package is never mistaken for it.
        self.input_package_list_file = []
        installed_packages = []

        for package_name in selected_packages:
            package_info = package_map.get(package_name, {})
            package_version = package_info.get('version', '')
            wheel_urls = package_info.get('wheels', []) or []
            source_info = package_info.get('source', {}) or {}

            if package_name != self.package_name and self._is_uv_lock_registry_source(source_info):
                metadata = self._fetch_pypi_metadata(
                    package_name,
                    package_version,
                    wheel_urls=wheel_urls,
                )
            else:
                # The root project itself (editable '.') has no registry entry either,
                # so its license must come from local wheel metadata only, never PyPI.
                metadata = self._fetch_uv_lock_local_source_metadata(wheel_urls)

            if metadata is None:
                metadata = self._get_empty_metadata()

            direct_url = self._get_uv_lock_direct_url(package_name, source_info)

            installed_packages.append(
                self._build_installed_package_entry(
                    package_name,
                    package_version,
                    metadata,
                    direct_url,
                )
            )

        self._write_dependency_input_file(installed_packages)
        self.set_manifest_file(['uv.lock'])
        return True

    def _python_version_label(self):
        info = sys.version_info
        return f'{info.major}.{info.minor}'

    def _read_requirement_lines(self, requirements_path):
        try:
            with open(requirements_path, encoding='utf-8') as req_file:
                raw_lines = req_file.readlines()
        except OSError as e:
            logger.debug(f'Failed to read {requirements_path}: {e}')
            return []

        lines = []
        pending = ''
        for raw_line in raw_lines:
            line = raw_line.split('#', 1)[0].strip()
            if pending:
                line = f'{pending} {line}'.strip()
                pending = ''
            if line.endswith('\\'):
                pending = line[:-1].strip()
                continue
            if line:
                lines.append(line)
        if pending:
            lines.append(pending)
        return lines

    def _pinned_requirements(self):
        requirements_path = os.path.join(self.input_dir, 'requirements.txt')
        if not os.path.isfile(requirements_path):
            return []

        pinned = []
        for line in self._read_requirement_lines(requirements_path):
            if line.startswith('-'):
                continue
            try:
                requirement = Requirement(line)
            except InvalidRequirement:
                continue
            if requirement.marker is not None and not requirement.marker.evaluate():
                continue
            exact_versions = [
                spec.version for spec in requirement.specifier
                if spec.operator == '==' and '*' not in spec.version
            ]
            if len(exact_versions) == 1:
                pinned.append((requirement.name, exact_versions[0]))
        return pinned

    def _pinned_requirement_text(self, package_name):
        normalized = self._normalize_package_name(package_name)
        for name, version in self._pinned_requirements():
            if self._normalize_package_name(name) == normalized:
                return f'{name}=={version}'
        return package_name

    def _failed_package_from_error(self, text):
        patterns = (
            r"Failed to build '([^']+)'",
            r"Failed building wheel for ([^\s]+)",
            r"Failed to build ([^\s']+)",
            r"Could not find a version that satisfies the requirement ([^\s\(]+)",
            r"No matching distribution found for ([^\s]+)",
            r"Failed to install ([^\s]+)",
        )
        for pattern in patterns:
            match = re.search(pattern, text)
            if match:
                return match.group(1).strip().rstrip('.')
        return ''

    def _install_failure_detail(self, text):
        pkg_config_names = []
        for name in re.findall(r"pkg-config --exists ([^\s']+)", text):
            if name not in pkg_config_names:
                pkg_config_names.append(name)
        if pkg_config_names:
            return 'pkg-config could not find ' + '/'.join(pkg_config_names) + '.'

        match = re.search(
            r'Could not find a version that satisfies the requirement ([^\n]+)',
            text,
        )
        if match:
            requirement = match.group(1).split(' (from ')[0].strip().rstrip('.')
            return f'Could not find a version that satisfies the requirement {requirement}.'

        for line in reversed(text.splitlines()):
            stripped = strip_ansi(line).strip()
            if stripped.upper().startswith('ERROR:'):
                return stripped[6:].strip()
        return ''

    def _format_install_failure(self, err_msg):
        text = strip_ansi(redact_secrets(str(err_msg or '')))
        package_name = self._failed_package_from_error(text)
        if package_name and '==' not in package_name:
            package_name = self._pinned_requirement_text(package_name)
        if not package_name:
            package_name = 'Python packages'

        message = (
            f'Failed to install {package_name}. '
            f'Current Python version is {self._python_version_label()}.'
        )
        detail = self._install_failure_detail(text)
        if detail:
            return f'{message}\n{detail}'
        return message

    def _format_venv_exception(self, error):
        if isinstance(error, subprocess.TimeoutExpired):
            timeout = error.timeout if error.timeout is not None else _VENV_SUBPROCESS_TIMEOUT
            return f'Timed out after {timeout}s creating the virtualenv.'
        text = redact_secrets(str(error)).strip()
        return text or 'Failed to create virtualenv.'

    def run_plugin(self):
        """Prefer lockfile analysis; inspect an installation only as a fallback."""
        uv_lock_path = os.path.join(self.input_dir, 'uv.lock')
        if os.path.exists(uv_lock_path):
            logger.info("Found uv.lock; attempting uv.lock-based PyPI analysis.")
            if self._prepare_uv_lock_direct():
                logger.info("uv.lock analysis succeeded; continuing with uv.lock-only manifest selection.")
                return True

            logger.warning("uv.lock analysis failed; falling back to virtualenv inspection.")
            if not self._prepare_installation_fallback():
                return False

        return self._inspect_installation()

    def _prepare_installation_fallback(self):
        """Drop the failed lockfile without re-reading the project declaration."""
        self._remove_manifest_file('uv.lock')
        if self.pip_activate_cmd or self.pip_deactivate_cmd:
            return True
        if self.manifest_file_name or any(
            os.path.exists(os.path.join(self.input_dir, name))
            for name in ('requirements.txt', 'setup.py', 'pyproject.toml')
        ):
            return True
        logger.error('No PyPI manifest files remain for virtualenv inspection after excluding uv.lock.')
        return False

    def _collect_index_comments(self):
        """Include index configuration in the report, with credentials redacted."""
        req_f = 'requirements.txt'
        if os.path.exists(req_f):
            with open(req_f, encoding='utf8') as rf:
                for rf_line in rf:
                    if any(option in rf_line for option in ('--extra-index-url ', '--index-url ')):
                        self.cover_comment += redact_secrets(rf_line)

    def _inspect_installation(self):
        """Inspect a caller-supplied environment or create a temporary one."""
        self._collect_index_comments()
        if not self.pip_activate_cmd and not self.pip_deactivate_cmd:
            if not self.create_virtualenv():
                return False
        return self.start_pip_inspect()

    def create_virtualenv(self):
        ret = True

        manifest_files = self.manifest_file_name
        if not manifest_files:
            manifest_files = copy.deepcopy(const.SUPPORT_PACKAGE[self.package_manager_name])
            self.set_manifest_file(manifest_files)

        install_cmd_list = []
        for manifest_file in list(manifest_files):
            if os.path.exists(manifest_file):
                if manifest_file == 'requirements.txt':
                    install_cmd_list.append(("requirements.txt", True))
                else:
                    install_cmd_list.append((".", False))
            else:
                manifest_files.remove(manifest_file)
                self.set_manifest_file(manifest_files)

        venv_path = self.venv_tmp_dir

        if self.platform == const.WINDOWS:
            create_venv_cmd = f'{venv_interpreter("python")} -m venv {quote_shell_path(self.venv_tmp_dir)}'
            activate_cmd = os.path.join(self.venv_tmp_dir, "Scripts", "activate.bat")
            venv_python = quote_shell_path(
                os.path.join(self.venv_tmp_dir, "Scripts", "python.exe")
            )
            cmd_separator = "&&"
        else:
            create_venv_cmd = (f'virtualenv -p {venv_interpreter("python3")} '
                               f'{quote_shell_path(self.venv_tmp_dir)}')
            activate_cmd = ". " + os.path.join(venv_path, "bin", "activate")
            venv_python = None
            cmd_separator = "&&"

        if not install_cmd_list:
            logger.error(const.SUPPORT_PACKAGE[self.package_manager_name])
            logger.error('Cannot create virtualenv because it cannot find: '
                         + ', '.join(const.SUPPORT_PACKAGE[self.package_manager_name]))
            logger.error("Please run with '-a' and '-d' option.")
            return False

        if self.platform == const.WINDOWS:
            # Avoid activate.bat + CALL quirks: install with the venv interpreter directly.
            pip_cmds = [
                f'{venv_python} -m pip install -r requirements.txt' if is_req
                else f'{venv_python} -m pip install {target}'
                for target, is_req in install_cmd_list
            ]
            pip_upgrade_cmd = f'{venv_python} -m pip install --upgrade pip'
            self.set_pip_activate_cmd(activate_cmd)
            self.set_pip_deactivate_cmd("deactivate")
            cmd_list = [create_venv_cmd, *pip_cmds, pip_upgrade_cmd]
            ret, err_msg = self._run_venv_setup_command(cmd_list, cmd_separator)
        else:
            pip_cmds = [
                "pip install -r requirements.txt" if is_req else f"pip install {target}"
                for target, is_req in install_cmd_list
            ]
            install_cmd = cmd_separator.join(pip_cmds)
            deactivate_cmd = "deactivate"
            pip_upgrade_cmd = "pip install --upgrade pip"

            self.set_pip_activate_cmd(activate_cmd)
            self.set_pip_deactivate_cmd(deactivate_cmd)

            cmd_list = [create_venv_cmd, quote_activate_cmd(activate_cmd), install_cmd,
                        pip_upgrade_cmd, deactivate_cmd]
            ret, err_msg = self._run_venv_setup_command(cmd_list, cmd_separator)

            if not ret:
                create_venv_cmd = (f'{venv_interpreter("python3")} -m venv '
                                   f'{quote_shell_path(self.venv_tmp_dir)}')
                cmd_list = [create_venv_cmd, quote_activate_cmd(activate_cmd), install_cmd,
                            pip_upgrade_cmd, deactivate_cmd]
                ret, err_msg = self._run_venv_setup_command(cmd_list, cmd_separator)

        if ret:
            logger.info(f"Created the temporary virtualenv({venv_path}).")
        else:
            # err_msg may also come from an exception carrying the command line,
            # which can embed the private index credentials.
            logger.error(f"Failed to create virtualenv: {redact_secrets(err_msg)}")
            if isinstance(err_msg, BaseException):
                self.set_cover_comment(self._format_venv_exception(err_msg))
            else:
                self.set_cover_comment(self._format_install_failure(err_msg))

        return ret

    def _pip_subprocess_env(self):
        """Env for nested pip/venv calls; drop parent VIRTUAL_ENV to avoid tox bleed-in."""
        pip_env = os.environ.copy()
        pip_env["PYTHONUTF8"] = "1"
        pip_env["PYTHONIOENCODING"] = "utf-8"
        pip_env.setdefault("PIP_PROGRESS_BAR", "off")
        pip_env.setdefault("PIP_DISABLE_PIP_VERSION_CHECK", "1")
        # pip 25+ can emit ANSI-colored `pip inspect` JSON; that breaks json.loads.
        pip_env["NO_COLOR"] = "1"
        pip_env["PIP_NO_COLOR"] = "1"
        pip_env["FORCE_COLOR"] = "0"
        pip_env["CLICOLOR_FORCE"] = "0"
        pip_env.setdefault("TERM", "dumb")
        # When tests run under tox, VIRTUAL_ENV points at the tox env. Nested analysis
        # venvs must not inherit it — pip/virtualenv can then target the wrong tree.
        pip_env.pop("VIRTUAL_ENV", None)
        pip_env.pop("_OLD_VIRTUAL_PATH", None)
        pip_env.pop("_OLD_VIRTUAL_PYTHONHOME", None)
        pip_env.pop("_OLD_VIRTUAL_PS1", None)
        return pip_env

    def _run_venv_setup_command(self, cmd_list, cmd_separator):
        """Run a virtualenv setup command list and return (success, error_message)."""
        cmd = cmd_separator.join(cmd_list)
        pip_env = self._pip_subprocess_env()
        try:
            # Capture stdout too. When the parent (e.g. pytest) has redirected stdout to a
            # pipe, leaving it inherited can fill the pipe and SIGPIPE mid-`pip install`,
            # leaving an incomplete venv and an empty DEP sheet.
            cmd_ret = run_venv_subprocess(
                cmd,
                shell=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=pip_env,
            )
            return describe_venv_failure(cmd_ret)
        except Exception as e:
            return False, e

    def start_pip_inspect(self):
        ret = True
        pipdeptree = 'pipdeptree'
        tmp_pip_list = os.path.join(self.input_dir, "tmp_list.txt")
        inspect_path = os.path.join(self.input_dir, self.tmp_file_name)
        deptree_path = os.path.join(self.input_dir, self.tmp_deptree_file)
        pip_env = self._pip_subprocess_env()

        # Prefer the venv interpreter directly. Shell `activate` + stdout redirects are
        # flaky when the parent process captures stdout (pytest), and have produced empty
        # `pip inspect` files while later commands still exited 0 with ';'.
        venv_python = self._resolve_venv_python()
        use_direct_venv = os.path.isabs(venv_python) and os.path.isfile(venv_python)

        if use_direct_venv:
            try:
                freeze = run_venv_subprocess(
                    [venv_python, "-m", "pip", "freeze"],
                    capture_output=True, text=True, env=pip_env, cwd=self.input_dir,
                )
                if freeze.returncode != 0:
                    logger.error(f"Failed to freeze dependencies: {freeze.stderr}")
                    return False
                exists_pipdeptree = any(
                    line.split("==", 1)[0] == pipdeptree
                    for line in freeze.stdout.splitlines()
                )

                inspect_proc = run_venv_subprocess(
                    [venv_python, "-m", "pip", "--no-color", "inspect"],
                    capture_output=True, text=True, encoding="utf-8", errors="replace",
                    env=pip_env, cwd=self.input_dir,
                )
                if inspect_proc.returncode != 0 or not (inspect_proc.stdout or "").strip():
                    logger.error(
                        "Failed to run pip inspect"
                        f" (rc={inspect_proc.returncode}): {inspect_proc.stderr}"
                    )
                    return False
                # Persist plain JSON so later parse_oss_information is not broken by
                # pip color codes that some environments still inject.
                inspect_text = strip_ansi(inspect_proc.stdout)
                with open(inspect_path, "w", encoding="utf-8") as inspect_file:
                    inspect_file.write(inspect_text)

                if not exists_pipdeptree:
                    install = run_venv_subprocess(
                        [venv_python, "-m", "pip", "install", pipdeptree],
                        capture_output=True, text=True, env=pip_env, cwd=self.input_dir,
                    )
                    if install.returncode != 0:
                        logger.error(f"Failed to install pipdeptree: {install.stderr}")
                        return False

                deptree = run_venv_subprocess(
                    [
                        venv_python, "-m", "pipdeptree",
                        "--json-tree", "-e", "pipdeptree,pip,wheel,setuptools",
                    ],
                    capture_output=True, text=True, env=pip_env, cwd=self.input_dir,
                )
                if deptree.returncode != 0:
                    logger.error(f"Failed to run pipdeptree: {deptree.stderr}")
                    return False
                with open(deptree_path, "w", encoding="utf-8") as deptree_file:
                    deptree_file.write(deptree.stdout)

                if not exists_pipdeptree:
                    run_venv_subprocess(
                        [venv_python, "-m", "pip", "uninstall", "-y", pipdeptree],
                        capture_output=True, text=True, env=pip_env, cwd=self.input_dir,
                    )

                self.append_input_package_list_file(self.tmp_file_name)
                inspect_data = loads_json_text(inspect_text)
                for package in inspect_data.get("installed", []):
                    metadata = package.get("metadata", {})
                    package_name = metadata.get("name", "")
                    if package_name and package_name not in ["pip", "setuptools", "wheel"]:
                        self.total_dep_list.append(
                            self._normalize_package_name(package_name)
                        )
                return True
            except Exception as e:
                logger.error(f"Failed to get package information using pip inspect: {e}")
                return False

        # Fallback for caller-supplied activation environments (no local venv path).
        python_cmd = "python -m"
        if self.pip_activate_cmd.startswith("source "):
            tmp_activate = self.pip_activate_cmd[7:]
            pip_activate_cmd = f". {tmp_activate}"
        elif self.pip_activate_cmd.startswith("conda "):
            if self.platform == const.LINUX:
                tmp_activate = "eval \"$(conda shell.bash hook)\";"
                pip_activate_cmd = tmp_activate + self.pip_activate_cmd
            else:
                pip_activate_cmd = self.pip_activate_cmd
        else:
            pip_activate_cmd = self.pip_activate_cmd

        command_separator = "&&"
        activate_command = quote_activate_cmd(pip_activate_cmd)
        pip_list_command = f"{python_cmd} pip freeze > {quote_shell_path(tmp_pip_list)}"
        deactivate_command = self.pip_deactivate_cmd

        command_list = [activate_command, pip_list_command, deactivate_command]
        command = command_separator.join(command_list)

        exists_pipdeptree = False
        try:
            cmd_ret = subprocess.call(command, shell=True, env=pip_env)
            if cmd_ret != 0:
                ret = False
                err_msg = f"cmd ret code({cmd_ret})"
            else:
                if os.path.isfile(tmp_pip_list):
                    with open(tmp_pip_list, 'r', encoding='utf-8') as pip_list_file:
                        for pip_list in pip_list_file.readlines():
                            pip_list_name = pip_list.split('==')[0]
                            if pip_list_name == pipdeptree:
                                exists_pipdeptree = True
                                break
                    os.remove(tmp_pip_list)
        except Exception as e:
            ret = False
            err_msg = str(e)

        if not ret:
            logger.error(f"Failed to freeze dependencies ({command}): {err_msg})")
            return False

        command_list = [activate_command]
        command_list.append(
            f"{python_cmd} pip --no-color inspect > {quote_shell_path(inspect_path)}"
        )
        if not exists_pipdeptree:
            command_list.append(f"{python_cmd} pip install {pipdeptree}")
            uninstall_deptree_command = f"{python_cmd} pip uninstall -y {pipdeptree}"
        command_list.append(
            f"{pipdeptree} --json-tree -e 'pipdeptree,pip,wheel,setuptools' > "
            f"{quote_shell_path(deptree_path)}"
        )
        if not exists_pipdeptree:
            command_list.append(uninstall_deptree_command)
        command_list.append(deactivate_command)
        command = command_separator.join(command_list)

        try:
            cmd_ret = subprocess.call(command, shell=True, env=pip_env)
            if cmd_ret == 0:
                if os.path.exists(inspect_path) and os.path.getsize(inspect_path) > 0:
                    with open(inspect_path, 'r', encoding='utf-8') as json_f:
                        inspect_text = strip_ansi(json_f.read())
                    with open(inspect_path, 'w', encoding='utf-8') as json_f:
                        json_f.write(inspect_text)
                    self.append_input_package_list_file(self.tmp_file_name)
                    inspect_data = loads_json_text(inspect_text)
                    for package in inspect_data.get('installed', []):
                        metadata = package.get('metadata', {})
                        package_name = metadata.get('name', '')
                        if package_name:
                            if package_name in ['pip', 'setuptools', 'wheel']:
                                continue
                            self.total_dep_list.append(
                                self._normalize_package_name(package_name)
                            )
                else:
                    logger.error(
                        f"pip inspect output file not found or empty: {inspect_path}"
                    )
                    ret = False
            else:
                logger.error(f"Failed to run command: {command}")
                ret = False
        except Exception as e:
            ret = False
            logger.error(f"Failed to get package information using pip inspect: {e}")

        return ret

    def parse_oss_information(self, f_name):
        purl_dict = {}
        try:
            oss_init_name = ''
            with open(f_name, 'r', encoding='utf-8') as json_file:
                inspect_data = loads_json_text(json_file.read())

            for package in inspect_data.get('installed', []):
                dep_item = DependencyItem()
                oss_item = OssItem()
                metadata = package.get('metadata', {})
                if not metadata:
                    continue

                oss_init_name = metadata.get('name', '')
                oss_init_name = self._normalize_package_name(oss_init_name)
                if oss_init_name not in self.total_dep_list:
                    continue
                oss_item.name = f"{self.package_manager_name}:{oss_init_name}"
                oss_item.version = metadata.get('version', '')

                # OssItem splits a string license on commas and drops order.
                # Keep the combined PyPI license text as a single value.
                license_name = self._resolve_installed_package_license(metadata)
                oss_item.license = [license_name] if license_name else ''

                oss_item.download_location = f"{self.dn_url}{oss_init_name}/{oss_item.version}"
                oss_item.homepage = self._resolve_installed_package_homepage(metadata, oss_init_name)

                dep_item.purl = get_url_to_purl(oss_item.download_location, self.package_manager_name)
                purl_dict[f'{oss_init_name}({oss_item.version})'] = dep_item.purl

                _is_local, local_path_comment = self._apply_direct_url_override(package, oss_item)

                dep_key = f'{oss_init_name}({oss_item.version})'
                if dep_key in self.relation_tree:
                    dep_item.depends_on_raw = self.relation_tree[dep_key]

                oss_item.comment = self._resolve_installed_package_comment(
                    oss_init_name, oss_item.version, local_path_comment
                )

                dep_item.oss_items.append(oss_item)
                self.dep_items.append(dep_item)

        except Exception as ex:
            logger.warning(f"Fail to parse oss information: {oss_init_name}({ex})")
        if self.direct_dep:
            self.dep_items = change_dependson_to_purl(purl_dict, self.dep_items)
        return

    def _resolve_installed_package_license(self, metadata):
        """Return the PyPI sidebar license, or askalono names from License-File."""
        license_name = display_pypi_license(metadata)
        if license_name:
            return license_name
        detected = self._detect_licenses_from_dist_info(metadata)
        if not detected:
            stored = metadata.get('license_file_detected', []) or []
            if isinstance(stored, list):
                detected = [name for name in stored if isinstance(name, str) and name]
        return ','.join(detected)

    def _resolve_installed_package_homepage(self, metadata, oss_init_name):
        """Resolve homepage using priority: project_url 'source' > download_url > project_url 'homepage' > homepage."""
        homepage_url = check_UNKNOWN(metadata.get('home_page', ''))
        download_url = check_UNKNOWN(metadata.get('download_url', ''))
        project_urls = check_UNKNOWN(metadata.get('project_url', []))
        if project_urls:
            priority_order = ['source', 'repository', 'github', 'code', 'source code', 'homepage']
            for priority in priority_order:
                for url_entry in project_urls:
                    url_entry_lower = url_entry.lower()
                    if url_entry_lower.startswith(priority):
                        download_url = url_entry.split(', ')[-1]
                        break
                if download_url:
                    break
        return download_url or homepage_url or f"{self.dn_url}{oss_init_name}"

    def _apply_direct_url_override(self, package, oss_item):
        """Apply direct_url info (local path or explicit URL) to oss_item.

        Returns (is_local, local_path_comment).
        """
        is_local = False
        local_path_comment = ''
        direct_url = package.get('direct_url', {})
        if direct_url:
            direct_url_str = direct_url.get('url', '')
            if direct_url_str.startswith('file://'):
                is_local = True
                local_path = direct_url_str[len('file://'):]
                local_path = re.sub(r'^/([A-Za-z]:)', r'\1', local_path)
                local_path = os.path.normpath(local_path)
                oss_item.download_location = ''
                oss_item.homepage = ''
                local_path_comment = f'local: {local_path}'
            else:
                oss_item.download_location = direct_url_str
                oss_item.homepage = oss_item.download_location
        if not is_local and not package.get('installer', ''):
            oss_item.download_location = oss_item.homepage
        return is_local, local_path_comment

    def _resolve_installed_package_comment(self, oss_init_name, version, local_path_comment):
        """Build the comment field: root package/direct/transitive, merged with any local path note."""
        comment = ''
        if oss_init_name == self.package_name:
            comment = 'root package'
        elif self.direct_dep and len(self.direct_dep_list) > 0:
            if f'{oss_init_name}({version})' in self.direct_dep_list:
                comment = 'direct'
            else:
                comment = 'transitive'

        if comment:
            if comment == 'root package' and local_path_comment:
                return f'{comment} / {local_path_comment}'
            return comment
        return local_path_comment

    def get_dependencies(self, dependencies, package):
        package_name = 'package_name'
        deps = 'dependencies'
        installed_ver = 'installed_version'

        pkg_name = self._normalize_package_name(package[package_name])
        pkg_ver = package[installed_ver]
        dependency_list = package[deps]
        dependencies[f"{pkg_name}({pkg_ver})"] = []
        for dependency in dependency_list:
            dep_name = self._normalize_package_name(dependency[package_name])
            dep_version = dependency[installed_ver]
            dependencies[f"{pkg_name}({pkg_ver})"].append(f"{dep_name}({dep_version})")
            if dependency[deps] != []:
                dependencies = self.get_dependencies(dependencies, dependency)
        return dependencies

    def parse_direct_dependencies(self):
        if 'uv.lock' in self.manifest_file_name:
            self.direct_dep = True
            return

        self.direct_dep = True
        deptree_path = os.path.join(self.input_dir, self.tmp_deptree_file)
        if not os.path.exists(deptree_path):
            self.direct_dep = False
            return
        try:
            with open(deptree_path, 'r', encoding='utf8') as f:
                json_f = json.load(f)
                root_package = json_f
                if ('pyproject.toml' in self.manifest_file_name) or ('setup.py' in self.manifest_file_name):
                    direct_without_system_package = 0
                    for package in root_package:
                        package_name = self._normalize_package_name(package['package_name'])
                        if package_name in self.total_dep_list:
                            direct_without_system_package += 1
                    if direct_without_system_package == 1:
                        self.package_name = self._normalize_package_name(json_f[0]['package_name'])
                        root_package = json_f[0]['dependencies']

                for package in root_package:
                    package_name = self._normalize_package_name(package['package_name'])
                    self.direct_dep_list.append(f"{package_name}({package['installed_version']})")
                    if package['dependencies'] == []:
                        continue
                    self.relation_tree = self.get_dependencies(self.relation_tree, package)
        except Exception as e:
            logger.warning(f'Fail to parse direct dependency: {e}')


def display_pypi_license(metadata):
    """License text shown on the PyPI project page.

    An SPDX license-expression is shown as-is. Otherwise legacy License trove
    classifiers are combined with the free-text license field. That field keeps
    the first line split on ``\n``. When that split does not shorten the
    original text and the line is longer than 100 characters, it is cut to 100
    characters and ``...`` is appended.
    """
    if not isinstance(metadata, dict):
        return ''

    license_expression = _metadata_text(metadata.get('license_expression', ''))
    if license_expression.strip():
        return license_expression.strip()

    classifiers = metadata.get('classifier', []) or []
    if not isinstance(classifiers, list):
        classifiers = []
    license_classifier_names = []
    for classifier in classifiers:
        if isinstance(classifier, str) and classifier.startswith('License'):
            license_classifier_names.append(classifier.split(' :: ')[-1])
    license_classifiers = ', '.join(license_classifier_names)

    license_text = _metadata_text(metadata.get('license', ''))
    short_license = license_text.split('\n')[0] if license_text else ''
    if len(short_license) > 100 and short_license == license_text:
        short_license = short_license[:100] + '...'

    if license_classifiers and short_license:
        return f'{license_classifiers} ({short_license})'
    return license_classifiers or short_license or ''


def _metadata_text(value):
    """Normalize a metadata scalar the way an absent or UNKNOWN field is empty."""
    if not isinstance(value, str):
        return ''
    value = check_UNKNOWN(value)
    return value if isinstance(value, str) else ''


def check_UNKNOWN(text):
    if text == ['UNKNOWN'] or text == 'UNKNOWN':
        text = ""
    return text
