#!/usr/bin/env bash
# Install ZCode skills from this repo into ~/.zcode/skills.
# Default: link each skill directory to the repo copy (edits in the repo apply
# immediately). Pass --copy to copy files instead.
set -euo pipefail

repo="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
mode="${1:-link}"

# On Windows use the PowerShell installer (creates a symlink or an NTFS
# junction, neither of which needs administrator rights).
case "$(uname -s)" in
  MINGW*|MSYS*|CYGWIN*)
    if command -v powershell.exe >/dev/null 2>&1; then
      ps_args=()
      [ "$mode" = "--copy" ] && ps_args+=(-Copy)
      # "${arr[@]+...}" keeps bash 3.2 (macOS) happy with `set -u` on empty arrays.
      powershell.exe -NoProfile -ExecutionPolicy Bypass -File "$(cygpath -w "$repo/install.ps1")" ${ps_args[@]+"${ps_args[@]}"}
      exit $?
    fi
    ;;
esac

dest="$HOME/.zcode/skills"
mkdir -p "$dest"

for src in "$repo"/skills/*/; do
  name="$(basename "$src")"
  dst="$dest/$name"
  if [ -e "$dst" ] || [ -L "$dst" ]; then
    if [ -L "$dst" ] || [ "$mode" = "--copy" ]; then
      rm -rf "$dst"
    else
      echo "Refusing to replace a real directory at $dst. Remove it manually or pass --copy." >&2
      exit 1
    fi
  fi
  if [ "$mode" = "--copy" ]; then
    cp -r "$src" "$dst"
    echo "copied  $name -> $dst"
  else
    ln -s "${src%/}" "$dst"
    echo "linked  $name -> ${src%/}"
  fi
done

echo "Done. Restart ZCode or open a new session to pick up skill changes."
