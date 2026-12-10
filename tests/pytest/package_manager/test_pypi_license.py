#!/usr/bin/env python
# -*- coding: utf-8 -*-
# Copyright (c) 2021 LG Electronics Inc.
# SPDX-License-Identifier: Apache-2.0
import shutil

import pytest
from fosslight_dependency.dependency_item import DependencyItem
from fosslight_dependency.package_manager.Pypi import Pypi, display_pypi_license
from fosslight_util.oss_item import OssItem

pytestmark = pytest.mark.ubuntu


def test_license_expression_is_shown_alone():
    metadata = {
        'license_expression': 'MIT OR Apache-2.0',
        'license': 'see license file',
        'classifier': ['License :: OSI Approved :: MIT License'],
        'license_file': ['LICENSE'],
    }
    assert display_pypi_license(metadata) == 'MIT OR Apache-2.0'


def test_classifiers_and_legacy_license_are_combined():
    metadata = {
        'license': 'MIT',
        'classifier': [
            'License :: OSI Approved :: MIT License',
            'License :: OSI Approved :: Apache Software License',
            'Programming Language :: Python',
        ],
    }
    assert display_pypi_license(metadata) == (
        'MIT License, Apache Software License (MIT)'
    )


def test_osi_approved_classifier_is_kept():
    metadata = {'classifier': ['License :: OSI Approved']}
    assert display_pypi_license(metadata) == 'OSI Approved'


def test_legacy_license_uses_first_line_only():
    metadata = {
        'license': 'MIT\n\nPermission is hereby granted, free of charge',
    }
    assert display_pypi_license(metadata) == 'MIT'


def test_newline_split_follows_warehouse():
    assert display_pypi_license({'license': 'MIT\r\nCopyright'}) == 'MIT\r'
    assert display_pypi_license({'license': 'MIT\rCopyright'}) == 'MIT\rCopyright'


def test_combined_license_stays_one_report_value():
    text = display_pypi_license({
        'license': 'Apache License, Version 2.0\nrest',
        'classifier': [
            'License :: OSI Approved :: MIT License',
            'License :: OSI Approved :: Apache Software License',
        ],
    })
    oss = OssItem()
    oss.license = [text] if text else ''
    dep = DependencyItem()
    dep.oss_items.append(oss)

    assert dep.get_print_array()[0][3] == (
        'MIT License, Apache Software License (Apache License, Version 2.0)'
    )


def test_legacy_license_without_newline_is_truncated_at_100():
    assert display_pypi_license({'license': 'A' * 101}) == ('A' * 100) + '...'
    assert display_pypi_license({'license': 'A' * 100}) == 'A' * 100


def test_long_first_line_after_newline_is_kept():
    assert display_pypi_license({'license': ('A' * 101) + '\nMIT'}) == 'A' * 101
    assert display_pypi_license({'license': ('A' * 101) + '\n'}) == 'A' * 101


def test_missing_license_metadata_is_empty():
    assert display_pypi_license({'license_file': ['LICENSE']}) == ''
    assert display_pypi_license({'license_expression': 'UNKNOWN', 'license': 'UNKNOWN'}) == ''


def test_uv_metadata_keeps_multiline_license_for_display():
    scanner = Pypi('.', '.', '', '')
    try:
        resolved = scanner._resolve_uv_license_metadata({
            'license': 'BSD\n\nRedistribution and use in source and binary forms',
            'classifiers': ['License :: OSI Approved :: BSD License'],
        })
    finally:
        shutil.rmtree(scanner.venv_tmp_dir, ignore_errors=True)

    assert resolved['license'].startswith('BSD\n')
    assert display_pypi_license({
        'license': resolved['license'],
        'classifier': resolved['classifier'],
    }) == 'BSD License (BSD)'
