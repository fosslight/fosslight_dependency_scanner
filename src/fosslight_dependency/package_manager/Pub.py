#!/usr/bin/env python
# -*- coding: utf-8 -*-
# Copyright (c) 2021 LG Electronics Inc.
# SPDX-License-Identifier: Apache-2.0

import os
import logging
import json
import re
import shutil
import yaml
import subprocess
from pathlib import Path
from urllib.parse import urlsplit
import fosslight_util.constant as constant
import fosslight_dependency.constant as const
from fosslight_dependency._package_manager import PackageManager
from fosslight_dependency._package_manager import get_url_to_purl, check_license_name
from fosslight_dependency.dependency_item import DependencyItem, change_dependson_to_purl
from fosslight_util.oss_item import OssItem
from fosslight_dependency._gitiles_auth import gitiles_credentials
from fosslight_dependency._gitiles_pub import _read_yaml, gitiles_pub_dependencies, preserve_pub_files

logger = logging.getLogger(constant.LOGGER_NAME)


class Pub(PackageManager):
    package_manager_name = const.PUB

    dn_url = 'https://pub.dev/packages/'
    cur_path = ''

    def __init__(self, input_dir, output_dir):
        super().__init__(self.package_manager_name, self.dn_url, input_dir, output_dir)
        self.pkg_source_list = {}
        self.name_version_dict = {}
        self.pkg_details = {}
        self.gitiles_packages = {}
        self._gitiles_context = None
        self.append_input_package_list_file(const.SUPPORT_PACKAGE.get(self.package_manager_name))

    def __del__(self):
        self.restore_cwd()

    def restore_cwd(self):
        context = getattr(self, '_gitiles_context', None)
        try:
            if context is not None:
                self._gitiles_context = None
                context.__exit__(None, None, None)
        finally:
            if self.cur_path and os.path.isdir(self.cur_path):
                try:
                    os.chdir(self.cur_path)
                except OSError as e:
                    logger.warning(f"Failed to restore working directory to {self.cur_path}: {e}")

    def run_plugin(self):
        if not os.path.exists(const.SUPPORT_PACKAGE.get(self.package_manager_name)):
            logger.error(f"Cannot find the file({const.SUPPORT_PACKAGE.get(self.package_manager_name)})")
            return False

        return True

    def supplement_pkg_details_from_lock(self):
        lock_file = os.path.join(self.input_dir, 'pubspec.lock')
        if not os.path.exists(lock_file):
            return
        try:
            with open(lock_file, 'r', encoding='utf-8') as f:
                lock_data = yaml.safe_load(f)
            if not lock_data:
                return
            packages = lock_data.get('packages', {})
            for pkg_name, pkg_info in packages.items():
                source = pkg_info.get('source', '')
                version = pkg_info.get('version', '')
                dep_key = f"{pkg_name}({version})"
                if source == 'path':
                    if dep_key not in self.pkg_details or not self.pkg_details[dep_key].get('path', ''):
                        desc = pkg_info.get('description', {})
                        path = desc.get('path', '') if isinstance(desc, dict) else ''
                        if dep_key not in self.pkg_details:
                            self.pkg_details[dep_key] = {}
                        self.pkg_details[dep_key]['source'] = 'path'
                        self.pkg_details[dep_key]['path'] = path
                elif source == 'git':
                    if dep_key not in self.pkg_details or not self.pkg_details[dep_key].get('url', ''):
                        desc = pkg_info.get('description', {})
                        url = desc.get('url', '') if isinstance(desc, dict) else ''
                        if dep_key not in self.pkg_details:
                            self.pkg_details[dep_key] = {}
                        self.pkg_details[dep_key]['source'] = 'git'
                        self.pkg_details[dep_key]['url'] = url
        except Exception as e:
            logger.debug(f'Failed to supplement pkg_details from pubspec.lock: {e}')

    def parse_pub_deps_file(self, rel_json):
        try:
            for p in rel_json['packages']:
                if p['kind'] == 'root':
                    self.package_name = p['name']
                self.name_version_dict[p['name']] = p['version']

                dep_key = f"{p['name']}({p['version']})"
                self.pkg_source_list[dep_key] = p['source']
                if p['source'] == 'git':
                    desc = p.get('description', {})
                    url = desc.get('url', '') if isinstance(desc, dict) else ''
                    self.pkg_details[dep_key] = {
                        'source': 'git',
                        'url': url
                    }
                elif p['source'] == 'path':
                    desc = p.get('description', {})
                    if isinstance(desc, dict):
                        path = desc.get('path', '')
                    else:
                        path = desc if desc else ''
                    self.pkg_details[dep_key] = {
                        'source': 'path',
                        'path': path
                    }

                if p['dependencies'] == []:
                    continue
                if dep_key not in self.relation_tree:
                    self.relation_tree[dep_key] = []
                self.relation_tree[dep_key].extend(p['dependencies'])

            for i in self.relation_tree:
                tmp_dep = []
                for d in self.relation_tree[i]:
                    d_ver = self.name_version_dict[d]
                    tmp_dep.append(f'{d}({d_ver})')
                self.relation_tree[i] = []
                self.relation_tree[i].extend(tmp_dep)
        except Exception as e:
            logger.error(f'Failed to parse dependency tree: {e}')

    def get_package_info_from_cache(self, package_name, version, pkg_source='hosted', pkg_with_version=None):
        try:
            package_dir = None
            if package_name in self.gitiles_packages:
                package_dir = self.gitiles_packages[package_name]['path']
            pub_cache_dir = os.environ.get('PUB_CACHE')
            if not pub_cache_dir:
                pub_cache_dir = os.path.join(Path.home(), '.pub-cache')

            if package_dir:
                pass
            elif pkg_source == 'hosted':
                package_dir = os.path.join(
                    pub_cache_dir,
                    'hosted',
                    'pub.dev',
                    f'{package_name}-{version}'
                )
                if not os.path.exists(package_dir):
                    package_dir = os.path.join(
                        pub_cache_dir,
                        'hosted',
                        'pub.dartlang.org',
                        f'{package_name}-{version}'
                    )
            elif pkg_source == 'git':
                git_cache_dir = os.path.join(pub_cache_dir, 'git')
                expected_url = ''
                if pkg_with_version and pkg_with_version in self.pkg_details:
                    expected_url = self.pkg_details[pkg_with_version].get('url', '')
                if os.path.exists(git_cache_dir):
                    name_only_match = None
                    for dir_name in os.listdir(git_cache_dir):
                        potential_dir = os.path.join(git_cache_dir, dir_name)
                        if not os.path.isdir(potential_dir):
                            continue
                        pubspec_path = os.path.join(potential_dir, 'pubspec.yaml')
                        if not os.path.exists(pubspec_path):
                            continue
                        try:
                            with open(pubspec_path, 'r', encoding='utf8') as f:
                                pubspec = yaml.safe_load(f)
                                if not pubspec or pubspec.get('name') != package_name:
                                    continue
                            if expected_url:
                                git_config_path = os.path.join(potential_dir, '.git', 'config')
                                remote_url = ''
                                if os.path.exists(git_config_path):
                                    try:
                                        with open(git_config_path, 'r', encoding='utf8') as gc:
                                            for line in gc:
                                                line = line.strip()
                                                if line.startswith('url ='):
                                                    remote_url = line.split('=', 1)[1].strip()
                                                    break
                                    except Exception as e:
                                        logger.debug(f"Failed to read .git/config for {package_name}: {e}")

                                if remote_url and remote_url == expected_url:
                                    package_dir = potential_dir
                                    break
                                else:
                                    if name_only_match is None:
                                        name_only_match = potential_dir
                            else:
                                package_dir = potential_dir
                                break
                        except Exception as e:
                            logger.debug(f"Failed to read pubspec.yaml for {package_name}: {e}")
                            continue

                    if not package_dir and name_only_match:
                        logger.debug(f"Falling back to name-only match for git package: {package_name}")
                        package_dir = name_only_match
            elif pkg_source == 'path':
                if pkg_with_version and pkg_with_version in self.pkg_details:
                    local_path = self.pkg_details[pkg_with_version].get('path', '')
                    if local_path:
                        if not os.path.isabs(local_path):
                            package_dir = os.path.join(self.input_dir, local_path)
                        else:
                            package_dir = local_path
            if not package_dir or not os.path.exists(package_dir):
                logger.debug(f"Package directory not found in cache: {package_name}-{version} (source: {pkg_source})")
                return None

            result = {}
            pubspec_path = os.path.join(package_dir, 'pubspec.yaml')
            if os.path.exists(pubspec_path):
                with open(pubspec_path, 'r', encoding='utf8') as f:
                    pubspec = yaml.safe_load(f)
                    result['homepage'] = pubspec.get('homepage', '')
                    result['repository'] = pubspec.get('repository', '')

            license_file = os.path.join(package_dir, 'LICENSE')
            if os.path.exists(license_file):
                try:
                    with open(license_file, 'r', encoding='utf8') as lf:
                        result['license_text'] = lf.read()
                except Exception as e:
                    logger.debug(f"Failed to read LICENSE file for {package_name}: {e}")

            return result

        except Exception as e:
            logger.debug(f"Failed to get package info from cache for {package_name}-{version}: {e}")
            return None

    def parse_oss_information(self, f_name=None):  # noqa: ARG002 - kept for API compatibility
        purl_dict = {}

        direct_deps = []
        if self.direct_dep and self.package_name:
            root_version = self.name_version_dict.get(self.package_name)
            if root_version:
                root_key = f"{self.package_name}({root_version})"
                if root_key in self.relation_tree:
                    direct_deps = [dep.split('(')[0] for dep in self.relation_tree[root_key]]

        for pkg_name in self.total_dep_list:
            try:
                version = self.name_version_dict.get(pkg_name)
                if not version:
                    logger.warning(f"Version not found for package: {pkg_name}")
                    continue

                pkg_with_version = f"{pkg_name}({version})"
                pkg_source = self.pkg_source_list.get(pkg_with_version, 'hosted')
                if pkg_source == 'sdk':
                    continue

                dep_item = DependencyItem()
                oss_item = OssItem()

                oss_item.name = f"{self.package_manager_name}:{pkg_name}"
                oss_item.version = version

                cache_info = self.get_package_info_from_cache(pkg_name, version, pkg_source, pkg_with_version)
                if cache_info:
                    oss_item.homepage = cache_info.get('homepage') or cache_info.get('repository') or ''
                    if cache_info.get('license_text'):
                        oss_item.license = check_license_name(cache_info['license_text'])
                else:
                    oss_item.homepage = ''
                local_path_comment = ''
                if pkg_name in self.gitiles_packages:
                    archive_info = self.gitiles_packages[pkg_name]
                    oss_item.download_location = archive_info['archive_url']
                    oss_item.comment = f"git package (Gitiles ref: {archive_info['ref']})"
                elif pkg_source == 'hosted':
                    oss_item.download_location = f"{self.dn_url}{pkg_name}/versions/{version}"
                elif pkg_source == 'git':
                    if pkg_with_version in self.pkg_details:
                        oss_item.download_location = self.pkg_details[pkg_with_version].get('url', '')
                    if not oss_item.download_location:
                        oss_item.download_location = oss_item.homepage
                    oss_item.comment = 'git package'
                elif pkg_source == 'path':
                    oss_item.download_location = ''
                    oss_item.homepage = ''
                    local_path = ''
                    if pkg_with_version in self.pkg_details:
                        raw_path = self.pkg_details[pkg_with_version].get('path', '')
                        if raw_path:
                            if not os.path.isabs(raw_path):
                                local_path = os.path.normpath(os.path.join(self.input_dir, raw_path))
                            else:
                                local_path = os.path.normpath(raw_path)
                    if local_path:
                        local_path_comment = f'local: {local_path}'
                    else:
                        local_path_comment = 'local path package'
                else:
                    oss_item.download_location = f"{self.dn_url}{pkg_name}/versions/{version}"
                dep_item.purl = get_url_to_purl(f"{self.dn_url}{pkg_name}/versions/{version}", self.package_manager_name)
                purl_dict[pkg_with_version] = dep_item.purl

                if self.direct_dep:
                    if self.package_name and pkg_name == self.package_name:
                        oss_item.comment = 'root package'
                    elif pkg_name in direct_deps:
                        oss_item.comment = 'direct'
                    else:
                        oss_item.comment = 'transitive'

                    if pkg_with_version in self.relation_tree:
                        dep_item.depends_on_raw = self.relation_tree[pkg_with_version]

                if local_path_comment:
                    oss_item.comment = local_path_comment

                dep_item.oss_items.append(oss_item)
                self.dep_items.append(dep_item)

            except Exception as e:
                logger.error(f"Failed to parse package information for {pkg_name}: {e}")

        if self.direct_dep:
            self.dep_items = change_dependson_to_purl(purl_dict, self.dep_items)

        return

    def parse_no_dev_command_file(self, pub_deps):
        for line in pub_deps.split('\n'):
            re_result = re.findall(r'\-\s(\S+)\s', line)
            if re_result:
                self.total_dep_list.append(re_result[0])
        self.total_dep_list = list(set(self.total_dep_list))

    def parse_direct_dependencies(self):
        try:
            if not (os.path.exists('tmp_deps.json') and os.path.exists('tmp_no_dev_deps.txt')):
                context = gitiles_pub_dependencies(self.input_dir)
                self.gitiles_packages = context.__enter__()
                self._gitiles_context = context
            success = self._parse_direct_dependencies()
            if not success:
                self.restore_cwd()
            return success
        except BaseException as error:
            self.restore_cwd()
            if not isinstance(error, Exception):
                raise
            logger.error(f'Failed to prepare Pub dependencies: {error}')
            return False

    def _pub_get_with_skip(self):
        root = Path(self.input_dir).resolve()
        manifest_path = root / 'pubspec.yaml'
        manifest = _read_yaml(manifest_path)
        override_file_path = root / 'pubspec_overrides.yaml'
        override_file = _read_yaml(override_file_path)
        overrides_in_file = 'dependency_overrides' in override_file
        overrides = (override_file.get('dependency_overrides') if overrides_in_file
                     else manifest.get('dependency_overrides')) or {}
        env = dict(os.environ, GIT_TERMINAL_PROMPT='0', GIT_SSH_COMMAND='ssh -oBatchMode=yes')
        flutter = shutil.which('flutter') or 'flutter'

        def pub_get():
            return subprocess.run([flutter, 'pub', 'get'], stdin=subprocess.DEVNULL, capture_output=True,
                                  text=True, errors='replace', env=env, timeout=300)

        def finish(result, skipped=None):
            if result.returncode == 0:
                return True, skipped
            # Git diagnostics can contain credentials. Log only a fixed classification.
            error = result.stderr.casefold()
            if 'git error.' in error:
                if any(marker in error for marker in ('authentication failed', 'permission denied', 'could not read username')):
                    reason = 'Git authentication or permission error'
                else:
                    reason = 'Git command failed'
            elif 'version solving failed' in error:
                reason = 'dependency version solving failed'
            else:
                reason = 'unclassified Flutter Pub error'
            stage = 'retry' if skipped else 'initial attempt'
            logger.error(f'flutter pub get failed ({stage}, exit {result.returncode}): {reason}')
            return False, None

        if ('workspace' in manifest or 'workspace' in override_file
                or override_file.get('resolution', manifest.get('resolution')) == 'workspace'):
            return finish(pub_get())

        sections = [manifest.get(key) or {} for key in ('dependencies', 'dev_dependencies')]
        candidates = []
        for section in sections:
            for name, spec in section.items():
                git = spec.get('git') if isinstance(spec, dict) else None
                url = git.get('url') if isinstance(git, dict) else git
                if isinstance(url, str):
                    candidates.append((section, name, url))

        def is_ssh_url(url):
            return urlsplit(url).scheme.lower() == 'ssh' or re.match(
                r'^(?:[^/@:]+@[^/:]+|[^/:]{2,}):(?!//)', url)

        ssh_skipped = list(dict.fromkeys(name for _, name, url in candidates
                                         if name not in overrides and is_ssh_url(url)))
        ssh_override_names = []
        for name, spec in overrides.items():
            git = spec.get('git') if isinstance(spec, dict) else None
            url = git.get('url') if isinstance(git, dict) else git
            if isinstance(url, str) and is_ssh_url(url):
                ssh_override_names.append(name)
        ssh_skipped.extend(name for name in ssh_override_names if name not in ssh_skipped)
        skipped = [f'{name} (SSH Git; credentials not supplied)' for name in ssh_skipped]
        if not candidates and not ssh_skipped:
            return finish(pub_get())

        context = preserve_pub_files(root, manifest_path)
        context.__enter__()
        self._gitiles_context = context
        for section in sections:
            for name in ssh_skipped:
                section.pop(name, None)
        for name in ssh_override_names:
            overrides.pop(name, None)
        if ssh_skipped:
            if ssh_override_names:
                if overrides_in_file:
                    override_file['dependency_overrides'] = overrides
                    override_file_path.write_text(yaml.safe_dump(override_file, sort_keys=False), encoding='utf-8')
                else:
                    manifest['dependency_overrides'] = overrides
            manifest_path.write_text(yaml.safe_dump(manifest, sort_keys=False), encoding='utf-8')
            logger.info(f"Skipping SSH Git dependencies in -dw skip mode: {', '.join(ssh_skipped)}")
        candidates = [candidate for candidate in candidates if candidate[1] not in ssh_skipped]
        result = pub_get()
        if result.returncode == 0:
            return True, skipped or None

        failed_urls = re.findall(r'^Git error\. Command: `git clone --mirror (?:-- )?(\S+) [^`\r\n]+`$',
                                 result.stderr, re.MULTILINE)
        matches = [(section, name) for section, name, url in candidates if failed_urls == [url]]
        if len(matches) != 1:
            return finish(result)
        section, name = matches[0]
        if name in overrides or sum(name in group for group in sections) != 1 or not re.fullmatch(r'\w+', name, re.ASCII):
            return finish(result)

        del section[name]
        manifest_path.write_text(yaml.safe_dump(manifest, sort_keys=False), encoding='utf-8')
        logger.warning(f'Retrying Pub analysis without {name}: Git clone failed')
        return finish(pub_get(), [*skipped, f'{name} (Git clone failed)'])

    def _parse_direct_dependencies(self):
        self.direct_dep = True
        skipped = None
        tmp_pub_deps_file = 'tmp_deps.json'
        tmp_no_dev_deps_file = 'tmp_no_dev_deps.txt'
        encoding_list = ['utf8', 'utf16']
        if gitiles_credentials.get() != 'skip' and os.path.exists(tmp_pub_deps_file) and os.path.exists(tmp_no_dev_deps_file):
            for encode in encoding_list:
                try:
                    logger.info(f'Try to encode with {encode}.')
                    with open(tmp_pub_deps_file, 'r+', encoding=encode) as deps_f:
                        lines = deps_f.readlines()
                        deps_f.seek(0)
                        deps_f.truncate()
                        for num, line in enumerate(lines):
                            if line.startswith('{'):
                                first_line = num
                                break
                        deps_f.writelines(lines[first_line:])
                        deps_f.seek(0)
                        deps_l = json.load(deps_f)
                        self.parse_pub_deps_file(deps_l)
                    with open(tmp_no_dev_deps_file, 'r', encoding=encode) as no_dev_f:
                        self.parse_no_dev_command_file(no_dev_f.read())
                    logger.info('Parse tmp pub deps file.')
                except UnicodeDecodeError as e1:
                    logger.info(f'Fail to encode with {encode}: {e1}')
                except Exception as e:
                    logger.error(f'Fail to parse tmp pub deps result file: {e}')
                    self.restore_cwd()
                    return False
                else:
                    logger.info(f'Success to encode with {encode}.')
                    break
        else:
            try:
                cmd = "flutter pub get"
                skip_mode = gitiles_credentials.get() == 'skip'
                if skip_mode:
                    success, skipped = self._pub_get_with_skip()
                else:
                    success = subprocess.call(cmd, shell=True) == 0
                if not success:
                    if not skip_mode:
                        logger.error(f"Failed to run: {cmd}")
                    self.restore_cwd()
                    return False

                cmd = "flutter pub deps --json"
                ret_txt = subprocess.check_output(cmd, text=True, shell=True)
                if ret_txt is not None:
                    deps_l = json.loads(ret_txt)
                    self.parse_pub_deps_file(deps_l)
                else:
                    self.restore_cwd()
                    return False

                cmd = "flutter pub deps --no-dev -s compact"
                ret_no_dev = subprocess.check_output(cmd, text=True, shell=True, encoding='utf8')
                if ret_no_dev:
                    self.parse_no_dev_command_file(ret_no_dev)

            except Exception as e:
                logger.error(f'Fail to run flutter command:{e}')
                self.restore_cwd()
                return False
        self.supplement_pkg_details_from_lock()
        if skipped:
            self.cover_comment = f'Partial Pub analysis: {", ".join(skipped)} excluded.'
            logger.warning(self.cover_comment)
        return True
