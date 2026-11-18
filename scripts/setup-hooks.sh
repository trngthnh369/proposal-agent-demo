#!/bin/sh
# Installs the repository's git hooks into .git/hooks as thin shims.
# It never changes core.hooksPath, so a machine-wide hooks setup keeps working; when one is
# configured, setup fails unless that hooks directory delegates pre-commit to .git/hooks.
set -eu

HOOKS_DIR="$(git rev-parse --git-common-dir)/hooks"
TARGET="$HOOKS_DIR/pre-commit"
MARKER="# proposal-agent-demo pre-commit shim"
mkdir -p "$HOOKS_DIR"

if [ -f "$TARGET" ] && ! grep -q "$MARKER" "$TARGET"; then
  backup="$TARGET.bak-$(date +%Y%m%d%H%M%S)"
  mv "$TARGET" "$backup"
  echo "Existing pre-commit hook moved to $backup"
fi

cat >"$TARGET" <<SHIM
#!/bin/sh
$MARKER
exec sh "\$(git rev-parse --show-toplevel)/scripts/hooks/pre-commit" "\$@"
SHIM
chmod +x "$TARGET"
echo "Installed $TARGET"

if hooks_path=$(git config --type=path --get core.hooksPath); then
  if [ -f "$hooks_path/pre-commit" ] && grep -q "hooks/pre-commit" "$hooks_path/pre-commit"; then
    echo "core.hooksPath is $hooks_path; its pre-commit appears to delegate to .git/hooks/pre-commit."
  else
    echo "core.hooksPath is $hooks_path and its pre-commit does not delegate to .git/hooks/pre-commit," >&2
    echo "so the secret gate would never run. Make it delegate, or unset core.hooksPath for this repo." >&2
    exit 2
  fi
fi
