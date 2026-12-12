"""Installed on the Oracle host by an operator. Never import code from a release as root."""
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
from pathlib import Path

REPO = "Sanidhya14321/LinkIQ"
API = f"https://api.github.com/repos/{REPO}"
BUILDS = Path("/opt/linkiq-builds")
ACTIVE = Path("/opt/linkiq-current")
STATE = Path("/var/lib/linkiq-delivery")
PYTHON = Path("/opt/linkiq/.venv/bin/python").resolve()
UV = "/opt/linkiq/bin/uv"
BRANCH = "main"
SHA = re.compile("[0-9a-f]{40}")


def get(url):
    req = urllib.request.Request(url, headers={"User-Agent": "LinkIQ-Oracle-deploy", "Cache-Control": "no-cache"})
    with urllib.request.urlopen(req, timeout=20) as response:
        return json.load(response)


def head():
    return get(f"{API}/git/ref/heads/{BRANCH}")["object"]["sha"]


def approved(run, revision):
    return (
        SHA.fullmatch(revision) is not None
        and run.get("head_sha") == revision
        and run.get("head_branch") == BRANCH
        and (run.get("head_repository") or {}).get("full_name") == REPO
        and run.get("event") == "push"
        and run.get("path") == ".github/workflows/ci.yml"
        and run.get("name") == "LinkIQ CI"
        and run.get("status") == "completed"
        and run.get("conclusion") == "success"
    )


def extract(archive, destination, revision):
    """Only regular runtime files. Ignore repository hooks, deploy scripts and development data."""
    prefix = f"LinkIQ-{revision}/"
    with tarfile.open(archive, mode="r:gz") as bundle:
        for item in bundle:
            if not item.isfile() or not item.name.startswith(prefix):
                continue
            name = item.name.removeprefix(prefix)
            if not (name.startswith(("web/", "linkiq/")) or name in {"pyproject.toml", "uv.lock", "LICENSE"}):
                continue
            if ".." in Path(name).parts:
                raise ValueError("Unexpected path in release")
            path = destination / name
            path.parent.mkdir(parents=True, exist_ok=True)
            with bundle.extractfile(item) as source, path.open("xb") as output:
                shutil.copyfileobj(source, output)
    index = destination / "web/index.html"
    html = index.read_text()
    if html.count("</head>") != 1 or 'name="linkiq-demo"' in html:
        raise ValueError("Unexpected index template")
    index.write_text(html.replace("</head>", '<meta name="linkiq-demo" content="public">\n</head>'))
    (destination / "web/release.json").write_text(json.dumps({"sha": revision}) + "\n")


def build(revision):
    if os.geteuid() == 0 or not SHA.fullmatch(revision):
        raise ValueError("Use the unprivileged builder and a full Git SHA")
    os.umask(0o022)
    target = BUILDS / revision
    if target == ACTIVE.resolve():
        raise RuntimeError("Cannot rebuild the active release")
    if target.exists():
        shutil.rmtree(target)
    target.mkdir()
    with tempfile.TemporaryDirectory() as temporary:
        archive = Path(temporary) / "source.tgz"
        url = f"https://codeload.github.com/{REPO}/tar.gz/{revision}"
        with urllib.request.urlopen(url, timeout=90) as source, archive.open("wb") as output:
            shutil.copyfileobj(source, output)
        extract(archive, target, revision)
        env = dict(os.environ, UV_CACHE_DIR=str(BUILDS / ".cache"), UV_CONCURRENT_INSTALLS="1",
                   UV_CONCURRENT_DOWNLOADS="2", UV_LINK_MODE="copy", LINKIQ_STATE=temporary, PYTHONDONTWRITEBYTECODE="1")
        subprocess.run([UV, "sync", "--locked", "--no-dev", "--no-install-project", "--no-build",
                        "--no-python-downloads", "--python", str(PYTHON)], env=env, cwd=target, check=True)
        subprocess.run([target / ".venv/bin/python", "-c", "from linkiq.app import app; assert app"],
                       env=env, cwd=target, check=True)
    (target / ".ready").write_text(revision)


def point_to(target):
    link = ACTIVE.with_name("linkiq-next")
    link.unlink(missing_ok=True)
    link.symlink_to(target)
    link.replace(ACTIVE)


def restart():
    subprocess.run(["systemctl", "restart", "linkiq.service"], check=True, timeout=75)


def healthy(revision):
    for _ in range(25):
        try:
            with urllib.request.urlopen("http://127.0.0.1:8300/", timeout=2) as response:
                if b'name="linkiq-demo"' not in response.read():
                    return False
            if revision is None or get("http://127.0.0.1:8300/static/release.json")["sha"] == revision:
                return True
        except (OSError, ValueError, KeyError):
            pass
        time.sleep(1)
    return False


def backup_database():
    database = Path("/var/lib/linkiq/linkiq.db")
    if database.is_file():
        with sqlite3.connect(f"file:{database}?mode=ro", uri=True) as source, sqlite3.connect(STATE / "backup.tmp") as backup:
            source.backup(backup)
        (STATE / "backup.tmp").replace(STATE / "before.db")


def activate(revision):
    previous = ACTIVE.resolve(strict=True)
    target = BUILDS / revision
    if target.resolve(strict=True) != target or not (target / ".ready").is_file():
        raise RuntimeError("Release is not ready")
    backup_database()
    (STATE / "previous").write_text(str(previous))
    point_to(target)
    try:
        restart()
        if not healthy(revision):
            raise RuntimeError("Release failed the local HTTP check")
    except Exception:
        point_to(previous)
        (STATE / "rejected").write_text(revision)
        restart()
        old = previous.name if previous.parent == BUILDS else None
        if not healthy(old):
            raise RuntimeError("Rollback needs operator attention") from None
        raise
    (STATE / "rejected").unlink(missing_ok=True)
    print(f"Serving {revision}", flush=True)


def deploy():
    revision = head()
    rejected = STATE / "rejected"
    if not SHA.fullmatch(revision):
        raise ValueError("Unrecognized revision")
    if ACTIVE.resolve() == BUILDS / revision or (rejected.exists() and rejected.read_text() == revision):
        return
    runs = get(f"{API}/actions/workflows/ci.yml/runs?branch={BRANCH}&event=push&per_page=1")["workflow_runs"]
    if not runs or not approved(runs[0], revision):
        print(f"Waiting for successful main CI at {revision}")
        return
    print(f"Preparing {revision}", flush=True)
    subprocess.run(["/usr/sbin/runuser", "-u", "linkiq-build", "--", PYTHON, "-I", Path(__file__).resolve(),
                    "--build", revision], check=True, timeout=480)
    if revision != head():
        print("A newer commit arrived during the build")
        return
    activate(revision)
    prior = Path((STATE / "previous").read_text())
    for path in BUILDS.iterdir():
        if SHA.fullmatch(path.name) and path not in {prior, BUILDS / revision} and not path.is_symlink():
            shutil.rmtree(path)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--build":
        build(sys.argv[2])
    elif len(sys.argv) == 1:
        deploy()
    else:
        raise SystemExit("Expected no arguments or --build COMMIT")
