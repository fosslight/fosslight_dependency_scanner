#!/usr/bin/env python
# -*- coding: utf-8 -*-
# Copyright (c) 2026 LG Electronics Inc.
# SPDX-License-Identifier: Apache-2.0
import pytest

from fosslight_dependency.package_manager.Pnpm import Pnpm


def _pnpm(tmp_path):
    pnpm = Pnpm(str(tmp_path), str(tmp_path))
    pnpm.optional_identities = {('opt', '1.0.0')}
    pnpm.direct_dep_list = ['opt']
    return pnpm


def _oss(pnpm, name, version):
    return pnpm.dep_item_by_identity[(name, version)].oss_items[0]


@pytest.mark.ubuntu
def test_appends_not_installed_without_replacing_comment(tmp_path):
    pnpm = _pnpm(tmp_path)
    pnpm.extract_dependencies({
        'opt': {
            'name': 'opt',
            'version': '1.0.0',
            'dependencies': {
                'child': {'name': 'child', 'version': '2.0.0'},
            },
        },
        'local-pkg': {
            'version': 'file:../local',
            'dependencies': {
                'under-file': {'name': 'under-file', 'version': '3.0.0'},
            },
        },
    }, {})
    pnpm._mark_uninstalled_packages()

    opt = _oss(pnpm, 'opt', '1.0.0')
    child = _oss(pnpm, 'child', '2.0.0')
    local = _oss(pnpm, 'local-pkg', '')
    under_file = _oss(pnpm, 'under-file', '3.0.0')

    assert opt.comment == 'direct / Not Installed'
    assert opt.exclude is True
    assert child.comment == 'transitive / Not Installed'
    assert child.exclude is True
    assert local.exclude is False
    assert 'Not Installed' not in local.comment
    assert under_file.exclude is False
    assert 'Not Installed' not in under_file.comment


@pytest.mark.ubuntu
def test_installed_path_is_not_marked_and_direct_still_promotes(tmp_path):
    installed = tmp_path / 'opt'
    installed.mkdir()
    pnpm = _pnpm(tmp_path)
    pnpm.direct_dep_list = []
    pnpm.extract_dependencies({'opt': {'name': 'opt', 'version': '1.0.0'}}, {})
    pnpm.direct_dep_list = ['opt']
    pnpm.extract_dependencies({
        'opt': {'name': 'opt', 'version': '1.0.0', 'path': str(installed)},
    }, {})
    pnpm._mark_uninstalled_packages()

    opt = _oss(pnpm, 'opt', '1.0.0')
    assert opt.comment == 'direct'
    assert opt.exclude is False
