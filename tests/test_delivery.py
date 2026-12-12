"""The Oracle updater must never promote a PR, an outdated run or a broken release."""
import io
import json
import tarfile
from pathlib import Path

import pytest

from deploy.oracle import deliver

SHA = "a" * 40
SUCCESS = {
    "head_sha": SHA, "head_repository": {"full_name": deliver.REPO}, "head_branch": "main",
    "path": ".github/workflows/ci.yml", "name": "LinkIQ CI", "event": "push",
    "status": "completed", "conclusion": "success",
}


def test_only_successful_main_push_is_eligible():
    assert deliver.approved(SUCCESS, SHA)
    for key, value in [
        ("event", "pull_request"), ("head_branch", "other"), ("head_sha", "b" * 40),
        ("name", "ci"), ("head_repository", {"full_name": "fork/LinkIQ"}), ("conclusion", "failure"),
        ("status", "in_progress"), ("conclusion", "cancelled"), ("path", ".github/workflows/other.yml"),
    ]:
        assert not deliver.approved({**SUCCESS, key: value}, SHA)


def test_public_release_contains_only_runtime_files(tmp_path):
    archive = tmp_path / "source.tgz"
    with tarfile.open(archive, "w:gz") as bundle:
        for name in ["web/index.html", "web/app.js", "linkiq/app.py", "deploy/oracle/install.sh", ".env"]:
            data = b"<head></head>"
            item = tarfile.TarInfo(f"LinkIQ-{SHA}/{name}")
            item.size = len(data)
            bundle.addfile(item, io.BytesIO(data))
    release = tmp_path / "release"
    deliver.extract(archive, release, SHA)
    assert set(p.name for p in release.iterdir()) == {"web", "linkiq"}
    assert 'name="linkiq-demo"' in (release / "web/index.html").read_text()
    assert json.loads((release / "web/release.json").read_text()) == {"sha": SHA}


@pytest.fixture
def host(tmp_path, monkeypatch):
    for name in ["BUILDS", "STATE", "ACTIVE"]:
        monkeypatch.setattr(deliver, name, tmp_path / name)
    old = tmp_path / "old"
    old.mkdir()
    deliver.ACTIVE.symlink_to(old)
    deliver.STATE.mkdir()
    target = deliver.BUILDS / SHA
    target.mkdir(parents=True)
    (target / ".ready").write_text(SHA)
    monkeypatch.setattr(deliver, "backup_database", lambda: None)
    return old


def test_new_push_during_build_cancels_switch(host, monkeypatch):
    heads = iter([SHA, "b" * 40])
    monkeypatch.setattr(deliver, "head", lambda: next(heads))
    monkeypatch.setattr(deliver, "get", lambda url: {"workflow_runs": [SUCCESS]})
    monkeypatch.setattr(deliver.subprocess, "run", lambda *args, **kwargs: None)
    deliver.deploy()
    assert deliver.ACTIVE.resolve() == host


def test_successful_switch_keeps_previous(host, monkeypatch):
    monkeypatch.setattr(deliver, "restart", lambda: None)
    monkeypatch.setattr(deliver, "healthy", lambda revision: revision == SHA)
    deliver.activate(SHA)
    assert deliver.ACTIVE.resolve() == deliver.BUILDS / SHA
    assert Path((deliver.STATE / "previous").read_text()) == host


def test_failed_health_check_rolls_back_and_blocks_retries(host, monkeypatch):
    restarts = []
    monkeypatch.setattr(deliver, "restart", lambda: restarts.append(deliver.ACTIVE.resolve()))
    monkeypatch.setattr(deliver, "healthy", lambda revision: revision is None)
    with pytest.raises(RuntimeError, match="HTTP check"):
        deliver.activate(SHA)
    assert restarts == [deliver.BUILDS / SHA, host]
    assert deliver.ACTIVE.resolve() == host
    assert (deliver.STATE / "rejected").read_text() == SHA
    monkeypatch.setattr(deliver, "head", lambda: SHA)
    monkeypatch.setattr(deliver, "get", lambda _: pytest.fail("rejected release retried"))
    deliver.deploy()
