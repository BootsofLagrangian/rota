# Adapted from CCSwap 0.38.0 (MIT), Copyright (c) 2026 Onur Cetinkol.
# See LICENSES/ccswap.txt and docs/upstream.md.

"""Atomic base64 credential files, shared by the per-account backups and the unclaimed stash."""

from __future__ import annotations

import base64
import os
import sys
import tempfile
from pathlib import Path

from rota.system.files import replace_with_retry


def atomic_b64_write(credentials_dir: Path, target: Path, credentials: str) -> None:
    """Atomically write a base64-encoded credential file (0600), staging the temp file in `credentials_dir`."""
    credentials_dir.mkdir(parents=True, exist_ok=True)
    enc_file = target
    encoded = base64.b64encode(credentials.encode("utf-8")).decode("utf-8")
    fd, tmp_path = tempfile.mkstemp(dir=str(credentials_dir), suffix=".tmp")
    try:
        os.write(fd, encoded.encode("utf-8"))
        os.close(fd)
        fd = -1
        replace_with_retry(tmp_path, str(enc_file))
        if sys.platform != "win32":
            os.chmod(str(enc_file), 0o600)
    except BaseException:
        if fd >= 0:
            os.close(fd)
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
