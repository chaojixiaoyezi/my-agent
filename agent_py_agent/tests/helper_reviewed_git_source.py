"""Check one immutable Git object without fetching it or substituting another revision."""
from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path


def has_local_review_commit(repo: Path, revision: str) -> bool:
    """False means Git successfully reported this exact object missing, not an archive/reader failure."""
    if not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise ValueError("expected a full reviewed commit id")
    result = subprocess.run(
        ["git", "-c", "protocol.allow=never", "cat-file", "--batch-check=%(objectname) %(objecttype)"],
        cwd=repo,
        env={"PATH": os.defpath, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
             "GIT_NO_LAZY_FETCH": "1", "GIT_NO_REPLACE_OBJECTS": "1", "GIT_TERMINAL_PROMPT": "0"},
        input=revision + "\n", capture_output=True, text=True, timeout=15, check=True,
    )
    if not result.stderr:
        if result.stdout == f"{revision} missing\n":
            return False
        if result.stdout == f"{revision} commit\n":
            return True
    raise AssertionError(f"Git could not confirm the object type for reviewed commit {revision}")
