#!/usr/bin/env python3
"""Resolve 1Password secrets ONCE into a long-lived shell.

Every `op run --env-file=.env --` is its own biometric prompt, so a normal
day of `make setup` / `make up` / `make ui` means a fingerprint per command.
`make shell` calls `op run` a single time, keeps only the resolved secrets,
and drops you into a shell with them exported plus DD_SECRETS_SESSION=1.
Inside that shell the Makefile stops calling `op` and `exec` below just
re-reads the NON-secret .env values, so edits (vertical, flags) still apply.

    secrets_session.py shell          # resolve once, open a subshell
    secrets_session.py exec -- CMD    # load plain .env values, exec CMD

Secrets never touch disk: they live only in the subshell's environment.
"""
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Dict, Tuple

ENV_FILE = ".env"
SESSION_FLAG = "DD_SECRETS_SESSION"


def parse_env(text: str) -> Dict[str, str]:
    """Minimal dotenv parser: KEY=VALUE, `#` comments, optional quotes."""
    out: Dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export ") :]
        key, _, value = line.partition("=")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        out[key.strip()] = value
    return out


def split_env(entries: Dict[str, str]) -> Tuple[Dict[str, str], Dict[str, str]]:
    """Return (secret op:// references, plain values)."""
    secrets = {k: v for k, v in entries.items() if v.startswith("op://")}
    plain = {k: v for k, v in entries.items() if k not in secrets}
    return secrets, plain


def _load(env_path: Path) -> Dict[str, str]:
    return parse_env(env_path.read_text()) if env_path.exists() else {}


def resolve_secrets(env_path: Path) -> Dict[str, str]:
    """One `op run` call (one prompt) returning the resolved secret values."""
    secrets, _ = split_env(_load(env_path))
    if not secrets:
        return {}
    dump = "import json,os,sys;print(json.dumps({k:os.environ.get(k,'') for k in sys.argv[1:]}))"
    r = subprocess.run(
        ["op", "run", f"--env-file={env_path}", "--", sys.executable, "-c", dump, *secrets],
        capture_output=True,
        text=True,
    )
    if r.returncode != 0:
        sys.exit(f"op run failed: {(r.stderr or '').strip() or 'no output'}")
    resolved = json.loads(r.stdout.strip().splitlines()[-1])
    bad = [k for k, v in resolved.items() if not v or v.startswith("op://")]
    if bad:
        sys.exit(f"Did not resolve: {', '.join(bad)} (check the op:// paths in .env)")
    return resolved


def cmd_shell(env_path: Path) -> None:
    if os.environ.get(SESSION_FLAG) == "1":
        sys.exit("Already inside a secrets session (exit it first to refresh).")
    resolved = resolve_secrets(env_path)
    env = {**os.environ, **resolved, SESSION_FLAG: "1"}
    shell = os.environ.get("SHELL", "/bin/zsh")
    print(f"\n  1Password secrets loaded once ({len(resolved)} keys). `make` will not prompt again.")
    print("  Type `exit` to end the session; start a new one after rotating keys.\n")
    os.execvpe(shell, [shell, "-i"], env)


def cmd_exec(env_path: Path, argv: list) -> None:
    if not argv:
        sys.exit("exec: no command given")
    _, plain = split_env(_load(env_path))
    os.execvpe(argv[0], argv, {**os.environ, **plain})


def main(args: list) -> None:
    env_path = Path(ENV_FILE)
    if args[:1] == ["shell"]:
        cmd_shell(env_path)
    elif args[:1] == ["exec"]:
        rest = args[1:]
        cmd_exec(env_path, rest[1:] if rest[:1] == ["--"] else rest)
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
