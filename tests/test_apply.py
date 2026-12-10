"""devenv apply: the pure rules, and whole runs in a temporary home with stub tools."""

import hashlib
import json
import shutil
import subprocess
from pathlib import Path

import pytest
from conftest import git, git_out

from devenv import apply, skills
from devenv.apply import (
    BASHRC_BLOCK,
    OLD_BASHRC_BLOCK,
    ZSHENV,
    merge_into,
    with_bashrc_block,
)


def test_merge_keeps_unrelated_keys():
    base = {"model": "x", "attribution": {"commit": "Co-authored", "other": 1}, "list": [1]}
    add = {"attribution": {"commit": "", "pr": ""}}
    merge_into(base, add, overwrite=True)
    assert base == {
        "model": "x",
        "attribution": {"commit": "", "other": 1, "pr": ""},
        "list": [1],
    }
    assert add == {"attribution": {"commit": "", "pr": ""}}


def test_merge_replaces_a_non_object():
    base = {"attribution": "on"}
    merge_into(base, {"attribution": {"pr": ""}}, overwrite=True)
    assert base == {"attribution": {"pr": ""}}


def test_merge_without_overwrite_only_fills_gaps():
    base = {"theme": "light", "tui": {"other": 1}, "flag": "on"}
    merge_into(base, {"theme": "auto", "tui": {"done": True}, "flag": {"x": 1}}, overwrite=False)
    assert base == {"theme": "light", "tui": {"other": 1, "done": True}, "flag": "on"}


def test_bashrc_block_is_appended_once():
    text = "alias ll='ls -l'\n"
    once = with_bashrc_block(text)
    assert once == text + "\n" + BASHRC_BLOCK
    assert with_bashrc_block(once) == once
    assert with_bashrc_block("") == BASHRC_BLOCK


def test_bashrc_block_is_replaced_in_place():
    stale = BASHRC_BLOCK.replace("common.sh", "old.sh")
    text = f"before\n{stale}after\n"
    assert with_bashrc_block(text) == f"before\n{BASHRC_BLOCK}after\n"


def test_old_unmarked_block_is_converted():
    text = f"before\n\n{OLD_BASHRC_BLOCK}after\n"
    converted = with_bashrc_block(text)
    assert converted == f"before\n\n{BASHRC_BLOCK}after\n"
    assert "# dev-base:" not in converted
    assert with_bashrc_block(converted) == converted


def test_unterminated_block_is_refused():
    with pytest.raises(ValueError):
        with_bashrc_block(f"{apply.BASHRC_START}\nexport PATH=x\n")


# ---------------------------------------------------------------- whole runs


@pytest.fixture
def home(machine):
    """A machine where every tool apply calls is a stub that logs its arguments."""
    log = machine.home.parent / "calls"
    for tool in ["mise", "npx", "claude", "cursor-agent", "codex", "pi", "grok", "agy"]:
        machine.stub(tool, f'echo "{tool} $*" >> "{log}"')
    # ~/dotfiles, cloned from a bare origin, with a seed checkout to push more from.
    url = machine.origin("dotfiles")
    seed = machine.home.parent / "seeds/dotfiles"
    (seed / "install.sh").write_text(f'#!/bin/sh\necho "install.sh" >> "{log}"\n')
    (seed / "install.sh").chmod(0o755)
    git(seed, "add", "install.sh")
    git(seed, "commit", "-qm", "install.sh")
    git(seed, "push", "-q", "origin", "main")
    git(machine.home, "clone", "-q", url, "dotfiles")
    machine.seed = seed
    machine.calls = log
    machine.stub("npx", f'''echo "npx $*" >> "{log}"
if [ "$3" = add ]; then
  printf '%s' '[{{"name":"current","status":"installed"}}]'
fi''')
    machine.env.pop("XDG_STATE_HOME", None)
    machine.env.pop("CLAUDE_CONFIG_DIR", None)
    return machine


def digests(home):
    paths = [
        ".zshenv", ".bashrc", ".zshrc",
        ".claude/settings.json", ".claude.json", ".codex/config.toml",
    ]
    present = [p for p in paths if (home / p).exists()]
    return {p: hashlib.sha256((home / p).read_bytes()).hexdigest() for p in present}


def test_apply_runs_every_step_and_a_second_run_changes_nothing(home):
    (home.home / ".bashrc").write_text(f"# distro bashrc\n\n{OLD_BASHRC_BLOCK}")
    result = home.ok("apply")
    assert "apply finished with no warnings" in result.stdout

    calls = home.calls.read_text().splitlines()
    assert calls[0] == "install.sh"
    assert "mise use -g node@lts pnpm@latest uv@latest yq@latest" in calls
    assert "mise use -g --yes npm:beads-ui@latest" in calls
    assert "npx --yes playwright install chromium" in calls
    assert not any(c.startswith(("claude", "cursor-agent", "codex", "pi", "grok", "agy", "curl")) for c in calls)
    assert not any("@openai/codex" in c or "pi-coding-agent" in c for c in calls)

    h = home.home
    assert (h / ".zshenv").read_text() == ZSHENV
    assert (h / ".bashrc").read_text() == f"# distro bashrc\n\n{BASHRC_BLOCK}"
    settings = json.loads((h / ".claude/settings.json").read_text())
    assert settings == {"attribution": {"commit": "", "pr": ""}, "theme": "auto"}
    assert json.loads((h / ".claude.json").read_text()) == {"hasCompletedOnboarding": True}
    codex = (h / ".codex/config.toml").read_text()
    assert codex == "[tui]\nscreen_reader_detection_done = true\n"
    assert not (h / ".cursor").exists()
    assert (h / ".zshrc").read_text() == apply.ZSHRC_FALLBACK

    before = digests(h)
    mtimes = {p: (h / p).stat().st_mtime_ns for p in before}
    again = home.ok("apply")
    assert digests(h) == before
    assert {p: (h / p).stat().st_mtime_ns for p in before} == mtimes
    assert "is up to date" in again.stdout


def catalog_entry(name, commit):
    return {
        "source": skills.SOURCE,
        "sourceType": "github",
        "skillPath": f"skills/{name}/SKILL.md",
        "commit": commit,
    }


def test_apply_reconciles_global_skills(home):
    state = home.home / ".state"
    (state / "skills").mkdir(parents=True)
    home.env["XDG_STATE_HOME"] = str(state)
    lock = state / "skills/.skill-lock.json"
    entries = {
        "current": catalog_entry("current", "old"),
        "deleted": catalog_entry("deleted", "old"),
        "external": {**catalog_entry("external", "old"), "source": "someone/else"},
    }
    lock.write_text(json.dumps({"version": 3, "skills": entries}))
    shared = home.home / ".agents/skills"
    claude = home.home / ".claude/skills"
    for directory in (shared, claude):
        directory.mkdir(parents=True)
    for name in ("current", "deleted", "local", "external"):
        (shared / name).mkdir()
        (shared / name / "SKILL.md").write_text("original")
    (claude / "current").symlink_to(shared / "current")
    (claude / "external").symlink_to(shared / "external")

    installed = {
        **entries, "current": catalog_entry("current", "new"), "new": catalog_entry("new", "new"),
    }
    after_prune = {name: entry for name, entry in installed.items() if name != "deleted"}
    home.stub(
        "npx",
        f"""echo "npx $*" >> "{home.calls}"
case "$3" in
  add)
    echo installed > "{shared}/current/SKILL.md"
    mkdir -p "{shared}/new"
    echo installed > "{shared}/new/SKILL.md"
    printf '%s' '{json.dumps({"version": 3, "skills": installed})}' > "{lock}"
    printf '%s' '[{{"name":"current","status":"installed"}},{{"name":"new","status":"installed"}}]'
    ;;
  remove)
    rm -r "{shared}/deleted"
    printf '%s' '{json.dumps({"version": 3, "skills": after_prune})}' > "{lock}"
    ;;
esac""",
    )
    home.ok("apply")
    calls = home.calls.read_text().splitlines()
    assert " ".join([
        *skills.CLI, "add", f"{skills.REPO}/tree/main/skills", "--global", "--yes",
        "--agent", "codex", "antigravity-cli", "grok", "claude-code", "--json",
    ]) in calls
    assert " ".join([*skills.CLI, "remove", "--global", "--yes", "--skill", "deleted"]) in calls
    assert (claude / "current").resolve() == shared / "current"
    assert (shared / "current/SKILL.md").read_text().strip() == "installed"
    assert (shared / "new/SKILL.md").read_text().strip() == "installed"
    assert (shared / "local/SKILL.md").read_text() == "original"
    assert (claude / "external/SKILL.md").read_text() == "original"
    assert not (shared / "deleted").exists()


@pytest.mark.parametrize("add_result", ["exit 1", "echo '[]'"])
def test_apply_leaves_old_skills_when_sync_fails(home, add_result):
    shared = home.home / ".agents/skills"
    (shared / "deleted").mkdir(parents=True)
    lock = shared.parent / ".skill-lock.json"
    lock.write_text(json.dumps({"skills": {"deleted": catalog_entry("deleted", "old")}}))
    home.stub("npx", f'if [ "$3" = add ]; then {add_result}; fi')
    result = home.ok("apply")
    assert "agent skills:" in result.stderr
    assert (shared / "deleted").is_dir()


def test_settings_keep_other_keys(home):
    settings = home.home / ".claude/settings.json"
    settings.parent.mkdir()
    settings.write_text(json.dumps({"model": "opus", "attribution": {"commit": "x"}}))
    home.ok("apply")
    merged = json.loads(settings.read_text())
    assert merged == {"model": "opus", "attribution": {"commit": "", "pr": ""}, "theme": "auto"}


def test_first_run_defaults_keep_the_users_choices(home):
    settings = home.home / ".claude/settings.json"
    settings.parent.mkdir()
    settings.write_text(json.dumps({"theme": "light"}))
    claude_json = home.home / ".claude.json"
    claude_json.write_text(json.dumps({"hasCompletedOnboarding": False, "projects": {}}))
    home.ok("apply")
    assert json.loads(settings.read_text())["theme"] == "light"
    assert json.loads(claude_json.read_text()) == {"hasCompletedOnboarding": False, "projects": {}}


def test_codex_config_keeps_its_comments_and_tables(home):
    config = home.home / ".codex/config.toml"
    config.parent.mkdir()
    config.write_text(
        '# mine\nmodel = "x"\n\n[tui.model_availability_nux]\n"gpt" = 4\n\n'
        '[projects."/a"]\ntrust_level = "trusted"\n'
    )
    home.ok("apply")
    assert config.read_text() == (
        '# mine\nmodel = "x"\n\n[tui]\nscreen_reader_detection_done = true\n\n'
        '[tui.model_availability_nux]\n"gpt" = 4\n\n[projects."/a"]\ntrust_level = "trusted"\n'
    )


def test_invalid_codex_config_is_left_untouched_and_fails_the_run(home):
    config = home.home / ".codex/config.toml"
    config.parent.mkdir()
    config.write_text("[tui\n")
    result = home.run("apply")
    assert result.returncode == 1
    assert config.read_text() == "[tui\n"
    assert "isn't valid TOML" in result.stderr


def test_invalid_settings_are_left_untouched_and_fail_the_run(home):
    settings = home.home / ".claude/settings.json"
    settings.parent.mkdir()
    settings.write_text("{not json")
    result = home.run("apply")
    assert result.returncode == 1
    assert settings.read_text() == "{not json"
    assert "required steps failed: agent settings" in result.stderr
    # The rest still ran.
    assert (home.home / ".zshenv").read_text() == ZSHENV


def test_existing_zshrc_is_left_alone(home):
    (home.home / ".zshrc").write_text("mine\n")
    home.ok("apply")
    assert (home.home / ".zshrc").read_text() == "mine\n"


def test_zshrc_symlink_is_never_written_through(home):
    zshrc = home.home / ".zshrc"
    zshrc.symlink_to(home.home / "dotfiles/zshrc")  # dangling, as before dotfiles are cloned
    home.ok("apply")
    assert zshrc.is_symlink()
    assert not (home.home / "dotfiles/zshrc").exists()

    (home.home / "dotfiles/zshrc").write_text("real\n")
    home.ok("apply")
    assert (home.home / "dotfiles/zshrc").read_text() == "real\n"


def test_optional_failures_warn_and_required_ones_fail(home):
    home.stub("npx", "exit 1")
    result = home.ok("apply")
    assert "playwright install chromium failed (optional, continuing)" in result.stderr
    assert "apply finished with 2 warning(s)" in result.stdout

    home.stub("mise", "exit 1")
    result = home.run("apply")
    assert result.returncode == 1
    assert "required steps failed: mise tools" in result.stderr
    # Two mise agent tools, skills and Chromium also warned.
    assert "apply finished with 5 warning(s)" in result.stdout


def test_a_missing_agent_cli_is_installed(home):
    (home.bin / "claude").unlink()
    # Only the stubs and the system, so a real claude can't be found.
    home.env["PATH"] = f"{home.bin}:/usr/bin:/bin"
    installer = f"echo installer ran >> {home.calls}"
    home.stub("curl", f'echo "curl $*" >> "{home.calls}"; echo "{installer}"')
    home.ok("apply")
    calls = home.calls.read_text().splitlines()
    assert "curl -fsSL https://claude.ai/install.sh" in calls
    assert "installer ran" in calls


def test_codex_from_mise_gets_its_own_installer_unattended(home):
    (home.bin / "codex").unlink()
    shims = home.home / ".local/share/mise/shims"
    shims.mkdir(parents=True)
    (shims / "codex").write_text("#!/bin/sh\n")
    (shims / "codex").chmod(0o755)
    home.env["PATH"] = f"{home.bin}:/usr/bin:/bin"
    installer = f'echo "installer ran with $CODEX_NON_INTERACTIVE" >> {home.calls}'
    home.stub("curl", f'echo "curl $*" >> "{home.calls}"; echo \'{installer}\'')
    home.ok("apply")
    calls = home.calls.read_text().splitlines()
    assert "curl -fsSL https://chatgpt.com/codex/install.sh" in calls
    assert "installer ran with 1" in calls
    assert "curl -fsSL https://claude.ai/install.sh" not in calls


def test_apply_refuses_root(monkeypatch):
    monkeypatch.setattr(apply.os, "geteuid", lambda: 0)
    with pytest.raises(apply.Die, match="not root"):
        apply.apply()


def test_upgrade_failure_doesnt_apply(home):
    home.stub("uv", "exit 1")
    result = home.run("upgrade")
    assert result.returncode == 1
    assert "nothing was applied" in result.stderr
    assert not home.calls.exists()


def test_upgrade_runs_apply_as_a_new_process(home):
    home.stub("uv", f'echo "uv $*" >> "{home.calls}"')
    home.stub("devenv", f'echo "devenv $*" >> "{home.calls}"; exit 3')
    result = home.run("upgrade")
    assert result.returncode == 3
    assert home.calls.read_text().splitlines() == [
        "uv tool upgrade devenv",
        "devenv apply --update-agents",
    ]


def test_a_symlinked_shell_file_is_read_but_never_written_through(home):
    target = home.home / "dotfiles/bashrc"
    target.write_text("mine\n")
    (home.home / ".bashrc").symlink_to(target)
    result = home.run("apply")
    assert result.returncode == 1
    assert "is a symlink, so it's left alone" in result.stderr
    assert target.read_text() == "mine\n"

    target.write_text(f"mine\n\n{BASHRC_BLOCK}")
    home.ok("apply")


def test_a_symlinked_settings_file_warns_with_what_to_add(home):
    target = home.home / "dotfiles/claude-settings.json"
    target.write_text('{"model": "opus"}\n')
    git(target.parent, "add", target.name)
    git(target.parent, "commit", "-qm", "claude settings")
    settings = home.home / ".claude/settings.json"
    settings.parent.mkdir()
    settings.symlink_to(target)
    result = home.ok("apply")
    assert f"{settings} is a symlink to {target}" in result.stderr
    assert '"commit": ""' in result.stderr
    assert "apply finished with 1 warning(s)" in result.stdout
    assert target.read_text() == '{"model": "opus"}\n'

    target.write_text(
        '{"model": "opus", "attribution": {"commit": "", "pr": ""}, "theme": "dark"}\n'
    )
    git(target.parent, "commit", "-qam", "attribution")
    result = home.ok("apply")
    assert "apply finished with no warnings" in result.stdout


def test_pi_installer_runs_without_a_terminal_or_mise_shims(home):
    """Pi's installer prompts on /dev/tty, and refuses to replace a pi it didn't install."""
    (home.bin / "pi").unlink()
    shims = home.home / ".local/share/mise/shims"
    shims.mkdir(parents=True)
    (shims / "pi").write_text("#!/bin/sh\n")
    (shims / "pi").chmod(0o755)
    node_bin = home.home / ".local/share/mise/installs/node/24/bin"
    home.stub("mise", f'[ "$1" = which ] && echo "{node_bin}/node"; exit 0')
    home.env["PATH"] = f"{home.bin}:{shims}:/usr/bin:/bin"
    installer = (
        "if ( : <>/dev/tty ) 2>/dev/null; then t=tty; else t=no-tty; fi; "
        "case :$PATH: in *mise/shims*) s=shims;; *) s=no-shims;; esac; "
        f'case $PATH in "{node_bin}":*) n=node;; *) n=no-node;; esac; '
        f'echo "pi installer: $t $s $n" >> {home.calls}'
    )
    home.stub("curl", f'echo "curl $*" >> "{home.calls}"; cat <<"EOF"\n{installer}\nEOF')
    home.ok("apply")
    calls = home.calls.read_text().splitlines()
    assert "curl -fsSL https://pi.dev/install.sh" in calls
    assert "pi installer: no-tty no-shims node" in calls


def test_grok_installer_runs_with_a_shell_it_doesnt_know(home):
    """So it doesn't add its block to ~/.zshrc or ~/.bashrc."""
    (home.bin / "grok").unlink()
    home.env["PATH"] = f"{home.bin}:/usr/bin:/bin"
    home.env["SHELL"] = "/bin/zsh"
    installer = f'echo "grok installer: $SHELL" >> {home.calls}'
    home.stub("curl", f'echo "curl $*" >> "{home.calls}"; cat <<"EOF"\n{installer}\nEOF')
    home.ok("apply")
    calls = home.calls.read_text().splitlines()
    assert "curl -fsSL https://x.ai/cli/install.sh" in calls
    assert "grok installer: /bin/sh" in calls


def test_agy_installer_gets_a_scratch_home_and_the_real_bin_dir(home):
    """So the PATH block it appends to ~/.zshrc and ~/.bashrc goes nowhere."""
    (home.bin / "agy").unlink()
    home.env["PATH"] = f"{home.bin}:/usr/bin:/bin"
    installer = (
        f'echo "agy installer: $*" >> {home.calls}; '
        f'echo "agy home: $HOME" >> {home.calls}; '
        'echo "export PATH=x" >> "$HOME/.zshrc"'
    )
    home.stub("curl", f'echo "curl $*" >> "{home.calls}"; cat <<"EOF"\n{installer}\nEOF')
    home.ok("apply")
    calls = home.calls.read_text().splitlines()
    assert "curl -fsSL https://antigravity.google/cli/install.sh" in calls
    assert f"agy installer: --dir {home.home}/.local/bin" in calls
    scratch = next(c for c in calls if c.startswith("agy home: ")).removeprefix("agy home: ")
    assert scratch != str(home.home)
    assert not Path(scratch).exists()
    assert "export PATH=x" not in (home.home / ".zshrc").read_text()


def dotfiles_checkout(home, origin):
    """A dotfiles checkout under ~/projects, linked from ~/.zshrc, instead of ~/dotfiles."""
    shutil.rmtree(home.home / "dotfiles")
    checkout = home.home / "projects/dotfiles"
    (checkout / "shell").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(checkout)], check=True, env=home.env)
    subprocess.run(["git", "-C", str(checkout), "remote", "add", "origin", origin], check=True)
    (checkout / "shell/zshrc").write_text("mine\n")
    (checkout / "install.sh").write_text(f'#!/bin/sh\necho "projects install.sh" >> "{home.calls}"\n')
    (checkout / "install.sh").chmod(0o755)
    (home.home / ".zshrc").symlink_to(checkout / "shell/zshrc")
    # Only local clones, so a run that tries to clone the real dotfiles fails fast.
    home.env["GIT_ALLOW_PROTOCOL"] = "file"


def test_dotfiles_that_zshrc_links_into_are_used_instead_of_a_clone(home):
    dotfiles_checkout(home, "git@github.com:anorth/dotfiles.git")
    result = home.ok("apply")
    assert "projects install.sh" in home.calls.read_text().splitlines()
    assert "which ~/.zshrc links into" in result.stdout
    assert not (home.home / "dotfiles").exists()


def test_a_linked_checkout_of_another_repo_isnt_taken_for_the_dotfiles(home):
    dotfiles_checkout(home, "git@github.com:someone/dotfiles.git")
    result = home.run("apply")
    assert result.returncode == 1
    assert "couldn't clone https://github.com/anorth/dotfiles" in result.stderr
    assert "projects install.sh" not in home.calls.read_text()


# ---------------------------------------------------------------- updating the dotfiles


def push_new_install_sh(home):
    """A new commit on origin whose install.sh logs a different line."""
    (home.seed / "install.sh").write_text(f'#!/bin/sh\necho "install.sh v2" >> "{home.calls}"\n')
    git(home.seed, "commit", "-qam", "v2")
    git(home.seed, "push", "-q", "origin", "main")
    return git_out(home.seed, "rev-parse", "HEAD")


def dotfiles_head(home):
    return git_out(home.home / "dotfiles", "rev-parse", "HEAD")


def test_a_clean_checkout_behind_origin_is_fast_forwarded_before_install(home):
    new = push_new_install_sh(home)
    result = home.ok("apply")
    assert dotfiles_head(home) == new
    assert "Updated" in result.stdout
    # The new install.sh is the one that ran.
    assert home.calls.read_text().splitlines()[0] == "install.sh v2"
    assert "apply finished with no warnings" in result.stdout


def test_an_up_to_date_checkout_says_so(home):
    result = home.ok("apply")
    assert f"{home.home / 'dotfiles'} is up to date" in result.stdout
    assert "!!!" not in result.stderr


def assert_left_alone(home, result, head, why):
    """Not updated, warned about, and still installed, without failing the run."""
    assert dotfiles_head(home) == head
    assert why in result.stderr
    assert "isn't updated" in result.stderr
    assert "install.sh" in home.calls.read_text().splitlines()
    assert "required steps failed" not in result.stderr


def test_a_dirty_checkout_isnt_pulled(home):
    head = dotfiles_head(home)
    push_new_install_sh(home)
    (home.home / "dotfiles/notes").write_text("mine\n")
    result = home.ok("apply")
    assert_left_alone(home, result, head, "has local changes")
    assert (home.home / "dotfiles/notes").read_text() == "mine\n"


def test_a_diverged_checkout_isnt_changed(home):
    push_new_install_sh(home)
    dotfiles = home.home / "dotfiles"
    (dotfiles / "local").write_text("mine\n")
    git(dotfiles, "add", "local")
    git(dotfiles, "commit", "-qm", "local")
    head = dotfiles_head(home)
    result = home.ok("apply")
    assert_left_alone(home, result, head, "couldn't fast-forward")
    assert git_out(dotfiles, "status", "--porcelain") == ""


def test_a_detached_head_is_left_alone(home):
    push_new_install_sh(home)
    git(home.home / "dotfiles", "checkout", "-q", "--detach")
    head = dotfiles_head(home)
    result = home.ok("apply")
    assert_left_alone(home, result, head, "detached HEAD")


def test_a_branch_with_no_upstream_is_left_alone(home):
    push_new_install_sh(home)
    git(home.home / "dotfiles", "branch", "--unset-upstream")
    head = dotfiles_head(home)
    result = home.ok("apply")
    assert_left_alone(home, result, head, "has no upstream")
    assert git_out(home.home / "dotfiles", "branch", "--show-current") == "main"


def test_a_fresh_clone_isnt_pulled(home):
    shutil.rmtree(home.home / "dotfiles")
    home.stub(
        "git",
        f"""case "$1 $2" in
  "clone {apply.DOTFILES_URL}")
    echo "git $*" >> "{home.calls}"
    mkdir -p "$3"
    printf '#!/bin/sh\n' > "$3/install.sh"
    chmod +x "$3/install.sh"
    ;;
  *)
    echo "git $*" >> "{home.calls}"
    ;;
esac""",
    )
    home.ok("apply")
    gits = [c for c in home.calls.read_text().splitlines() if c.startswith("git ")]
    assert gits == [f"git clone {apply.DOTFILES_URL} {home.home / 'dotfiles'}"]


def test_update_agents_runs_each_cli_s_own_update_with_its_installer_env(home):
    home.stub("codex", f'echo "codex $* $CODEX_NON_INTERACTIVE" >> "{home.calls}"')
    home.stub("grok", f'echo "grok $* $SHELL" >> "{home.calls}"')
    home.ok("apply", "--update-agents")
    calls = home.calls.read_text().splitlines()
    for update in ["claude update", "codex update 1", "pi update", "grok update /bin/sh", "agy update"]:
        assert update in calls
    # After the installs, before the settings.
    assert calls.index("claude update") > calls.index("install.sh")


def test_a_failed_update_warns(home):
    home.stub("pi", "exit 1")
    result = home.ok("apply", "--update-agents")
    assert "pi update failed (optional, continuing)" in result.stderr
