"""Regression tests for the one-prompt 1Password secrets session (`make shell`)."""

import importlib.util
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).parent.parent
_spec = importlib.util.spec_from_file_location("secrets_session", REPO / "scripts" / "secrets_session.py")
ss = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ss)


def test_parse_and_split_env():
    entries = ss.parse_env(
        "# c\nDD_API_KEY=op://Employee/Datadog/api-key\nDD_SITE='datadoghq.com'\nexport X=\"a b\"\n\nbad\n"
    )
    secrets, plain = ss.split_env(entries)
    assert secrets == {"DD_API_KEY": "op://Employee/Datadog/api-key"}
    assert plain == {"DD_SITE": "datadoghq.com", "X": "a b"}


def test_exec_loads_plain_values_but_never_calls_op(tmp_path):
    (tmp_path / ".env").write_text("DD_API_KEY=op://V/I/f\nDD_DEMO_VERTICAL=retail\n")
    r = subprocess.run(
        ["python3", str(REPO / "scripts" / "secrets_session.py"), "exec", "--", "sh", "-c",
         'echo "$DD_DEMO_VERTICAL|${DD_API_KEY:-unset}"'],
        cwd=tmp_path, capture_output=True, text=True, env={"PATH": "/usr/bin:/bin"},
    )
    assert r.stdout.strip() == "retail|unset"  # plain loaded, op:// ref not injected


@pytest.mark.skipif(shutil.which("make") is None, reason="make not installed")
def test_makefile_skips_op_inside_session():
    def dry(env_flag):
        return subprocess.run(
            ["make", "-n", "setup", *env_flag], cwd=REPO, capture_output=True, text=True
        ).stdout

    normal = dry([])
    session = dry(["DD_SECRETS_SESSION=1"])
    assert "op run --env-file=.env --" in normal and "op vault list" in normal
    assert "op run" not in session and "op vault list" not in session
    assert "secrets_session.py exec --" in session
