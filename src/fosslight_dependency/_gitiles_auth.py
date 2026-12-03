# Copyright (c) 2026 LG Electronics Inc.
# SPDX-License-Identifier: Apache-2.0
"""Credentials scoped to the current private Pub Git analysis."""

import argparse
from contextlib import contextmanager
from contextvars import ContextVar
import re


gitiles_credentials = ContextVar('gitiles_credentials', default=None)


def parse_gitiles_auth(value):
    parts = value.split('|', 1)
    if (len(parts) != 2 or not re.fullmatch(r'[^\s\x00-\x1f\x7f]+', parts[0])
            or not parts[1] or any(char in parts[1] for char in '\r\n\0')):
        raise argparse.ArgumentTypeError('Expected USER|AUTH_KEY (nonempty key).')
    return tuple(parts)


@contextmanager
def gitiles_auth(credentials):
    token = gitiles_credentials.set(credentials)
    try:
        yield
    finally:
        gitiles_credentials.reset(token)
