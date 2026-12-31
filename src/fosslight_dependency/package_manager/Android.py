#!/usr/bin/env python
# -*- coding: utf-8 -*-
# Copyright (c) 2021 LG Electronics Inc.
# SPDX-License-Identifier: Apache-2.0

import os
import shutil
import logging
import fosslight_util.constant as constant
import fosslight_dependency.constant as const
from fosslight_dependency._package_manager import PackageManager, get_url_to_purl
from fosslight_dependency._package_manager import collect_gradle_download_urls, get_download_location
from fosslight_dependency.dependency_item import DependencyItem, change_dependson_to_purl
from fosslight_dependency.package_manager.Maven import _get_custom_repository_url
from fosslight_util.get_pom_license import get_license_from_pom
from fosslight_util.oss_item import OssItem

logger = logging.getLogger(constant.LOGGER_NAME)


class Android(PackageManager):
    package_manager_name = const.ANDROID

    plugin_output_file = 'android_dependency_output.txt'
    app_name = const.default_app_name
    input_file_name = ''
    plugin_auto_run = False
    input_file_preexisted = False
    gradle_cache_preexisted = False

    def __init__(self, input_dir, output_dir, app_name):
        super().__init__(self.package_manager_name, '', input_dir, output_dir)
        self.download_url_map = {}
        if app_name:
            self.app_name = app_name
        self.input_file_name = self.check_input_path()
        self.input_file_preexisted = os.path.isfile(self._get_absolute_input_path())
        self.gradle_cache_dir = os.path.join(os.path.abspath(input_dir), '.gradle')
        self.gradle_cache_preexisted = os.path.isdir(self.gradle_cache_dir)
        self.append_input_package_list_file(self.input_file_name)

    def run_plugin(self):
        app_dir = os.path.join(self.input_dir, self.app_name)
        if (
            self.app_name == const.default_app_name
            and not os.path.isdir(app_dir)
            and not self.input_file_preexisted
        ):
            self.set_cover_comment(
                'No app directory exists. Use -n to specify the Android module.'
            )
            return False
        return super().run_plugin()

    def _get_absolute_input_path(self):
        """Resolve input_file_name to an absolute path anchored at input_dir.

        The plugin runs inside input_dir, so a relative input_file_name refers to
        a location under input_dir, not under the process's current directory.
        """
        if os.path.isabs(self.input_file_name):
            return self.input_file_name
        return os.path.join(self.input_dir, self.input_file_name)

    def __del__(self):
        if self.plugin_auto_run and not self.input_file_preexisted:
            path = self._get_absolute_input_path()
            if path and os.path.isfile(path):
                try:
                    os.remove(path)
                except OSError as e:
                    logger.warning(f'Failed to remove generated file {path}: {e}')
        if not self.gradle_cache_preexisted and os.path.isdir(self.gradle_cache_dir):
            try:
                shutil.rmtree(self.gradle_cache_dir)
                logger.debug(f'Removed gradle cache directory: {self.gradle_cache_dir}')
            except Exception as e:
                logger.warning(f'Failed to remove gradle cache directory: {e}')

    def check_input_path(self):
        # Anchor to input_dir so the choice does not depend on the process's
        # current working directory: run_dependency_scanner chdirs into the
        # project before instantiating Android, but library users may not.
        if os.path.isfile(os.path.join(self.input_dir, self.plugin_output_file)):
            return self.plugin_output_file
        else:
            return os.path.join(self.app_name, self.plugin_output_file)

    def parse_oss_information(self, f_name):
        if not self.download_url_map:
            self.download_url_map = collect_gradle_download_urls(
                self.input_dir, self.package_manager_name, self.app_name
            )

        with open(f_name, 'r', encoding='utf8') as input_fp:
            purl_dict = {}
            for i, line in enumerate(input_fp.readlines()):
                dep_item = DependencyItem()
                oss_item = OssItem()
                split_str = line.strip().split("\t")
                if i < 2:
                    continue

                if len(split_str) == 9 or len(split_str) == 7:
                    _, _, oss_item.name, oss_item.version, oss_item.license, \
                        oss_item.download_location, oss_item.homepage = split_str[:7]
                else:
                    continue

                if not oss_item.license:
                    license_names = get_license_from_pom(oss_item.name.split(':')[0],
                                                         oss_item.name.split(':')[1],
                                                         oss_item.version)
                    if license_names:
                        oss_item.license = license_names

                group_id, artifact_id = '', ''
                if ':' in oss_item.name:
                    group_id, artifact_id = oss_item.name.split(':', 1)

                if group_id:
                    repository_url = _get_custom_repository_url(
                        oss_item.download_location, group_id, artifact_id, oss_item.version
                    )
                    mvn_dn_url = f'https://mvnrepository.com/artifact/{group_id}/{artifact_id}/{oss_item.version}'
                    dep_item.purl = get_url_to_purl(mvn_dn_url, 'maven', repository_url=repository_url)
                else:
                    dep_item.purl = get_url_to_purl(oss_item.download_location, 'maven')
                purl_dict[f'{oss_item.name}({oss_item.version})'] = dep_item.purl

                if group_id:
                    oss_item.download_location = get_download_location(self.download_url_map,
                                                                       group_id, artifact_id, oss_item.version,
                                                                       'https://mvnrepository.com/artifact/')

                if self.direct_dep:
                    dep_key = f"{oss_item.name}({oss_item.version})"
                    if self.total_dep_list:
                        if dep_key not in self.total_dep_list:
                            continue
                    if dep_key in self.direct_dep_list:
                        oss_item.comment = 'direct'
                    else:
                        oss_item.comment = 'transitive'
                    try:
                        if dep_key in self.relation_tree:
                            dep_item.depends_on_raw = self.relation_tree[dep_key]
                    except Exception as e:
                        logger.error(f"Fail to find oss scope in dependency tree: {e}")

                dep_item.oss_items.append(oss_item)
                self.dep_items.append(dep_item)

            if self.direct_dep:
                self.dep_items = change_dependson_to_purl(purl_dict, self.dep_items)

        return
