#!/usr/bin/env python
# -*- coding: utf-8 -*-
# Copyright (c) 2021 LG Electronics Inc.
# SPDX-License-Identifier: Apache-2.0

import os
import logging
import platform
import re
import base64
import subprocess
import shutil
import stat
import requests
from urllib.parse import quote, unquote, urlsplit
from packageurl import PackageURL
from packageurl.contrib import url2purl
from askalono import identify
import fosslight_util.constant as constant
import fosslight_dependency.constant as const

try:
    from github import Github
except Exception:
    pass

logger = logging.getLogger(constant.LOGGER_NAME)

_URL_USERINFO_RE = re.compile(r'(?<=://)([^/\s:@]+)(?::([^/\s@]*))?@')
_URL_QUERY_SECRET_RE = re.compile(
    r'([?&](?:X-Amz-Signature|X-Amz-Credential|X-Amz-Security-Token|sig|signature|token)=)[^&\s]+',
    re.IGNORECASE,
)


def _mask_url_userinfo(match):
    user, password = match.group(1), match.group(2)
    if password:
        return f'{user}:***@'
    return '***@'


def redact_url_credentials(text):
    """Mask URL userinfo and signed query values before Cover Comment or logs."""
    if not text:
        return text
    text = _URL_USERINFO_RE.sub(_mask_url_userinfo, str(text))
    return _URL_QUERY_SECRET_RE.sub(r'\1***', text)


gradle_config = ['runtimeClasspath', 'runtime']
android_config = ['releaseRuntimeClasspath']
ASKALONO_THRESHOLD = 0.7
FOSSLIGHT_ALL_DEPS_TASK = 'fosslightAllDeps'

_GROOVY_LICENSE_REPORT_IMPORTS = (
    'import com.github.jk1.license.ModuleData\n'
    'import com.github.jk1.license.ProjectData\n'
    'import com.github.jk1.license.render.ReportRenderer\n'
    'import static com.github.jk1.license.render.LicenseDataCollector.multiModuleLicenseInfo\n'
    '\n'
)

_KTS_LICENSE_REPORT_IMPORTS = (
    'import com.github.jk1.license.ModuleData\n'
    'import com.github.jk1.license.ProjectData\n'
    'import com.github.jk1.license.render.ReportRenderer\n'
    'import com.github.jk1.license.render.LicenseDataCollector.multiModuleLicenseInfo\n'
    'import java.io.File\n'
    '\n'
)


class PackageManager:
    input_package_list_file = []
    direct_dep = False
    total_dep_list = []
    direct_dep_list = []

    def __init__(self, package_manager_name, dn_url, input_dir, output_dir):
        self.input_package_list_file = []
        self.direct_dep = False
        self.total_dep_list = []
        self.direct_dep_list = []
        self.package_manager_name = package_manager_name
        self.input_dir = os.path.abspath(input_dir) if input_dir else input_dir
        self.output_dir = output_dir
        self.dn_url = dn_url
        self.manifest_file_name = []
        self.relation_tree = {}
        self.package_name = ''
        self.cover_comment = ''
        self.dep_items = []
        self.runtime_config = ''

        self.platform = platform.system()

    def __del__(self):
        self._reset_state()

    def _reset_state(self):
        self.input_package_list_file = []
        self.direct_dep = False
        self.total_dep_list = []
        self.direct_dep_list = []
        self.package_manager_name = ''
        self.input_dir = ''
        self.output_dir = ''
        self.dn_url = ''
        self.manifest_file_name = []
        self.relation_tree = {}
        self.package_name = ''
        self.dep_items = []

    def _get_java_version(self):
        java_bin = os.getenv("JAVA_HOME")
        if java_bin:
            java_bin = os.path.join(java_bin, "bin", "java")
        else:
            java_bin = "java"

        try:
            cmd = [java_bin, "-version"]
            result = self._run_command(cmd)
        except OSError as e:
            logger.error(f"[Java] Failed to execute Java: {e}")
            return False
        except subprocess.TimeoutExpired:
            logger.error("[Java] Timeout while checking Java version.")
            return False

        version_text = result.stderr or result.stdout or ""
        match = re.search(r'version "([^"]+)"', version_text)

        if not match:
            logger.error(f"[Java] Could not parse Java version: {version_text}")
            return False

        raw_value = match.group(1).strip()
        if not raw_value:
            logger.error(f"[Java] Could not parse Java version: {version_text}")
            return False

        major = _normalize_java_major(raw_value)

        if major is None:
            logger.error(f"[Java] Could not parse Java version: {version_text}")
            return False

        logger.info(
            f"Java Version : Java {major} "
            f"({version_text.splitlines()[0].strip()})"
        )

        if self.package_manager_name in (const.GRADLE, const.ANDROID):
            gradle_ver = get_gradle_version_from_wrapper(self.input_dir)
            if gradle_ver is not None:
                logger.info(f"Gradle Version : {'.'.join(map(str, gradle_ver))} (gradle wrapper)")
        elif self.package_manager_name == const.MAVEN:
            maven_ver = get_maven_version_from_wrapper(self.input_dir)
            if maven_ver is not None:
                logger.info(f"Maven Version : {'.'.join(map(str, maven_ver))} (maven wrapper)")

        return major

    def _resolve_wrapper_command(self):
        # Return an absolute path. The wrapper command is passed to subprocess as a list
        # with shell=False, and on Windows CreateProcess cannot resolve a bare '.bat'
        # name, so returning 'gradlew.bat' fails with [WinError 2] on every Windows
        # machine. An absolute path keeps shell=False (no quoting/injection concerns)
        # and is equally valid on POSIX.
        if self.platform == const.WINDOWS:
            return os.path.abspath('gradlew.bat') if os.path.isfile('gradlew.bat') else ''
        if os.path.isfile('gradlew'):
            return os.path.abspath('gradlew')
        return ''

    def _run_command_output(self, cmd):
        return subprocess.check_output(cmd, encoding='utf-8')

    def _run_command(self, cmd):
        return subprocess.run(cmd, capture_output=True, encoding='utf-8')

    def run_plugin(self):
        ret = True

        if self.package_manager_name in (const.GRADLE, const.ANDROID, const.MAVEN):
            java_ver = self._get_java_version()
            if java_ver is False:
                return False

            if self.package_manager_name in (const.GRADLE, const.ANDROID):
                gradle_ver = get_gradle_version_from_wrapper(self.input_dir)

                if gradle_ver is None:
                    logger.info('Gradle wrapper version is not available. Skipping Java version check.')
                else:
                    min_java_ver = 8
                    max_java_ver = None
                    requirement_text = 'Java 8 or higher'

                    if gradle_ver >= (9, 0):
                        min_java_ver = 17
                        requirement_text = 'Java 17 or higher'
                    elif gradle_ver >= (8, 5):
                        min_java_ver = 17
                        max_java_ver = 21
                        requirement_text = 'from Java 17 to Java 21'
                    elif gradle_ver >= (7, 3):
                        min_java_ver = 11
                        max_java_ver = 17
                        requirement_text = 'from Java 11 to Java 17'
                    else:
                        min_java_ver = 8
                        max_java_ver = 11
                        requirement_text = 'from Java 8 to Java 11'

                    if java_ver < min_java_ver or (max_java_ver is not None and java_ver > max_java_ver):
                        self.set_cover_comment(
                            f'Gradle {gradle_ver[0]}.{gradle_ver[1]} requires {requirement_text}. '
                            f'Current Java version is {java_ver}.'
                        )
                        return False

            elif self.package_manager_name == const.MAVEN:
                pom_ver = get_java_version_from_pom(self.input_dir)
                maven_ver = get_maven_version_from_wrapper(self.input_dir)

                min_java_ver = 7
                if maven_ver is not None:
                    if maven_ver >= (4, 0):
                        min_java_ver = 17
                    elif maven_ver >= (3, 9):
                        min_java_ver = 8

                if pom_ver is not None and pom_ver > min_java_ver:
                    min_java_ver = pom_ver

                if java_ver < min_java_ver:
                    self.set_cover_comment(
                        f'Maven requires Java {min_java_ver} or higher. '
                        f'Current Java version is {java_ver}.'
                    )
                    return False

        if self.package_manager_name in (const.GRADLE, const.ANDROID):
            ret = self.run_gradle_task()
        else:
            logger.info(f"This package manager({self.package_manager_name}) skips the step to run plugin.")
        return ret

    def set_cover_comment(self, comment):
        """Log a warning and append the same message to cover_comment."""
        if comment:
            logger.warning(comment)
            if self.cover_comment:
                self.cover_comment += '\n' + comment
            else:
                self.cover_comment = comment

    def append_input_package_list_file(self, input_package_file):
        self.input_package_list_file.append(input_package_file)

    def set_manifest_file(self, manifest_file_name):
        self.manifest_file_name = manifest_file_name

    def set_direct_dependencies(self, direct):
        self.direct_dep = direct

    def set_runtime_config(self, runtime_config):
        if runtime_config is None:
            self.runtime_config = ''
            return

        normalized = str(runtime_config).strip()
        self.runtime_config = normalized

    def parse_direct_dependencies(self):
        pass

    def _run_gradle_plugin_task(self, cmd_gradle):
        if self.package_manager_name == const.ANDROID:
            cmd = [cmd_gradle, f':{self.app_name}:generateLicenseTxt']
            plugin_label = 'android-dependency-scanning'
        elif self.package_manager_name == const.GRADLE:
            cmd = [cmd_gradle, 'generateLicenseReport', '--no-parallel']
            plugin_label = 'gradle-license-report'
        else:
            return True

        logger.info(f"Execute Gradle task: {' '.join(cmd)}")
        try:
            result = self._run_command(cmd)
            if result.returncode != 0:
                failure_output = redact_url_credentials(
                    (result.stderr or result.stdout or '').strip()
                )
                logger.error(f'Cannot run Gradle task {" ".join(cmd)}: {failure_output}')
                failure_comment = summarize_gradle_failure(
                    '\n'.join(part for part in (result.stderr, result.stdout) if part)
                )
                if failure_comment:
                    self.set_cover_comment(failure_comment)
                return False
            if os.path.isfile(self.input_file_name):
                logger.info(f'Generate output with {plugin_label} plugin.')
                self.plugin_auto_run = True
                return True

            logger.warning(f'Generate output with {plugin_label} plugin fails.')
            return False
        except Exception as e:
            logger.error(f'Cannot run Gradle task {" ".join(cmd)}: {e}')
            return False

    def _run_fosslight_all_deps_task(self, cmd_gradle):
        cmd = [cmd_gradle, FOSSLIGHT_ALL_DEPS_TASK]
        logger.info(f"Execute Gradle task: {' '.join(cmd)}")
        try:
            dep_output = self._run_command_output(cmd)
            if dep_output:
                self.parse_dependency_tree(dep_output)
                self.set_direct_dependencies(bool(self.direct_dep_list))
                return True

            self.set_direct_dependencies(False)
            logger.warning(f"Cannot run Gradle task {' '.join(cmd)}")
            return False
        except Exception as e:
            self.set_direct_dependencies(False)
            logger.warning(f"Cannot print 'depends on' information. (cannot run {cmd}: {e})")
            return False

    def run_gradle_task(self):
        ret_task = True
        prev_dir = os.getcwd()
        gradle_file = ''
        gradle_backup = ''
        module_build_gradle = ''
        module_gradle_backup = ''
        os.chdir(self.input_dir)
        try:
            candidates = const.SUPPORT_PACKAGE.get(self.package_manager_name, '')
            if isinstance(candidates, list):
                gradle_file = next((f for f in candidates if os.path.isfile(f)), '')
            else:
                gradle_file = candidates
            if os.path.isfile(gradle_file):
                gradle_backup = f'{gradle_file}_bk'
                shutil.copy(gradle_file, gradle_backup)

                # Inject plugin first (overwrites file with write mode)
                ret_plugin = False
                if self.package_manager_name == const.ANDROID:
                    module_build_gradle = os.path.join(self.app_name, gradle_file)
                    module_gradle_backup = f'{module_build_gradle}_bk'
                    if os.path.isfile(module_build_gradle) and (not os.path.isfile(self.input_file_name)):
                        shutil.copy(module_build_gradle, module_gradle_backup)
                        ret_plugin = self.add_android_plugin_in_gradle(module_build_gradle, gradle_file)
                elif self.package_manager_name == const.GRADLE:
                    if not os.path.isfile(self.input_file_name):
                        ret_plugin = self.add_gradle_plugin_in_gradle(gradle_file)

                cmd_gradle = self._resolve_wrapper_command()
                if not cmd_gradle:
                    ret_task = False
                    self.set_direct_dependencies(False)
                    logger.warning('No gradlew file exists (Skip to find dependencies relationship.).')
                    if not os.path.isfile(self.input_file_name):
                        self.set_cover_comment('No gradlew file exists.')
                    if ret_plugin:
                        if self.package_manager_name == const.ANDROID:
                            logger.warning('Also it cannot run android-dependency-scanning plugin.')
                        else:
                            logger.warning('Also it cannot run gradle-license-report plugin.')

                if ret_task:
                    if not ret_plugin:
                        logger.warning('Skip the Gradle plugin (gradle-license-report or android-dependency-scanning).')

                    ret_alldeps = self.add_allDeps_in_gradle(gradle_file)
                    current_mode, changed_mode = ensure_executable(cmd_gradle)
                    if ret_plugin:
                        ret_task = self._run_gradle_plugin_task(cmd_gradle) and ret_task

                    if ret_alldeps:
                        self._run_fosslight_all_deps_task(cmd_gradle)
                    if changed_mode:
                        change_file_mode(cmd_gradle, current_mode)

            if os.path.isfile(self.input_file_name):
                logger.info(f'Found {self.input_file_name}.')
                self.set_direct_dependencies(bool(self.direct_dep_list))
                ret_task = True
            elif self.package_manager_name == const.GRADLE:
                ret_task = False
        except Exception as e:
            logger.error(f'Unexpected error in run_gradle_task: {e}')
            ret_task = False
        finally:
            if gradle_backup and os.path.isfile(gradle_backup):
                if gradle_file and os.path.isfile(gradle_file):
                    os.remove(gradle_file)
                shutil.move(gradle_backup, gradle_file)

            if module_gradle_backup and os.path.isfile(module_gradle_backup):
                if module_build_gradle and os.path.isfile(module_build_gradle):
                    os.remove(module_build_gradle)
                shutil.move(module_gradle_backup, module_build_gradle)

            os.chdir(prev_dir)

        return ret_task

    def _get_runtime_config_names(self, default_config):
        raw = str(self.runtime_config or '').strip()
        config_names = [item.strip() for item in raw.split(',') if item.strip()]
        return config_names or list(default_config)

    def add_android_plugin_in_gradle(self, module_build_gradle, gradle_file):
        is_kts = gradle_file == 'build.gradle.kts'

        gradle_ver = get_gradle_version_from_wrapper(self.input_dir)
        if gradle_ver and gradle_ver >= (9, 0):   # Gradle 9+
            plugin_version = '2.0.1'
        else:
            plugin_version = '1.0.0'

        if is_kts:
            apply = 'apply(plugin = "org.fosslight")\n'
            plugin_classpath = f'        classpath("org.fosslight:android-dependency-scanning:{plugin_version}")'
        else:
            apply = "apply plugin: 'org.fosslight'\n"
            plugin_classpath = f"        classpath 'org.fosslight:android-dependency-scanning:{plugin_version}'"

        complete_buildscript = (
            "buildscript {\n"
            "    repositories {\n"
            "        mavenCentral()\n"
            "    }\n"
            "    dependencies {\n"
            f"{plugin_classpath}\n"
            "    }\n"
            "}\n"
        )
        try:
            with open(gradle_file, 'r', encoding='utf-8') as f:
                data = f.read()
            if 'buildscript {' in data:
                bs_start = data.index('buildscript {')
                bs_block = data[bs_start:]
                if 'dependencies {' in bs_block:
                    dep_pos = bs_start + bs_block.index('dependencies {') + len('dependencies {')
                    data = data[:dep_pos] + f'\n{plugin_classpath}' + data[dep_pos:]
                else:
                    data = data.replace(
                        'buildscript {',
                        f'buildscript {{\n    dependencies {{\n{plugin_classpath}\n    }}',
                        1
                    )
            else:
                data = complete_buildscript + data
            with open(gradle_file, 'w', encoding='utf-8') as f:
                f.write(data)
        except Exception as e:
            logging.warning(f"Cannot add the buildscript task in build.gradle: {e}")
            return False

        runtime_cfg_block = ''
        if gradle_ver and gradle_ver >= (9, 0):   # Gradle 9+
            runtime_config_name = self.runtime_config or 'releaseRuntimeClasspath'
            runtime_cfg_block = (
                f'licenseTools {{\n'
                f"    runtimeConfigurationName = '{runtime_config_name}'\n"
                f'}}\n'
            ) if not is_kts else (
                f'licenseTools {{\n'
                f'    runtimeConfigurationName = "{runtime_config_name}"\n'
                f'}}\n'
            )

        try:
            with open(module_build_gradle, 'a', encoding='utf-8') as f:
                f.write(f'\n{apply}\n{runtime_cfg_block}\n')
            return True
        except Exception as e:
            logging.warning(f"Cannot add the apply plugin in {module_build_gradle}: {e}")
            return False

    def _resolve_plugin_output_dir(self):
        """Gradle plugin output dir the scanner watches for dependency-license.json.

        The injected jk1 plugin config previously hardcoded outputDir to the
        project's build directory, while -c (output_custom_dir) only changes
        where the scanner looks for the report. When the two differ the plugin
        writes build/reports/license/dependency-license.json but the scanner
        watches custom_dir/reports/license/, so the generated file is never
        detected (plugin_auto_run stays False) and never cleaned up. Point the
        plugin at the watched directory so write and watch always match.
        The watched dir is made absolute: run_gradle_task() runs the plugin
        from inside input_dir, so a relative outputDir would be resolved
        against the project directory again (input_dir doubled) and the
        report would land where the scanner never looks.
        """
        if os.path.isabs(self.input_file_name):
            watched_dir = os.path.dirname(self.input_file_name)
        else:
            watched_dir = os.path.dirname(os.path.join(self.input_dir, self.input_file_name))
        return os.path.abspath(watched_dir).replace(os.sep, '/')

    def add_gradle_plugin_in_gradle(self, gradle_file):
        is_kts = gradle_file == 'build.gradle.kts'

        try:
            with open(gradle_file, 'r', encoding='utf-8') as f:
                data = f.read()

            plugin_declared = 'com.github.jk1.dependency-license-report' in data
            if plugin_declared:
                logger.info('Skip plugin injection because gradle-license-report is already configured.')
                return True

        except Exception as e:
            logger.warning(f"Cannot read {gradle_file}: {e}")
            return False

        gradle_ver = get_gradle_version_from_wrapper(self.input_dir)
        if gradle_ver and gradle_ver >= (9, 0):   # Gradle 9+
            plugin_version = '3.1.4'
        elif gradle_ver and gradle_ver >= (7, 0):    # Gradle 7+
            plugin_version = '2.9'
        else:
            plugin_version = '1.9'

        if is_kts:
            imports = _KTS_LICENSE_REPORT_IMPORTS
            plugin_id_line, license_report_block = _build_kts_license_report_config(
                plugin_version, self._resolve_plugin_output_dir())
        else:
            imports = _GROOVY_LICENSE_REPORT_IMPORTS
            plugin_id_line, license_report_block = _build_groovy_license_report_config(
                plugin_version, self._resolve_plugin_output_dir())

        try:
            data = imports + data

            if not plugin_declared:
                if 'plugins {' in data:
                    plugins_start = data.index('plugins {')
                    brace_count = 0
                    search_pos = plugins_start + len('plugins {')
                    plugins_end = -1

                    for i in range(search_pos, len(data)):
                        if data[i] == '{':
                            brace_count += 1
                        elif data[i] == '}':
                            if brace_count == 0:
                                plugins_end = i
                                break
                            brace_count -= 1

                    if plugins_end > 0:
                        data = data[:plugins_end] + plugin_id_line + data[plugins_end:]
                    else:
                        logger.warning("Could not find closing brace for plugins block")
                        return False
                else:
                    new_plugins_block = f'plugins {{\n{plugin_id_line}}}\n'
                    data = _insert_plugins_block_after_buildscript(data, new_plugins_block)

            data = data + license_report_block

            with open(gradle_file, 'w', encoding='utf-8') as f:
                f.write(data)

            logger.info(f'Injected gradle-license-report plugin (v{plugin_version}) into {gradle_file}.')
            return True

        except Exception as e:
            logger.warning(f"Cannot inject gradle-license-report plugin into {gradle_file}: {e}")
            return False

    def add_allDeps_in_gradle(self, gradle_file):
        default_config = android_config if self.package_manager_name == const.ANDROID else gradle_config
        config = self._get_runtime_config_names(default_config)
        is_kts = gradle_file == 'build.gradle.kts'

        try:
            with open(gradle_file, 'r', encoding='utf-8') as f:
                data = f.read()
            if (
                f'task {FOSSLIGHT_ALL_DEPS_TASK}' in data
                or f'tasks.register("{FOSSLIGHT_ALL_DEPS_TASK}"' in data
                or f"tasks.register('{FOSSLIGHT_ALL_DEPS_TASK}'" in data
            ):
                logger.info(
                    f'Skip injection because {FOSSLIGHT_ALL_DEPS_TASK} task already exists in build.gradle; '
                    'the existing task will be executed.'
                )
                return True
        except Exception as e:
            logger.warning(f"Cannot read {gradle_file}: {e}")
            return False

        allDeps = _build_kts_all_deps_block(config) if is_kts else _build_groovy_all_deps_block(config)

        try:
            with open(gradle_file, 'a', encoding='utf8') as f:
                f.write(f'\n{allDeps}\n')
            logger.info(f'Inject {FOSSLIGHT_ALL_DEPS_TASK} configuration into {gradle_file}.')
            return True
        except Exception as e:
            logger.warning(f"Cannot add the {FOSSLIGHT_ALL_DEPS_TASK} task in build.gradle: {e}")
            return False

    def create_dep_stack(self, dep_line, config):
        packages_in_config = False
        dep_stack = []
        cur_flag = ''
        dep_level = -1
        dep_level_plus = False

        for line in dep_line.split('\n'):
            try:
                if not packages_in_config:
                    filtered = next(filter(lambda c: re.findall(rf'^{c}\s\-', line), config), None)
                    if filtered:
                        packages_in_config = True
                else:
                    if line == '':
                        packages_in_config = False
                    prev_flag = cur_flag
                    prev_dep_level = dep_level
                    dep_level = line.count("|")

                    re_result = re.findall(r'([\+|\\])\-\-\-\s([^\:\s]+\:[^\:\s]+)\:([^\:\s]+)', line)
                    if re_result:
                        cur_flag = re_result[0][0]
                        if (prev_flag == '\\') and (prev_dep_level == dep_level):
                            dep_level_plus = True
                        if dep_level_plus and (prev_flag == '\\') and (prev_dep_level != dep_level):
                            dep_level_plus = False
                        if dep_level_plus:
                            dep_level += 1
                        dep_name = f'{re_result[0][1]}({re_result[0][2]})'
                        dep_stack = dep_stack[:dep_level] + [dep_name]
                        yield dep_stack[:dep_level], dep_name
                    else:
                        cur_flag = ''
            except Exception as e:
                logger.warning(f"Failed to parse dependency tree: {e}")

    def parse_dependency_tree(self, f_name):
        default_config = android_config if self.package_manager_name == const.ANDROID else gradle_config
        config = self._get_runtime_config_names(default_config)

        try:
            for stack, name in self.create_dep_stack(f_name, config):
                self.total_dep_list.append(name)
                if len(stack) == 0:
                    self.direct_dep_list.append(name)
                else:
                    if stack[-1] not in self.relation_tree:
                        self.relation_tree[stack[-1]] = []
                    self.relation_tree[stack[-1]].append(name)
        except Exception as e:
            logger.warning(f'Fail to parse gradle dependency tree:{e}')


def _find_block_end(content, keyword):
    start = content.find(keyword)
    if start == -1:
        return -1

    open_brace_pos = content.find('{', start)
    if open_brace_pos == -1:
        return -1

    brace_depth = 0
    quote_char = None
    escaped = False

    for idx in range(open_brace_pos, len(content)):
        char = content[idx]
        next_char = content[idx + 1] if idx + 1 < len(content) else ''

        if quote_char is not None:
            if escaped:
                escaped = False
            elif char == '\\':
                escaped = True
            elif char == quote_char:
                quote_char = None
            continue

        if char == '/' and next_char == '/':
            while idx < len(content) and content[idx] != '\n':
                idx += 1
            continue

        if char == '/' and next_char == '*':
            idx += 2
            while idx + 1 < len(content) and not (content[idx] == '*' and content[idx + 1] == '/'):
                idx += 1
            continue

        if char in {"'", '"'}:
            quote_char = char
            continue

        if char == '{':
            brace_depth += 1
        elif char == '}':
            brace_depth -= 1
            if brace_depth == 0:
                return idx

    return -1


def _insert_plugins_block_after_buildscript(content, plugin_block):
    if not plugin_block:
        return content

    buildscript_keywords = ['buildscript {', 'buildscript{']
    buildscript_end = -1
    for keyword in buildscript_keywords:
        buildscript_end = _find_block_end(content, keyword)
        if buildscript_end != -1:
            break

    if buildscript_end != -1:
        return content[:buildscript_end + 1] + f'\n{plugin_block}\n' + content[buildscript_end + 1:]

    return plugin_block + '\n' + content


def _escape_gradle_dsl_string(value):
    """Escape a path for use inside a Groovy/Kotlin double-quoted string.

    Both DSLs treat $... in double-quoted strings as interpolation, so a
    project path containing $ (e.g. /work/$workspace) would be evaluated as
    a missing variable and break the generated build file. Escape backslash,
    dollar and double quote, and encode control characters.
    """
    escaped = []
    for ch in str(value):
        if ch == '\\':
            escaped.append('\\\\')
        elif ch == '$':
            escaped.append('\\$')
        elif ch == '"':
            escaped.append('\\"')
        elif ord(ch) < 0x20 or ord(ch) == 0x7f:
            escaped.append(f'\\u{ord(ch):04x}')
        else:
            escaped.append(ch)
    return ''.join(escaped)


def _build_groovy_license_report_config(plugin_version, output_dir):
    escaped_output_dir = _escape_gradle_dsl_string(output_dir)
    plugin_id_line = f'  id "com.github.jk1.dependency-license-report" version "{plugin_version}"\n'
    output_property = 'outputDir' if plugin_version in ('1.9', '2.9') else 'absoluteOutputDir'

    renderer_body = f'''                def outputFile = new File(
                    data.project.licenseReport.{output_property},
                    "dependency-license.json"
                )
                outputFile.parentFile.mkdirs()
                def result = []
                data.allDependencies.each {{ ModuleData module ->
                    def info = multiModuleLicenseInfo(module)
                    def licenses = info.licenses.collect {{ lic ->
                        [name: lic.name, url: lic.url]
                    }}
                    result << [
                        moduleName    : "${{module.group}}:${{module.name}}",
                        moduleVersion : module.version,
                        moduleUrls    : info.moduleUrls,
                        moduleLicenses: licenses
                    ]
                }}

                def json = groovy.json.JsonOutput.prettyPrint(groovy.json.JsonOutput.toJson(result))
                outputFile.text = json'''

    # The jk1 plugin unions parent POM licenses into each module by default
    # (unionParentPomLicenses=true since plugin 2.x). When an artifact declares
    # its own licenses, parent licenses (e.g. org.eclipse.ee4j:project) must not
    # be reported. Only set the flag for plugin versions that support it.
    union_flag_line = ''
    if not plugin_version.startswith('1.'):
        union_flag_line = '    unionParentPomLicenses = false\n'

    license_report_block = (
        '\nlicenseReport {\n'
        "    configurations = ['runtimeClasspath']\n"
        f'    outputDir = "{escaped_output_dir}"\n'
        f'{union_flag_line}'
        '    renderers = [\n'
        '        new ReportRenderer() {\n'
        '            @Override\n'
        '            void render(ProjectData data) {\n'
        f'{renderer_body}\n'
        '            }\n'
        '        }\n'
        '    ]\n'
        '}\n'
    )
    return plugin_id_line, license_report_block


def _build_kts_license_report_config(plugin_version, output_dir):
    escaped_output_dir = _escape_gradle_dsl_string(output_dir)
    plugin_id_line = f'    id("com.github.jk1.dependency-license-report") version "{plugin_version}"\n'
    output_config = f'    outputDir = "{escaped_output_dir}"'
    output_property_access = 'outputDir' if plugin_version in ('1.9', '2.9') else 'absoluteOutputDir'

    custom_renderer_body_kts = f'''                val outputFile = File(
                    data.project.licenseReport.{output_property_access},
                    "dependency-license.json"
                )
                outputFile.parentFile.mkdirs()

                val result = mutableListOf<Map<String, Any>>()

                data.allDependencies.forEach {{ module ->
                    val info = multiModuleLicenseInfo(module)
                    val moduleLicenses = info.licenses.map {{ lic ->
                        mapOf("name" to lic.name, "url" to lic.url)
                    }}

                    result.add(mapOf(
                        "moduleName" to "${{module.group}}:${{module.name}}",
                        "moduleVersion" to module.version,
                        "moduleUrls" to info.moduleUrls,
                        "moduleLicenses" to moduleLicenses
                    ))
                }}

                val json = groovy.json.JsonOutput.prettyPrint(groovy.json.JsonOutput.toJson(result))
                outputFile.writeText(json)'''

    # The jk1 plugin unions parent POM licenses into each module by default
    # (unionParentPomLicenses=true since plugin 2.x). When an artifact declares
    # its own licenses, parent licenses (e.g. org.eclipse.ee4j:project) must not
    # be reported. Only set the flag for plugin versions that support it.
    union_flag_line = ''
    if not plugin_version.startswith('1.'):
        union_flag_line = '    unionParentPomLicenses = false\n'

    license_report_block = (
        '\nlicenseReport {\n'
        '    configurations = arrayOf("runtimeClasspath")\n'
        f'{output_config}\n'
        f'{union_flag_line}'
        '    renderers = arrayOf(\n'
        '        object : ReportRenderer {\n'
        '            override fun render(data: ProjectData) {\n'
        f'{custom_renderer_body_kts}\n'
        '            }\n'
        '        }\n'
        '    )\n'
        '}\n'
    )
    return plugin_id_line, license_report_block


def _build_groovy_all_deps_block(config):
    configuration = ','.join([f'project.configurations.{c}' for c in config])
    return f'''
                    allprojects {{
                        if (!tasks.names.contains("{FOSSLIGHT_ALL_DEPS_TASK}")) {{
                            task {FOSSLIGHT_ALL_DEPS_TASK}(type: DependencyReportTask) {{
                                doFirst{{
                                    try {{
                                        configurations = [{configuration}] as Set }}
                                    catch(UnknownConfigurationException) {{}}
                                }}
                            }}
                        }}
                    }}'''


def _build_kts_all_deps_block(config):
    configuration = '\n'.join([
        f'                try {{ cfgs.add(project.configurations.getByName("{c}")) }} catch (e: Exception) {{}}'
        for c in config
    ])
    return f'''
                    allprojects {{
                        if (!tasks.names.contains("{FOSSLIGHT_ALL_DEPS_TASK}")) {{
                            tasks.register("{FOSSLIGHT_ALL_DEPS_TASK}",
                            org.gradle.api.tasks.diagnostics.DependencyReportTask::class) {{
                                doFirst {{
                                    val cfgs = mutableSetOf<org.gradle.api.artifacts.Configuration>()
                    {configuration}
                                    setConfigurations(cfgs)
                                }}
                            }}
                        }}
                    }}'''


def _normalize_java_major(raw_value):
    text = str(raw_value).strip()
    if text.startswith('1.'):
        parts = text.split('.')
        if len(parts) >= 2:
            try:
                return int(parts[1])
            except ValueError:
                pass

    try:
        return int(text)
    except ValueError:
        try:
            return int(text.split('.')[0])
        except ValueError:
            return None


def _gradle_build_file_name(output):
    match = re.search(r"Build file '([^']+)'", str(output))
    if match:
        return os.path.basename(match.group(1))
    return 'build.gradle'


def _format_project_java_requirement(message, output=''):
    match = re.search(
        r'Java\s+([0-9]+(?:\.[0-9]+)?)\s+required but\s+([0-9]+(?:\.[0-9]+)?)\s+found',
        message,
        re.IGNORECASE,
    )
    if not match:
        return ''
    required = _normalize_java_major(match.group(1))
    current = _normalize_java_major(match.group(2))
    if required is None or current is None:
        return ''
    return (
        f'{_gradle_build_file_name(output)} requires Java {required}. '
        f'Current Java version is {current}.'
    )


def _clean_gradle_failure_message(message):
    message = str(message or '').strip()
    if message.upper().startswith('ERROR:'):
        message = message[6:].strip()
    return message


def _is_generic_gradle_progress(message):
    lower = message.lower()
    return (
        (lower.startswith('task ') and lower.endswith(' failed'))
        or lower.startswith('configure project')
        or lower.startswith('run with --')
    )


def _gradle_what_went_wrong_lines(lines):
    try:
        start = lines.index('* What went wrong:') + 1
    except ValueError:
        return []
    section = []
    for line in lines[start:]:
        if line.startswith('* ') and line.endswith(':'):
            break
        section.append(line)
    return section


def summarize_gradle_failure(output):
    """Return the concrete Gradle error line for logs and Cover Comment."""
    if not output:
        return ''

    lines = [line.strip() for line in str(output).splitlines() if line.strip()]
    section = _gradle_what_went_wrong_lines(lines)
    search_lines = section or lines
    causes = []
    generic = []
    for line in search_lines:
        if not line.startswith('>'):
            continue
        message = _clean_gradle_failure_message(line.lstrip('> '))
        if not message:
            continue
        if _is_generic_gradle_progress(message):
            generic.append(message)
            continue
        causes.append(message)

    ordered = list(reversed(causes)) if section else causes
    for message in ordered:
        formatted = _format_project_java_requirement(message, output)
        if formatted:
            return redact_url_credentials(formatted)
    if ordered:
        return redact_url_credentials(ordered[0])

    if section:
        message = _clean_gradle_failure_message(section[0].lstrip('> '))
        if message and not message.startswith('*'):
            return redact_url_credentials(_format_project_java_requirement(message, output) or message)
    if generic:
        return redact_url_credentials(generic[0])
    for line in lines:
        cleaned = _clean_gradle_failure_message(line)
        lower = cleaned.lower()
        if (
            lower.startswith('*')
            or lower.startswith('failure')
            or lower.startswith('build ')
            or lower.startswith('caused by:')
            or lower.startswith('warning')
        ):
            continue
        if cleaned:
            return redact_url_credentials(cleaned)
    return ''


def get_gradle_version_from_wrapper(input_dir):
    props_path = os.path.join(input_dir, 'gradle', 'wrapper', 'gradle-wrapper.properties')
    if not os.path.isfile(props_path):
        return None
    try:
        with open(props_path, 'r', encoding='utf-8') as f:
            content = f.read()
        m = re.search(r'gradle-(\d+\.\d+(?:\.\d+)?)-', content)
        if m:
            return tuple(int(x) for x in m.group(1).split('.'))
    except Exception:
        pass
    return None


def get_maven_version_from_wrapper(input_dir):
    props_path = os.path.join(input_dir, '.mvn', 'wrapper', 'maven-wrapper.properties')
    if not os.path.isfile(props_path):
        return None
    try:
        with open(props_path, 'r', encoding='utf-8') as f:
            content = f.read()
        m = re.search(r'apache-maven-(\d+\.\d+(?:\.\d+)?)-', content)
        if m:
            return tuple(int(x) for x in m.group(1).split('.'))
    except Exception:
        pass
    return None


def get_java_version_from_pom(input_dir):
    pom_path = os.path.join(input_dir, 'pom.xml')
    if not os.path.isfile(pom_path):
        return None

    try:
        with open(pom_path, 'r', encoding='utf-8') as f:
            content = f.read()

        patterns = [
            r"<maven\.compiler\.release>([^<]+)</maven\.compiler\.release>",
            r"<maven\.compiler\.source>([^<]+)</maven\.compiler\.source>",
            r"<maven\.compiler\.target>([^<]+)</maven\.compiler\.target>",
            r"<java\.version>([^<]+)</java\.version>",
        ]

        candidates = []
        for pattern in patterns:
            match = re.search(pattern, content)
            if not match:
                continue

            raw_value = match.group(1).strip()
            if not raw_value:
                continue

            normalized = _normalize_java_major(raw_value)
            if normalized is not None:
                candidates.append(normalized)

        return max(candidates) if candidates else None

    except Exception:
        return None


def get_url_to_purl(url, pkg_manager, oss_name='', oss_version='', repository_url=''):
    purl_prefix = f'pkg:{pkg_manager}'

    if pkg_manager == 'swift':
        if not oss_name:
            return ''

        cleaned_name = oss_name.strip('/')
        if not cleaned_name:
            return ''

        namespace = ''
        name = cleaned_name
        if '/' in cleaned_name:
            namespace, name = cleaned_name.rsplit('/', 1)

        purl_obj = PackageURL(type='swift', namespace=namespace, name=name, version=oss_version or None)
        return str(purl_obj)

    if pkg_manager == 'carthage':
        if _get_git_host(url) == 'github.com':
            parsed = urlsplit(url)
            if parsed.hostname:
                scp_path = parsed.path
            else:
                # scp-like syntax, e.g. git@github.com:owner/repo.git
                scp_path = url.rsplit('@', 1)[-1].partition(':')[-1]
            parts = scp_path.strip('/').removesuffix('.git').split('/')
            if len(parts) == 2:
                # GitHub repositories use the dedicated github type without the host.
                package_path = '/'.join(_purl_encode_component(part) for part in parts)
                purl = f'pkg:github/{package_path}'
                if oss_version:
                    purl += f'@{_purl_encode_component(oss_version)}'
                return purl
        return _get_carthage_purl(url, oss_version)

    purl = str(url2purl.get_purl(url))
    if not re.match(purl_prefix, purl):
        match = re.match(constant.PKG_PATTERN.get(pkg_manager, 'not_support'), url)
        try:
            if match and (match != ''):
                if pkg_manager == 'maven':
                    purl = f'{purl_prefix}/{match.group(1)}/{match.group(2)}@{match.group(3)}'
                elif pkg_manager == 'pub':
                    purl = f'{purl_prefix}/{match.group(1)}@{match.group(2)}'
                elif pkg_manager == 'cocoapods':
                    match = re.match(r'([^\/]+)\/?([^\/]*)', oss_name)  # ex, GoogleUtilities/NSData+zlib
                    purl = f'{purl_prefix}/{match.group(1)}@{oss_version}'
                    if match.group(2):
                        purl = f'{purl}#{match.group(2)}'
                elif pkg_manager == 'go':
                    purl = f'{purl_prefix}lang/{match.group(1)}@{match.group(2)}'
                elif pkg_manager == 'cargo':
                    purl = f'{purl_prefix}/{oss_name}@{oss_version}'
            elif pkg_manager == 'carthage':
                if oss_version:
                    purl = f'{purl}@{oss_version}'
        except Exception:
            logger.debug('Fail to get purl. So use the link purl({purl}).')
    if pkg_manager == 'maven' and repository_url and purl.startswith('pkg:maven/'):
        parsed_purl = PackageURL.from_string(purl)
        # qualifiers can be None on some packageurl-python versions when the
        # purl has no qualifiers, so default to an empty dict.
        qualifiers = dict(parsed_purl.qualifiers or {})
        qualifiers['repository_url'] = repository_url
        return _purl_with_qualifiers(parsed_purl, qualifiers)
    return _encode_purl_qualifiers(purl)


def _purl_encode_component(value, allow_colon=False):
    """Encode data components per the PURL rule: qualifier values may keep ':'."""
    if value is None:
        return ''
    safe = '.-_~:' if allow_colon else '.-_~'
    return quote(str(value), safe=safe)


def _purl_with_qualifiers(package_url, qualifiers):
    """Serialize qualifiers once, independent of packageurl-python's version."""
    purl = str(PackageURL(
        type=package_url.type,
        namespace=package_url.namespace,
        name=package_url.name,
        version=package_url.version,
        subpath=package_url.subpath,
    ))
    if not qualifiers:
        return purl

    encoded_qualifiers = '&'.join(
        f'{key}={_purl_encode_component(value, allow_colon=True)}'
        for key, value in sorted(qualifiers.items())
    )
    path, separator, subpath = purl.partition('#')
    result = f'{path}?{encoded_qualifiers}'
    if separator:
        result += f'#{subpath}'
    return result


def _get_git_host(url):
    """Return the host of an HTTPS or scp-like Git URL, '' if neither."""
    if not url:
        return ''
    parsed = urlsplit(url)
    if parsed.scheme and parsed.hostname:
        return parsed.hostname.lower()
    # scp-like syntax, e.g. git@github.com:owner/repo.git
    scp_url = url.rsplit('@', 1)
    if len(scp_url) == 2 and ':' in scp_url[1]:
        host = scp_url[1].split(':', 1)[0].strip('/')
        return host.lower()
    return ''


def _get_carthage_purl(url, version=''):
    """Build a git PURL from a Carthage repository URL."""
    parsed = urlsplit(url)
    if parsed.scheme and parsed.netloc:
        host = parsed.netloc.rsplit('@', 1)[-1]
        path = parsed.path.strip('/')
        segments = [unquote(segment) for segment in path.split('/') if segment]
    else:
        # Support Git's scp-like SSH syntax, e.g. git@github.com:owner/repo.git.
        scp_url = url.rsplit('@', 1)
        if len(scp_url) != 2 or ':' not in scp_url[1]:
            return ''
        host, path = scp_url[1].split(':', 1)
        path = path.strip('/')
        segments = [segment for segment in path.split('/') if segment]
    if segments and segments[-1].endswith('.git'):
        segments[-1] = segments[-1][:-4]
    if not host or not segments:
        return ''

    git_path = '/'.join(_purl_encode_component(segment) for segment in [host, *segments])
    purl = f'pkg:git/{git_path}'
    if version:
        purl += f'@{_purl_encode_component(version)}'
    return purl


def _encode_purl_qualifiers(purl):
    """Percent-encode qualifier values while preserving PURL separators and colons."""
    if not purl or '?' not in purl:
        return purl

    try:
        parsed_purl = PackageURL.from_string(purl)
    except Exception:
        parsed_purl = None

    if parsed_purl is not None:
        return _purl_with_qualifiers(parsed_purl, dict(parsed_purl.qualifiers or {}))

    path, query = purl.split('?', 1)
    query, separator, subpath = query.partition('#')
    encoded_qualifiers = []
    for qualifier in query.split('&'):
        if '=' not in qualifier:
            encoded_qualifiers.append(qualifier)
            continue
        key, value = qualifier.split('=', 1)
        encoded_value = _purl_encode_component(value, allow_colon=True)
        encoded_qualifiers.append(f'{key}={encoded_value}')

    result = f'{path}?{"&".join(encoded_qualifiers)}'
    if separator:
        result += f'#{subpath}'
    return result


def connect_github(github_token):
    if len(github_token) > 0:
        g = Github(github_token)
    else:
        g = Github()

    return g


def get_github_license(g, github_repo):
    license_name = ''

    try:
        repository = g.get_repo(github_repo)
    except Exception:
        logger.info("It cannot find the license name. Please use '-t' option with github token.")
        logger.info("{0}{1}".format("refer:https://docs.github.com/en/github/authenticating-to-github/",
                    "keeping-your-account-and-data-secure/creating-a-personal-access-token"))
        repository = ''

    if repository != '':
        try:
            license_name = repository.get_license().license.spdx_id
            if license_name == "" or license_name == "NOASSERTION":
                try:
                    license_txt_data = base64.b64decode(repository.get_license().content).decode('utf-8')
                    license_name = check_license_name(license_txt_data)
                except Exception:
                    logger.info("Cannot find the license name with askalono.")
        except Exception:
            logger.info("Cannot find the license name with github api.")

    return license_name


def check_license_name(license_txt, is_filepath=False):
    license_name = ''
    if is_filepath:
        with open(license_txt, 'r', encoding='utf-8') as f:
            license_content = f.read()
    else:
        license_content = license_txt

    detect_askalono = identify(license_content)
    if detect_askalono.score > ASKALONO_THRESHOLD:
        license_name = detect_askalono.name
    return license_name


def ensure_executable(filepath):
    if not os.path.exists(filepath):
        logger.debug(f"The file{filepath} does not exist.")
        return '', False

    current_mode = os.stat(filepath).st_mode
    executable_bits = stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH

    if os.access(filepath, os.X_OK):
        return current_mode, False

    new_mode = current_mode | executable_bits
    os.chmod(filepath, new_mode)
    return current_mode, True


def change_file_mode(filepath, mode=''):
    if not os.path.exists(filepath):
        logger.debug(f"The file{filepath} does not exist.")
        return ''

    current_mode = os.stat(filepath).st_mode
    new_mode = current_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH if not mode else mode
    if current_mode != new_mode:
        os.chmod(filepath, new_mode)
    return current_mode


def deduplicate_dep_items(dep_items):
    if not dep_items:
        return dep_items

    unique_items = []
    seen = set()

    for item in dep_items:
        oss_metadata = tuple(
            (oss.name, oss.version, tuple(oss.license), oss.download_location, oss.homepage,
             oss.copyright, oss.exclude, oss.comment,
             tuple(sorted((getattr(oss, "license_texts", None) or {}).items())))
            for oss in (getattr(item, "oss_items", None) or [])
        )

        depends_on = None
        if getattr(item, "depends_on", None):
            depends_on = tuple(sorted(item.depends_on))

        key = (getattr(item, "purl", None), oss_metadata, depends_on,
               getattr(item, "source_name_or_path", None), getattr(item, "exclude", False))
        if key in seen:
            continue
        seen.add(key)
        unique_items.append(item)

    return unique_items


def get_gradle_cmd():
    cmd_gradle = ''
    current_mode = ''
    changed_mode = False
    # Absolute path: the command is run through subprocess with shell=False, and
    # on Windows CreateProcess cannot resolve a bare '.bat' name ([WinError 2]).
    if platform.system() == const.WINDOWS:
        if os.path.isfile("gradlew.bat"):
            cmd_gradle = os.path.abspath("gradlew.bat")
    else:
        if os.path.isfile("gradlew"):
            cmd_gradle = os.path.abspath("gradlew")
            current_mode, changed_mode = ensure_executable(cmd_gradle)
    return cmd_gradle, current_mode, changed_mode


def collect_gradle_download_urls(input_dir, package_manager_name, app_name=None):
    download_url_map = {}
    cmd_gradle, current_mode, changed_mode = get_gradle_cmd()
    if not cmd_gradle:
        return download_url_map
    try:
        if app_name:
            cmd = [cmd_gradle, f':{app_name}:dependencies', '--refresh-dependencies', '--debug']
        else:
            cmd = [cmd_gradle, 'dependencies', '--debug']
        proc = subprocess.run(cmd, capture_output=True, text=True, cwd=input_dir, timeout=600)
        if proc.returncode == 0:
            download_url_map = parse_gradle_download_lines(proc.stdout, package_manager_name)
        else:
            logger.debug(f"[{package_manager_name}] Command '{cmd}' failed (rc={proc.returncode})")
    except subprocess.TimeoutExpired:
        logger.warning(f"[{package_manager_name}] Gradle dependencies command timed out")
    finally:
        if changed_mode and current_mode and os.path.exists(cmd_gradle):
            change_file_mode(cmd_gradle, current_mode)

    return download_url_map


def parse_gradle_download_lines(stdout_text, package_manager_name=''):
    download_url_map = {}
    for raw in stdout_text.splitlines():
        line = raw.strip()
        try:
            if "Download " not in line and "Metadata of " not in line:
                continue
            m = re.search(r'(?:Download|Metadata of) (https?://\S+)', line)
            if not m:
                continue
            url = m.group(1)
            url = url.rstrip("'\")>,")
            m2 = re.match(r'([^-]+)-([0-9][^-]*?)(?:-sources)?\.(?:jar|pom|aar)', url.split('/')[-1])
            if not m2:
                continue
            artifactid = m2.group(1)
            version = m2.group(2)

            parts = url.split('/')
            art_idx = None
            for i, p in enumerate(parts):
                if p == artifactid and i + 1 < len(parts) and parts[i + 1] == version:
                    art_idx = i
                    break
            if art_idx is None or art_idx < 4:
                continue

            common_roots = ['com', 'org', 'io', 'net', 'edu', 'gov']
            group_start_idx = None
            for i in range(3, art_idx):
                if parts[i] in common_roots:
                    group_start_idx = i
                    break

            if group_start_idx is None:
                repo_keywords = [
                    'maven2', 'maven', 'repository', 'nexus', 'content',
                    'groups', 'public', 'releases', 'snapshots'
                ]
                group_parts = []
                for i in range(art_idx - 1, 2, -1):
                    part = parts[i]
                    if part.lower() in repo_keywords:
                        break
                    if part and re.match(r'^[a-z][a-z0-9\-]*$', part.lower()):
                        group_parts.insert(0, part)
                    else:
                        break
                if not group_parts:
                    continue
                groupid = '.'.join(group_parts)
            else:
                group_parts = parts[group_start_idx:art_idx]
                groupid = '.'.join(group_parts)

            key = f"{groupid}:{artifactid}:{version}"
            if '.pom' in url.split('/')[-1]:
                extension = '.aar' if package_manager_name == const.ANDROID else '.jar'
                url = url.replace('.pom', extension)
            tail = url.split('/')[-1]
            if '-sources.jar' in tail:
                download_url_map[key] = url
            elif key not in download_url_map or '-sources.jar' not in download_url_map[key]:
                if '.jar' in tail or '.aar' in tail:
                    download_url_map[key] = url
        except Exception as e:
            logger.debug(f"Failed to parse gradle URL: {url} ({e})")
            continue

    return download_url_map


def get_download_location(download_url_map, group_id, artifact_id, version, mvnrepo_url):
    actual_key = f"{group_id}:{artifact_id}:{version}"
    actual_url = download_url_map.get(actual_key) if download_url_map else None
    if actual_url:
        if any(host in actual_url for host in ("repo1.maven.org", "repo.maven.apache.org")):
            return f"{mvnrepo_url}{group_id}/{artifact_id}/{version}"
        if not any(host in actual_url for host in (
                "maven.google.com", "dl.google.com/android/maven2", "dl.google.com/dl/android/maven2")):
            return actual_url
    return get_google_maven_url(mvnrepo_url, group_id, artifact_id, version)


def get_google_maven_url(mvnrepo_url, group_id, artifact_id, version):
    group_path = group_id.replace('.', '/')
    pom_url = (f"https://dl.google.com/dl/android/maven2"
               f"/{group_path}/{artifact_id}/{version}/{artifact_id}-{version}.pom")
    try:
        resp = requests.head(pom_url, timeout=5, allow_redirects=True)
        if resp.status_code == 200:
            return f"https://maven.google.com/web/index.html#{group_id}:{artifact_id}:{version}"
    except Exception:
        logger.debug(f"Failed to check Google Maven URL: {pom_url}")
    return f"{mvnrepo_url}{group_id}/{artifact_id}/{version}"
