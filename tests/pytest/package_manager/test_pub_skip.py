#!/usr/bin/env python
# -*- coding: utf-8 -*-
# Copyright (c) 2026 LG Electronics Inc.
# SPDX-License-Identifier: Apache-2.0

from types import SimpleNamespace

import pytest
import yaml

from fosslight_dependency.package_manager.Pub import Pub


@pytest.mark.parametrize('use_override_file', [False, True])
def test_skip_removes_ssh_git_overrides_and_restores_manifests(tmp_path, monkeypatch, use_override_file):
    manifest = {
        'name': 'example',
        'dependencies': {
            'public_package': '^1.0.0',
            'private_direct': {'git': {'url': 'ssh://git@example.com/private.git'}},
            'private_overridden': '^1.0.0',
        },
        'dependency_overrides': {} if use_override_file else {
            'private_overridden': {'git': {'url': 'ssh://git@example.com/override.git'}},
        },
    }
    manifest_path = tmp_path / 'pubspec.yaml'
    manifest_path.write_text(yaml.safe_dump(manifest, sort_keys=False), encoding='utf-8')
    override_path = tmp_path / 'pubspec_overrides.yaml'
    if use_override_file:
        override_path.write_text(yaml.safe_dump({
            'dependency_overrides': {
                'private_overridden': {'git': {'url': 'ssh://git@example.com/override.git'}},
            },
        }, sort_keys=False), encoding='utf-8')

    observed = {}

    def fake_pub_get(*_args, **_kwargs):
        observed['manifest'] = yaml.safe_load(manifest_path.read_text(encoding='utf-8'))
        observed['overrides'] = yaml.safe_load(override_path.read_text(encoding='utf-8')) if override_path.exists() else {}
        return SimpleNamespace(returncode=0, stderr='')

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr('fosslight_dependency.package_manager.Pub.subprocess.run', fake_pub_get)
    manager = Pub(str(tmp_path), str(tmp_path))
    try:
        success, skipped = manager._pub_get_with_skip()
        assert success
        assert skipped == [
            'private_direct (SSH Git; credentials not supplied)',
            'private_overridden (SSH Git; credentials not supplied)',
        ]
        assert list(observed['manifest']['dependencies']) == ['public_package']
        active_overrides = observed['overrides'].get('dependency_overrides', observed['manifest']['dependency_overrides'])
        assert active_overrides == {}
    finally:
        manager.restore_cwd()

    assert yaml.safe_load(manifest_path.read_text(encoding='utf-8')) == manifest
    assert override_path.exists() is use_override_file
    if use_override_file:
        assert yaml.safe_load(override_path.read_text(encoding='utf-8')) == {
            'dependency_overrides': {
                'private_overridden': {'git': {'url': 'ssh://git@example.com/override.git'}},
            },
        }
