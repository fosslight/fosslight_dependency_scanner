#!/usr/bin/env python
# -*- coding: utf-8 -*-
# Copyright (c) 2026 LG Electronics Inc.
# SPDX-License-Identifier: Apache-2.0

from contextlib import contextmanager

import pytest
import yaml

from fosslight_dependency._gitiles_auth import gitiles_credentials
from fosslight_dependency._gitiles_pub import gitiles_pub_dependencies


@contextmanager
def mock_gitiles_archives(monkeypatch):
    def download(url, destination, _credentials):
        if 'wrapper-repo' in url:
            package = {
                'name': 'wrapper',
                'dependencies': {
                    'foo': {'git': {'url': 'ssh://wall.lge.com/foo.git', 'ref': 'incompatible'}},
                },
            }
        else:
            package = {'name': 'foo', 'version': '1.0.0'}
        (destination / 'pubspec.yaml').write_text(yaml.safe_dump(package), encoding='utf-8')

    monkeypatch.setattr('fosslight_dependency._gitiles_pub._download_archive', download)
    token = gitiles_credentials.set(('wall.lge.com', 'user', 'key'))
    try:
        yield
    finally:
        gitiles_credentials.reset(token)


def write_manifest(root, manifest):
    (root / 'pubspec.yaml').write_text(yaml.safe_dump(manifest, sort_keys=False), encoding='utf-8')


def test_transitive_git_ref_conflict_is_not_hidden_by_root_dependency(tmp_path, monkeypatch):
    write_manifest(tmp_path, {
        'name': 'app',
        'dependencies': {
            'foo': {'git': {'url': 'ssh://wall.lge.com/foo.git', 'ref': 'stable'}},
            'wrapper': {'git': {'url': 'ssh://wall.lge.com/wrapper-repo.git', 'ref': 'main'}},
        },
    })

    with mock_gitiles_archives(monkeypatch), pytest.raises(ValueError, match='Conflicting Gitiles references for package: foo'):
        with gitiles_pub_dependencies(str(tmp_path)):
            pytest.fail('Conflicting root and transitive refs should be rejected')


def test_explicit_empty_override_file_does_not_inherit_manifest_overrides(tmp_path, monkeypatch):
    write_manifest(tmp_path, {
        'name': 'app',
        'dependencies': {
            'foo': {'git': {'url': 'ssh://wall.lge.com/foo.git', 'ref': 'stable'}},
            'wrapper': {'git': {'url': 'ssh://wall.lge.com/wrapper-repo.git', 'ref': 'main'}},
        },
        'dependency_overrides': {
            'foo': {'git': {'url': 'ssh://wall.lge.com/foo.git', 'ref': 'stable'}},
        },
    })
    (tmp_path / 'pubspec_overrides.yaml').write_text('dependency_overrides: {}\n', encoding='utf-8')

    with mock_gitiles_archives(monkeypatch), pytest.raises(ValueError, match='Conflicting Gitiles references for package: foo'):
        with gitiles_pub_dependencies(str(tmp_path)):
            pytest.fail('The empty override file should supersede manifest overrides')


def test_explicit_git_override_wins_over_transitive_specification(tmp_path, monkeypatch):
    write_manifest(tmp_path, {
        'name': 'app',
        'dependencies': {
            'foo': {'git': {'url': 'ssh://wall.lge.com/foo.git', 'ref': 'stable'}},
            'wrapper': {'git': {'url': 'ssh://wall.lge.com/wrapper-repo.git', 'ref': 'main'}},
        },
        'dependency_overrides': {
            'foo': {'git': {'url': 'ssh://wall.lge.com/foo.git', 'ref': 'stable'}},
        },
    })

    with mock_gitiles_archives(monkeypatch):
        with gitiles_pub_dependencies(str(tmp_path)) as packages:
            assert packages['foo']['ref'] == 'stable'
