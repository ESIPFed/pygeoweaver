"""A database held by a Geoweaver JVM (on this host or on another node of a shared file
system) must be reported as in use: never as damaged, never "recovered"."""
from unittest.mock import patch

import pytest

import pygeoweaver.h2_utils as h2_utils

LOCKED_TEXT = (
    'Database may be already in use: "/groups/x/h2/gw.mv.db". Possible solutions: close all other '
    'connection(s); use the server mode [90020-224] Caused by: org.h2.mvstore.MVStoreException: '
    "The file is locked: /groups/x/h2/gw.mv.db [2.2.224/7]"
)


def _db(tmp_path, holder="amd073.orc.gmu.edu"):
    d = tmp_path / "h2"
    d.mkdir(parents=True, exist_ok=True)
    (d / "gw.mv.db").write_bytes(b"x" * 4096)
    if holder:
        (d / "gw.lock.db").write_text(
            "#FileLock\n#Wed Dec 02 11:00:48 EST 2026\nserver=172.16.130.73\\:43325\n"
            f"hostName={holder}\nmethod=file\nid=1a2377ca\n",
            encoding="utf-8",
        )
    return str(d / "gw")


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(h2_utils, "get_home_dir", lambda: str(tmp_path))
    monkeypatch.setattr(h2_utils, "H2_AUTO_MAINTENANCE", True)
    monkeypatch.setattr(h2_utils, "H2_LOCK_RETRY_DELAY_SECONDS", 0)
    monkeypatch.setattr(h2_utils, "is_geoweaver_process_running", lambda: False)
    monkeypatch.setattr(h2_utils, "ensure_h2_safe_datasource_url", lambda: False)
    monkeypatch.setattr(h2_utils, "_local_host_names", lambda: {"hop044", "hop044.orc.gmu.edu"})
    return tmp_path


def test_mvstore_lock_message_is_locked_not_fatal():
    assert h2_utils.classify_h2_error(LOCKED_TEXT) == "locked"
    assert h2_utils.classify_h2_error("MVStoreException: File corrupted in chunk 12") == "fatal"


def test_lock_holder_is_read_from_lock_file(env):
    db = _db(env)
    assert h2_utils.read_h2_lock_holder(db) == "amd073.orc.gmu.edu"
    assert h2_utils.h2_holder_is_remote(db) is True
    assert h2_utils.read_h2_lock_holder(_db(env / "other", holder=None)) is None


def test_start_on_other_node_reports_in_use_and_never_recovers(env):
    db = _db(env)
    probes = []

    def probe(*a, **k):
        probes.append(1)
        return False, "locked"

    with patch.object(h2_utils, "probe_h2_database", side_effect=probe), \
            patch.object(h2_utils, "restore_database_from_backup") as restore, \
            patch.object(h2_utils, "move_matching_db_files") as move, \
            patch.object(h2_utils, "_find_recoverable_work_dirs") as find:
        with pytest.raises(h2_utils.H2DatabaseInUse) as err:
            h2_utils.run_automatic_h2_maintenance("start", db_path=db)
    restore.assert_not_called()
    move.assert_not_called()
    find.assert_not_called()
    assert err.value.holder_host == "amd073.orc.gmu.edu" and err.value.remote
    msg = err.value.describe()
    assert "already running on amd073.orc.gmu.edu" in msg and "gw stop" in msg
    # a remote holder is not waited for: guard pre-check, one probe in the wait loop, one to classify
    assert len(probes) == 3


def test_recovery_refuses_a_locked_database(env):
    db = _db(env)
    with patch.object(h2_utils, "probe_h2_database", return_value=(False, "locked")), \
            patch.object(h2_utils, "restore_database_from_backup") as restore, \
            patch.object(h2_utils, "_find_recoverable_work_dirs") as find:
        assert h2_utils.recover_from_interrupted_maintenance(db) is False
    restore.assert_not_called()
    find.assert_not_called()


def test_local_jvm_at_start_is_in_use(env, monkeypatch):
    db = _db(env, holder=None)
    monkeypatch.setattr(h2_utils, "is_geoweaver_process_running", lambda: True)
    with pytest.raises(h2_utils.H2DatabaseInUse):
        h2_utils.run_automatic_h2_maintenance("start", db_path=db)
    assert h2_utils.run_automatic_h2_maintenance("stop", db_path=db) is True


def test_gw_start_prints_holder_and_exits_1(env, capsys):
    import pygeoweaver.server as server

    exc = h2_utils.H2DatabaseInUse("/groups/x/h2/gw.mv.db", "amd073.orc.gmu.edu")
    with patch.object(server, "ensure_geoweaver_runtime"), \
            patch.object(server, "download_geoweaver_jar"), \
            patch.object(server, "check_geoweaver_status", return_value=False), \
            patch.object(server, "prepare_h2_database_for_start", side_effect=exc), \
            patch.object(server, "start_on_mac_linux") as start, \
            patch.object(server, "safe_exit") as safe_exit:
        server._start_locked()
    start.assert_not_called()
    safe_exit.assert_called_once_with(1)
    out = capsys.readouterr().out
    assert "already running on amd073.orc.gmu.edu" in out and "maintenance failed" not in out
