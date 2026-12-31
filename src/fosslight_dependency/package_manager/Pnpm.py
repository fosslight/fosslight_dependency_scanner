#!/usr/bin/env python
# -*- coding: utf-8 -*-
# Copyright (c) 2025 LG Electronics Inc.
# SPDX-License-Identifier: Apache-2.0

import os
import logging
import subprocess
import json
import shutil
import yaml
import fosslight_util.constant as constant
import fosslight_dependency.constant as const
from fosslight_dependency._package_manager import PackageManager, redact_url_credentials
from fosslight_dependency.dependency_item import DependencyItem, change_dependson_to_purl
from fosslight_dependency.package_manager.Npm import Npm, check_multi_license
from fosslight_util.oss_item import OssItem

logger = logging.getLogger(constant.LOGGER_NAME)
node_modules = 'node_modules'
optional_not_installed = 'Not Installed'


def _read_local_package_info(package_path):
    """Read name and version from a package.json of a file: dependency.

    Returns (name, version) with empty values when unavailable.
    """
    name, version = '', ''
    try:
        pkg_json_path = os.path.join(package_path, 'package.json')
        if os.path.isfile(pkg_json_path):
            with open(pkg_json_path, encoding='utf8') as json_file:
                local_json = json.load(json_file)
            name = local_json.get('name') or ''
            version = local_json.get('version') or ''
    except Exception as e:
        logger.debug(f'Failed to read local package.json ({package_path}): {e}')
    return name, version


def _is_local_reference(dep_info):
    return (dep_info.get('version') or '').startswith(('file:', 'link:'))


def _identity_from_lock_key(package_key):
    """Return (name, version) from a pnpm-lock.yaml packages/snapshots key."""
    if not isinstance(package_key, str):
        return None
    package_key = package_key.strip().strip("'\"")
    if not package_key:
        return None
    body = package_key[1:] if package_key.startswith('/') else package_key
    body = body.split('(', 1)[0]
    try:
        if body.startswith('@'):
            scope, rest = body.split('/', 1)
            if '/' in rest:
                name, version = rest.split('/', 1)
            else:
                name, version = rest.split('@', 1)
            package_name = f'{scope}/{name}'
        elif '/' in body.split('@', 1)[0]:
            package_name, version = body.split('/', 1)
        else:
            package_name, version = body.split('@', 1)
    except ValueError:
        return None
    version = version.split('_', 1)[0]
    package_name = package_name.strip()
    version = version.strip()
    if not package_name or not version:
        return None
    return package_name, version


class Pnpm(PackageManager):
    package_manager_name = const.PNPM

    dn_url = 'https://www.npmjs.com/package/'
    input_file_name = 'tmp_pnpm_license_output.json'
    flag_tmp_node_modules = False
    project_name_list = []
    pkg_list = {}

    def __init__(self, input_dir, output_dir):
        super().__init__(self.package_manager_name, self.dn_url, input_dir, output_dir)
        self.project_name_list = []
        self.pkg_list = {}
        self.dep_item_by_identity = {}
        self.license_by_identity = {}
        self.optional_identities = set()
        self.installed_identities = set()
        self.uninstalled_candidates = set()
        self.flag_tmp_node_modules = False

    def _resolve_dependency(self, dep_name, dep_info, base_dir):
        """Use package identity, not a file/link reference or dependency alias."""
        version = dep_info.get('version') or ''
        if version.startswith(('file:', 'link:')):
            package_path = dep_info.get('path') or version.split(':', 1)[1]
            if not os.path.isabs(package_path):
                package_path = os.path.join(base_dir, package_path)
            local_name, local_version = _read_local_package_info(os.path.normpath(package_path))
            dep_name = local_name or dep_name
            # A filesystem reference is not a package version. If unavailable,
            # leave it empty rather than inventing an npm registry identity.
            version = local_version
        else:
            package_name = dep_info.get('name') or dep_info.get('from') or dep_name
            # pnpm may include a version in from; preserve a scoped name's leading @.
            dep_name = package_name.rsplit('@', 1)[0] if '@' in package_name[1:] else package_name
        return dep_name, version

    def __del__(self):
        if os.path.isfile(self.input_file_name):
            os.remove(self.input_file_name)
        if self.flag_tmp_node_modules:
            shutil.rmtree(node_modules, ignore_errors=True)

    def _parse_json_output(self, json_text):
        json_text = json_text.strip()
        if not json_text:
            return []
        try:
            result = json.loads(json_text)
            if not isinstance(result, list):
                return [result]
            return result
        except json.JSONDecodeError:
            results = []
            decoder = json.JSONDecoder()
            idx = 0
            while idx < len(json_text):
                json_text_trimmed = json_text[idx:].lstrip()
                if not json_text_trimmed:
                    break
                try:
                    obj, end_idx = decoder.raw_decode(json_text_trimmed)
                    if isinstance(obj, list):
                        results.extend(obj)
                    else:
                        results.append(obj)
                    idx += len(json_text[idx:]) - len(json_text_trimmed) + end_idx
                except json.JSONDecodeError as e:
                    logger.warning(f'Failed to parse JSON at position {idx}: {e}')
                    break
            return results

    def _get_pnpm_license_map(self):
        try:
            output = subprocess.check_output(
                'pnpm licenses list --json -r -P', text=True, shell=True)
            licenses_by_name = json.loads(output)
        except (subprocess.CalledProcessError, json.JSONDecodeError) as e:
            logger.warning(f'Failed to retrieve pnpm licenses: {e}')
            return {}

        license_by_identity = {}
        ambiguous_identities = set()
        if isinstance(licenses_by_name, dict):
            for group_license, packages in licenses_by_name.items():
                if not isinstance(packages, list):
                    continue
                for package in packages:
                    if not isinstance(package, dict) or not package.get('name'):
                        continue
                    license_name = package.get('license') or group_license
                    versions = package.get('versions') or [package.get('version')]
                    for version in versions:
                        if version and license_name:
                            identity = (package['name'], version)
                            existing_license = license_by_identity.get(identity)
                            if existing_license and existing_license != license_name:
                                ambiguous_identities.add(identity)
                            else:
                                license_by_identity[identity] = license_name
        for identity in ambiguous_identities:
            license_by_identity.pop(identity, None)
        return license_by_identity

    def _find_lockfile(self):
        lock_name = const.SUPPORT_PACKAGE.get(const.PNPM)
        current = os.path.abspath(self.input_dir or os.getcwd())
        while True:
            candidate = os.path.join(current, lock_name)
            if os.path.isfile(candidate):
                return candidate
            parent = os.path.dirname(current)
            if parent == current:
                return ''
            current = parent

    def _load_optional_identities(self):
        """Collect optional package identities from pnpm-lock.yaml."""
        self.optional_identities = set()
        lock_path = self._find_lockfile()
        if not lock_path:
            logger.warning('pnpm-lock.yaml was not found. Continue without optional package marks.')
            return
        try:
            with open(lock_path, encoding='utf8') as lock_file:
                lock_data = yaml.safe_load(lock_file)
        except Exception as e:
            logger.warning(f'Failed to read optional dependencies from {lock_path}: {e}')
            return
        if not isinstance(lock_data, dict):
            return
        for section in ('packages', 'snapshots'):
            entries = lock_data.get(section)
            if not isinstance(entries, dict):
                continue
            for package_key, meta in entries.items():
                if not isinstance(meta, dict) or meta.get('optional') is not True:
                    continue
                identity = _identity_from_lock_key(package_key)
                if identity:
                    self.optional_identities.add(identity)

    def _is_installed(self, dep_info):
        package_path = dep_info.get('path')
        return bool(package_path and os.path.isdir(package_path))

    def _mark_uninstalled_packages(self):
        """Exclude packages that stayed uninstalled and append Not Installed."""
        for identity in self.uninstalled_candidates - self.installed_identities:
            dep_item = self.dep_item_by_identity.get(identity)
            if not dep_item:
                continue
            for oss_item in dep_item.oss_items:
                oss_item.comment = optional_not_installed
                oss_item.exclude = True

    def _install_failure_comment(self, output, fallback):
        resolve_line = ''
        unauthorized = ''
        fallback_line = ''
        for raw_line in str(output or '').splitlines():
            line = raw_line.strip().lstrip('│').lstrip('├─▶').lstrip('╰─▶').lstrip('×').strip()
            if not resolve_line and line.startswith('Failed to resolve ') and 'dependency tree' not in line:
                resolve_line = line.rstrip('.')
            if not unauthorized and 'Unauthorized - 401' in line:
                unauthorized = 'Unauthorized - 401'
            if not fallback_line and ('Unauthorized' in line or 'ERR_PNPM_' in line):
                fallback_line = line
        if resolve_line and unauthorized:
            return redact_url_credentials(f'{resolve_line}. {unauthorized}.')
        return redact_url_credentials(resolve_line or fallback_line or fallback)

    def run_plugin(self):
        ret = True

        if not shutil.which('pnpm'):
            logger.warning('pnpm is not available on this system')
            self.set_cover_comment('pnpm is not available on this system.')
            return False

        pnpm_install_cmd = 'pnpm install -r --prod --ignore-scripts --ignore-pnpmfile'
        if os.path.isdir(node_modules) != 1:
            logger.info(f"node_modules directory is not existed. So it executes '{pnpm_install_cmd}'.")
            self.flag_tmp_node_modules = True
            try:
                result = subprocess.run(pnpm_install_cmd, shell=True, capture_output=True, text=True)
            except UnicodeDecodeError:
                logger.error(f"{pnpm_install_cmd} returns an error")
                self.set_cover_comment(f'{pnpm_install_cmd} failed')
                ret = False
            else:
                if result.returncode != 0:
                    logger.error(f"{pnpm_install_cmd} returns an error")
                    self.set_cover_comment(
                        self._install_failure_comment(
                            '\n'.join(part for part in (result.stderr, result.stdout) if part),
                            f'{pnpm_install_cmd} failed',
                        )
                    )
                    ret = False
        if ret:
            project_cmd = 'pnpm ls -r --depth -1 -P --json'
            ret_txt = subprocess.check_output(project_cmd, text=True, shell=True)
            if ret_txt is not None:
                deps_l = self._parse_json_output(ret_txt)
                for items in deps_l:
                    if "name" in items:
                        self.project_name_list.append(items["name"])
        return ret

    def parse_direct_dependencies(self):
        if not self.direct_dep:
            return
        try:
            direct_cmd = 'pnpm ls -r --depth 0 -P --json'
            ret_txt = subprocess.check_output(direct_cmd, text=True, shell=True)
            if ret_txt is not None:
                deps_l = self._parse_json_output(ret_txt)
                for item in deps_l:
                    if isinstance(item, dict) and isinstance(item.get('dependencies'), dict):
                        for dep_name, dep_info in item['dependencies'].items():
                            if dep_name not in self.project_name_list or _is_local_reference(dep_info):
                                self.direct_dep_list.append(dep_name)
            else:
                self.direct_dep = False
                logger.warning('Cannot print direct/transitive dependency')
        except Exception as e:
            logger.warning(f'Fail to print direct/transitive dependency: {e}')
            self.direct_dep = False

    def extract_dependencies(self, dependencies, purl_dict, base_dir=None, parent_skipped_optional=False):
        base_dir = base_dir or self.input_dir
        dep_item_list = []
        for dep_name, dep_info in dependencies.items():
            dependency_alias = dep_name
            is_local_dependency = _is_local_reference(dep_info)
            dep_name, dep_reference = self._resolve_dependency(dep_name, dep_info, base_dir)
            identity = (dep_name, dep_reference)
            if self._is_installed(dep_info):
                self.installed_identities.add(identity)
            known_installed = identity in self.installed_identities
            skipped_optional = (
                not is_local_dependency
                and not known_installed
                and (parent_skipped_optional or identity in self.optional_identities)
            )
            if skipped_optional:
                self.uninstalled_candidates.add(identity)
            if is_local_dependency or dependency_alias not in self.project_name_list:

                dep_item = self.dep_item_by_identity.get(identity)
                is_direct = dependency_alias in self.direct_dep_list or dep_name in self.direct_dep_list
                if dep_item:
                    if is_direct:
                        for existing_oss in dep_item.oss_items:
                            comment_parts = [part.strip() for part in (existing_oss.comment or '').split(' / ')]
                            if 'transitive' in comment_parts:
                                comment_parts = [
                                    'direct' if part == 'transitive' else part
                                    for part in comment_parts
                                ]
                            elif 'direct' not in comment_parts:
                                comment_parts.append('direct')
                            existing_oss.comment = ''
                            existing_oss.comment = ' / '.join(filter(None, comment_parts))
                else:
                    self.pkg_list.setdefault(dep_name, []).append(dep_reference)
                    dep_item = DependencyItem()
                    oss_item = OssItem()
                    oss_item.name = f'npm:{dep_name}'
                    oss_item.version = dep_reference or ''

                    license_name = dep_info.get('license')
                    if not license_name or license_name == 'Unknown':
                        license_name = self.license_by_identity.get((dep_name, dep_reference), license_name)
                    if license_name:
                        multi_license, license_comment, multi_flag = check_multi_license(license_name, '')
                        if multi_flag:
                            oss_item.comment = license_comment
                            license_name = multi_license
                        else:
                            license_name = license_name.replace(",", "")
                        oss_item.license = license_name

                    oss_item.homepage = f'{self.dn_url}{dep_name}'
                    oss_item.download_location = dep_info.get('repository')
                    if oss_item.download_location:
                        if oss_item.download_location.endswith('.git'):
                            oss_item.download_location = oss_item.download_location[:-4]
                        if oss_item.download_location.startswith('git://'):
                            oss_item.download_location = 'https://' + oss_item.download_location[6:]
                        elif oss_item.download_location.startswith('git+https://'):
                            oss_item.download_location = 'https://' + oss_item.download_location[12:]
                        elif oss_item.download_location.startswith('git+ssh://git@'):
                            oss_item.download_location = 'https://' + oss_item.download_location[14:]
                    else:
                        oss_item.download_location = f'{self.dn_url}{dep_name}/v/{oss_item.version}'

                    # Keep npm name casing; the URL-based conversion lowercases names.
                    dep_item.purl = Npm._get_npm_purl(dep_name, oss_item.version) if oss_item.version else ''
                    purl_dict[f'{dep_name}({oss_item.version})'] = dep_item.purl

                    if is_direct:
                        oss_item.comment = 'direct'
                    else:
                        oss_item.comment = 'transitive'

                    dep_item.oss_items.append(oss_item)
                    dep_item_list.append(dep_item)
                    self.dep_item_by_identity[identity] = dep_item

                if 'dependencies' in dep_info:
                    for dn, di in dep_info.get('dependencies').items():
                        if dn not in self.project_name_list or _is_local_reference(di):
                            dn, dep_version = self._resolve_dependency(
                                dn, di, dep_info.get('path') or base_dir)
                            dependency_key = f"{dn}({dep_version})"
                            if dependency_key not in dep_item.depends_on_raw:
                                dep_item.depends_on_raw.append(dependency_key)

            if 'dependencies' in dep_info:
                dep_item_list_inner, purl_dict_inner = self.extract_dependencies(
                    dep_info['dependencies'], purl_dict, dep_info.get('path') or base_dir,
                    parent_skipped_optional=skipped_optional)
                dep_item_list.extend(dep_item_list_inner)
                purl_dict.update(purl_dict_inner)

        return dep_item_list, purl_dict

    def parse_oss_information_for_pnpm(self):
        self._load_optional_identities()
        self.license_by_identity = self._get_pnpm_license_map()
        project_cmd = 'pnpm ls --json -r --depth Infinity -P --long'
        ret_txt = subprocess.check_output(project_cmd, text=True, shell=True)
        if ret_txt is not None:
            deps_l = self._parse_json_output(ret_txt)
            purl_dict = {}
            for items in deps_l:
                if isinstance(items, dict) and isinstance(items.get('dependencies'), dict):
                    dep_item_list_inner, purl_dict_inner = self.extract_dependencies(
                        items['dependencies'], purl_dict, items.get('path') or self.input_dir)
                    self.dep_items.extend(dep_item_list_inner)
                    purl_dict.update(purl_dict_inner)
            self._mark_uninstalled_packages()
            if self.direct_dep:
                self.dep_items = change_dependson_to_purl(purl_dict, self.dep_items)
        else:
            logger.warning(f'No output for {project_cmd}')
