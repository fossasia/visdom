#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Only the owner can read the cookie secret, also when the file is an old one."""

import logging
import os

import pytest

from visdom.utils import server_utils

pytestmark = [
    pytest.mark.unit,
    pytest.mark.skipif(os.name == "nt", reason="Windows has no POSIX file modes"),
]


@pytest.fixture
def secret(tmp_path, monkeypatch):
    monkeypatch.setattr(server_utils, "DEFAULT_ENV_PATH", str(tmp_path) + os.sep)
    return tmp_path / "COOKIE_SECRET"


@pytest.fixture
def old_secret(secret):
    secret.write_text("old")
    secret.chmod(0o644)
    return secret


@pytest.fixture
def refused_chmod(monkeypatch):
    def refuse(*args, **kwargs):
        raise PermissionError("not the owner")

    monkeypatch.setattr(os, "chmod", refuse)


def mode(path):
    return path.stat().st_mode & 0o777


def test_new_secret_is_private(secret):
    server_utils.set_cookie("new")
    assert mode(secret) == 0o600
    assert secret.read_text() == "new"


def test_old_file_is_private_before_the_new_secret_is_written(old_secret, monkeypatch):
    modes = []
    real_open = os.open

    def spy(path, *args, **kwargs):
        modes.append(mode(old_secret))
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", spy)
    server_utils.set_cookie("new")
    assert modes == [0o600]
    assert mode(old_secret) == 0o600
    assert old_secret.read_text() == "new"


def test_existing_file_is_tightened(old_secret):
    server_utils.restrict_to_owner(str(old_secret))
    assert mode(old_secret) == 0o600
    assert old_secret.read_text() == "old"


def test_missing_file_is_left_alone(secret, caplog):
    server_utils.restrict_to_owner(str(secret))
    assert not secret.exists()
    assert not caplog.records


def test_refused_chmod_only_warns(old_secret, refused_chmod, caplog):
    with caplog.at_level(logging.WARNING):
        server_utils.set_cookie("new")
    assert old_secret.read_text() == "new"
    assert "Other users may be able to read" in caplog.text
