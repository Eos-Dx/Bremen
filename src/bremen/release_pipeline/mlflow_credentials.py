"""MLflow client credentials for the pinned MLflow client subprocesses.

When the local MLflow server runs with basic-auth, the private runner profile
names a credential *file* (never a credential) in ``XRD_MLFLOW_CREDENTIALS_FILE``.
The file uses MLflow's own credentials format::

    [mlflow]
    mlflow_tracking_username = <service account>
    mlflow_tracking_password = <password>

It must be a regular file (not a symlink) owned by the running account with no
group/other permission bits. Its values are handed only to the MLflow client
subprocesses (``XRD_MLFLOW_PYTHON``: resolve and MLflow-backed scoring
harnesses), never to Workers, ONNX tooling, stage reports, events or logs.
Unset variable -> unauthenticated client (MLflow without auth), unchanged.
"""

from __future__ import annotations

import configparser
import os
import stat
from pathlib import Path

from bremen.release_pipeline.errors import StageBlocked

ENV_NAME = "XRD_MLFLOW_CREDENTIALS_FILE"
_SECTION = "mlflow"


def mlflow_client_env(path_value: str) -> dict[str, str]:
    """Return MLFLOW_TRACKING_USERNAME/PASSWORD for an MLflow client subprocess."""
    if not path_value:
        return {}
    path = Path(path_value)
    if not path.is_absolute():
        raise StageBlocked("MLFLOW_CREDENTIALS_INVALID", f"{ENV_NAME} must be absolute")
    try:
        st = os.lstat(path)
    except OSError:
        raise StageBlocked("MLFLOW_CREDENTIALS_INVALID", f"{ENV_NAME} not readable") from None
    if not stat.S_ISREG(st.st_mode):
        raise StageBlocked("MLFLOW_CREDENTIALS_INVALID", f"{ENV_NAME} must be a regular file")
    if st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) & 0o077:
        raise StageBlocked("MLFLOW_CREDENTIALS_INVALID", f"{ENV_NAME} must be owner-only (0600)")
    parser = configparser.ConfigParser(interpolation=None)
    try:
        parser.read_string(path.read_text(encoding="utf-8"))
        user = parser.get(_SECTION, "mlflow_tracking_username").strip()
        password = parser.get(_SECTION, "mlflow_tracking_password").strip()
    except (OSError, UnicodeDecodeError, configparser.Error):
        raise StageBlocked("MLFLOW_CREDENTIALS_INVALID", f"{ENV_NAME} unreadable or malformed") from None
    if not user or not password:
        raise StageBlocked("MLFLOW_CREDENTIALS_INVALID", f"{ENV_NAME} incomplete")
    return {"MLFLOW_TRACKING_USERNAME": user, "MLFLOW_TRACKING_PASSWORD": password}
