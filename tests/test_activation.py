from __future__ import annotations

import json
import threading
import time

import pytest

from aether.core.config import Settings


def test_visible_startup_is_default_and_legacy_hidden_setting_migrates(tmp_path) -> None:
    assert Settings().start_in_tray is False
    path = tmp_path / "legacy.json"
    path.write_text(json.dumps({"start_in_tray": True}), encoding="utf-8")

    migrated = Settings.load(path)

    assert migrated.start_in_tray is False
    assert migrated.ui_schema_version == 1


def test_onboarding_status_accepts_utf8_bom(tmp_path) -> None:
    from aether.ui.onboarding import should_show_onboarding

    (tmp_path / "onboarding.json").write_text('\ufeff{"first_run_complete": true}', encoding="utf-8")

    assert should_show_onboarding(False, tmp_path) is False


def test_second_instance_activation_uses_local_channel() -> None:
    QtNetwork = pytest.importorskip("PySide6.QtNetwork")
    QtWidgets = pytest.importorskip("PySide6.QtWidgets")
    from aether.ui import app as app_module

    application = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    server = QtNetwork.QLocalServer()
    assert server.listen(app_module._INSTANCE_CHANNEL)

    result: list[bool] = []
    worker = threading.Thread(target=lambda: result.append(app_module._signal_existing_instance()))
    worker.start()
    if not server.hasPendingConnections():
        server.waitForNewConnection(2000)
    socket = server.nextPendingConnection()
    assert socket is not None
    received = bytearray()
    socket.readyRead.connect(lambda: received.extend(socket.readAll()))
    # The client can finish writing before this test accepts the pending
    # connection. Drain bytes that arrived before readyRead was connected.
    received.extend(socket.readAll())
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        # Process the server even when the client worker has already returned;
        # otherwise its queued readyRead notification is never delivered.
        application.processEvents()
        if bytes(received).strip() == b"show":
            break
        time.sleep(0.01)
    worker.join(timeout=1)
    assert result == [True]
    assert bytes(received).strip() == b"show"
    socket.disconnectFromServer()
    server.close()
