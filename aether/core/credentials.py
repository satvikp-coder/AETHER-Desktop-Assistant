"""NVIDIA credential lookup and OS keyring persistence.

Secrets are never written to AETHER's JSON settings or logged by this module.
The environment takes precedence so temporary credentials do not modify the
user's saved keyring entry.
"""

from __future__ import annotations

import os
from types import ModuleType
from typing import Any

KEYRING_SERVICE = "AETHER"
KEYRING_ACCOUNT = "NVIDIA_API_KEY"
_ENVIRONMENT_VARIABLES = ("NVIDIA_API_KEY", "NVIDIA_NIM_API_KEY")


def _keyring_backend() -> ModuleType:
    try:
        import keyring
    except ImportError as exc:
        raise RuntimeError(
            "Saving an NVIDIA API key requires the optional 'keyring' package. "
            "Install keyring or set NVIDIA_API_KEY in the environment."
        ) from exc
    return keyring


def get_nvidia_api_key() -> str | None:
    """Return an environment or keyring key, without exposing it in errors."""
    for variable in _ENVIRONMENT_VARIABLES:
        value = os.environ.get(variable, "").strip()
        if value:
            return value

    try:
        backend = _keyring_backend()
        value = backend.get_password(KEYRING_SERVICE, KEYRING_ACCOUNT)
    except Exception:
        # A missing or locked OS credential backend is equivalent to no saved
        # key for fallback eligibility. Saving/deleting still report failures.
        return None
    if not isinstance(value, str):
        return None
    return value.strip() or None


def save_nvidia_api_key(api_key: str) -> None:
    """Save a non-empty NVIDIA key in the OS keyring, never in JSON settings."""
    if not isinstance(api_key, str) or not api_key.strip():
        raise ValueError("The NVIDIA API key must be a non-empty string.")
    backend = _keyring_backend()
    try:
        backend.set_password(KEYRING_SERVICE, KEYRING_ACCOUNT, api_key.strip())
    except Exception as exc:
        # Backend exceptions can contain call arguments; do not echo them.
        raise RuntimeError(
            f"Could not save the NVIDIA API key in the OS keyring ({type(exc).__name__})."
        ) from exc


def delete_nvidia_api_key() -> None:
    """Delete the saved key; an already absent keyring entry is success."""
    backend = _keyring_backend()
    try:
        backend.delete_password(KEYRING_SERVICE, KEYRING_ACCOUNT)
    except Exception as exc:
        errors: Any = getattr(backend, "errors", None)
        not_found = getattr(errors, "PasswordDeleteError", None)
        if isinstance(not_found, type) and isinstance(exc, not_found):
            return
        raise RuntimeError(
            f"Could not delete the NVIDIA API key from the OS keyring ({type(exc).__name__})."
        ) from exc
