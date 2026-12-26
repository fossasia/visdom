#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Tests for compiled template caching behavior in server settings."""

import pytest

from visdom.server.app import tornado_settings

pytestmark = pytest.mark.integration


def test_compiled_template_cache_enabled_by_default(app_factory, monkeypatch):
    """Production mode leaves Tornado's compiled template cache enabled."""
    assert "compiled_template_cache" not in tornado_settings
    monkeypatch.setitem(tornado_settings, "debug", False)
    app = app_factory()
    assert app.settings.get("compiled_template_cache", True) is True
