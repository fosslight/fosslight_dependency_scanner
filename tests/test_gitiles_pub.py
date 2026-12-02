# Copyright (c) 2026 LG Electronics Inc.
# SPDX-License-Identifier: Apache-2.0
import io
import json
from pathlib import Path
import tarfile

import pytest
import yaml

from fosslight_dependency import _gitiles_pub as gitiles
from fosslight_dependency._gitiles_auth import gitiles_auth
from fosslight_dependency.package_manager.Pub import Pub


@pytest.fixture
def credentials():
    with gitiles_auth(('wall.example', 'test.user', 'dummy-secret')):
        yield


def write_yaml(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data), encoding='utf-8')


def private(name, ref='master', path=None, port=''):
    git = {'url': f'ssh://wall.example{port}/module/plugins', 'ref': ref}
    if path:
        git['path'] = path
    return {'git': git}


@pytest.fixture
def fake_download(monkeypatch):
    calls = []

    def download(url, destination, auth):
        calls.append(url)
        assert auth == ('wall.example', 'test.user', 'dummy-secret')
        for name in ('one', 'two', 'nested'):
            package_dir = destination / 'packages' / name
            document = {'name': name, 'version': '1.0.0', 'homepage': 'https://example.com/project'}
            if name == 'one':
                document['dependencies'] = {'nested': private('nested', path='packages/nested')}
            write_yaml(package_dir / 'pubspec.yaml', document)
            (package_dir / 'LICENSE').write_text('test license', encoding='utf-8')

    monkeypatch.setattr(gitiles, '_download_archive', download)
    return calls


def test_mixed_refs_nested_overrides_and_restoration(tmp_path, credentials, fake_download):
    original = {
        'name': 'app', 'dependencies': {
            'one': private('one', path='packages/one'),
            'two': private('two', path='packages/two', port=':29448'),
            'public_git': {'git': {'url': 'https://github.com/example/public', 'ref': 'main'}},
            'hosted': '^1.0.0',
        },
        'dependency_overrides': {'two': private('two', 'v1.2', 'packages/two', ':29448'), 'hosted': 'any'},
    }
    write_yaml(tmp_path / 'pubspec.yaml', original)
    write_yaml(tmp_path / 'pubspec_overrides.yaml', {'dependency_overrides': {'unrelated': {'path': '../local'}}})
    write_yaml(tmp_path / 'pubspec.lock', {'packages': {'one': {
        'source': 'git', 'description': dict(original['dependencies']['one']['git'], **{'resolved-ref': 'abc123'})}}})
    dart = tmp_path / '.dart_tool'
    dart.mkdir()
    (dart / 'original').write_bytes(b'keep')
    before = {path: path.read_bytes() for path in tmp_path.glob('pubspec*')}
    with pytest.raises(RuntimeError, match='flutter failed'):
        with gitiles.gitiles_pub_dependencies(tmp_path) as packages:
            assert set(packages) == {'one', 'two', 'nested'}
            assert packages['one']['ref'] == 'abc123'
            assert packages['two']['ref'] == 'v1.2'
            assert len(fake_download) == 3  # Different refs must not share the extracted tree.
            document = yaml.safe_load((tmp_path / 'pubspec_overrides.yaml').read_text())
            overrides = document['dependency_overrides']
            assert overrides['unrelated'] == {'path': '../local'}
            assert overrides['hosted'] == 'any'
            assert 'public_git' not in overrides
            assert 'dummy-secret' not in (tmp_path / 'pubspec_overrides.yaml').read_text()
            assert all(Path(info['path']).exists() for info in packages.values())
            dart.mkdir()
            (dart / 'generated').write_text('temporary')
            (tmp_path / 'pubspec.lock').write_text('changed')
            raise RuntimeError('flutter failed')
    assert all(path.read_bytes() == content for path, content in before.items())
    assert (dart / 'original').read_bytes() == b'keep'
    assert not (dart / 'generated').exists()
    assert all(not Path(info['path']).exists() for info in packages.values())


def test_existing_local_override_wins(tmp_path, credentials, fake_download):
    write_yaml(tmp_path / 'pubspec.yaml', {'dependencies': {'one': private('one', path='packages/one')}})
    write_yaml(tmp_path / 'pubspec_overrides.yaml', {'dependency_overrides': {'one': {'path': '../local'}}})
    with gitiles.gitiles_pub_dependencies(tmp_path) as packages:
        assert packages == {}
    assert fake_download == []


def test_no_credentials_no_changes(tmp_path):
    with gitiles.gitiles_pub_dependencies(tmp_path) as packages:
        assert packages == {}
    assert list(tmp_path.iterdir()) == []


def test_dart_backup_survives_failed_restore(tmp_path, credentials, fake_download, monkeypatch):
    write_yaml(tmp_path / 'pubspec.yaml', {'dependencies': {'one': private('one', path='packages/one')}})
    dart_tool = tmp_path / '.dart_tool'
    dart_tool.mkdir()
    (dart_tool / 'original').write_text('keep', encoding='utf-8')
    rename = Path.rename

    def fail_restore(self, target):
        if target == dart_tool:
            raise PermissionError('cannot restore Dart config')
        return rename(self, target)

    monkeypatch.setattr(Path, 'rename', fail_restore)
    with pytest.raises(PermissionError, match='cannot restore Dart config'):
        with gitiles.gitiles_pub_dependencies(tmp_path):
            pass
    backup, = tmp_path.glob('.fosslight_dart_backup_*/.dart_tool/original')
    assert backup.read_text(encoding='utf-8') == 'keep'


def test_same_repo_ref_downloaded_once(tmp_path, credentials, fake_download):
    write_yaml(tmp_path / 'pubspec.yaml', {'dependencies': {
        'one': private('one', path='packages/one'), 'two': private('two', path='packages/two')}})
    with gitiles.gitiles_pub_dependencies(tmp_path) as packages:
        assert len(packages) == 3
        assert len(fake_download) == 1
        assert fake_download[0] == 'https://wall.example/a/plugins/gitiles/module/plugins/+archive/master.tar.gz'
    assert not (tmp_path / 'pubspec_overrides.yaml').exists()


def test_default_ref_uses_locked_commit(tmp_path, credentials, fake_download):
    dependency = private('two', path='packages/two')
    dependency['git'].pop('ref')
    write_yaml(tmp_path / 'pubspec.yaml', {'dependencies': {'two': dependency}})
    description = dict(dependency['git'], ref='HEAD', **{'resolved-ref': 'locked-commit'})
    write_yaml(tmp_path / 'pubspec.lock', {'packages': {'two': {'source': 'git', 'description': description}}})
    with gitiles.gitiles_pub_dependencies(tmp_path) as packages:
        assert packages['two']['ref'] == 'locked-commit'
        assert fake_download[0].endswith('/locked-commit.tar.gz')


def test_bad_archive_download_does_not_modify_configuration(tmp_path, credentials, monkeypatch):
    write_yaml(tmp_path / 'pubspec.yaml', {'dependencies': {'one': private('one', path='packages/one')}})
    original = (tmp_path / 'pubspec.yaml').read_bytes()

    def fail(*args):
        raise ValueError('HTTP 401')

    monkeypatch.setattr(gitiles, '_download_archive', fail)
    with pytest.raises(ValueError, match='401'):
        with gitiles.gitiles_pub_dependencies(tmp_path):
            pass
    assert (tmp_path / 'pubspec.yaml').read_bytes() == original
    assert not (tmp_path / 'pubspec_overrides.yaml').exists()


def test_same_host_https_and_scp_urls():
    for url in ['https://wall.example/plugins/gitiles/module/plugins',
                'https://wall.example/a/plugins/gitiles/module/plugins',
                'user@wall.example:module/plugins.git']:
        assert gitiles._repository({'url': url}, 'wall.example')[0] == 'module/plugins'
    assert gitiles._repository({'url': 'ssh://wall.example.evil/module/plugins'}, 'wall.example') is None


@pytest.mark.parametrize('path', ['/etc', '../escape'])
def test_package_path_rejected(tmp_path, credentials, fake_download, path):
    write_yaml(tmp_path / 'pubspec.yaml', {'dependencies': {'one': private('one', path=path)}})
    with pytest.raises(ValueError, match='inside the archive'):
        with gitiles.gitiles_pub_dependencies(tmp_path):
            pass
    assert not (tmp_path / 'pubspec_overrides.yaml').exists()


class Response:
    def __init__(self, body=b'', status=200, location=None):
        self.body = body
        self.status_code = status
        self.is_redirect = location is not None
        self.headers = {'Location': location} if location else {}

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def iter_content(self, size):
        yield self.body


def mock_response(monkeypatch, response):
    calls = []

    def get(self, url, **kwargs):
        if callable(kwargs.get('auth')):
            return Response(status=401)
        calls.append((url, kwargs))
        return response

    monkeypatch.setattr(gitiles.requests.Session, 'get', get)
    return calls


def make_tar(name='pubspec.yaml', content=b'name: one\n'):
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode='w:gz') as archive:
        entry = tarfile.TarInfo(name)
        entry.size = len(content)
        archive.addfile(entry, io.BytesIO(content))
    return stream.getvalue()


def test_real_archive_parser_and_basic_auth(tmp_path, monkeypatch):
    calls = mock_response(monkeypatch, Response(make_tar()))
    gitiles._download_archive('https://wall.example/archive', tmp_path, ('wall.example', 'user', 'dummy'))
    assert (tmp_path / 'pubspec.yaml').read_text() == 'name: one\n'
    assert calls[0][1]['auth'] == ('user', 'dummy')
    assert calls[0][1]['allow_redirects'] is False
    assert not (tmp_path / 'source.tar.gz').exists()


@pytest.mark.parametrize('status,body,expected', [
    (200, b'\x1f\x8b', 'public_access=yes'),
    (401, b'', 'public_access=no'),
    (403, b'', 'public_access=no'),
    (200, b'<html>', 'public_access=unknown'),
    (302, b'', 'public_access=unknown'),
])
def test_download_access_logs(tmp_path, monkeypatch, caplog, status, body, expected):
    calls = []

    def get(self, url, **kwargs):
        calls.append((url, kwargs))
        if callable(kwargs.get('auth')):
            return Response(body=body, status=status)
        return Response(make_tar())

    monkeypatch.setattr(gitiles.requests.Session, 'get', get)
    with caplog.at_level('INFO', logger=gitiles.logger.name):
        gitiles._download_archive(
            'https://wall.example/a/plugins/gitiles/module/test/+archive/master.tar.gz',
            tmp_path, ('wall.example', 'user', 'dummy-secret'))
    assert calls[0][0] == 'https://wall.example/plugins/gitiles/module/test/+archive/master.tar.gz'
    assert callable(calls[0][1]['auth'])
    assert expected in caplog.text
    assert 'authentication=HTTP Basic' in caplog.text
    assert '[Git download] success' in caplog.text
    assert 'dummy-secret' not in caplog.text


@pytest.mark.parametrize('response,match', [
    (Response(b'<html>login</html>'), 'safe tar.gz'),
    (Response(status=401), 'HTTP 401'),
    (Response(status=403), 'HTTP 403'),
    (Response(location='https://evil.example/archive'), 'outside'),
    (Response(location='http://wall.example/archive'), 'outside'),
    (Response(make_tar('../escape')), 'safe tar.gz'),
])
def test_bad_downloads_fail_closed(tmp_path, monkeypatch, response, match):
    calls = mock_response(monkeypatch, response)
    with pytest.raises(ValueError, match=match):
        gitiles._download_archive('https://wall.example/archive', tmp_path, ('wall.example', 'user', 'dummy-secret'))
    assert len(calls) == 1
    assert not (tmp_path.parent / 'escape').exists()


def test_pub_commands_metadata_and_cleanup(tmp_path, monkeypatch, credentials, fake_download):
    write_yaml(tmp_path / 'pubspec.yaml', {'name': 'app', 'dependencies': {'one': private('one', path='packages/one')}})
    monkeypatch.chdir(tmp_path)
    commands = []

    def get(command, **kwargs):
        commands.append(command)
        assert (tmp_path / 'pubspec_overrides.yaml').exists()
        write_yaml(tmp_path / 'pubspec.lock', {'packages': {'one': {
            'source': 'path', 'version': '1.0.0', 'description': {'path': 'temporary'}}}})
        return 0

    def output(command, **kwargs):
        commands.append(command)
        if '--json' in command:
            return json.dumps({'packages': [
                {'name': 'app', 'version': '1.0.0', 'kind': 'root', 'source': 'root', 'dependencies': ['one']},
                {'name': 'one', 'version': '1.0.0', 'kind': 'direct', 'source': 'path', 'dependencies': []},
            ]})
        return '- one 1.0.0\n'

    monkeypatch.setattr('fosslight_dependency.package_manager.Pub.subprocess.call', get)
    monkeypatch.setattr('fosslight_dependency.package_manager.Pub.subprocess.check_output', output)
    monkeypatch.setattr('fosslight_dependency.package_manager.Pub.check_license_name', lambda text: 'MIT')
    pub = Pub(str(tmp_path), str(tmp_path))
    assert pub.parse_direct_dependencies()
    pub.parse_oss_information()
    item = pub.dep_items[0].oss_items[0]
    assert item.download_location.startswith('https://wall.example/a/plugins/gitiles/')
    assert item.homepage == 'https://example.com/project'
    assert item.license == ['MIT']
    assert 'local:' not in item.comment
    paths = [info['path'] for info in pub.gitiles_packages.values()]
    pub.restore_cwd()
    assert not (tmp_path / 'pubspec.lock').exists()
    assert not (tmp_path / 'pubspec_overrides.yaml').exists()
    assert all(not Path(path).exists() for path in paths)
    assert commands == ['flutter pub get', 'flutter pub deps --json', 'flutter pub deps --no-dev -s compact']


def test_pub_failure_restores_files(tmp_path, monkeypatch, credentials, fake_download):
    write_yaml(tmp_path / 'pubspec.yaml', {'dependencies': {'one': private('one', path='packages/one')}})
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr('fosslight_dependency.package_manager.Pub.subprocess.call', lambda *args, **kwargs: 1)
    pub = Pub(str(tmp_path), str(tmp_path))
    assert pub.parse_direct_dependencies() is False
    assert not (tmp_path / 'pubspec_overrides.yaml').exists()
    assert all(not Path(info['path']).exists() for info in pub.gitiles_packages.values())
