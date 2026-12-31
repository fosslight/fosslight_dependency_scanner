#!/usr/bin/env python
# -*- coding: utf-8 -*-
# Copyright (c) 2021 LG Electronics Inc.
# SPDX-License-Identifier: Apache-2.0

import os
import logging
import subprocess
import json
import shutil
import re
import requests
from urllib.parse import quote
import fosslight_util.constant as constant
import fosslight_dependency.constant as const
from fosslight_dependency._package_manager import PackageManager
from fosslight_dependency.dependency_item import DependencyItem, change_dependson_to_purl
from fosslight_dependency.package_manager.Pypi import redact_secrets
from fosslight_util.oss_item import OssItem

logger = logging.getLogger(constant.LOGGER_NAME)
node_modules = 'node_modules'
_YARN_BERRY_SKIP_CODES = frozenset({'YN0000', 'YN0013'})
_YARN_BERRY_ERROR_CODES = frozenset({'YN0001', 'YN0018', 'YN0028', 'YN0041'})


def _parse_node_version(raw_version):
    text = str(raw_version).strip().lstrip('vV')
    parts = []
    for item in text.split('.'):
        match = re.match(r'(\d+)', item)
        if not match:
            break
        parts.append(int(match.group(1)))
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts[:3])


def _compare_node_versions(left, right):
    if left < right:
        return -1
    if left > right:
        return 1
    return 0


def _node_clause_satisfies(version, clause):
    clause = clause.strip()
    if not clause or clause in ('*', 'x', 'X'):
        return True

    match = re.fullmatch(r'(>=|<=|>|<|=)?\s*v?(\d+|x|X|\*)(?:\.(\d+|x|X|\*))?(?:\.(\d+|x|X|\*))?', clause)
    if clause.startswith('^') or clause.startswith('~'):
        operator = clause[0]
        raw = clause[1:]
    elif match:
        operator = match.group(1) or '='
        raw = clause[len(match.group(1) or ''):].strip()
    else:
        return True

    raw_parts = raw.lstrip('vV').split('.')
    numbers = []
    wildcard_at = None
    for index, part in enumerate(raw_parts):
        if part in ('x', 'X', '*', ''):
            wildcard_at = index
            break
        matched = re.match(r'(\d+)', part)
        if not matched:
            return True
        numbers.append(int(matched.group(1)))
    specified = len(numbers)
    if specified == 0:
        return True
    partial = wildcard_at is None and specified < 3
    if operator == '=' and partial:
        wildcard_at = specified
    while len(numbers) < 3:
        numbers.append(0)
    target = tuple(numbers[:3])

    if operator == '^':
        if target[0] != 0:
            upper = (target[0] + 1, 0, 0)
        elif specified <= 1:
            upper = (1, 0, 0)
        elif target[1] != 0 or specified == 2:
            upper = (0, target[1] + 1, 0)
        else:
            upper = (0, 0, target[2] + 1)
        return version >= target and version < upper
    if operator == '~':
        upper = (target[0] + 1, 0, 0) if specified <= 1 else (target[0], target[1] + 1, 0)
        return version >= target and version < upper
    if wildcard_at == 0:
        return True
    if operator == '=' and wildcard_at == 1:
        return version[0] == target[0]
    if operator == '=' and wildcard_at == 2:
        return version[0] == target[0] and version[1] == target[1]

    # Partial and x-range versions: >20 => >=21.0.0, <=20 => <21.0.0.
    range_partial = partial or wildcard_at in (1, 2)
    if range_partial and operator in ('>', '<='):
        bound = (target[0] + 1, 0, 0) if specified == 1 else (target[0], target[1] + 1, 0)
        return version >= bound if operator == '>' else version < bound

    compared = _compare_node_versions(version, target)
    if operator == '>=':
        return compared >= 0
    if operator == '<=':
        return compared <= 0
    if operator == '>':
        return compared > 0
    if operator == '<':
        return compared < 0
    return compared == 0


def node_version_satisfies(current_version, engines_range):
    """Return True when current Node satisfies a package.json engines.node range."""
    if not engines_range:
        return True
    # Hyphen ranges are unsupported; skip rather than treating each side as exact.
    if re.search(r'\d\s*-\s*v?\d', str(engines_range)):
        return True
    version = _parse_node_version(current_version)
    for or_part in str(engines_range).split('||'):
        # Keep ">= 18" as one clause instead of splitting the operator from the version.
        normalized = re.sub(r'(>=|<=|>|<|=|\^|~)\s+', r'\1', or_part)
        clauses = [item for item in normalized.strip().split() if item]
        # npm treats an empty || alternative as a wildcard.
        if not clauses:
            return True
        if all(_node_clause_satisfies(version, clause) for clause in clauses):
            return True
    return False


class Npm(PackageManager):
    package_manager_name = const.NPM

    dn_url = 'https://www.npmjs.com/package/'
    input_file_name = 'tmp_npm_license_output.json'
    tmp_custom_json = 'custom.json'
    flag_tmp_node_modules = False
    _network_available = False

    def _current_node_version(self):
        node_cmd = shutil.which('node') or shutil.which('nodejs')
        if not node_cmd:
            return ''
        try:
            result = subprocess.run(
                [node_cmd, '--version'],
                capture_output=True,
                text=True,
                encoding='utf-8',
            )
        except OSError:
            return ''
        if result.returncode != 0:
            return ''
        return (result.stdout or result.stderr or '').strip().lstrip('vV')

    def _package_engines_node(self):
        package_path = os.path.join(self.input_dir, 'package.json')
        if not os.path.isfile(package_path):
            return ''
        try:
            with open(package_path, encoding='utf-8') as package_file:
                package_data = json.load(package_file)
        except (OSError, json.JSONDecodeError):
            return ''
        engines = package_data.get('engines', {}) if isinstance(package_data, dict) else {}
        if not isinstance(engines, dict):
            return ''
        node_range = engines.get('node', '')
        return node_range.strip() if isinstance(node_range, str) else ''

    def _check_node_engine(self):
        engines_range = self._package_engines_node()
        if not engines_range:
            return True
        current_version = self._current_node_version()
        if not current_version:
            return True
        logger.info(f'Node Version : {current_version}')
        if node_version_satisfies(current_version, engines_range):
            return True
        self.set_cover_comment(
            f'package.json requires Node {engines_range}. '
            f'Current Node version is {current_version}.'
        )
        return False

    @staticmethod
    def _npm_error_rest(line):
        lower = line.lower()
        for prefix in ('npm error ', 'npm err! '):
            if lower.startswith(prefix):
                return line[len(prefix):].strip()
        return ''

    @staticmethod
    def _strip_npm_error_url(message):
        text = re.sub(r'\s*-?\s*GET\s+https?://\S+', '', message, flags=re.IGNORECASE)
        text = re.sub(r'https?://\S+', '', text)
        return re.sub(r'\s{2,}', ' ', text).strip(' -')

    def _install_failure_comment(self, result, fallback):
        output = '\n'.join(part for part in (result.stderr, result.stdout) if part)
        preferred_line = ''
        npm_error_line = ''
        url_line = ''
        berry_error_line = ''
        berry_other_line = ''
        for raw_line in output.splitlines():
            line = raw_line.strip()
            lower = line.lower()
            rest = self._npm_error_rest(line)
            rest_lower = rest.lower()
            if rest_lower.startswith('notarget '):
                return redact_secrets(rest[len('notarget '):].strip())
            if lower.startswith('error '):
                return redact_secrets(line[6:].strip())
            berry_code, berry_comment = self._yarn_berry_line_comment(line)
            if berry_comment:
                berry_lower = berry_comment.lower()
                if berry_code in _YARN_BERRY_ERROR_CODES or any(
                    token in berry_lower for token in ('error', 'failed', 'forbidden', 'invalid')
                ):
                    if not berry_error_line:
                        berry_error_line = berry_comment
                elif not berry_other_line:
                    berry_other_line = berry_comment
                continue
            if not rest:
                continue
            if (
                rest_lower.startswith('code ')
                or 'complete log of this run' in rest_lower
                or rest.isdigit()
            ):
                continue
            cleaned = re.sub(r'^\d{3}\s+', '', rest).strip()
            if 'is not in this registry' in rest_lower:
                preferred_line = cleaned
                break
            if 'http://' in rest_lower or 'https://' in rest_lower:
                if not url_line:
                    url_line = rest
                continue
            if not npm_error_line:
                npm_error_line = cleaned or rest
        comment = (
            preferred_line
            or npm_error_line
            or berry_error_line
            or berry_other_line
            or self._strip_npm_error_url(url_line)
        )
        return redact_secrets(comment or fallback)

    @staticmethod
    def _yarn_berry_line_comment(line):
        match = re.match(r'^(?:➤\s*)?(YN\d+):\s*(.*)$', line)
        if not match or match.group(1) in _YARN_BERRY_SKIP_CODES:
            return '', ''
        message = match.group(2).lstrip('│└┌├─└▶╰× ').strip()
        return match.group(1), message

    @staticmethod
    def _get_npm_purl(package_name, version):
        """Build an npm PURL without losing case-sensitive name characters."""
        if package_name.startswith('@'):
            namespace, separator, name = package_name.partition('/')
            if separator and name:
                package_path = f'{quote(namespace, safe="")}/{quote(name, safe="-._~")}'
            else:
                package_path = quote(package_name, safe='-._~')
        else:
            package_path = quote(package_name, safe='-._~')

        purl = f'pkg:npm/{package_path}'
        if version is not None and str(version):
            purl += f'@{quote(str(version), safe="-._~")}'
        return purl

    def __init__(self, input_dir, output_dir):
        super().__init__(self.package_manager_name, self.dn_url, input_dir, output_dir)
        self._check_network_available()
        self.IS_WINDOWS = self.platform == const.WINDOWS
        self._owns_local_node_dir = False

    def __del__(self):
        if os.path.isfile(os.path.join(self.input_dir, self.input_file_name)):
            os.remove(os.path.join(self.input_dir, self.input_file_name))
        if self.flag_tmp_node_modules:
            shutil.rmtree(os.path.join(self.input_dir, node_modules), ignore_errors=True)
        if os.path.exists(os.path.join(self.input_dir, self.tmp_custom_json)):
            os.remove(os.path.join(self.input_dir, self.tmp_custom_json))
        local_node_dir = os.path.join(self.input_dir, ".fosslight_node")
        if self._owns_local_node_dir and os.path.exists(local_node_dir):
            shutil.rmtree(local_node_dir, ignore_errors=True)

    def run_plugin(self):
        node_cmd = shutil.which("node") or shutil.which("nodejs")
        npm_cmd = shutil.which("npm")
        if not node_cmd:
            logger.warning("Node.js is not available on this system")
            self.set_cover_comment("Node.js is not available on this system.")
            return False
        if not npm_cmd:
            logger.warning("npm is not available on this system")
            self.set_cover_comment("npm is not available on this system.")
            return False
        license_checker_cmd = shutil.which("license-checker")
        if not license_checker_cmd:
            if not self.install_license_checker():
                return False
        return self.start_license_checker()

    def install_license_checker(self):
        logger.info("Install license-checker")
        NODE_DIR = os.path.join(self.input_dir, ".fosslight_node")
        NODE_BIN = NODE_DIR if self.IS_WINDOWS else os.path.join(NODE_DIR, "bin")
        PATH_SEP = ";" if self.IS_WINDOWS else ":"
        os.makedirs(NODE_DIR, exist_ok=True)
        self._owns_local_node_dir = True
        os.environ["PATH"] = NODE_BIN + PATH_SEP + os.environ.get("PATH", "")

        npm_cmd = shutil.which("npm.cmd" if self.IS_WINDOWS else "npm")
        result = subprocess.run(
            [npm_cmd, "install", "-g", "license-checker", "--prefix", NODE_DIR],
            text=True,
            capture_output=True,
        )
        if result.returncode != 0:
            logger.warning(f"license-checker install fail:\n{result.stderr}")
            return False
        return True

    def start_license_checker(self):
        npm_install_cmd = 'npm install --production --ignore-scripts'

        if not os.path.isdir(node_modules):
            if not self._check_node_engine():
                return False
            logger.info(f"node_modules directory is not existed. So it executes '{npm_install_cmd}'.")
            self.flag_tmp_node_modules = True

            result = subprocess.run(npm_install_cmd, shell=True, capture_output=True, text=True)
            if result.returncode != 0:
                logger.error(f"{npm_install_cmd} failed")
                self.set_cover_comment(self._install_failure_comment(result, f'{npm_install_cmd} failed'))
                return False

        return self._run_license_checker()

    def _run_license_checker(self):
        ret = True
        self.make_custom_json(self.tmp_custom_json)

        cmd = (f'license-checker --production --json --out {self.input_file_name}'
               f' --customPath {self.tmp_custom_json}')
        result = subprocess.run(cmd, shell=True, capture_output=True, text=True)
        if result.returncode != 0:
            logger.error(f"It returns the error: {cmd}")
            ret = False
        else:
            self.append_input_package_list_file(self.input_file_name)
        if os.path.exists(self.tmp_custom_json):
            os.remove(self.tmp_custom_json)

        return ret

    def make_custom_json(self, tmp_custom_json):
        with open(tmp_custom_json, 'w', encoding='utf8') as custom:
            custom.write(
                "{\n\t\"name\": \"\",\n\t\"version\": \"\",\n\t\"licenses\": \"\",\n\t\"repository\": \
                \"\",\n\t\"url\": \"\",\n\t\"copyright\": \"\",\n\t\"licenseText\": \"\"\n}\n".encode().decode("utf-8"))

    def parse_rel_dependencies(self, rel_name, rel_ver, rel_dependencies):
        _dependencies = 'dependencies'
        _version = 'version'
        _peer = 'peerMissing'

        for rel_dep_name in rel_dependencies.keys():
            # Optional, non-installed dependencies are listed as empty objects
            if rel_dependencies[rel_dep_name] == {}:
                continue
            if _peer in rel_dependencies[rel_dep_name]:
                if rel_dependencies[rel_dep_name][_peer]:
                    continue
            if f'{rel_name}({rel_ver})' not in self.relation_tree:
                self.relation_tree[f'{rel_name}({rel_ver})'] = []
            elif f'{rel_dep_name}({rel_dependencies[rel_dep_name][_version]})' in self.relation_tree[f'{rel_name}({rel_ver})']:
                continue
            self.relation_tree[f'{rel_name}({rel_ver})'].append(f'{rel_dep_name}({rel_dependencies[rel_dep_name][_version]})')
            if _dependencies in rel_dependencies[rel_dep_name]:
                self.parse_rel_dependencies(rel_dep_name, rel_dependencies[rel_dep_name][_version],
                                            rel_dependencies[rel_dep_name][_dependencies])

    def parse_transitive_relationship(self):
        _dependencies = 'dependencies'
        _version = 'version'
        _name = 'name'
        ret = True
        err_msg = ''

        cmd = 'npm ls -a --omit=dev --json -s'
        result = subprocess.run(cmd, shell=True, capture_output=True, text=True, encoding='utf-8')
        rel_tree = result.stdout
        if not rel_tree or rel_tree.strip() == '':
            logger.error(f"No output for {cmd}, stderr: {result.stderr}")
            ret = False
            err_msg = result.stderr or "No output from command"
        elif result.returncode > 1:
            logger.error(f"'{cmd}' failed with exit code({result.returncode}), stderr: {result.stderr}")
            ret = False
            err_msg = result.stderr or f"exit code({result.returncode})"
        if ret:
            if result.returncode == 1:
                logger.debug(f"'{cmd}' has warnings: {result.stderr}")

            try:
                rel_json = json.loads(rel_tree)
                if len(rel_json) < 1:
                    ret = False
                else:
                    self.package_name = f'{rel_json[_name]}({rel_json.get(_version, "")})'
                    if _dependencies in rel_json:
                        self.parse_rel_dependencies(rel_json[_name], rel_json.get(_version, ""), rel_json[_dependencies])
            except Exception as e:
                ret = False
                err_msg = e
        return ret, err_msg

    def parse_direct_dependencies(self):
        if not self.direct_dep:
            return
        try:
            if os.path.isfile(const.SUPPORT_PACKAGE.get(self.package_manager_name)):
                ret, err_msg = self.parse_transitive_relationship()
                if not ret:
                    self.direct_dep = False
                    logger.warning(f'It cannot print direct/transitive dependency: {err_msg}')
            else:
                logger.info('Direct/transitive support is not possible because the package.json file does not exist.')
                self.direct_dep = False
        except Exception as e:
            logger.warning(f'Cannot print direct/transitive dependency: {e}')
            self.direct_dep = False

    def parse_oss_information(self, f_name):
        with open(f_name, 'r', encoding='utf8') as json_file:
            json_data = json.load(json_file)

        _licenses = 'licenses'
        _repository = 'repository'
        _private = 'private'

        keys = [key for key in json_data]
        purl_dict = {}
        for i in range(0, len(keys)):
            dep_item = DependencyItem()
            oss_item = OssItem()
            d = json_data.get(keys[i - 1])
            oss_init_name = d['name']
            oss_item.name = self.package_manager_name + ":" + oss_init_name

            license_name = d.get(_licenses) or ''

            oss_item.version = d['version']
            package_path = d['path']

            private_pkg = False
            if _private in d and d[_private]:
                private_pkg = True

            oss_item.download_location = ''

            npm_dl_url = f"{self.dn_url}{oss_init_name}/v/{oss_item.version}"
            npm_home_url = f"{self.dn_url}{oss_init_name}"
            dep_item.purl = self._get_npm_purl(oss_init_name, oss_item.version)
            purl_dict[f'{oss_init_name}({oss_item.version})'] = dep_item.purl

            # license-checker may omit repository when package.json has a non-string
            # repository object without url (customPath default is then skipped).
            repo_url = d.get(_repository) or ''
            if private_pkg:
                oss_item.homepage = repo_url or ''
                oss_item.download_location = oss_item.homepage
                oss_item.comment = 'private'
            else:
                npm_url_exists = False
                if self._network_available is True:
                    npm_url_exists = self._npm_url_exists(oss_init_name, oss_item.version)
                if self._network_available and not npm_url_exists:
                    oss_item.homepage = repo_url or ""
                    oss_item.download_location = oss_item.homepage
                else:
                    oss_item.homepage = repo_url or npm_home_url
                    oss_item.download_location = npm_dl_url

            if self.package_name == f'{oss_init_name}({oss_item.version})':
                oss_item.comment = 'root package'
            elif self.direct_dep and len(self.relation_tree) > 0:
                if f'{oss_init_name}({oss_item.version})' in self.relation_tree[self.package_name]:
                    oss_item.comment = 'direct'
                else:
                    oss_item.comment = 'transitive'

                if f'{oss_init_name}({oss_item.version})' in self.relation_tree:
                    dep_item.depends_on_raw = self.relation_tree[f'{oss_init_name}({oss_item.version})']

            manifest_file_path = os.path.join(package_path, const.SUPPORT_PACKAGE.get(self.package_manager_name))
            multi_license, license_comment, multi_flag = check_multi_license(license_name, manifest_file_path)

            if multi_flag:
                oss_item.comment = license_comment
                license_name = multi_license
            else:
                license_name = license_name.replace(",", "")
                license_name = check_unknown_license(license_name, manifest_file_path)
            oss_item.license = license_name

            dep_item.oss_items.append(oss_item)
            self.dep_items.append(dep_item)

        if self.direct_dep:
            self.dep_items = change_dependson_to_purl(purl_dict, self.dep_items)
        return

    def _check_network_available(self) -> bool:
        test_url = 'https://registry.npmjs.org/'
        try:
            resp = requests.head(test_url, timeout=3, allow_redirects=True)
            self._network_available = resp.status_code < 400
        except Exception:
            self._network_available = False
        return self._network_available

    def _npm_url_exists(self, package_name: str, oss_version="") -> bool:
        if oss_version:
            url = f"https://registry.npmjs.org/{package_name}/{oss_version}"
        else:
            url = f"https://registry.npmjs.org/{package_name}"
        try:
            resp = requests.head(url, timeout=3, allow_redirects=True)
            if resp.status_code == 405:
                resp = requests.get(url, timeout=3, allow_redirects=True)
            return resp.status_code < 400
        except Exception:
            return False


def check_multi_license(license_name, manifest_file_path):
    multi_license_list = []
    multi_license = ''
    license_comment = ''
    multi_flag = False
    try:
        if isinstance(license_name, list):
            for i in range(0, len(license_name)):
                l_i = license_name[i].replace(",", "")
                multi_license_list.append(check_unknown_license(l_i, manifest_file_path))
            multi_license = ','.join(multi_license_list)
            multi_flag = True
        else:
            if license_name.startswith('(') and license_name.endswith(')'):
                license_name = license_name.lstrip('(').rstrip(')')
                license_comment = license_name
                multi_license = ','.join(re.split(r'OR|AND', license_name))
                multi_flag = True
    except Exception as e:
        multi_license = license_name
        logger.warning(f'Fail to parse multi license in npm: {e}')

    return multi_license, license_comment, multi_flag


def check_unknown_license(license_name, manifest_file_path):
    if license_name.endswith('*'):
        license_name = license_name[:-1]

    if license_name == 'UNKNOWN':
        try:
            with open(manifest_file_path, 'r') as f:
                json_f = json.load(f)
                for key in json_f.keys():
                    if key == 'license':
                        license_name = json_f[key]
                        break
        except Exception as e:
            logging.warning(f"Cannot check unknown license: {e}")

    return license_name
