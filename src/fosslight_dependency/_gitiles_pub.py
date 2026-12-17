# Copyright (c) 2026 LG Electronics Inc.
# SPDX-License-Identifier: Apache-2.0
"""Resolve authenticated Git packages without changing the source manifest."""

from contextlib import contextmanager
import logging
from pathlib import Path, PurePosixPath
import re
import shutil
import tarfile
import tempfile
from urllib.parse import quote, unquote, urlsplit

import requests
import yaml
from fosslight_util.constant import LOGGER_NAME
from fosslight_dependency._gitiles_auth import gitiles_credentials

logger = logging.getLogger(LOGGER_NAME)
MAX_ARCHIVE_SIZE = 512 * 1024 * 1024
_WINDOWS_RESERVED_NAMES = frozenset({
    'CON', 'PRN', 'AUX', 'NUL', 'CONIN$', 'CONOUT$',
    *(f'COM{number}' for number in range(1, 10)),
    *(f'LPT{number}' for number in range(1, 10)),
})


def _windows_reserved_name(part):
    stem = part.split('.', 1)[0].rstrip(' ')
    return stem.upper() in _WINDOWS_RESERVED_NAMES


def _read_yaml(path):
    if not path.exists():
        return {}
    data = yaml.safe_load(path.read_text(encoding='utf-8')) or {}
    if not isinstance(data, dict):
        raise ValueError(f'Expected YAML mapping: {path.name}')
    return data


def _repository(git):
    if isinstance(git, str):
        git = {'url': git}
    if not isinstance(git, dict) or not isinstance(git.get('url'), str):
        return None
    url = git['url']
    if '://' not in url:
        authority, separator, path = url.partition(':')
        host = authority.rsplit('@', 1)[-1].lower()
        if not separator:
            return None
        url = f'ssh://{authority}/{path}'
    parsed = urlsplit(url)
    host = (parsed.hostname or '').lower()
    if not host or parsed.password:
        logger.warning('Skip Git dependency with a missing host or an embedded password.')
        return None
    if parsed.scheme == 'https' and parsed.port not in (None, 443):
        logger.warning(f'Skip Git dependency on {host}: HTTPS port is not 443.')
        return None
    if parsed.scheme not in ('ssh', 'https') or parsed.query or parsed.fragment:
        logger.warning(f'Skip Git dependency on {host}: only SSH and HTTPS repository URLs are downloaded.')
        return None
    repo = parsed.path.strip('/')
    if host == 'github.com':
        if repo.endswith('.git'):
            repo = repo[:-4]
        if len(repo.split('/')) != 2:
            logger.warning(f'Skip Git dependency on {host}: repository path is not owner/name.')
            return None
    elif parsed.scheme == 'https':
        if repo.startswith('a/plugins/gitiles/'):
            repo = repo[len('a/plugins/gitiles/'):]
        elif repo.startswith('plugins/gitiles/'):
            repo = repo[len('plugins/gitiles/'):]
        elif repo.startswith('a/'):
            repo = repo[2:]
    if repo.endswith('.git'):
        repo = repo[:-4]
    if not repo or any(part in ('', '.', '..') for part in repo.split('/')):
        logger.warning(f'Skip Git dependency on {host}: repository path is invalid.')
        return None
    return host, repo, git


def _extract_archive(source, destination, members):
    if hasattr(tarfile, 'data_filter'):
        source.extractall(destination, members=members, filter='data')
        return

    # Older Python: copy only file data into the private extraction directory.
    for member in members:
        path = PurePosixPath(member.name)
        if (path.is_absolute() or '..' in path.parts or '\\' in member.name or ':' in member.name
                or any(part.endswith(('.', ' ')) or _windows_reserved_name(part) for part in path.parts)):
            raise tarfile.TarError('Unsafe Gitiles archive path.')
        target = destination.joinpath(*path.parts)
        if member.isdir():
            target.mkdir(parents=True, exist_ok=True)
        elif member.isfile():
            target.parent.mkdir(parents=True, exist_ok=True)
            with source.extractfile(member) as content, target.open('xb') as output:
                shutil.copyfileobj(content, output)
        else:
            raise tarfile.TarError('Unsupported Gitiles archive member type.')


def _noop_auth(request):
    """Prevent requests from adding credentials out of .netrc."""
    return request


_gitiles_host_cache = {}


def _gitiles_redirect_target(url, host, response):
    if not response.is_redirect:
        return None
    target = requests.compat.urljoin(url, response.headers['Location'])
    parsed = urlsplit(target)
    if (parsed.scheme != 'https' or parsed.hostname != host.lower()
            or parsed.port not in (None, 443) or parsed.username or parsed.password):
        raise ValueError('Refusing Gitiles redirect outside the authenticated HTTPS host.')
    return target


def _gitiles_status(request, url, host, timeout):
    for _ in range(6):
        with request(url, auth=_noop_auth, stream=True, allow_redirects=False, timeout=timeout) as response:
            target = _gitiles_redirect_target(url, host, response)
            if target:
                url = target
                continue
            return response.status_code
    raise ValueError('Too many Gitiles archive redirects.')


def _host_has_gitiles(request, host):
    cached = _gitiles_host_cache.get(host)
    if cached is not None:
        return cached
    status = _gitiles_status(request, f'https://{host}/plugins/gitiles/', host, (15, 30))
    if status == 404:
        present = False
    elif status in (200, 401, 403):
        present = True
    else:
        raise ValueError(f'Could not check Git dependency https://{host}.')
    _gitiles_host_cache[host] = present
    return present


def _anonymous_gitiles_access(status, host, request, prefix=b''):
    """Classify an anonymous Gitiles response. 401, 403, and a Gitiles 404 are private."""
    if status == 200:
        return 'public' if prefix.startswith(b'\x1f\x8b') else 'private'
    if status in (401, 403):
        return 'private'
    if status == 404:
        return 'private' if _host_has_gitiles(request, host) else 'unsupported'
    raise ValueError(f'Could not check Git dependency https://{host}.')


def _download_archive(url, destination, credentials, authenticate=True):
    host, user, password = credentials
    anonymous_url = url.replace('/a/plugins/gitiles/', '/plugins/gitiles/', 1)
    if not authenticate:
        _download_gitiles_archive(anonymous_url, destination, host, _noop_auth, authenticated=False)
        return
    _download_gitiles_archive(url, destination, host, (user, password), authenticated=True)


def _write_gitiles_archive(chunks, destination, first):
    with tempfile.TemporaryFile() as output:
        output.write(first)
        size = len(first)
        for chunk in chunks:
            size += len(chunk)
            if size > MAX_ARCHIVE_SIZE:
                raise ValueError('Gitiles archive exceeds the download size limit.')
            output.write(chunk)
        output.seek(0)
        with tarfile.open(fileobj=output, mode='r:gz') as source:
            members = source.getmembers()
            if any(member.size < 0 for member in members):
                raise tarfile.TarError('Invalid Gitiles archive member size.')
            if sum(member.size for member in members) > MAX_ARCHIVE_SIZE:
                raise ValueError('Gitiles archive exceeds the extraction size limit.')
            _extract_archive(source, destination, members)
    return size


def _download_gitiles_archive(url, destination, host, auth, authenticated, classify=False):
    """Download a Gitiles archive. With classify, a public gzip body is saved from that same response."""
    log_url = urlsplit(url)._replace(query='', fragment='').geturl()
    try:
        with requests.Session() as session:
            for _ in range(6):
                probe_404 = False
                with session.get(url, auth=auth, stream=True,
                                 allow_redirects=False, timeout=(15, 120)) as response:
                    if response.is_redirect:
                        target = _gitiles_redirect_target(url, host, response)
                        url = target
                        log_url = urlsplit(target)._replace(query='', fragment='').geturl()
                        continue
                    if classify and response.status_code == 404:
                        probe_404 = True
                    elif classify and response.status_code != 200:
                        return _anonymous_gitiles_access(response.status_code, host, session.get)
                    elif response.status_code != 200:
                        if authenticated:
                            _reject_bad_credentials(response.status_code)
                            logger.error(
                                f'[Git download] failed host={host} '
                                f'authenticated_http={response.status_code} url={log_url}')
                        raise ValueError(f'Gitiles archive download failed (HTTP {response.status_code}).')
                    else:
                        chunks = response.iter_content(65536)
                        first = next(chunks, b'')
                        if classify and not first.startswith(b'\x1f\x8b'):
                            return 'private'
                        try:
                            size = _write_gitiles_archive(chunks, destination, first)
                        except tarfile.TarError:
                            if not authenticated:
                                raise ValueError('Gitiles response is not a gzip archive.') from None
                            raise ValueError('Git id or token is incorrect, or the repository may be private.') from None
                        auth_label = 'HTTP Basic' if authenticated else 'none'
                        logger.info(
                            f'[Git download] success host={host} authentication={auth_label} '
                            f'bytes={size} url={log_url}')
                        return 'public' if classify else None
                if probe_404:
                    return 'private' if _host_has_gitiles(session.get, host) else 'unsupported'
            raise ValueError('Too many Gitiles archive redirects.')
    except requests.RequestException:
        # Do not propagate server response text or request credentials into scanner logs.
        if not authenticated:
            raise ValueError('Gitiles HTTPS request failed; check TLS and network access.') from None
        raise ValueError('Gitiles HTTPS request failed; check authentication, TLS and network access.') from None


def _github_request(session, url, credentials, stream=False):
    auth = _noop_auth if credentials is None else credentials
    return session.get(url, auth=auth, stream=stream, allow_redirects=False,
                       headers={'Accept': 'application/vnd.github+json',
                                'X-GitHub-Api-Version': '2022-11-28'}, timeout=(15, 120 if stream else 30))


def _refuse_unapproved_github(status, credentials):
    if credentials is None and status in (401, 403):
        raise ValueError('Refusing to send Git credentials to github.com.')


def _reject_bad_credentials(status):
    if status == 401:
        raise ValueError('Git id or token is incorrect.')
    if status in (403, 404):
        raise ValueError('Git id or token was rejected, or the repository may be private.')


def _github_resolved_commit(repository, ref, credentials):
    try:
        with requests.Session() as session:
            if ref == 'HEAD':
                repository_url = f'https://api.github.com/repos/{quote(repository, safe="/")}'
                with _github_request(session, repository_url, credentials) as response:
                    if response.status_code != 200:
                        _refuse_unapproved_github(response.status_code, credentials)
                        if credentials is not None:
                            _reject_bad_credentials(response.status_code)
                        raise ValueError(f'GitHub repository lookup failed (HTTP {response.status_code}).')
                    ref = response.json().get('default_branch')
                    if not isinstance(ref, str) or not ref:
                        raise ValueError('GitHub repository response has no default branch.')
            url = f'https://api.github.com/repos/{quote(repository, safe="/")}/commits/{quote(ref, safe="")}'
            with _github_request(session, url, credentials) as response:
                if response.status_code != 200:
                    _refuse_unapproved_github(response.status_code, credentials)
                    if credentials is not None:
                        _reject_bad_credentials(response.status_code)
                    raise ValueError(f'GitHub commit lookup failed (HTTP {response.status_code}).')
                commit = response.json().get('sha')
                if not isinstance(commit, str) or not re.fullmatch(r'[0-9a-fA-F]{40}', commit):
                    raise ValueError('GitHub commit response has an invalid SHA.')
                return commit.lower()
    except requests.RequestException:
        if credentials is None:
            raise ValueError('Refusing to send Git credentials to github.com.') from None
        raise ValueError('GitHub API request failed; check PAT permissions and network access.') from None


def _download_github_archive(repository, ref, destination, credentials):
    if credentials is None:
        url = f'https://github.com/{quote(repository, safe="/")}/archive/{quote(ref, safe="/")}.tar.gz'
    else:
        url = f'https://api.github.com/repos/{quote(repository, safe="/")}/tarball/{quote(ref, safe="")}'
    try:
        with requests.Session() as session:
            if credentials is None:
                response = session.get(url, auth=_noop_auth, stream=True, allow_redirects=False, timeout=(15, 120))
            else:
                response = _github_request(session, url, credentials, stream=True)
            if response.is_redirect:
                target = requests.compat.urljoin(url, response.headers.get('Location', ''))
                parsed = urlsplit(target)
                if parsed.scheme != 'https' or parsed.hostname != 'codeload.github.com' or parsed.username or parsed.password:
                    response.close()
                    raise ValueError('Refusing GitHub archive redirect outside codeload.github.com.')
                response.close()
                response = session.get(target, auth=_noop_auth, stream=True,
                                       allow_redirects=False, timeout=(15, 120))
            with response:
                if response.status_code != 200:
                    if credentials is not None:
                        _reject_bad_credentials(response.status_code)
                    raise ValueError(f'GitHub archive download failed (HTTP {response.status_code}).')
                with tempfile.TemporaryFile() as output:
                    size = 0
                    for chunk in response.iter_content(65536):
                        size += len(chunk)
                        if size > MAX_ARCHIVE_SIZE:
                            raise ValueError('GitHub archive exceeds the download size limit.')
                        output.write(chunk)
                    output.seek(0)
                    try:
                        with tarfile.open(fileobj=output, mode='r:gz') as source:
                            members = source.getmembers()
                            if any(member.size < 0 for member in members):
                                raise tarfile.TarError('Invalid GitHub archive member size.')
                            if sum(member.size for member in members) > MAX_ARCHIVE_SIZE:
                                raise ValueError('GitHub archive exceeds the extraction size limit.')
                            roots = {PurePosixPath(member.name).parts[0] for member in members
                                     if PurePosixPath(member.name).parts}
                            if len(roots) != 1:
                                raise tarfile.TarError('Unexpected GitHub archive layout.')
                            root_name = roots.pop()
                            _extract_archive(source, destination, members)
                    except tarfile.TarError:
                        raise ValueError('GitHub response is not a safe tar.gz archive.') from None
            root = destination / unquote(root_name)
            if not root.is_dir():
                raise ValueError('GitHub archive has no repository root directory.')
            logger.info(f'[GitHub download] success repository={repository} ref={ref} bytes={size}')
            return root
    except requests.RequestException:
        if credentials is None:
            raise ValueError('GitHub archive request failed; check network access.') from None
        raise ValueError('GitHub archive request failed; check PAT permissions and network access.') from None


def _manifest_git_repositories(root):
    documents = (_read_yaml(root / 'pubspec.yaml'), _read_yaml(root / 'pubspec_overrides.yaml'))
    repositories = []
    for document in documents:
        for key in ('dependencies', 'dev_dependencies', 'dependency_overrides'):
            section = document.get(key) or {}
            if not isinstance(section, dict):
                continue
            for specification in section.values():
                if not isinstance(specification, dict):
                    continue
                repository = _repository(specification.get('git'))
                if repository:
                    repositories.append(repository)
    return repositories


def _github_redirect_is_private(url, response):
    if not response.is_redirect:
        return None
    target = requests.compat.urljoin(url, response.headers.get('Location', ''))
    parsed = urlsplit(target)
    return not (parsed.scheme == 'https' and parsed.hostname == 'codeload.github.com')


def _github_archive_status_is_private(status):
    """401 and 404 hide a private repository. Other statuses still use the public archive."""
    return status in (401, 404)


def _github_archive_is_private(repo, ref):
    url = f'https://github.com/{quote(repo, safe="/")}/archive/{quote(ref, safe="/")}.tar.gz'
    try:
        with requests.head(url, auth=_noop_auth, allow_redirects=False, timeout=(15, 30)) as response:
            redirected = _github_redirect_is_private(url, response)
            if redirected is not None:
                return redirected
            if response.status_code != 405:
                return _github_archive_status_is_private(response.status_code)
        with requests.get(url, auth=_noop_auth, stream=True, allow_redirects=False, timeout=(15, 30)) as response:
            redirected = _github_redirect_is_private(url, response)
            if redirected is not None:
                return redirected
            return _github_archive_status_is_private(response.status_code)
    except requests.RequestException:
        raise ValueError(f'Could not check Git dependency https://github.com/{repo}.') from None


def _git_access(host, repo, ref):
    """Return public, private, or unsupported. Does not save the archive."""
    if host == 'github.com':
        api = f'https://api.github.com/repos/{quote(repo, safe="/")}'
        try:
            with requests.get(api, auth=_noop_auth, timeout=(15, 30),
                              headers={'Accept': 'application/vnd.github+json',
                                       'X-GitHub-Api-Version': '2022-11-28'}) as response:
                if response.status_code == 200:
                    return 'public'
                if response.status_code == 404:
                    return 'private'
        except requests.RequestException:
            pass
        return 'private' if _github_archive_is_private(repo, ref) else 'public'
    url = f'https://{host}/plugins/gitiles/{quote(repo, safe="/")}/+archive/{quote(ref, safe="/")}.tar.gz'
    try:
        for _ in range(6):
            with requests.get(url, auth=_noop_auth, stream=True,
                              allow_redirects=False, timeout=(15, 30)) as response:
                target = _gitiles_redirect_target(url, host, response)
                if target:
                    url = target
                    continue
                prefix = b''
                if response.status_code == 200:
                    prefix = next(response.iter_content(2), b'')
                return _anonymous_gitiles_access(response.status_code, host, requests.get, prefix)
        raise ValueError('Too many Gitiles archive redirects.')
    except requests.RequestException:
        raise ValueError(f'Could not check Git dependency https://{host}/{repo}.') from None


def _anonymous_git_denied(repository):
    host, repo, git = repository
    return _git_access(host, repo, str(git.get('ref') or 'HEAD')) == 'private'


def _reject_private_git_without_credentials(input_dir):
    root = Path(input_dir).resolve()
    for repository in _manifest_git_repositories(root):
        if _anonymous_git_denied(repository):
            raise ValueError(
                f'Git dependency may be private: {repository[2]["url"]}. '
                'id and --git_token were not provided.')


@contextmanager
def gitiles_pub_dependencies(input_dir):
    _gitiles_host_cache.clear()
    credentials = gitiles_credentials.get()
    if credentials is None:
        _reject_private_git_without_credentials(input_dir)
        yield {}
        return
    user, token = credentials
    root = Path(input_dir).resolve()
    manifest = _read_yaml(root / 'pubspec.yaml')
    override_file = root / 'pubspec_overrides.yaml'
    overrides_doc = _read_yaml(override_file)
    root_overrides = (overrides_doc.get('dependency_overrides')
                      if 'dependency_overrides' in overrides_doc else manifest.get('dependency_overrides')) or {}
    dependencies = dict(manifest.get('dependencies') or {})
    dependencies.update(manifest.get('dev_dependencies') or {})
    dependencies.update(root_overrides)
    manifest_git = dict(manifest.get('dependencies') or {})
    manifest_git.update(manifest.get('dev_dependencies') or {})
    manifest_git.update(manifest.get('dependency_overrides') or {})
    override_specs = overrides_doc.get('dependency_overrides')
    if isinstance(override_specs, dict):
        manifest_git.update(override_specs)
    approved_hosts = set()
    for specification in manifest_git.values():
        if not isinstance(specification, dict):
            continue
        repository = _repository(specification.get('git'))
        if repository:
            approved_hosts.add(repository[0])
    locked = _read_yaml(root / 'pubspec.lock').get('packages', {})

    with tempfile.TemporaryDirectory(prefix='fosslight_gitiles_') as directory:
        temporary = Path(directory)
        archives = {}
        packages = {}
        pending = list(dependencies.items())
        while pending:
            name, specification = pending.pop(0)
            if name in root_overrides:
                specification = root_overrides[name]
            if not isinstance(specification, dict):
                continue
            repository = _repository(specification.get('git'))
            if repository is None:
                continue
            host, repo, git = repository
            ref = str(git.get('ref') or 'HEAD')
            lock = locked.get(name, {})
            desc = lock.get('description', {})
            if (lock.get('source') == 'git' and isinstance(desc, dict)
                    and desc.get('url') == git['url'] and (desc.get('ref') or 'HEAD') == (git.get('ref') or 'HEAD')
                    and PurePosixPath(desc.get('path') or '.') == PurePosixPath(git.get('path') or '.')
                    and desc.get('resolved-ref')):
                ref = str(desc['resolved-ref'])
            subpath_key = str(PurePosixPath(git.get('path') or '.'))
            if host == 'github.com':
                access = _git_access(host, repo, ref)
                logger.info(f'[Git access] host={host} repository={repo} visibility={access}')
                if access == 'private' and host not in approved_hosts:
                    raise ValueError(f'Refusing to send Git credentials to {host}.')
                request_credentials = credentials if access == 'private' and host in approved_hosts else None
                if request_credentials is not None:
                    ref = _github_resolved_commit(repo, ref, request_credentials)
                key = (host, repo, ref)
                if name in packages:
                    previous = packages[name]
                    if (previous['host'] != host or previous['repository'] != repo or previous['ref'] != ref
                            or previous['subpath'] != subpath_key):
                        raise ValueError(f'Conflicting Gitiles references for package: {name}; use dependency_overrides.')
                    continue
                archive_url = f'https://github.com/{quote(repo, safe="/")}/archive/{ref}.tar.gz'
                if key not in archives:
                    destination = temporary / str(len(archives))
                    destination.mkdir()
                    logger.info(f'Download GitHub archive: repository={repo} ref={ref}')
                    archives[key] = _download_github_archive(repo, ref, destination, request_credentials)
                archive_root = archives[key]
            else:
                key = (host, repo, ref)
                if name in packages:
                    previous = packages[name]
                    if (previous['host'] != host or previous['repository'] != repo or previous['ref'] != ref
                            or previous['subpath'] != subpath_key):
                        raise ValueError(f'Conflicting Gitiles references for package: {name}; use dependency_overrides.')
                    continue
                archive_url = f'https://{host}/a/plugins/gitiles/{quote(repo, safe="/")}/+archive/{quote(ref, safe="/")}.tar.gz'
                if key not in archives:
                    destination = temporary / str(len(archives))
                    destination.mkdir()
                    anonymous_url = archive_url.replace('/a/plugins/gitiles/', '/plugins/gitiles/', 1)
                    access = _download_gitiles_archive(
                        anonymous_url, destination, host, _noop_auth, authenticated=False, classify=True)
                    logger.info(f'[Git access] host={host} repository={repo} visibility={access}')
                    if access == 'unsupported':
                        logger.warning(f'Skip Git archive download for non-Gitiles host {host}.')
                        destination.rmdir()
                        continue
                    if access == 'private':
                        if host not in approved_hosts:
                            raise ValueError(f'Refusing to send Git credentials to {host}.')
                        logger.info(f'Download Gitiles archive: {archive_url}')
                        _download_archive(archive_url, destination, (host, user, token), authenticate=True)
                    archives[key] = destination
                archive_root = archives[key]
            subpath = PurePosixPath(str(git.get('path') or '.'))
            if subpath.is_absolute() or '..' in subpath.parts:
                raise ValueError('Gitiles package path must remain inside the archive.')
            package_dir = (archive_root / str(subpath)).resolve()
            if not package_dir.is_relative_to(archive_root.resolve()):
                raise ValueError('Gitiles package path escapes the archive.')
            package_manifest = _read_yaml(package_dir / 'pubspec.yaml')
            if package_manifest.get('name') != name:
                raise ValueError(f'Gitiles archive does not contain the requested package: {name}')
            homepage = ''
            if host == 'github.com':
                homepage = f'https://github.com/{quote(repo, safe="/")}/tree/{ref}'
                if str(subpath) != '.':
                    homepage += f'/{quote(str(subpath), safe="/")}'
            packages[name] = {'path': str(package_dir), 'url': git['url'], 'archive_url': archive_url,
                              'homepage': homepage, 'ref': ref, 'host': host, 'repository': repo,
                              'subpath': str(subpath)}
            pending.extend((package_manifest.get('dependencies') or {}).items())

        if not packages:
            yield {}
            return

        with preserve_pub_files(root):
            updated = dict(root_overrides)
            updated.update({name: {'path': info['path']} for name, info in packages.items()})
            overrides_doc['dependency_overrides'] = updated
            override_file.write_text(yaml.safe_dump(overrides_doc, sort_keys=False), encoding='utf-8')
            yield packages


@contextmanager
def preserve_pub_files(root, *extra_files):
    files = [*extra_files, *(root / name for name in ('pubspec_overrides.yaml', 'pubspec.lock',
                                                      '.flutter-plugins', '.flutter-plugins-dependencies'))]
    if any(path.is_symlink() for path in files):
        raise ValueError('Refusing to replace a symlinked Pub configuration file.')
    backup_dir = Path(tempfile.mkdtemp(prefix='.fosslight_pub_backup_', dir=root))
    dart_tool = root / '.dart_tool'
    dart_backup = backup_dir / dart_tool.name
    try:
        for path in files:
            if path.exists():
                shutil.copy2(path, backup_dir / path.name)
        if dart_tool.exists() or dart_tool.is_symlink():
            dart_tool.rename(dart_backup)
    except OSError:
        shutil.rmtree(backup_dir)
        raise
    try:
        yield
    finally:
        failed = []
        for path in files:
            backup = backup_dir / path.name
            try:
                if not backup.exists():
                    path.unlink(missing_ok=True)
                elif not path.is_symlink() and path.is_file() and path.read_bytes() == backup.read_bytes():
                    backup.unlink()
                else:
                    backup.replace(path)
            except OSError:
                failed.append(path.name)
        try:
            if dart_tool.is_symlink():
                dart_tool.unlink()
            elif dart_tool.exists():
                shutil.rmtree(dart_tool)
            if dart_backup.exists() or dart_backup.is_symlink():
                dart_backup.rename(dart_tool)
        except OSError:
            failed.append(dart_tool.name)
        if failed:
            message = f'Could not restore Pub configuration ({", ".join(failed)}); recovery directory: {backup_dir}'
            logger.error(message)
            raise OSError(message)
        backup_dir.rmdir()
