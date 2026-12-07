"""Reconcile the global skills from the anorth catalog."""

import json
import os
import re
import sys
from pathlib import Path

from devenv.system import call, capture
from devenv.ui import log

SOURCE = "anorth/agent-skills"
REPO = f"https://github.com/{SOURCE}"
BRANCH = "main"
# Pin the CLI for its global lock and add JSON formats.
CLI = ["npx", "--yes", "skills@1.10.1"]
SKILL_NAME = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")


class SkillsError(Exception):
    """An install or prune could not complete."""


def _read_lock(path: Path) -> dict[str, dict]:
    try:
        entries = json.loads(path.read_text(encoding="utf-8"))["skills"]
    except FileNotFoundError:
        return {}
    except (KeyError, TypeError, ValueError) as err:
        raise SkillsError(f"can't read {path}: {err}") from err
    if not isinstance(entries, dict) or not all(isinstance(entry, dict) for entry in entries.values()):
        raise SkillsError(f"invalid skill entries in {path}")
    return entries


def _owned(name: str, entry: dict) -> bool:
    return (
        entry.get("source") == SOURCE
        and entry.get("sourceType") == "github"
        and entry.get("skillPath") == f"skills/{name}/SKILL.md"
        and not entry.get("skillName")
    )


def sync(home: Path, path: str) -> None:
    env = {**os.environ, "HOME": str(home), "PATH": path, "GIT_TERMINAL_PROMPT": "0"}
    state = env.get("XDG_STATE_HOME")
    lock = (home / state / "skills" if state else home / ".agents") / ".skill-lock.json"

    log(f"Installing or updating global skills from {SOURCE}")
    result = capture(
        [
            *CLI, "add", f"{REPO}/tree/{BRANCH}/skills", "--global", "--yes",
            "--agent", "codex", "antigravity-cli", "grok", "claude-code", "--json",
        ],
        cwd=home,
        env=env,
    )
    if result.returncode:
        if result.stderr:
            print(result.stderr.rstrip(), file=sys.stderr)
        raise SkillsError(f"couldn't install {SOURCE}")
    try:
        installed = json.loads(result.stdout)
    except json.JSONDecodeError as err:
        raise SkillsError(f"invalid install response from {SOURCE}: {err}") from err
    if not isinstance(installed, list) or not installed or not all(
        isinstance(row, dict) and row.get("status") == "installed" and isinstance(row.get("name"), str)
        for row in installed
    ):
        raise SkillsError(f"unexpected install result from {SOURCE}")
    desired = {row["name"] for row in installed}

    # The list command omits skillPath, which distinguishes this catalog from other repo skills.
    entries = _read_lock(lock)
    remove = sorted(name for name in entries.keys() - desired if _owned(name, entries[name]))
    if remove:
        if not all(SKILL_NAME.fullmatch(name) for name in remove):
            raise SkillsError(f"unexpected skill name in {lock}")
        log(f"Removing skills deleted from {SOURCE}: {', '.join(remove)}")
        if not call([*CLI, "remove", "--global", "--yes", "--skill", *remove], cwd=home, env=env):
            raise SkillsError(f"couldn't remove deleted skills from {SOURCE}")
        remaining = set(remove) & _read_lock(lock).keys()
        if remaining:
            raise SkillsError(f"skills remove left {', '.join(sorted(remaining))} in {lock}")
