# Copyright (c) 2026 LG Electronics Inc.
# SPDX-License-Identifier: Apache-2.0
"""Credentials scoped to the current private Pub Git analysis."""

import argparse
from contextlib import contextmanager
from contextvars import ContextVar
import re


gitiles_credentials = ContextVar('gitiles_credentials', default=None)


def parse_git_id(value):
    if not re.fullmatch(r'[^\s\x00-\x1f\x7f]+', value or ''):
        raise argparse.ArgumentTypeError(
            'id must be a nonempty value without spaces or control characters.')
    return value


def parse_git_token(value):
    if not value or any(char in value for char in '\r\n\0'):
        raise argparse.ArgumentTypeError(
            'git_token must be a nonempty token or password without CR, LF, or NUL.')
    return value


@contextmanager
def gitiles_auth(credentials):
    token = gitiles_credentials.set(credentials)
    try:
        yield
    finally:
        gitiles_credentials.reset(token)
