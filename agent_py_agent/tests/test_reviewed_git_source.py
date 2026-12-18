"""The optional SA-8 pin may be absent, but no other Git or verification failure is a skip."""
from __future__ import annotations

import subprocess

import pytest

from agent_py_agent.tests.helper_reviewed_git_source import has_local_review_commit


def test_presence_and_absence_are_about_the_exact_commit(tmp_path):
    def git(*args, data=""):
        return subprocess.check_output(["git", *args], cwd=tmp_path, input=data, text=True).strip()

    # Synthetic bare repo, no remote, HEAD, checkout or hooks; the commit need not be an ancestor.
    git("init", "--bare", "--quiet", "--object-format=sha1", ".")
    tree = git("mktree")
    commit = git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                 "commit-tree", tree, "-m", "fixture")
    assert has_local_review_commit(tmp_path, commit) is True
    assert has_local_review_commit(tmp_path, "a" * 40) is False
    with pytest.raises(AssertionError, match="object type"):
        has_local_review_commit(tmp_path, tree)


def test_unusable_repository_is_not_a_missing_commit(tmp_path):
    with pytest.raises(subprocess.CalledProcessError):
        has_local_review_commit(tmp_path, "a" * 40)


def test_malformed_pin_is_not_treated_as_missing(tmp_path):
    with pytest.raises(ValueError, match="full reviewed commit"):
        has_local_review_commit(tmp_path, "HEAD")
