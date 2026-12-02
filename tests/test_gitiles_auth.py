# Copyright (c) 2026 LG Electronics Inc.
# SPDX-License-Identifier: Apache-2.0
import argparse
import os
import sys

import pytest

from fosslight_dependency._gitiles_auth import gitiles_auth, gitiles_credentials, parse_gitiles_auth
from fosslight_dependency import cli


def test_parse_keeps_password_characters():
    assert parse_gitiles_auth('test.user|wall.example|p@ss+word|tail') == (
        'wall.example', 'test.user', 'p@ss+word|tail')


@pytest.mark.parametrize('value', [
    'user', 'user|wall.example', 'user|wall.example|', 'wall.example@user@private',
    'user|-host|private', '-user|host|private', 'user|host/path|private',
    'user|host|private\nvalue', 'user|host|private\0value',
])
def test_parse_errors_do_not_echo_password(value):
    with pytest.raises(argparse.ArgumentTypeError) as error:
        parse_gitiles_auth(value)
    assert 'private' not in str(error.value)


def test_credentials_stay_out_of_environment_and_reset_on_error():
    before = dict(os.environ)
    credentials = ('wall.example', 'test.user', 'dummy-secret')
    with pytest.raises(RuntimeError, match='scan failed'):
        with gitiles_auth(credentials):
            assert gitiles_credentials.get() == credentials
            assert dict(os.environ) == before
            raise RuntimeError('scan failed')
    assert gitiles_credentials.get() is None


@pytest.mark.parametrize('option', ['--git-ssh-auth', '-dw'])
def test_dependency_cli_auth(monkeypatch, option):
    def scan(*args, **kwargs):
        assert gitiles_credentials.get() == ('wall.example', 'test.user', 'dummy')

    monkeypatch.setattr(cli, 'run_dependency_scanner', scan)
    monkeypatch.setattr(sys, 'argv', ['fosslight_dependency', option, 'test.user|wall.example|dummy'])
    cli.main()
    assert gitiles_credentials.get() is None
