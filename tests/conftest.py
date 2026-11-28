import os
import shutil
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
os.environ["LEASH_PROVIDER"] = "mock"  # tests never call a real model or need a key


@pytest.fixture()
def cfg(tmp_path):
    from leash.config import Config
    return Config(root=ROOT, runtime=tmp_path / "runtime", port_offset=600)


@pytest.fixture(scope="module")
def sandbox():
    """A real sandbox (SMTP + Radicale) on private ports, shared by one test module."""
    from leash.config import Config
    from leash.sandbox.stack import SandboxStack
    tmp = Path(tempfile.mkdtemp(prefix="leash-test-"))
    c = Config(root=ROOT, runtime=tmp, port_offset=700)
    c.policy["mail"]["send"]["undo_window_seconds"] = 2
    stack = SandboxStack(c)
    stack.start()
    yield c, stack
    stack.stop()
    shutil.rmtree(tmp, ignore_errors=True)
