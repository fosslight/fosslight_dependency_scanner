#!/usr/bin/env python
# -*- coding: utf-8 -*-
# Copyright (c) 2026 LG Electronics Inc.
# SPDX-License-Identifier: Apache-2.0
import json
from unittest.mock import patch

import pytest

from fosslight_dependency.dependency_item import change_dependson_to_purl
from fosslight_dependency.package_manager.Pnpm import Pnpm


@pytest.mark.parametrize('metadata, expected_name', [
    ({'from': 'strip-ansi'}, 'strip-ansi'),
    ({'from': 'strip-ansi@6.0.1'}, 'strip-ansi'),
    ({'from': '@scope/runtime'}, '@scope/runtime'),
    ({'from': '@scope/runtime@1.9.0'}, '@scope/runtime'),
    ({'name': '@scope/runtime', 'from': 'other@1.9.0'}, '@scope/runtime'),
    ({}, 'alias-name'),
])
def test_resolve_registry_identity(tmp_path, metadata, expected_name):
    pnpm = Pnpm(str(tmp_path), str(tmp_path))
    assert pnpm._resolve_dependency(
        'alias-name', dict(metadata, version='1.9.0'), str(tmp_path)
    ) == (expected_name, '1.9.0')


@pytest.mark.parametrize('reference', ['file:../local', 'link:../local'])
def test_local_identity_uses_package_json(tmp_path, reference):
    package_dir = tmp_path / 'local'
    package_dir.mkdir()
    (package_dir / 'package.json').write_text(
        json.dumps({'name': '@scope/local', 'version': '2.0.0'}), encoding='utf8')
    pnpm = Pnpm(str(tmp_path), str(tmp_path))
    assert pnpm._resolve_dependency('alias-name', {
        'version': reference, 'path': str(package_dir), 'from': 'wrong@1.0.0',
    }, str(tmp_path)) == ('@scope/local', '2.0.0')


@pytest.mark.parametrize('from_value', ['strip-ansi', 'strip-ansi@6.0.1'])
@pytest.mark.parametrize('alias_first', [False, True])
def test_alias_metadata_and_dependency_edges(tmp_path, from_value, alias_first):
    pnpm = Pnpm(str(tmp_path), str(tmp_path))
    pnpm.direct_dep_list = ['strip-ansi-cjs']
    license_output = {'MIT': [{'name': 'strip-ansi', 'versions': ['6.0.1']}]}
    with patch('fosslight_dependency.package_manager.Pnpm.subprocess.check_output',
               return_value=json.dumps(license_output)):
        pnpm.license_by_identity = pnpm._get_pnpm_license_map()

    child = {'from': from_value, 'version': '6.0.1', 'license': 'Unknown'}
    parent = {'parent': {'version': '1.0.0', 'dependencies': {
        'strip-ansi-cjs': child, 'second-alias': dict(child),
    }}}
    real = {'strip-ansi': {'from': 'strip-ansi', 'version': '6.0.1'}}
    dependencies = dict([*parent.items(), *real.items()] if alias_first else [*real.items(), *parent.items()])
    items, purls = pnpm.extract_dependencies(dependencies, {})
    change_dependson_to_purl(purls, items)

    assert len(items) == 2
    target = next(item for item in items if item.purl == 'pkg:npm/strip-ansi@6.0.1')
    oss = target.oss_items[0]
    assert oss.name == 'npm:strip-ansi'
    assert oss.license == ['MIT']
    assert oss.homepage == 'https://www.npmjs.com/package/strip-ansi'
    assert oss.download_location == 'https://www.npmjs.com/package/strip-ansi/v/6.0.1'
    assert oss.comment == 'direct'
    assert next(item for item in items if item.purl == 'pkg:npm/parent@1.0.0').depends_on == [target.purl]


def test_alias_repository_is_preserved(tmp_path):
    pnpm = Pnpm(str(tmp_path), str(tmp_path))
    items, _ = pnpm.extract_dependencies({'alias-name': {
        'from': '@scope/runtime@1.9.0', 'version': '1.9.0',
        'repository': 'git+https://example.com/runtime.git',
    }}, {})
    assert items[0].purl == 'pkg:npm/%40scope/runtime@1.9.0'
    assert items[0].oss_items[0].download_location == 'https://example.com/runtime'


@pytest.mark.parametrize('name', ['runtime', '@scope/runtime'])
@pytest.mark.parametrize('license_value', [None, 'Unknown'])
def test_versioned_from_license_fallback(tmp_path, name, license_value):
    pnpm = Pnpm(str(tmp_path), str(tmp_path))
    pnpm.license_by_identity = {(name, '1.9.0'): 'MIT'}
    items, _ = pnpm.extract_dependencies({'alias-name': {
        'from': f'{name}@1.9.0', 'version': '1.9.0', 'license': license_value,
    }}, {})
    assert items[0].oss_items[0].license == ['MIT']


@pytest.mark.parametrize('version_fields', [
    {'version': '7.0.0'},
    {'versions': [], 'version': '7.0.0'},
    {'versions': ['7.0.0']},
    {'versions': ['7.0.0'], 'version': '6.0.0'},
    {},
])
def test_license_map_version_formats(tmp_path, version_fields):
    pnpm = Pnpm(str(tmp_path), str(tmp_path))
    output = {'MIT': [dict(name='is-number', **version_fields)]}
    with patch('fosslight_dependency.package_manager.Pnpm.subprocess.check_output',
               return_value=json.dumps(output)):
        licenses = pnpm._get_pnpm_license_map()
    expected = {('is-number', '7.0.0'): 'MIT'} if version_fields else {}
    assert licenses == expected


def test_registry_alias_matching_workspace_name_is_retained(tmp_path):
    pnpm = Pnpm(str(tmp_path), str(tmp_path))
    pnpm.project_name_list = ['is-number']
    pnpm.direct_dep_list = ['alias-num']
    items, purls = pnpm.extract_dependencies({'parent': {
        'version': '1.0.0', 'dependencies': {
            'alias-num': {'from': 'is-number@7.0.0', 'version': '7.0.0'},
        },
    }}, {})
    change_dependson_to_purl(purls, items)
    assert len(items) == 2
    assert items[0].depends_on == ['pkg:npm/is-number@7.0.0']
    assert items[1].purl == 'pkg:npm/is-number@7.0.0'
    assert items[1].oss_items[0].comment == 'direct'


def test_uninstalled_optional_chain_is_marked(tmp_path):
    installed = tmp_path / 'installed'
    installed.mkdir()
    pnpm = Pnpm(str(tmp_path), str(tmp_path))
    pnpm.optional_identities = {
        ('@unrs/resolver-binding-wasm32-wasi', '1.11.1'),
        ('@unrs/resolver-binding-linux-x64-gnu', '1.11.1'),
    }
    items, _ = pnpm.extract_dependencies({'unrs-resolver': {
        'version': '1.11.1', 'path': str(installed), 'license': 'MIT',
        'dependencies': {
            '@unrs/resolver-binding-wasm32-wasi': {
                'version': '1.11.1', 'license': 'Unknown',
                'dependencies': {'@napi-rs/wasm-runtime': {
                    'version': '0.2.12',
                    'dependencies': {'@emnapi/runtime': {
                        'version': '1.9.0', 'license': 'Unknown',
                    }},
                }},
            },
            '@unrs/resolver-binding-linux-x64-gnu': {
                'version': '1.11.1', 'path': str(installed), 'license': 'MIT',
            },
        },
    }}, {})
    by_purl = {item.purl: item.oss_items[0] for item in items}
    resolver = by_purl['pkg:npm/unrs-resolver@1.11.1']
    assert resolver.comment == 'transitive'
    assert resolver.license == ['MIT']
    assert resolver.exclude is False
    wasm = by_purl['pkg:npm/%40unrs/resolver-binding-wasm32-wasi@1.11.1']
    assert wasm.comment == 'transitive / Not Installed'
    assert wasm.license == ['Unknown']
    assert wasm.exclude is True
    napi = by_purl['pkg:npm/%40napi-rs/wasm-runtime@0.2.12']
    assert napi.comment == 'transitive / Not Installed'
    assert napi.exclude is True
    emnapi = by_purl['pkg:npm/%40emnapi/runtime@1.9.0']
    assert emnapi.comment == 'transitive / Not Installed'
    assert emnapi.license == ['Unknown']
    assert emnapi.exclude is True
    emnapi_row = next(item for item in items if item.purl == 'pkg:npm/%40emnapi/runtime@1.9.0')
    assert emnapi_row.get_print_array()[0][7] == 'Exclude'
    linux = by_purl['pkg:npm/%40unrs/resolver-binding-linux-x64-gnu@1.11.1']
    assert linux.comment == 'transitive'
    assert linux.license == ['MIT']
    assert linux.exclude is False


def test_installed_identity_and_direct_optional_comment(tmp_path):
    pnpm = Pnpm(str(tmp_path), str(tmp_path))
    pnpm.optional_identities = {('@emnapi/runtime', '1.9.0')}
    pnpm.license_by_identity = {('@emnapi/runtime', '1.9.0'): 'MIT'}
    pnpm.direct_dep_list = ['@emnapi/runtime']
    items, _ = pnpm.extract_dependencies({'@emnapi/runtime': {
        'version': '1.9.0', 'license': 'Unknown',
    }}, {})
    assert items[0].oss_items[0].comment == 'direct'
    assert items[0].oss_items[0].license == ['MIT']
    assert items[0].oss_items[0].exclude is False

    skipped = Pnpm(str(tmp_path), str(tmp_path))
    skipped.optional_identities = {('@emnapi/runtime', '1.9.0')}
    skipped.direct_dep_list = ['@emnapi/runtime']
    items, _ = skipped.extract_dependencies({'@emnapi/runtime': {
        'version': '1.9.0', 'license': 'Unknown',
    }}, {})
    assert items[0].oss_items[0].comment == 'direct / Not Installed'
    assert items[0].oss_items[0].exclude is True
    assert items[0].get_print_array()[0][7] == 'Exclude'
    installed = tmp_path / 'runtime'
    installed.mkdir()
    skipped.extract_dependencies({'@emnapi/runtime': {
        'version': '1.9.0', 'license': 'MIT', 'path': str(installed),
    }}, {})
    assert items[0].oss_items[0].comment == 'direct'
    assert items[0].oss_items[0].exclude is False
    assert items[0].get_print_array()[0][7] == ''


def test_optional_identities_are_read_from_lockfile(tmp_path):
    nested = tmp_path / 'pkg'
    nested.mkdir()
    (tmp_path / 'pnpm-lock.yaml').write_text(
        """
lockfileVersion: '9.0'
packages:
  '@unrs/resolver-binding-wasm32-wasi@1.11.1':
    optional: true
  '@emnapi/runtime@1.9.0':
    optional: false
  '@scope/runtime@1.9.0(react@18.2.0)':
    optional: true
snapshots:
  /is-number/7.0.0:
    optional: true
  /@scope/pkg/1.2.3_react@18.2.0:
    optional: true
""".strip(),
        encoding='utf8')
    pnpm = Pnpm(str(nested), str(nested))
    pnpm._load_optional_identities()
    assert pnpm.optional_identities == {
        ('@unrs/resolver-binding-wasm32-wasi', '1.11.1'),
        ('@scope/runtime', '1.9.0'),
        ('is-number', '7.0.0'),
        ('@scope/pkg', '1.2.3'),
    }

    (nested / 'pnpm-lock.yaml').write_text(':\n  - [', encoding='utf8')
    pnpm._load_optional_identities()
    assert pnpm.optional_identities == set()


@pytest.mark.parametrize('reference', ['file:./local', 'link:./local'])
def test_workspace_local_dependencies_are_retained(tmp_path, reference):
    local = tmp_path / 'local'
    local.mkdir()
    (local / 'package.json').write_text(
        json.dumps({'name': 'workspace-package', 'version': '1.0.0'}), encoding='utf8')
    pnpm = Pnpm(str(tmp_path), str(tmp_path))
    pnpm.project_name_list = ['workspace-package']
    items, _ = pnpm.extract_dependencies({'workspace-package': {'version': reference}}, {})
    assert len(items) == 1
    assert items[0].purl == 'pkg:npm/workspace-package@1.0.0'
