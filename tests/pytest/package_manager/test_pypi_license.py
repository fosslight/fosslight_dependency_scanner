# Copyright (c) 2026 LG Electronics Inc.
# SPDX-License-Identifier: Apache-2.0
import io
import json
import os
import shutil
import zipfile

import pytest

from fosslight_dependency.package_manager.Pypi import Pypi

pytestmark = [pytest.mark.ubuntu, pytest.mark.windows, pytest.mark.macos]

WHEEL_URL = 'https://example.test/demo_pkg-1.0-py3-none-any.whl'


@pytest.fixture
def pypi(tmp_path):
    scanner = Pypi(str(tmp_path), str(tmp_path), '', '')
    yield scanner
    shutil.rmtree(scanner.venv_tmp_dir, ignore_errors=True)


def _names_for_text(source, is_filepath=False):
    text = open(source, encoding='utf-8').read() if is_filepath else source
    if 'mit-body' in text:
        return 'MIT'
    if 'apache-body' in text:
        return 'Apache-2.0'
    return ''


def _dist_info(tmp_path):
    site = tmp_path / 'site-packages'
    dist = site / 'demo_pkg-1.0.dist-info'
    (dist / 'licenses').mkdir(parents=True)
    (dist / 'licenses' / 'LICENSE').write_text('mit-body', encoding='utf-8')
    (dist / 'nested').mkdir()
    (dist / 'nested' / 'COPYING').write_text('apache-body', encoding='utf-8')
    return site


def _response(payload):
    class Response(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

    return Response(json.dumps(payload).encode())


def _wheel(path, metadata, members):
    with zipfile.ZipFile(path, 'w') as archive:
        archive.writestr('demo_pkg-1.0.dist-info/METADATA', metadata)
        for name, text in members.items():
            archive.writestr(name, text)


def test_license_file_uses_path_then_filename(pypi, tmp_path, monkeypatch):
    site = _dist_info(tmp_path)
    monkeypatch.setattr(pypi, 'get_virtualenv_site_packages', lambda: str(site))
    monkeypatch.setattr(
        'fosslight_dependency.package_manager.Pypi.check_license_name',
        _names_for_text,
    )

    license_name = pypi._resolve_installed_package_license({
        'name': 'demo-pkg',
        'version': '1.0',
        'license_file': ['licenses/LICENSE', 'COPYING'],
    })

    assert license_name == 'MIT,Apache-2.0'


def test_license_file_is_empty_when_askalono_finds_nothing(pypi, tmp_path, monkeypatch):
    site = _dist_info(tmp_path)
    monkeypatch.setattr(pypi, 'get_virtualenv_site_packages', lambda: str(site))
    monkeypatch.setattr(
        'fosslight_dependency.package_manager.Pypi.check_license_name',
        lambda source, is_filepath=False: '',
    )

    assert pypi._resolve_installed_package_license({
        'name': 'demo-pkg',
        'version': '1.0',
        'license_file': ['licenses/LICENSE'],
    }) == ''


def test_license_expression_skips_license_files(pypi, monkeypatch):
    def fail_lookup():
        raise AssertionError('dist-info was scanned')

    monkeypatch.setattr(pypi, 'get_virtualenv_site_packages', fail_lookup)

    assert pypi._resolve_installed_package_license({
        'name': 'demo-pkg',
        'version': '1.0',
        'license_expression': 'MIT',
        'license_file': ['licenses/LICENSE'],
    }) == 'MIT'


def test_json_license_does_not_download_wheel(pypi, monkeypatch):
    downloads = []
    monkeypatch.setattr(
        pypi,
        '_fetch_wheel_metadata_sidecar',
        lambda url: 'License-File: licenses/LICENSE\n',
    )
    monkeypatch.setattr(
        pypi,
        '_download_wheel_file',
        lambda url, max_bytes: downloads.append(url),
    )
    monkeypatch.setattr(
        'fosslight_dependency.package_manager.Pypi.urllib.request.urlopen',
        lambda req, timeout=10: _response({'info': {'license': 'MIT'}, 'urls': []}),
    )

    metadata = pypi._fetch_pypi_metadata(
        'demo-pkg',
        '1.0',
        wheel_urls=[{'packagetype': 'bdist_wheel', 'url': WHEEL_URL}],
    )

    assert downloads == []
    assert metadata['license'] == 'MIT'
    assert metadata['license_file_detected'] == []


def test_empty_sidecar_downloads_wheel_once(pypi, tmp_path, monkeypatch):
    wheel_path = tmp_path / 'demo.whl'
    _wheel(
        wheel_path,
        'License-File: licenses/LICENSE\n',
        {'demo_pkg-1.0.dist-info/licenses/LICENSE': 'mit-body'},
    )
    downloads = []

    def download(url, max_bytes):
        downloads.append(url)
        copied = tmp_path / 'sidecar-copy.whl'
        shutil.copy(wheel_path, copied)
        return str(copied)

    monkeypatch.setattr(
        pypi,
        '_fetch_wheel_metadata_sidecar',
        lambda url: 'License-File: licenses/LICENSE\n',
    )
    monkeypatch.setattr(pypi, '_download_wheel_file', download)
    monkeypatch.setattr(
        'fosslight_dependency.package_manager.Pypi.check_license_name',
        _names_for_text,
    )
    monkeypatch.setattr(
        'fosslight_dependency.package_manager.Pypi.urllib.request.urlopen',
        lambda req, timeout=10: _response({'info': {}, 'urls': []}),
    )

    metadata = pypi._fetch_pypi_metadata(
        'demo-pkg',
        '1.0',
        wheel_urls=[{'packagetype': 'bdist_wheel', 'url': WHEEL_URL}],
    )

    assert downloads == [WHEEL_URL]
    assert metadata['license_file_detected'] == ['MIT']
    assert not os.path.exists(tmp_path / 'sidecar-copy.whl')


def test_empty_license_downloads_wheel_once(pypi, tmp_path, monkeypatch):
    wheel_path = tmp_path / 'demo.whl'
    _wheel(
        wheel_path,
        'License-File: licenses/LICENSE\n',
        {'demo_pkg-1.0.dist-info/licenses/LICENSE': 'mit-body'},
    )
    downloads = []

    def download(url, max_bytes):
        downloads.append(url)
        copied = tmp_path / f'copy-{len(downloads)}.whl'
        shutil.copy(wheel_path, copied)
        return str(copied)

    monkeypatch.setattr(pypi, '_fetch_wheel_metadata_sidecar', lambda url: None)
    monkeypatch.setattr(pypi, '_download_wheel_file', download)
    monkeypatch.setattr(
        'fosslight_dependency.package_manager.Pypi.check_license_name',
        _names_for_text,
    )
    monkeypatch.setattr(
        'fosslight_dependency.package_manager.Pypi.urllib.request.urlopen',
        lambda req, timeout=10: _response({'info': {}, 'urls': []}),
    )

    metadata = pypi._fetch_pypi_metadata(
        'demo-pkg',
        '1.0',
        wheel_urls=[{'packagetype': 'bdist_wheel', 'url': WHEEL_URL}],
    )

    assert downloads == [WHEEL_URL]
    assert metadata['license_file_detected'] == ['MIT']
    assert not os.path.exists(tmp_path / 'copy-1.whl')
