from __future__ import annotations

import logging
import sys
from pathlib import Path


def configure_logging(
    level: str = "WARNING",
    log_file: Path | None = None,
) -> None:
    """Configure grind's logging hierarchy.

    Call this once at CLI entry before any other grind imports do real work.
    The ``grind`` logger is the root for all submodules; stderr gets a clean
    timestamped format at the requested level.  If *log_file* is given a
    second handler writes the same records to that path (always at the same
    level so the file is a complete trace).
    """
    root = logging.getLogger("grind")
    root.setLevel(getattr(logging, level.upper(), logging.WARNING))

    if root.handlers:
        # Already configured (e.g. in tests); skip re-registration.
        return

    fmt = logging.Formatter(
        "%(asctime)s %(levelname)-8s %(name)s  %(message)s",
        datefmt="%H:%M:%S",
    )

    stderr_handler = logging.StreamHandler(sys.stderr)
    stderr_handler.setFormatter(fmt)
    root.addHandler(stderr_handler)

    if log_file is not None:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        file_handler = logging.FileHandler(log_file, encoding="utf-8")
        file_handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)-8s %(name)s  %(message)s")
        )
        root.addHandler(file_handler)
