from __future__ import annotations

import json
import subprocess
import sys
import time
import uuid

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
    application = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    server = QtNetwork.QLocalServer()
    channel = f"aether-activation-test-{uuid.uuid4().hex}"
    assert server.listen(channel)

    client_code = (
        "import sys; "
        "from PySide6.QtCore import QCoreApplication; "
        "import aether.ui.app as app_module; "
        f"app_module._INSTANCE_CHANNEL = {channel!r}; "
        "app = QCoreApplication([]); "
        "sys.exit(0 if app_module._signal_existing_instance() else 2)"
    )
    client = subprocess.Popen([sys.executable, "-c", client_code])
    try:
        deadline = time.monotonic() + 10
        while not server.hasPendingConnections() and time.monotonic() < deadline:
            application.processEvents()
            server.waitForNewConnection(50)
        socket = server.nextPendingConnection()
        assert socket is not None
        received = bytearray()
        socket.readyRead.connect(lambda: received.extend(socket.readAll()))
        received.extend(socket.readAll())
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and bytes(received).strip() != b"show":
            application.processEvents()
            time.sleep(0.01)
        assert bytes(received).strip() == b"show"
        socket.disconnectFromServer()
        assert client.wait(timeout=3) == 0
    finally:
        if client.poll() is None:
            client.kill()
            client.wait(timeout=3)
        server.close()
