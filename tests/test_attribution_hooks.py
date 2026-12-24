"""scripts/install-git-hooks.sh wires scripts/attribution-check.sh into the
commit-msg and pre-push hooks next to the public push guard and the beads
blocks, without disturbing either."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ("scripts/install-git-hooks.sh", "scripts/bump-version.sh",
           "scripts/git-hooks/pre-commit-version",
           "scripts/git-hooks/pre-push-public-guard",
           "scripts/attribution-check.sh")

# Built from parts so this file is not itself a hit for the checker.
TRAILER = "Co-" + "Authored-By: Claude <noreply@" + "anthropic.com>"


def _repo(tmp_path: Path) -> tuple[Path, Path]:
    repo = tmp_path / "repo"
    (repo / "scripts" / "git-hooks").mkdir(parents=True)
    for rel in SCRIPTS:
        shutil.copy2(ROOT / rel, repo / rel)
    hooks = repo / "hooks"
    hooks.mkdir()
    (hooks / "pre-push").write_text("#!/usr/bin/env sh\necho existing-pre-push\ncat\n")
    git = ["git", "-C", str(repo)]
    subprocess.run(git + ["init", "-q"], check=True)
    subprocess.run(git + ["config", "core.hooksPath", str(hooks)], check=True)
    subprocess.run(git + ["config", "user.name", "Tester"], check=True)
    subprocess.run(git + ["config", "user.email",
                          "1+tester@users.noreply.github.com"], check=True)
    for _ in range(2):
        subprocess.run(["bash", "scripts/install-git-hooks.sh"], cwd=repo,
                       check=True, capture_output=True)
    return repo, hooks


def test_installer_wires_the_check_once_and_after_the_guard(tmp_path):
    _repo_dir, hooks = _repo(tmp_path)
    push = (hooks / "pre-push").read_text()
    assert push.count("BEGIN PANTRY RAIDER ATTRIBUTION CHECK") == 1
    assert (push.index("END PANTRY RAIDER PUBLIC PUSH GUARD")
            < push.index("BEGIN PANTRY RAIDER ATTRIBUTION CHECK")
            < push.index("existing-pre-push"))
    msg = (hooks / "commit-msg").read_text()
    assert msg.startswith("#!/usr/bin/env sh\n")
    assert msg.count("BEGIN PANTRY RAIDER ATTRIBUTION CHECK") == 1
    assert os.access(hooks / "commit-msg", os.X_OK)


def test_commit_msg_hook_refuses_attribution(tmp_path):
    repo, hooks = _repo(tmp_path)
    bad = tmp_path / "bad.txt"
    bad.write_text(f"fix: a thing\n\n{TRAILER}\n")
    good = tmp_path / "good.txt"
    good.write_text("fix: a thing\n")

    def run(f):
        return subprocess.run([str(hooks / "commit-msg"), str(f)], cwd=repo,
                              capture_output=True, text=True)

    assert run(bad).returncode != 0
    assert run(good).returncode == 0


def test_pre_push_hook_hands_the_refs_on_after_a_clean_check(tmp_path):
    repo, hooks = _repo(tmp_path)
    git = ["git", "-C", str(repo)]
    subprocess.run(git + ["commit", "-q", "--allow-empty", "--no-verify",
                          "-m", "chore: start"], check=True)
    sha = subprocess.run(git + ["rev-parse", "HEAD"], check=True,
                         capture_output=True, text=True).stdout.strip()
    refs = f"refs/heads/main {sha} refs/heads/main {'0' * 40}\n"
    env = {k: v for k, v in os.environ.items() if k != "PR_SYNC_PUBLIC"}
    out = subprocess.run([str(hooks / "pre-push"), "devrepo", "https://example.com/dev.git"],
                         cwd=repo, env=env, input=refs, capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    assert "existing-pre-push" in out.stdout
    assert refs.strip() in out.stdout


def test_pre_push_hook_refuses_a_commit_with_attribution(tmp_path):
    repo, hooks = _repo(tmp_path)
    git = ["git", "-C", str(repo)]
    subprocess.run(git + ["commit", "-q", "--allow-empty", "--no-verify",
                          "-m", f"fix: a thing\n\n{TRAILER}"], check=True)
    sha = subprocess.run(git + ["rev-parse", "HEAD"], check=True,
                         capture_output=True, text=True).stdout.strip()
    refs = f"refs/heads/main {sha} refs/heads/main {'0' * 40}\n"
    env = {k: v for k, v in os.environ.items() if k != "PR_SYNC_PUBLIC"}
    out = subprocess.run([str(hooks / "pre-push"), "devrepo", "https://example.com/dev.git"],
                         cwd=repo, env=env, input=refs, capture_output=True, text=True)
    assert out.returncode != 0
    assert "existing-pre-push" not in out.stdout


@pytest.mark.skipif(not (ROOT / ".beads" / "hooks").is_dir(),
                    reason="the public copy has no tracked hooks to point at")
def test_fresh_clone_is_pointed_at_the_tracked_beads_hooks(tmp_path):
    # A new clone has no core.hooksPath, so without this it would run no
    # hooks at all, the attribution check included.
    repo = tmp_path / "repo"
    (repo / "scripts" / "git-hooks").mkdir(parents=True)
    for rel in SCRIPTS:
        shutil.copy2(ROOT / rel, repo / rel)
    (repo / ".beads" / "hooks").mkdir(parents=True)
    git = ["git", "-C", str(repo)]
    subprocess.run(git + ["init", "-q"], check=True)
    subprocess.run(["bash", "scripts/install-git-hooks.sh"], cwd=repo,
                   check=True, capture_output=True)
    path = subprocess.run(git + ["config", "core.hooksPath"], check=True,
                          capture_output=True, text=True).stdout.strip()
    assert path == ".beads/hooks"
    msg = (repo / ".beads" / "hooks" / "commit-msg").read_text()
    assert "BEGIN PANTRY RAIDER ATTRIBUTION CHECK" in msg
