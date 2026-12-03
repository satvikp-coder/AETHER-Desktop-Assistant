"""Background workers and native global-hotkey integration for the UI."""

from __future__ import annotations

import inspect
import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

from PySide6.QtCore import QObject, QThread, Signal

from aether.core.contracts import ApprovalRequest, ConfirmationHandler, EventHandler

_LOGGER = logging.getLogger(__name__)


class AgentRunner(Protocol):
    """The small portion of the agent API used by the UI."""

    def run(self, text: str, cancellation: Callable[[], bool] | None = None) -> str:
        """Execute one prompt and return its final response."""


class ModelPreparer(Protocol):
    """The small portion of the model manager API used by the UI."""

    def prepare(
        self,
        progress: Callable[[str, int | None], None] | None = None,
    ) -> object:
        """Prepare and return the selected local model."""


AgentFactory = Callable[[ConfirmationHandler, EventHandler], AgentRunner]


@dataclass
class _PendingApproval:
    request_id: str
    decided: threading.Event = field(default_factory=threading.Event)
    approved: bool = False


class AgentWorker(QThread):
    """Run one agent prompt without blocking the Qt event loop.

    Agent confirmation callbacks execute on this thread. They wait on a native
    event while the modal Qt dialog is handled on the GUI thread. Cancellation
    always releases that event and resolves the request as denied.
    """

    event_emitted = Signal(str, str)
    run_completed = Signal(str)
    run_failed = Signal(str)
    run_cancelled = Signal()
    confirmation_requested = Signal(object)

    def __init__(
        self,
        agent_factory: AgentFactory,
        text: str,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._agent_factory = agent_factory
        self._text = text
        self._cancelled = threading.Event()
        self._approval_lock = threading.Lock()
        self._pending_approval: _PendingApproval | None = None

    @property
    def cancellation_requested(self) -> bool:
        return self._cancelled.is_set()

    def run(self) -> None:
        try:
            if self._cancelled.is_set():
                self.run_cancelled.emit()
                return
            agent = self._agent_factory(self.request_confirmation, self._emit_event)
            run_method = agent.run
            if "cancellation" in inspect.signature(run_method).parameters:
                response = run_method(self._text, cancellation=self._cancelled.is_set)
            else:
                response = run_method(self._text)
            if self._cancelled.is_set():
                self.run_cancelled.emit()
            else:
                self.run_completed.emit(response)
        except Exception as exc:
            if self._cancelled.is_set():
                self.run_cancelled.emit()
            else:
                self.run_failed.emit(f"{type(exc).__name__}: {exc}")
        finally:
            self._release_approval(False)

    def _emit_event(self, event: str, message: str) -> None:
        self.event_emitted.emit(event, message)

    def request_confirmation(self, request: ApprovalRequest) -> bool:
        """Block the agent thread until the GUI approves, denies, or cancels."""
        if self._cancelled.is_set():
            return False
        pending = _PendingApproval(request.request_id)
        with self._approval_lock:
            if self._cancelled.is_set():
                return False
            self._pending_approval = pending
        self.confirmation_requested.emit(request)
        pending.decided.wait()
        with self._approval_lock:
            if self._pending_approval is pending:
                self._pending_approval = None
        return pending.approved and not self._cancelled.is_set()

    def resolve_confirmation(self, request_id: str, approved: bool) -> None:
        """Release a pending approval; stale dialog answers are ignored."""
        with self._approval_lock:
            pending = self._pending_approval
            if pending is None or pending.request_id != request_id:
                return
            pending.approved = approved and not self._cancelled.is_set()
            pending.decided.set()

    def _release_approval(self, approved: bool) -> None:
        with self._approval_lock:
            pending = self._pending_approval
            if pending is not None:
                pending.approved = approved and not self._cancelled.is_set()
                pending.decided.set()

    def stop(self) -> None:
        """Request cooperative cancellation and immediately unblock approval."""
        self._cancelled.set()
        self.requestInterruption()
        self._release_approval(False)


class ModelPreparationWorker(QThread):
    """Load or download the selected model away from the GUI thread."""

    progress_changed = Signal(str, object)
    model_prepared = Signal(object)
    preparation_failed = Signal(str)
    preparation_cancelled = Signal()

    def __init__(
        self,
        manager: ModelPreparer,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._manager = manager
        self._cancelled = threading.Event()

    def run(self) -> None:
        try:
            if self._cancelled.is_set():
                self.preparation_cancelled.emit()
                return
            model = self._manager.prepare(progress=self._report_progress)
            if self._cancelled.is_set():
                self.preparation_cancelled.emit()
            else:
                self.model_prepared.emit(model)
        except Exception as exc:
            if self._cancelled.is_set():
                self.preparation_cancelled.emit()
            else:
                self.preparation_failed.emit(f"{type(exc).__name__}: {exc}")

    def _report_progress(self, message: str, percentage: int | None) -> None:
        self.progress_changed.emit(message, percentage)

    def stop(self) -> None:
        self._cancelled.set()
        self.requestInterruption()


def _pynput_hotkey(hotkey: str) -> str:
    """Accept friendly named keys while producing pynput's canonical syntax."""
    named_keys = {"space", "enter", "tab", "esc", "backspace", "delete", "insert"}
    parts = []
    for raw_part in hotkey.split("+"):
        part = raw_part.strip()
        if part.casefold() in named_keys:
            part = f"<{part.casefold()}>"
        parts.append(part)
    return "+".join(parts)


class GlobalHotkey(QObject):
    """A lazily imported pynput global hotkey with a Qt-safe callback."""

    toggle_requested = Signal()

    def __init__(self, hotkey: str, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._hotkey = hotkey
        self._listener: Any | None = None

    @property
    def running(self) -> bool:
        return self._listener is not None

    def start(self) -> str | None:
        """Start listening, returning a user-facing error instead of raising."""
        self.stop()
        try:
            from pynput import keyboard
        except (ImportError, ModuleNotFoundError) as exc:
            return f"Global hotkey unavailable: {exc}. Install pynput to enable Alt+Space."
        try:
            listener = keyboard.GlobalHotKeys({_pynput_hotkey(self._hotkey): self.toggle_requested.emit})
            listener.daemon = True
            listener.start()
            self._listener = listener
        except Exception as exc:
            return f"Could not register {self._hotkey}: {exc}"
        return None

    def stop(self) -> None:
        listener, self._listener = self._listener, None
        if listener is not None:
            try:
                listener.stop()
            except Exception as exc:
                _LOGGER.warning("Global hotkey listener shutdown reported: %s", exc)
