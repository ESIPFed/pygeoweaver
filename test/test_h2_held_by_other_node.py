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


URL_SHARED = "jdbc:h2:file:/groups/x/h2/gw;AUTO_SERVER=true;INIT=create domain if not exists jsonb as text"
URL_PRIVATE = "jdbc:h2:file:/groups/x/h2/gw;RETENTION_TIME=0"


def _start(env, exc, jar_version="3.3.3", url=URL_SHARED):
    import pygeoweaver.server as server
    import pygeoweaver.utils as utils

    with patch.object(server, "ensure_geoweaver_runtime"), \
            patch.object(server, "download_geoweaver_jar"), \
            patch.object(server, "check_geoweaver_status", return_value=False), \
            patch.object(server, "prepare_h2_database_for_start", side_effect=exc), \
            patch.object(utils, "get_geoweaver_jar_version", return_value=jar_version), \
            patch.object(h2_utils, "get_database_url_from_properties", return_value=url), \
            patch.object(server, "check_os", return_value=1), \
            patch.object(server, "start_on_mac_linux") as start, \
            patch.object(server, "safe_exit") as safe_exit:
        server._start_locked()
    return start, safe_exit


def test_gw_start_joins_a_database_held_on_another_node(env, capsys):
    exc = h2_utils.H2DatabaseInUse("/groups/x/h2/gw.mv.db", "amd073.orc.gmu.edu")
    start, safe_exit = _start(env, exc)
    start.assert_called_once()
    safe_exit.assert_not_called()
    out = capsys.readouterr().out
    assert "held by the Geoweaver on amd073.orc.gmu.edu" in out and "joins it" in out
    assert "Error" not in out


@pytest.mark.parametrize(
    "jar_version,url,why",
    [
        ("3.3.0", URL_SHARED, "needs Geoweaver 3.3.1 or later"),
        (None, URL_SHARED, "needs Geoweaver 3.3.1 or later"),
        ("3.3.3", URL_PRIVATE, "no AUTO_SERVER=TRUE"),
        ("3.3.3", URL_SHARED.replace("true", "false", 1), "no AUTO_SERVER=TRUE"),
    ],
)
def test_gw_start_refuses_when_joining_cannot_work(env, capsys, jar_version, url, why):
    exc = h2_utils.H2DatabaseInUse("/groups/x/h2/gw.mv.db", "amd073.orc.gmu.edu")
    start, safe_exit = _start(env, exc, jar_version=jar_version, url=url)
    start.assert_not_called()
    safe_exit.assert_called_once_with(1)
    out = capsys.readouterr().out
    assert "already running on amd073.orc.gmu.edu" in out and why in out
    assert "maintenance failed" not in out


def test_gw_start_never_joins_a_holder_on_this_machine(env, capsys):
    exc = h2_utils.H2DatabaseInUse("/groups/x/h2/gw.mv.db", "hop044.orc.gmu.edu")
    start, safe_exit = _start(env, exc)
    start.assert_not_called()
    safe_exit.assert_called_once_with(1)
    assert "stop it first with `gw stop`" in capsys.readouterr().out


def test_agent_ensure_child_joins_a_database_held_on_another_node(env, monkeypatch):
    import pygeoweaver.agent.ensure as ensure
    import pygeoweaver.jdk_utils as jdk_utils
    import pygeoweaver.server as server
    import pygeoweaver.utils as utils

    monkeypatch.delenv(ensure.ALLOW_SECOND_ENV, raising=False)
    exc = h2_utils.H2DatabaseInUse("/groups/x/h2/gw.mv.db", "amd073.orc.gmu.edu")
    with patch.object(ensure, "start_lock"), \
            patch.object(ensure, "own_geoweaver_processes", return_value=[]), \
            patch.object(jdk_utils, "ensure_geoweaver_runtime"), \
            patch.object(utils, "download_geoweaver_jar"), \
            patch.object(utils, "check_os", return_value=1), \
            patch.object(utils, "get_geoweaver_jar_version", return_value="3.3.3"), \
            patch.object(h2_utils, "prepare_h2_database_for_start", side_effect=exc), \
            patch.object(h2_utils, "get_database_url_from_properties", return_value=URL_SHARED), \
            patch.object(server, "start_on_mac_linux") as start:
        ensure._child_start()
    start.assert_called_once()


def test_default_start_url_keeps_auto_server(env):
    url = h2_utils.get_safe_datasource_url_for_start()
    assert h2_utils.jdbc_url_has_auto_server(url)
