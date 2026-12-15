"""The real sandbox path: build a workspace image, then start stages from it."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from relay.stages import StageError, _changed, prepare_image, workspace


def docker_available() -> bool:
    if shutil.which("docker") is None:
        return False
    return subprocess.run(["docker", "info"], capture_output=True).returncode == 0


pytestmark = pytest.mark.skipif(not docker_available(), reason="Docker is not running")

PATCH = """diff --git a/stats/core.py b/stats/core.py
--- a/stats/core.py
+++ b/stats/core.py
@@ -1,3 +1,3 @@
 def mean(values):
     \"\"\"Return the arithmetic mean of a non-empty list.\"\"\"
-    return sum(values) / (len(values) - 1)
+    return sum(values) / len(values)
"""
TEST_PATCH = """diff --git a/tests/test_new.py b/tests/test_new.py
new file mode 100644
--- /dev/null
+++ b/tests/test_new.py
@@ -0,0 +1,2 @@
+def test_new():
+    assert True
"""


def test_stages_start_from_a_prepared_image_with_no_network(template: Path) -> None:
    image = prepare_image(template, "python:3.12", "echo installed > .setup-ran")
    job = {"id": "j", "issue": "", "image": image, "workdir": "/workspace"}
    try:
        with workspace(job, test_patch=TEST_PATCH, patch=PATCH) as sandbox:
            assert sandbox.read(".setup-ran").strip() == "installed"  # setup ran once, earlier
            assert "len(values)\n" in sandbox.read("stats/core.py")
            # the test is committed, so what differs from HEAD is the fix alone
            assert sandbox.run("git log --oneline | wc -l").output.strip() == "2"
            assert sandbox.run("git diff HEAD --name-only").output.split() == ["stats/core.py"]
            sandbox.write("stats/core.py", "x = 1\n")  # copied files are writable
            assert "stats/core.py" in _changed(sandbox)
            offline = sandbox.run(
                "python -c \"import socket; socket.create_connection(('1.1.1.1', 53), 3)\"", 20
            )
            assert offline.exit_code != 0
        with workspace(job) as clean:  # every stage starts from the same clean state
            assert "len(values) - 1" in clean.read("stats/core.py")
            assert clean.run("test -e tests/test_new.py").exit_code != 0
    finally:
        subprocess.run(["docker", "rmi", "-f", image], capture_output=True)
    with pytest.raises(StageError, match="setup failed"):
        prepare_image(template, "python:3.12", "exit 3")
