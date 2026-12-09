"""Optional data-directory root for CLI defaults.

``WECHAT_STUDIO_DATA`` is consulted only when a default path is chosen. An
empty or unset value keeps the historical relative paths, so a checkout keeps
working from the current directory on macOS and Linux. An explicit ``--state``
or ``--output`` is never rewritten.
"""

import os
from pathlib import Path

from .safety import WorkflowError

DATA_ENV = "WECHAT_STUDIO_DATA"


def data_root():
    raw = os.environ.get(DATA_ENV, "")
    if not isinstance(raw, str):
        raise WorkflowError("invalid_data_dir")
    if any(char in raw for char in ("\x00", "\n", "\r")):
        raise WorkflowError("invalid_data_dir")
    raw = raw.strip()
    if not raw:
        return None
    return Path(raw)


def relocated(fallback):
    """Place one repository-relative default under the data directory, if set."""
    if (not isinstance(fallback, str) or not fallback or fallback.startswith("/")
            or ".." in Path(fallback).parts):
        raise WorkflowError("invalid_data_dir")
    root = data_root()
    if root is None:
        return fallback
    return str(root / fallback)
