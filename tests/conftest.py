import copy
import subprocess
from pathlib import Path

import pytest
import yaml

BASE = {
    "suite": "demo",
    "target": {"skill": "notes", "install_path": ".claude/skills/notes/SKILL.md", "source": "vault"},
    "arms": {"none": None, "new": {"file": "skill_new.md"}},
    "fixture": {"dir": "fixture"},
    "defaults": {"model": "claude-haiku-5-5", "effort": "high", "timeout": 60},
    "cases": [
        {
            "id": "write",
            "prompt": "write the file",
            "tags": ["explicit"],
            "graders": [{"type": "file_exists", "path": "out.txt"}],
        }
    ],
}


@pytest.fixture
def base():
    return copy.deepcopy(BASE)


@pytest.fixture
def suite_dir(tmp_path):
    d = tmp_path / "suite"
    (d / "fixture").mkdir(parents=True)
    (d / "fixture" / "readme.md").write_text("fixture\n")
    (d / "skill_new.md").write_text("# new skill\n")
    return d


@pytest.fixture
def write_suite(suite_dir):
    def _write(data):
        p = suite_dir / "suite.yaml"
        p.write_text(yaml.safe_dump(data))
        return p

    return _write


@pytest.fixture
def git_repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    run = lambda *a: subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True)
    run("init", "-q")
    run("config", "user.email", "t@example.com")
    run("config", "user.name", "t")
    (repo / "skill.md").write_text("v1\n")
    run("add", ".")
    run("commit", "-qm", "v1")
    c1 = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    (repo / "skill.md").write_text("v2\n")
    run("commit", "-qam", "v2")
    return repo, c1
