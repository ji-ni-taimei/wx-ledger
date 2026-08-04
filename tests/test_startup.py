from __future__ import annotations

import os
import socket
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

import pytest

import app as app_module


ROOT = Path(__file__).resolve().parents[1]


@contextmanager
def instance_state(acquired: bool) -> Iterator[bool]:
    yield acquired


def test_port_probe_detects_listening_server() -> None:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = listener.getsockname()[1]

        assert app_module._port_is_in_use("127.0.0.1", port)


@pytest.mark.parametrize("host", ["127.0.0.1", "127.0.0.2", "localhost", "::1", "[::1]"])
def test_loopback_host_validation_accepts_only_local_variants(host: str) -> None:
    assert app_module._is_loopback_host(host)


@pytest.mark.parametrize("host", ["0.0.0.0", "::", "192.168.1.10", "example.invalid", ""])
def test_loopback_host_validation_rejects_external_or_wildcard_hosts(host: str) -> None:
    assert not app_module._is_loopback_host(host)


def test_main_rejects_non_loopback_host_before_startup(
    monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.setattr(sys, "argv", ["app.py", "--host", "0.0.0.0", "--no-open"])
    monkeypatch.setattr(
        app_module,
        "create_app",
        lambda *_args: pytest.fail("非回环地址不应初始化应用"),
    )

    with pytest.raises(SystemExit) as exc_info:
        app_module.main()

    assert exc_info.value.code == 2
    assert "仅允许回环地址" in capsys.readouterr().err


def test_server_url_brackets_ipv6_loopback() -> None:
    assert app_module._server_url("::1", 8765) == "http://[::1]:8765"
    assert app_module._server_url("[::1]", 8765) == "http://[::1]:8765"
    assert app_module._server_url("127.0.0.1", 8765) == "http://127.0.0.1:8765"


@pytest.mark.skipif(os.name != "nt", reason="Windows 命名互斥量仅在 Windows 上使用")
def test_single_instance_mutex_rejects_second_holder() -> None:
    port = 50_000 + os.getpid() % 10_000

    with app_module._single_instance(port) as first:
        with app_module._single_instance(port) as second:
            assert first is True
            assert second is False


def test_main_reports_existing_instance(monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    monkeypatch.setattr(sys, "argv", ["app.py", "--no-open"])
    monkeypatch.setattr(
        app_module,
        "_single_instance",
        lambda _port: instance_state(False),
    )
    monkeypatch.setattr(
        app_module,
        "_port_is_in_use",
        lambda *_args: pytest.fail("已有实例时不应继续检查端口"),
    )

    with pytest.raises(SystemExit) as exc_info:
        app_module.main()

    assert exc_info.value.code == app_module.ALREADY_RUNNING_EXIT_CODE
    assert "已在运行" in capsys.readouterr().err


def test_main_rejects_occupied_port_before_database_init(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "argv", ["app.py", "--no-open"])
    monkeypatch.setattr(
        app_module,
        "_single_instance",
        lambda _port: instance_state(True),
    )
    monkeypatch.setattr(app_module, "_port_is_in_use", lambda *_args: True)
    monkeypatch.setattr(
        app_module,
        "create_app",
        lambda *_args: pytest.fail("端口被占用时不应初始化应用或数据库"),
    )

    with pytest.raises(SystemExit, match="端口 8765 已被占用"):
        app_module.main()


def test_main_uses_daemon_browser_timer(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    timer_instances = []
    run_options = {}
    database = tmp_path / "ledger.db"

    class FakeRuntimeApp:
        config = {"DB_PATH": database}

        def run(self, **options) -> None:
            run_options.update(options)

    class FakeTimer:
        def __init__(self, interval, callback):
            self.interval = interval
            self.callback = callback
            self.daemon = False
            self.started = False
            timer_instances.append(self)

        def start(self) -> None:
            self.started = True

    monkeypatch.setattr(
        sys,
        "argv",
        ["app.py", "--db", str(database), "--port", "8877"],
    )
    monkeypatch.setattr(
        app_module,
        "_single_instance",
        lambda _port: instance_state(True),
    )
    monkeypatch.setattr(app_module, "_port_is_in_use", lambda *_args: False)
    monkeypatch.setattr(app_module, "create_app", lambda _config: FakeRuntimeApp())
    monkeypatch.setattr(app_module.threading, "Timer", FakeTimer)

    app_module.main()

    assert len(timer_instances) == 1
    assert timer_instances[0].interval == 1.0
    assert timer_instances[0].daemon is True
    assert timer_instances[0].started is True
    assert run_options == {
        "host": "127.0.0.1",
        "port": 8877,
        "debug": False,
        "use_reloader": False,
    }


def test_start_batch_preserves_auto_import_argument() -> None:
    script = (ROOT / "start.bat").read_text(encoding="ascii")

    assert 'app.py %*' in script
    assert 'app.py --no-auto-import %*' not in script
