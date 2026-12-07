# SPDX-License-Identifier: GPL-3.0-or-later
import pytest

from cps import constants
from cps.render_template import cwa_update_available

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("installed,base,latest,expected", [
    ("CUSTOM-abc123", "v4.0.8", "v4.0.8", False),
    ("CUSTOM-abc123", "v4.0.8", "v4.0.9", True),
    ("CUSTOM-abc123", "v4.0.8", "v4.1.0", True),
    ("CUSTOM-abc123", "v4.0.8", "v4.0.7", False),
    ("CUSTOM-abc123", "v4.0.8", "v4.0.10", True),
    ("CUSTOM-abc123", "v4.0.8", "v0.0.0", False),
    ("CUSTOM-abc123", "v4.0.8", "", False),
    ("CUSTOM-abc123", "", "v4.0.8", False),
    ("v4.0.8", "", "V4.0.8", False),
    ("v4.0.7", "", "v4.0.8", True),
    ("v4.0.9", "", "v4.0.8", False),
])
def test_notice_compares_integrated_release_not_custom_build(monkeypatch, installed, base, latest, expected):
    monkeypatch.setattr(constants, "INSTALLED_VERSION", installed)
    monkeypatch.setattr(constants, "UPSTREAM_VERSION", base)
    monkeypatch.setattr(constants, "STABLE_VERSION", latest)
    assert cwa_update_available()[0] is expected
