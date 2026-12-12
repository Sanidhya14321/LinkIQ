"""F32: the chat's command parser (web/commands.js), run with Node's test runner when Node is installed."""
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


@pytest.mark.skipif(not shutil.which("node"), reason="Node isn't installed")
def test_chat_commands():
    out = subprocess.run(["node", "--test", str(ROOT / "tests" / "commands.test.mjs")], capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stdout[-3000:] + out.stderr[-2000:]
