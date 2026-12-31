#!/usr/bin/env python
# -*- coding: utf-8 -*-
# Copyright (c) 2021 LG Electronics Inc.
# SPDX-License-Identifier: Apache-2.0

import os
import logging
import fosslight_dependency.constant as const
from fosslight_dependency._package_manager import deduplicate_dep_items
from fosslight_dependency.package_manager.Pypi import Pypi
from fosslight_dependency.package_manager.Npm import Npm
from fosslight_dependency.package_manager.Yarn import Yarn
from fosslight_dependency.package_manager.Maven import Maven
from fosslight_dependency.package_manager.Gradle import Gradle
from fosslight_dependency.package_manager.Pub import Pub
from fosslight_dependency.package_manager.Cocoapods import Cocoapods
from fosslight_dependency.package_manager.Android import Android
from fosslight_dependency.package_manager.Swift import Swift
from fosslight_dependency.package_manager.Carthage import Carthage
from fosslight_dependency.package_manager.Go import Go
from fosslight_dependency.package_manager.Nuget import Nuget
from fosslight_dependency.package_manager.Helm import Helm
from fosslight_dependency.package_manager.Unity import Unity
from fosslight_dependency.package_manager.Cargo import Cargo
from fosslight_dependency.package_manager.Pnpm import Pnpm
import fosslight_util.constant as constant

logger = logging.getLogger(constant.LOGGER_NAME)


def analyze_dependency(package_manager_name, input_dir, output_dir, pip_activate_cmd='', pip_deactivate_cmd='',
                       output_custom_dir='', app_name=const.default_app_name, github_token='', manifest_file_name=None,
                       direct=True, runtime_config=''):
    if manifest_file_name is None:
        manifest_file_name = []

    ret = True
    package_dep_item_list = []
    cover_comment = ''
    constructors = {
        const.PYPI: (Pypi, (pip_activate_cmd, pip_deactivate_cmd)),
        const.NPM: (Npm, ()),
        const.YARN: (Yarn, ()),
        const.MAVEN: (Maven, (output_custom_dir,)),
        const.GRADLE: (Gradle, (output_custom_dir,)),
        const.PUB: (Pub, ()),
        const.COCOAPODS: (Cocoapods, ()),
        const.ANDROID: (Android, (app_name,)),
        const.SWIFT: (Swift, (github_token,)),
        const.CARTHAGE: (Carthage, (github_token,)),
        const.GO: (Go, ()),
        const.NUGET: (Nuget, ()),
        const.HELM: (Helm, ()),
        const.UNITY: (Unity, ()),
        const.CARGO: (Cargo, ()),
        const.PNPM: (Pnpm, ()),
    }
    # Preserve equality-based lookup for string-like and unhashable API inputs.
    for manager_name, (manager_class, extra_args) in constructors.items():
        if package_manager_name == manager_name:
            break
    else:
        logger.error(f"Not supported package manager name: {package_manager_name}")
        ret = False
        return ret, package_dep_item_list, cover_comment, package_manager_name

    package_manager = manager_class(input_dir, output_dir, *extra_args)

    if runtime_config:
        package_manager.set_runtime_config(runtime_config)

    if manifest_file_name:
        package_manager.set_manifest_file(manifest_file_name)

    if direct:
        package_manager.set_direct_dependencies(direct)
    ret = package_manager.run_plugin()

    if ret and isinstance(manifest_file_name, list):
        manifest_file_name[:] = list(package_manager.manifest_file_name)

    if not ret and manager_name == const.NPM:
        logger.warning("Npm analysis failed. Attempting to use Yarn as fallback...")
        npm_failure_comment = package_manager.cover_comment
        del package_manager
        package_manager = Yarn(input_dir, output_dir)
        package_manager_name = const.YARN

        if manifest_file_name:
            package_manager.set_manifest_file(manifest_file_name)
        if direct:
            package_manager.set_direct_dependencies(direct)

        try:
            ret = package_manager.run_plugin()
        except Exception as e:
            ret = False
            if not package_manager.cover_comment:
                package_manager.set_cover_comment(str(e))
        if ret:
            logger.info("Successfully switched to Yarn")
        else:
            logger.error("Yarn also failed")
            if npm_failure_comment:
                yarn_failure_comment = package_manager.cover_comment
                if yarn_failure_comment and npm_failure_comment not in yarn_failure_comment:
                    package_manager.cover_comment = (
                        npm_failure_comment + '\n' + yarn_failure_comment
                    )
                elif not yarn_failure_comment:
                    package_manager.cover_comment = npm_failure_comment

    if ret:
        if direct:
            direct_ret = package_manager.parse_direct_dependencies()
            if direct_ret is False:
                ret = False

        if ret:
            for f_name in package_manager.input_package_list_file:
                logger.info(f"Parse oss information with file: {f_name}")

                file_path = os.path.join(input_dir, f_name) if not os.path.isabs(f_name) else f_name
                if os.path.isfile(file_path):
                    package_manager.parse_oss_information(file_path)
                    package_dep_item_list.extend(package_manager.dep_items)
                else:
                    logger.error(f"Failed to open input file: {file_path}")
                    ret = False
                    break

            if ret and package_manager_name == const.PNPM:
                logger.info("Parse oss information for pnpm")
                package_manager.parse_oss_information_for_pnpm()
                package_dep_item_list.extend(package_manager.dep_items)
            if ret and package_dep_item_list:
                package_dep_item_list = deduplicate_dep_items(package_dep_item_list)
    if ret:
        logger.warning(f"### Complete to analyze: {package_manager_name}({input_dir}: {','.join(manifest_file_name)})")
    else:
        logger.error(f"### Fail to analyze: {package_manager_name}({input_dir}: {','.join(manifest_file_name)})")

    if package_manager.cover_comment:
        cover_comment = package_manager.cover_comment

    if hasattr(package_manager, 'restore_cwd'):
        package_manager.restore_cwd()

    del package_manager

    return ret, package_dep_item_list, cover_comment, package_manager_name
