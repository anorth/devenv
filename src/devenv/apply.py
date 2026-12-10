"""Converging the user-level environment: tools, skills, settings and shell files.

Each step is a plain function taking the home directory and a Run, so a later
subcommand can run one on its own.
"""

import copy
import json
import os
import shlex
import shutil
import sys
import tempfile
from collections.abc import Callable, Mapping, MutableMapping
from dataclasses import dataclass, field
from pathlib import Path

import tomlkit
import tomlkit.exceptions

from devenv import rules, skills
from devenv.system import call, capture, status
from devenv.ui import Die, log, warn

# ---------------------------------------------------------------- the data

DOTFILES_URL = "https://github.com/anorth/dotfiles"
DOTFILES_DIR = "dotfiles"

# Installed with one `mise use -g`. Required.
MISE_TOOLS = ["node@lts", "pnpm@latest", "uv@latest", "yq@latest"]


@dataclass(frozen=True)
class Installer:
    """A vendor's install script, piped from curl to the shell its docs name."""

    url: str
    shell: str = "bash"
    env: dict[str, str] = field(default_factory=dict)
    # Passed to the script, after `{home}` in each is replaced with the home directory.
    args: tuple[str, ...] = ()
    # Run with HOME a new empty directory, deleted afterwards, for an installer
    # that edits shell profiles whatever it's told.
    scratch_home: bool = False
    # Run with no controlling terminal, for an installer that prompts on
    # /dev/tty whenever it can open it and has no setting to stop that.
    detach: bool = False


# Installed only when missing. Each has `<command> update`, which
# `apply --update-agents` runs. Optional.
AGENT_INSTALLERS = {
    "claude": Installer("https://claude.ai/install.sh"),
    # Not installed, or updated by --update-agents, for now.
    # "cursor-agent": Installer("https://cursor.com/install"),
    # Without this it asks on the terminal whether to start Codex.
    "codex": Installer(
        "https://chatgpt.com/codex/install.sh", shell="sh", env={"CODEX_NON_INTERACTIVE": "1"}
    ),
    # Grok Build. It links grok and agent into ~/.local/bin (taking agent from
    # Cursor's, if that's there, which is fine). A $SHELL it doesn't know is
    # the only way to stop it adding a block to ~/.zshrc or ~/.bashrc, which
    # it writes through a symlink into the dotfiles.
    "grok": Installer("https://x.ai/cli/install.sh", env={"SHELL": "/bin/sh"}),
    # It asks what to do, and whether to start pi, on the terminal.
    "pi": Installer("https://pi.dev/install.sh", shell="sh", detach=True),
    # Google's Antigravity CLI. Its installer appends a PATH block to
    # ~/.zshrc and ~/.bashrc, through their symlinks into the dotfiles,
    # whatever $SHELL is, so it gets a scratch home and is told where the real
    # ~/.local/bin is. (Its success message names the scratch home instead.)
    # `agy update` leaves the profiles alone.
    "agy": Installer(
        "https://antigravity.google/cli/install.sh",
        args=("--dir", "{home}/.local/bin"),
        scratch_home=True,
    ),
}

# Each is its own `mise use -g`, so one failing doesn't stop the others. Optional.
MISE_AGENT_TOOLS = [
    # bd from its GitHub release: the npm package fetches the binary in a
    # postinstall script, which mise's npm installs don't run.
    ["github:steveyegge/beads@latest"],
    # mise flags npm packages with few downloads; this one is chosen on purpose.
    ["--yes", "npm:beads-ui@latest"],
]


@dataclass(frozen=True)
class AgentSettings:
    """What's deep-merged into one agent config file under home, keeping its other keys."""

    # Always written, replacing what's there.
    enforce: dict = field(default_factory=dict)
    # Written only where the file has no value, so a choice made later in the
    # agent's own UI stays.
    defaults: dict = field(default_factory=dict)


# No agent credits itself in commits or PRs: Codex has no local setting for
# this, and pi and agy don't add any. The defaults skip the screens an agent
# shows on its first run, which otherwise stall it until someone answers.
AGENT_SETTINGS = {
    ".claude/settings.json": AgentSettings(
        enforce={"attribution": {"commit": "", "pr": ""}},
        defaults={"theme": "auto"},
    ),
    ".claude.json": AgentSettings(defaults={"hasCompletedOnboarding": True}),
    ".codex/config.toml": AgentSettings(defaults={"tui": {"screen_reader_detection_done": True}}),
    # Not written while Cursor's CLI isn't installed, so ~/.cursor isn't made.
    # ".cursor/cli-config.json": AgentSettings(enforce={
    #     "attribution": {"attributeCommitsToAgent": False, "attributePRsToAgent": False}
    # }),
}

USER_PATH = "$HOME/bin:$HOME/.local/bin:$HOME/.local/share/mise/shims:$PATH"

ZSHENV = f'export PATH="{USER_PATH}"\n'

COMMON_SH = "[ -f ~/.config/shell/common.sh ] && . ~/.config/shell/common.sh"

BASHRC_START = "# >>> devenv: same PATH and shared shell config as zsh >>>"
BASHRC_END = "# <<< devenv <<<"
BASHRC_BLOCK = f'{BASHRC_START}\nexport PATH="{USER_PATH}"\n{COMMON_SH}\n{BASHRC_END}\n'

# What older dev-base images appended, unmarked. Replaced by the block once.
OLD_BASHRC_BLOCK = (
    "# dev-base: same PATH and shared shell config as zsh\n"
    f'export PATH="{USER_PATH}"\n'
    f"{COMMON_SH}\n"
)

ZSHRC_FALLBACK = """\
# Fallback from devenv apply; the real config comes from ~/dotfiles.
autoload -Uz compinit && compinit
command -v mise >/dev/null && eval "$(mise activate zsh)"
command -v direnv >/dev/null && eval "$(direnv hook zsh)"
[[ -f ~/.config/shell/common.sh ]] && source ~/.config/shell/common.sh
"""

# ---------------------------------------------------------------- a run


@dataclass
class Run:
    """Counts warnings, and names the required steps that failed."""

    warnings: int = 0
    failed: list[str] = field(default_factory=list)

    def warning(self, message: str) -> None:
        self.warnings += 1
        warn(message)

    def optional_failed(self, message: str) -> None:
        self.warnings += 1
        warn(f"{message} (optional, continuing)")

    def required_failed(self, step: str, message: str) -> None:
        self.warnings += 1
        self.failed.append(step)
        warn(message)


# ---------------------------------------------------------------- pure logic


def merge_into(target: MutableMapping, add: Mapping, overwrite: bool) -> None:
    """Merge `add` into `target` in place, recursing into objects.

    With `overwrite`, `add` wins, as in jq's `*`. Without it, only keys that
    `target` lacks are added. In place, so a TOML document keeps its layout.
    """
    for key, value in add.items():
        current = target.get(key)
        if isinstance(value, Mapping) and isinstance(current, MutableMapping):
            merge_into(current, value, overwrite)
        elif overwrite or key not in target:
            target[key] = copy.deepcopy(value)


def with_bashrc_block(text: str) -> str:
    """A .bashrc with devenv's block replaced in place, converted from the old one, or appended."""
    start = text.find(BASHRC_START)
    if start != -1:
        end = text.find(BASHRC_END, start)
        if end == -1:
            raise ValueError(f"it has the line {BASHRC_START!r} but not {BASHRC_END!r}")
        after = text.find("\n", end)
        after = len(text) if after == -1 else after + 1
        return text[:start] + BASHRC_BLOCK + text[after:]
    if OLD_BASHRC_BLOCK in text:
        return text.replace(OLD_BASHRC_BLOCK, BASHRC_BLOCK, 1)
    if not text:
        return BASHRC_BLOCK
    return text + ("\n" if text.endswith("\n") else "\n\n") + BASHRC_BLOCK


# ---------------------------------------------------------------- files


def _write_if_changed(path: Path, text: str) -> bool:
    """Write a file only if its content would change; say whether it did.

    Never writes through a symlink, which would edit the file it points to.
    """
    if path.is_file() and path.read_text() == text:
        return False
    if path.is_symlink():
        raise OSError(f"{path} is a symlink, so it's left alone")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return True


def _say_written(path: Path, changed: bool) -> None:
    log(f"Wrote {path}" if changed else f"{path} is up to date")


# ---------------------------------------------------------------- steps


def _mise_use(args: list[str]) -> bool:
    return call(["mise", "use", "-g", *args])


def _linked_dotfiles(home: Path) -> Path | None:
    """The dotfiles checkout that ~/.zshrc links into, wherever it is.

    That's how a machine with its dotfiles somewhere other than ~/dotfiles
    keeps them: cloning a second copy would relink ~/.zshrc and the rest away
    from the one being edited.
    """
    zshrc = home / ".zshrc"
    if not zshrc.is_symlink():
        return None
    target_dir = Path(os.path.realpath(zshrc)).parent
    if not target_dir.is_dir():
        return None
    top = capture(["git", "-C", str(target_dir), "rev-parse", "--show-toplevel"])
    if top.returncode != 0:
        return None
    checkout = Path(top.stdout.strip())
    origin = capture(["git", "-C", str(checkout), "remote", "get-url", "origin"])
    if origin.returncode != 0 or rules.repo_id(origin.stdout) != rules.repo_id(DOTFILES_URL):
        return None
    return checkout


def update_dotfiles(dotfiles: Path, run: Run) -> None:
    """Fast-forward a dotfiles checkout to its upstream, if that's safe.

    Only a clean checkout on a branch with an upstream is pulled, and only
    with --ff-only. Anything else is left as it is, with a warning: nothing
    here resets, rebases, merges, stashes or switches branches.
    """
    git = ["git", "-C", str(dotfiles)]

    def left_alone(why: str, fix: str) -> None:
        run.warning(f"{dotfiles} {why}, so it isn't updated; {fix}")

    # Its own repo, not a directory inside another one, such as a home that's a repo.
    top = capture([*git, "rev-parse", "--show-toplevel"])
    if top.returncode != 0 or Path(top.stdout.strip()).resolve() != dotfiles.resolve():
        left_alone("isn't a git checkout", "update it by hand")
        return
    status = capture([*git, "status", "--porcelain"])
    if status.returncode != 0 or status.stdout.strip():
        left_alone("has local changes", f"commit or stash them, then git -C {dotfiles} pull")
        return
    branch = capture([*git, "symbolic-ref", "--quiet", "--short", "HEAD"])
    if branch.returncode != 0:
        left_alone("is on a detached HEAD", "check out a branch, then pull it")
        return
    upstream = capture([*git, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}"])
    if upstream.returncode != 0:
        name = branch.stdout.strip()
        left_alone(
            f"is on {name}, which has no upstream",
            f"set one with git -C {dotfiles} branch -u origin/{name}, then pull",
        )
        return
    before = capture([*git, "rev-parse", "HEAD"]).stdout.strip()
    pull = capture([*git, "pull", "--ff-only"])
    if pull.returncode != 0:
        print(pull.stdout + pull.stderr, file=sys.stderr, end="")
        left_alone(
            f"couldn't fast-forward to {upstream.stdout.strip()}",
            "if it has diverged, merge or rebase it by hand; otherwise check the network",
        )
        return
    after = capture([*git, "rev-parse", "HEAD"]).stdout.strip()
    if after == before:
        log(f"{dotfiles} is up to date")
    else:
        log(f"Updated {dotfiles} from {before[:7]} to {after[:7]}")


def apply_dotfiles(home: Path, run: Run) -> None:
    """Clone the dotfiles if they're missing, or else update them, then run their installer.

    They're ~/dotfiles, or else the checkout ~/.zshrc links into. An existing
    checkout is only ever fast-forwarded; see update_dotfiles.
    """
    dotfiles = home / DOTFILES_DIR
    if not (dotfiles.exists() or dotfiles.is_symlink()) and (linked := _linked_dotfiles(home)):
        log(f"Using the dotfiles at {linked}, which ~/.zshrc links into")
        dotfiles = linked
    if dotfiles.exists() or dotfiles.is_symlink():
        update_dotfiles(dotfiles, run)
    else:
        log(f"Cloning {DOTFILES_URL} to {dotfiles}")
        if not call(["git", "clone", DOTFILES_URL, str(dotfiles)]):
            run.required_failed(
                "dotfiles",
                f"couldn't clone {DOTFILES_URL}; check the network and run devenv apply again",
            )
            return
    log(f"Running {dotfiles}/install.sh")
    if not call([str(dotfiles / "install.sh")], cwd=home):
        run.required_failed("dotfiles", f"{dotfiles}/install.sh failed; see its output above")


def apply_mise_tools(home: Path, run: Run) -> None:
    """Install or upgrade the global tools. Re-running `@latest` upgrades them."""
    log(f"mise global tools: {' '.join(MISE_TOOLS)}")
    if not _mise_use(MISE_TOOLS):
        run.required_failed(
            "mise tools", "mise use -g failed for the global tools; see its output above"
        )


def _mise_shims(home: Path) -> Path:
    return home / ".local/share/mise/shims"


def _installed_outside_mise(home: Path, command: str) -> bool:
    """Whether a command is on PATH, not counting mise's shims.

    An agent CLI that devenv used to install through mise has a shim, but its
    own installer should still run.
    """
    found = shutil.which(command)
    return found is not None and Path(found).parent != _mise_shims(home)


def _installer_path(home: Path) -> str:
    """PATH for installers and skills, with mise's Node directory in place of its shims.

    A shim left from devenv's old mise installs would otherwise look like a
    conflicting install (pi's installer refuses to replace one). Pi's needs node.
    """
    shims = str(_mise_shims(home))
    dirs = [d for d in os.environ.get("PATH", "").split(os.pathsep) if d.rstrip("/") != shims]
    node = capture(["mise", "which", "node"], cwd=home)
    if node.returncode == 0 and node.stdout.strip():
        dirs.insert(0, str(Path(node.stdout.strip()).parent))
    return os.pathsep.join(dirs)


def _run_installer(home: Path, installer: Installer, path: str) -> bool:
    env = {**os.environ, **installer.env, "PATH": path}
    # The one place a shell runs: vendor installers are piped from curl.
    script = f"curl -fsSL {installer.url} | {installer.shell}"
    if installer.args:
        args = [arg.format(home=home) for arg in installer.args]
        script += f" -s -- {shlex.join(args)}"
    cmd = ["bash", "-o", "pipefail", "-c", script]
    if not installer.scratch_home:
        return call(cmd, cwd=home, env=env, detach=installer.detach)
    with tempfile.TemporaryDirectory(prefix="devenv-installer-home-") as scratch:
        env["HOME"] = scratch
        return call(cmd, cwd=home, env=env, detach=installer.detach)


def apply_agent_clis(home: Path, run: Run) -> None:
    """Install missing agent CLIs, and install or upgrade the ones from mise."""
    # Some installers link into ~/.local/bin only if it's already there.
    (home / ".local/bin").mkdir(parents=True, exist_ok=True)
    path = None
    for command, installer in AGENT_INSTALLERS.items():
        if _installed_outside_mise(home, command):
            log(f"{command} is installed")
            continue
        log(f"Installing {command} from {installer.url}")
        path = path or _installer_path(home)
        if not _run_installer(home, installer, path):
            run.optional_failed(f"couldn't install {command} from {installer.url}")
    for args in MISE_AGENT_TOOLS:
        log(f"mise use -g {' '.join(args)}")
        if not _mise_use(args):
            run.optional_failed(f"mise use -g {' '.join(args)} failed")


def update_agent_clis(home: Path, run: Run) -> None:
    """Run each installed agent CLI's own update, with the environment its installer gets."""
    path = _installer_path(home)
    for command, installer in AGENT_INSTALLERS.items():
        if not _installed_outside_mise(home, command):
            continue
        log(f"{command} update")
        env = {**os.environ, **installer.env, "PATH": path}
        if not call([command, "update"], cwd=home, env=env, detach=installer.detach):
            run.optional_failed(f"{command} update failed")


def apply_agent_skills(home: Path, run: Run) -> None:
    try:
        skills.sync(home, _installer_path(home))
    except (OSError, skills.SkillsError) as err:
        run.optional_failed(f"agent skills: {err}")


class SymlinkedSettings(Exception):
    """A settings file that needs changing is a symlink, probably into dotfiles."""


def _parse_settings(path: Path, text: str) -> MutableMapping:
    """A config file's content as a mapping; a TOML one keeps its comments and layout."""
    if not text.strip():
        return tomlkit.document() if path.suffix == ".toml" else {}
    if path.suffix == ".toml":
        try:
            return tomlkit.parse(text)
        except tomlkit.exceptions.ParseError as err:
            raise ValueError(f"{path} isn't valid TOML ({err})") from None
    try:
        current = json.loads(text)
    except json.JSONDecodeError as err:
        raise ValueError(f"{path} isn't valid JSON ({err})") from None
    if not isinstance(current, dict):
        raise ValueError(f"{path} isn't a JSON object")
    return current


def _format_settings(path: Path, settings: Mapping) -> str:
    if path.suffix == ".toml":
        return tomlkit.dumps(settings)
    return json.dumps(settings, indent=2) + "\n"


def merge_settings_file(path: Path, settings: AgentSettings) -> bool:
    """Merge settings into a JSON or TOML file, keeping its other keys; say whether it changed.

    A file that can't be parsed is left untouched, since overwriting it would
    lose an agent's config. A symlink is never written through: the file it
    points to is someone else's to edit.
    """
    text = path.read_text() if path.is_file() else ""
    current = _parse_settings(path, text)
    before = copy.deepcopy(current)
    merge_into(current, settings.defaults, overwrite=False)
    merge_into(current, settings.enforce, overwrite=True)
    if current == before and text.strip():
        return False
    if path.is_symlink():
        wanted: dict = {}
        merge_into(wanted, settings.defaults, overwrite=True)
        merge_into(wanted, settings.enforce, overwrite=True)
        raise SymlinkedSettings(
            f"{path} is a symlink to {os.readlink(path)}, so devenv leaves it alone. "
            f"Merge this into it yourself:\n{_format_settings(path, wanted).rstrip()}"
        )
    return _write_if_changed(path, _format_settings(path, current))


def apply_agent_settings(home: Path, run: Run) -> None:
    for rel, settings in AGENT_SETTINGS.items():
        path = home / rel
        try:
            _say_written(path, merge_settings_file(path, settings))
        except SymlinkedSettings as err:
            run.warning(str(err))
        except (ValueError, OSError) as err:
            run.required_failed(
                "agent settings", f"{err}; fix it by hand and run devenv apply again"
            )


def apply_chromium(home: Path, run: Run) -> None:
    """Playwright's Chromium for the user. Its system libraries come with the machine."""
    log("Playwright's Chromium (a download of about 300 MB when there's a new one)")
    # Its output is mostly a warning box meant for projects, so show it only on failure.
    result = capture(["npx", "--yes", "playwright", "install", "chromium"], cwd=home)
    if result.returncode != 0:
        print(result.stdout + result.stderr, file=sys.stderr, end="")
        run.optional_failed("npx playwright install chromium failed")


def apply_shell_files(home: Path, run: Run) -> None:
    """PATH for every shell, a marked .bashrc block, and a .zshrc only if there's none."""
    zshenv = home / ".zshenv"
    try:
        _say_written(zshenv, _write_if_changed(zshenv, ZSHENV))
    except OSError as err:
        run.required_failed("shell files", f"can't write {zshenv}: {err}")

    bashrc = home / ".bashrc"
    try:
        current = bashrc.read_text() if bashrc.is_file() else ""
        _say_written(bashrc, _write_if_changed(bashrc, with_bashrc_block(current)))
    except (ValueError, OSError) as err:
        run.required_failed("shell files", f"can't update {bashrc}: {err}; fix it by hand")

    zshrc = home / ".zshrc"
    # A dangling symlink doesn't exist but must still be left alone.
    if zshrc.exists() or zshrc.is_symlink():
        return
    log(f"No {zshrc}, so writing a minimal fallback (the dotfiles normally provide it)")
    try:
        _write_if_changed(zshrc, ZSHRC_FALLBACK)
    except OSError as err:
        run.required_failed("shell files", f"can't write {zshrc}: {err}")


STEPS: list[Callable[[Path, Run], None]] = [
    apply_dotfiles,
    apply_mise_tools,
    apply_agent_clis,
    apply_agent_skills,
    apply_agent_settings,
    apply_chromium,
    apply_shell_files,
]


def apply(home: Path | None = None, update_agents: bool = False) -> None:
    """Run every step in order, then fail if a required one did.

    `update_agents` also runs each agent CLI's own update, after the installs.
    """
    if os.geteuid() == 0:
        raise Die("apply sets up the dev user's environment; run it as that user, not root")
    home = home or Path.home()
    # A new machine's shells may not have these yet: .zshenv is written last.
    user_bins = [str(home / ".local/bin"), str(home / ".local/share/mise/shims")]
    os.environ["PATH"] = os.pathsep.join([*user_bins, os.environ.get("PATH", "")])
    run = Run()
    steps = list(STEPS)
    if update_agents:
        steps.insert(steps.index(apply_agent_clis) + 1, update_agent_clis)
    for step in steps:
        step(home, run)
    print(flush=True)
    if run.warnings:
        log(f"apply finished with {run.warnings} warning(s); see the !!! lines above")
    else:
        log("apply finished with no warnings")
    if run.failed:
        raise Die(f"required steps failed: {', '.join(dict.fromkeys(run.failed))}")


def upgrade() -> int:
    """Upgrade devenv with uv, then apply with the new version in a new process.

    That apply also updates the agent CLIs, so the new version's list is the one used.
    """
    log("uv tool upgrade devenv")
    if not call(["uv", "tool", "upgrade", "devenv"]):
        raise Die("uv tool upgrade devenv failed, so nothing was applied; see uv's output above")
    devenv = shutil.which("devenv")
    if not devenv:
        raise Die(
            "devenv isn't on PATH after the upgrade; "
            "run uv tool install git+https://github.com/anorth/devenv"
        )
    log(f"{devenv} apply --update-agents")
    return status([devenv, "apply", "--update-agents"])
