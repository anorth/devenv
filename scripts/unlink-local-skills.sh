#!/usr/bin/env bash
# One-time migration from the old dotfiles skill links.
# Pass the checkout previously used by dotfiles, such as ~/agent-skills or ~/projects/agent-skills.
set -euo pipefail
shopt -s nullglob dotglob

if (( $# != 1 )); then
    printf 'Usage: %s /path/to/agent-skills\n' "$0" >&2
    exit 2
fi

checkout=$(realpath -m -- "$1")
catalog=$(realpath -m -- "$checkout/skills")

for directory in "$HOME/.agents/skills" "$HOME/.claude/skills"; do
    [[ -d "$directory" ]] || continue
    directory=$(realpath -m -- "$directory")
    [[ "$directory" != "$checkout" && "$directory" != "${checkout%/}/"* ]] || continue

    for link in "$directory"/*; do
        [[ -L "$link" ]] || continue
        target=$(readlink -- "$link")
        [[ "$target" == /* ]] || target="$directory/$target"
        # Resolve the parent only so a dangling link still matches.
        target="$(realpath -m -- "${target%/*}/")/${target##*/}"
        if [[ "$target" == "$catalog/"* ]]; then
            rm -- "$link"
            printf 'Unlinked %s\n' "$link"
        fi
    done
done
