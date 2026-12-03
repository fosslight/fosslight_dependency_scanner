# Copyright (c) 2026 LG Electronics Inc.
# SPDX-License-Identifier: Apache-2.0
import pytest
import yaml

from fosslight_dependency._gitiles_auth import gitiles_auth
from fosslight_dependency import _gitiles_pub


@pytest.mark.parametrize(('second_foo_commit', 'conflicts'), [
    ('a' * 40, False),
    ('c' * 40, True),
])
def test_github_duplicate_refs_compare_resolved_commits(tmp_path, monkeypatch, second_foo_commit, conflicts):
    foo_url = 'https://github.com/example/foo.git'
    bar_url = 'https://github.com/example/bar.git'
    (tmp_path / 'pubspec.yaml').write_text(yaml.safe_dump({
        'dependencies': {
            'foo': {'git': {'url': foo_url, 'ref': 'main'}},
            'bar': {'git': {'url': bar_url, 'ref': 'main'}},
        },
    }), encoding='utf-8')

    foo_commits = iter(('a' * 40, second_foo_commit))

    def resolve_commit(repository, ref, credentials):
        return next(foo_commits) if repository.endswith('/foo') else 'b' * 40

    def download_archive(repository, ref, destination, credentials):
        package_name = repository.rsplit('/', 1)[-1]
        archive_root = destination / f'{package_name}-root'
        archive_root.mkdir()
        manifest = {'name': package_name}
        if package_name == 'bar':
            manifest['dependencies'] = {'foo': {'git': {'url': foo_url, 'ref': 'main'}}}
        (archive_root / 'pubspec.yaml').write_text(yaml.safe_dump(manifest), encoding='utf-8')
        return archive_root

    monkeypatch.setattr(_gitiles_pub, '_github_resolved_commit', resolve_commit)
    monkeypatch.setattr(_gitiles_pub, '_download_github_archive', download_archive)

    with gitiles_auth(('user', 'token')):
        if conflicts:
            with pytest.raises(ValueError, match='Conflicting Gitiles references for package: foo'):
                with _gitiles_pub.gitiles_pub_dependencies(tmp_path):
                    pass
        else:
            with _gitiles_pub.gitiles_pub_dependencies(tmp_path) as packages:
                assert packages['foo']['ref'] == 'a' * 40
