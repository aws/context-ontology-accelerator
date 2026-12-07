# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A walker over sealed suite result files that never opens a cohort's folder, for the refusal-registry tests."""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

COHORT_SEAL_PREFIX = "suite-cohort-"
"""Reference-result folders that the code must never inspect."""


def _cohort_seal(name: str) -> bool:
    return name.lower().startswith(COHORT_SEAL_PREFIX)


class SealedSuiteLinkError(RuntimeError):
    """A FOR_SEAL file with more than one hard link: it may be a cohort file, so it is never read."""


def _inside_cohort(path: Path) -> bool:
    """Whether ``path``, with every link resolved, is or sits inside a cohort folder."""
    resolved = path.resolve()
    return any(_cohort_seal(part.name) for part in (resolved, *resolved.parents))


def sealed_suite_files(root: Path) -> Iterator[Path]:
    """Every ``*FOR_SEAL.json`` under ``root``; a ``suite-cohort-*`` folder, in any case, is never listed.

    A root that is, or sits anywhere inside, a cohort folder lists nothing. A file whose
    link resolves into one is skipped, and so is a dangling or unreadable link. A file with more
    than one hard link, which a path cannot tell from a cohort file, raises ``SealedSuiteLinkError`` naming it:
    never read, never dropped silently.
    """
    if _inside_cohort(Path(root)):
        return
    for folder, subfolders, files in os.walk(root):
        subfolders[:] = sorted(d for d in subfolders if not _cohort_seal(d))
        for name in sorted(files):
            path = Path(folder) / name
            if name.endswith("FOR_SEAL.json") and not _inside_cohort(path) and _plain_file(path):
                yield path


def _plain_file(path: Path) -> bool:
    """Whether ``path`` is a readable single-link file; a hard link raises, a dangling link is skipped."""
    try:
        links = os.stat(path).st_nlink
    except OSError:
        return False
    if links != 1:
        raise SealedSuiteLinkError(f"{path} has {links} hard links; a sealed suite file must be a plain file")
    return True
