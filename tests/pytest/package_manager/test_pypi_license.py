# Copyright (c) 2026 LG Electronics Inc.
# SPDX-License-Identifier: Apache-2.0
import io
import json
import os
import shutil
import zipfile

import pytest

from fosslight_dependency.package_manager.Pypi import Pypi, display_pypi_license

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


def test_wheel_license_path_prefers_licenses_directory(pypi, tmp_path, monkeypatch):
    wheel_path = tmp_path / 'demo.whl'
    _wheel(
        wheel_path,
        'License-File: legal/LICENSE\n',
        {
            'demo_pkg-1.0.dist-info/licenses/legal/LICENSE': 'mit-body',
            'demo_pkg-1.0.dist-info/legal/LICENSE': 'apache-body',
        },
    )
    monkeypatch.setattr(
        'fosslight_dependency.package_manager.Pypi.check_license_name',
        _names_for_text,
    )

    assert pypi._detect_licenses_in_wheel(str(wheel_path), ['legal/LICENSE']) == ['MIT']


def test_wheel_license_path_falls_back_without_licenses_directory(pypi, tmp_path, monkeypatch):
    wheel_path = tmp_path / 'demo.whl'
    _wheel(
        wheel_path,
        'License-File: legal/LICENSE\n',
        {'demo_pkg-1.0.dist-info/legal/LICENSE': 'apache-body'},
    )
    monkeypatch.setattr(
        'fosslight_dependency.package_manager.Pypi.check_license_name',
        _names_for_text,
    )

    assert pypi._detect_licenses_in_wheel(str(wheel_path), ['legal/LICENSE']) == ['Apache-2.0']


def test_bare_license_filename_prefers_licenses_directory(pypi, tmp_path, monkeypatch):
    wheel_path = tmp_path / 'demo.whl'
    _wheel(
        wheel_path,
        'License-File: LICENSE\n',
        {
            'demo_pkg-1.0.dist-info/licenses/LICENSE': 'mit-body',
            'demo_pkg-1.0.dist-info/LICENSE': 'apache-body',
        },
    )
    monkeypatch.setattr(
        'fosslight_dependency.package_manager.Pypi.check_license_name',
        _names_for_text,
    )

    assert pypi._detect_licenses_in_wheel(str(wheel_path), ['LICENSE']) == ['MIT']


def test_installed_bare_license_filename_prefers_licenses_directory(pypi, tmp_path, monkeypatch):
    site = tmp_path / 'site-packages'
    dist = site / 'demo_pkg-1.0.dist-info'
    (dist / 'licenses').mkdir(parents=True)
    (dist / 'licenses' / 'LICENSE').write_text('mit-body', encoding='utf-8')
    (dist / 'LICENSE').write_text('apache-body', encoding='utf-8')
    monkeypatch.setattr(pypi, 'get_virtualenv_site_packages', lambda: str(site))
    monkeypatch.setattr(
        'fosslight_dependency.package_manager.Pypi.check_license_name',
        _names_for_text,
    )

    assert pypi._resolve_installed_package_license({
        'name': 'demo-pkg',
        'version': '1.0',
        'license_file': ['LICENSE'],
    }) == 'MIT'


def test_oversized_preferred_license_uses_the_next_location(pypi, tmp_path, monkeypatch):
    monkeypatch.setattr(
        'fosslight_dependency.package_manager.Pypi.MAX_LICENSE_MEMBER_BYTES',
        12,
    )
    wheel_path = tmp_path / 'demo.whl'
    _wheel(
        wheel_path,
        'License-File: LICENSE\n',
        {
            'demo_pkg-1.0.dist-info/licenses/LICENSE': 'mit-body-extra',
            'demo_pkg-1.0.dist-info/LICENSE': 'apache-body',
        },
    )
    monkeypatch.setattr(
        'fosslight_dependency.package_manager.Pypi.check_license_name',
        _names_for_text,
    )
    assert pypi._detect_licenses_in_wheel(str(wheel_path), ['LICENSE']) == ['Apache-2.0']

    site = tmp_path / 'site-packages'
    dist = site / 'demo_pkg-1.0.dist-info'
    (dist / 'licenses').mkdir(parents=True)
    (dist / 'licenses' / 'LICENSE').write_text('mit-body-extra', encoding='utf-8')
    (dist / 'LICENSE').write_text('apache-body', encoding='utf-8')
    monkeypatch.setattr(pypi, 'get_virtualenv_site_packages', lambda: str(site))
    assert pypi._resolve_installed_package_license({
        'name': 'demo-pkg',
        'version': '1.0',
        'license_file': ['LICENSE'],
    }) == 'Apache-2.0'


def test_bare_license_filename_uses_root_before_nested_files(pypi, tmp_path, monkeypatch):
    site = tmp_path / 'site-packages'
    dist = site / 'demo_pkg-1.0.dist-info'
    (dist / 'nested').mkdir(parents=True)
    (dist / 'LICENSE').write_text('apache-body', encoding='utf-8')
    (dist / 'nested' / 'LICENSE').write_text('mit-body', encoding='utf-8')
    monkeypatch.setattr(pypi, 'get_virtualenv_site_packages', lambda: str(site))
    monkeypatch.setattr(
        'fosslight_dependency.package_manager.Pypi.check_license_name',
        _names_for_text,
    )

    assert pypi._resolve_installed_package_license({
        'name': 'demo-pkg',
        'version': '1.0',
        'license_file': ['LICENSE'],
    }) == 'Apache-2.0'


def test_installed_license_uses_normalized_name_and_licenses_directory(pypi, tmp_path, monkeypatch):
    site = tmp_path / 'site-packages'
    standard = site / 'demo_pkg-1.0.dist-info' / 'licenses' / 'legal'
    legacy = site / 'demo_pkg-1.0.dist-info' / 'legal'
    standard.mkdir(parents=True)
    legacy.mkdir(parents=True)
    (standard / 'LICENSE').write_text('mit-body', encoding='utf-8')
    (legacy / 'LICENSE').write_text('apache-body', encoding='utf-8')
    monkeypatch.setattr(pypi, 'get_virtualenv_site_packages', lambda: str(site))
    monkeypatch.setattr(
        'fosslight_dependency.package_manager.Pypi.check_license_name',
        _names_for_text,
    )

    for name in ('Demo-Pkg', 'demo-pkg'):
        assert pypi._resolve_installed_package_license({
            'name': name,
            'version': '1.0',
            'license_file': ['legal/LICENSE'],
        }) == 'MIT'


def test_installed_license_keeps_historical_directory_spelling(pypi, tmp_path, monkeypatch):
    site = tmp_path / 'site-packages'
    dist = site / 'Demo_Pkg-1.0.dist-info' / 'licenses' / 'legal'
    dist.mkdir(parents=True)
    (dist / 'LICENSE').write_text('mit-body', encoding='utf-8')
    monkeypatch.setattr(pypi, 'get_virtualenv_site_packages', lambda: str(site))
    monkeypatch.setattr(
        'fosslight_dependency.package_manager.Pypi.check_license_name',
        _names_for_text,
    )

    assert pypi._resolve_installed_package_license({
        'name': 'Demo-Pkg',
        'version': '1.0',
        'license_file': ['legal/LICENSE'],
    }) == 'MIT'


def test_oversized_license_member_is_not_decoded(pypi):
    class Archive:
        def __init__(self, file_size, payload):
            self.file_size = file_size
            self.payload = payload
            self.opened = False

        def getinfo(self, member):
            return type('Info', (), {'file_size': self.file_size})()

        def open(self, member, mode='r'):
            self.opened = True
            return io.BytesIO(self.payload)

    declared = Archive(9, b'mit-body')
    assert pypi._read_bounded_zip_member(declared, 'LICENSE', 8) is None
    assert declared.opened is False

    expanded = Archive(0, b'mit-body-extra')
    assert pypi._read_bounded_zip_member(expanded, 'LICENSE', 8) is None
    assert expanded.opened is True

    assert pypi._read_bounded_zip_member(Archive(3, b'MIT'), 'LICENSE', 8) == 'MIT'


def test_oversized_wheel_license_member_is_skipped(pypi, tmp_path, monkeypatch):
    monkeypatch.setattr(
        'fosslight_dependency.package_manager.Pypi.MAX_LICENSE_MEMBER_BYTES',
        12,
    )
    wheel_path = tmp_path / 'demo.whl'
    _wheel(
        wheel_path,
        'License-File: licenses/LICENSE\nLicense-File: COPYING\n',
        {
            'demo_pkg-1.0.dist-info/licenses/LICENSE': 'mit-body-extra',
            'demo_pkg-1.0.dist-info/licenses/COPYING': 'apache-body',
        },
    )
    seen = []

    def detect(source, is_filepath=False):
        seen.append(source)
        return _names_for_text(source, is_filepath)

    monkeypatch.setattr(
        'fosslight_dependency.package_manager.Pypi.check_license_name',
        detect,
    )

    assert pypi._detect_licenses_in_wheel(
        str(wheel_path),
        ['licenses/LICENSE', 'COPYING'],
    ) == ['Apache-2.0']
    assert seen == ['apache-body']


def test_oversized_installed_license_file_is_skipped(pypi, tmp_path, monkeypatch):
    monkeypatch.setattr(
        'fosslight_dependency.package_manager.Pypi.MAX_LICENSE_MEMBER_BYTES',
        12,
    )
    site = tmp_path / 'site-packages'
    dist = site / 'demo_pkg-1.0.dist-info'
    (dist / 'licenses').mkdir(parents=True)
    (dist / 'licenses' / 'LICENSE').write_text('mit-body-extra', encoding='utf-8')
    (dist / 'COPYING').write_text('apache-body', encoding='utf-8')
    monkeypatch.setattr(pypi, 'get_virtualenv_site_packages', lambda: str(site))
    seen = []

    def detect(source, is_filepath=False):
        seen.append(source)
        return _names_for_text(source, is_filepath)

    monkeypatch.setattr(
        'fosslight_dependency.package_manager.Pypi.check_license_name',
        detect,
    )

    assert pypi._resolve_installed_package_license({
        'name': 'demo-pkg',
        'version': '1.0',
        'license_file': ['licenses/LICENSE', 'COPYING'],
    }) == 'Apache-2.0'
    assert [os.path.basename(path) for path in seen] == ['COPYING']


def test_license_expression_is_shown_alone():
    assert display_pypi_license({
        'license_expression': 'MIT OR Apache-2.0',
        'license': 'should-not-appear',
        'classifier': ['License :: OSI Approved :: MIT License'],
    }) == 'MIT OR Apache-2.0'


def test_classifier_and_first_license_line_are_combined():
    assert display_pypi_license({
        'classifier': [
            'Development Status :: 5 - Production/Stable',
            'License :: OSI Approved :: MIT License',
            'License :: OSI Approved :: Apache Software License',
        ],
        'license': 'see LICENSE\nfull text',
    }) == 'MIT License, Apache Software License (see LICENSE)'


def test_single_line_license_over_100_chars_is_truncated():
    assert display_pypi_license({'license': 'a' * 100}) == 'a' * 100
    assert display_pypi_license({'license': 'a' * 101}) == ('a' * 100) + '...'


def test_long_first_line_after_newline_is_kept():
    first_line = 'b' * 101
    assert display_pypi_license({'license': first_line + '\nrest'}) == first_line


def test_unknown_license_fields_are_empty():
    assert display_pypi_license({
        'license_expression': 'UNKNOWN',
        'license': 'UNKNOWN',
    }) == ''
