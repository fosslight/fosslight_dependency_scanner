# Copyright (c) 2026 LG Electronics Inc.
# SPDX-License-Identifier: Apache-2.0
"""Credentials scoped to the current Gitiles analysis."""

import argparse
from contextlib import contextmanager
from contextvars import ContextVar
import re


gitiles_credentials = ContextVar('gitiles_credentials', default=None)


def parse_gitiles_auth(value):
    if value == 'skip':
        return value
    parts = value.split('|', 2)
    if (len(parts) != 3 or not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.-]*', parts[0])
            or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9.-]*', parts[1]) or not parts[2]
            or any(char in parts[2] for char in '\r\n\0')):
        raise argparse.ArgumentTypeError('Expected skip or USER|DOMAIN|AUTH_KEY (DNS domain, nonempty user/key).')
    user, host, password = parts
    return host, user, password


@contextmanager
def gitiles_auth(credentials):
    token = gitiles_credentials.set(credentials)
    try:
        yield
    finally:
        gitiles_credentials.reset(token)
