#!/usr/bin/env bash
set -euo pipefail

# Verify that skills mirrored across .agents/skills and .claude/skills stay
# byte-identical, while allowing host-specific skills to live in only one root.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
AGENTS_SKILLS_DIR="$REPO_ROOT/.agents/skills"
CLAUDE_SKILLS_DIR="$REPO_ROOT/.claude/skills"

# Skills that must exist in both .agents/skills and .claude/skills.
REQUIRED_SHARED_SKILLS=(
  "zenml-pr-artifacts"
)

# Skills intentionally allowed to differ between hosts (empty by default).
HOST_SPECIFIC_SKILLS=()

is_host_specific() {
  local target="$1"
  local item
  for item in "${HOST_SPECIFIC_SKILLS[@]+"${HOST_SPECIFIC_SKILLS[@]}"}"; do
    if [ "$item" = "$target" ]; then
      return 0
    fi
  done
  return 1
}

seen_skill() {
  local target="$1"
  shift
  local item
  for item in "$@"; do
    if [ "$item" = "$target" ]; then
      return 0
    fi
  done
  return 1
}

shared_skills=("${REQUIRED_SHARED_SKILLS[@]}")

# Also catch drift for any other skill present in both directories.
if [ -d "$AGENTS_SKILLS_DIR" ] && [ -d "$CLAUDE_SKILLS_DIR" ]; then
  for dir in "$AGENTS_SKILLS_DIR"/*/; do
    [ -d "$dir" ] || continue
    name="$(basename "$dir")"
    if [ -d "$CLAUDE_SKILLS_DIR/$name" ] && ! seen_skill "$name" "${shared_skills[@]}"; then
      shared_skills+=("$name")
    fi
  done
fi

status=0
checked=0

for name in "${shared_skills[@]}"; do
  if is_host_specific "$name"; then
    continue
  fi

  agents_dir="$AGENTS_SKILLS_DIR/$name"
  claude_dir="$CLAUDE_SKILLS_DIR/$name"

  if [ ! -f "$agents_dir/SKILL.md" ]; then
    echo "ERROR: Shared skill '$name' is missing $agents_dir/SKILL.md" >&2
    status=1
    continue
  fi

  if [ ! -f "$claude_dir/SKILL.md" ]; then
    echo "ERROR: Shared skill '$name' is missing $claude_dir/SKILL.md" >&2
    status=1
    continue
  fi

  checked=$((checked + 1))

  if ! diff_output="$(diff -ru -x .DS_Store "$agents_dir" "$claude_dir")"; then
    echo "ERROR: Shared skill '$name' has drifted between .agents/skills/$name and .claude/skills/$name:" >&2
    echo "$diff_output" >&2
    echo "Sync the two directories so both copies stay identical." >&2
    status=1
  fi
done

if [ "$status" -ne 0 ]; then
  exit "$status"
fi

echo "Shared skill parity check passed ($checked skill(s): ${shared_skills[*]})."
