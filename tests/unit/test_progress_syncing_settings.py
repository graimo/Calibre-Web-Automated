# SPDX-License-Identifier: GPL-3.0-or-later
import sqlite3

import pytest

from cps.progress_syncing import settings

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("explicit_file", [False, True])
@pytest.mark.parametrize("enabled", [0, 1])
def test_direct_flag_lookup_preserves_custom_database_paths(tmp_path, monkeypatch, explicit_file, enabled):
    database = tmp_path / ("personal.db" if explicit_file else "cwa.db")
    with sqlite3.connect(database) as connection:
        connection.execute("CREATE TABLE cwa_settings (koreader_sync_enabled INTEGER)")
        connection.execute("INSERT INTO cwa_settings VALUES (?)", (enabled,))
    monkeypatch.setenv("CWA_DB_PATH", str(database if explicit_file else tmp_path))
    assert settings._read_setting_directly() is bool(enabled)
