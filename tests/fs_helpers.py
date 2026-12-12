"""Filesystem capabilities shared by the offline suites."""

import unittest
from pathlib import Path


def symlink(link: Path, target: Path, *, target_is_directory: bool = False) -> None:
    try:
        link.symlink_to(target, target_is_directory=target_is_directory)
    except OSError as exc:
        if getattr(exc, "winerror", None) != 1314:
            raise
        raise unittest.SkipTest("Windows symlink privilege unavailable") from exc
