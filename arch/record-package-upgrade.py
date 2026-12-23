#!/usr/bin/env python3
"""Record a package-upgrade transaction; invoked as root by pacman."""

import os
from pathlib import Path
import tempfile
import time


def record(directory=Path("/var/lib/linux-status-mqtt")):
    try:
        directory.mkdir(mode=0o755, parents=True)
    except FileExistsError:
        pass
    else:
        directory.chmod(0o755)
    path = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", dir=directory, delete=False) as stream:
            path = Path(stream.name)
            stream.write(f"{int(time.time())}\n")
            stream.flush()
            os.fchmod(stream.fileno(), 0o644)
            os.fsync(stream.fileno())
        path.replace(directory / "last-package-upgrade")
    finally:
        if path is not None:
            path.unlink(missing_ok=True)


if __name__ == "__main__":
    record()
