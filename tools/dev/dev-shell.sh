#!/usr/bin/env bash
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

# Launch from the checkout root, after any required Make prerequisites.
unset MAKEFLAGS MFLAGS MAKELEVEL
repo_root="$1"
shell="${SHELL:-/bin/sh}"
if [ "$TOOLCHAIN" = "mise" ]; then
  case "$shell" in
    bash|*/bash|zsh|*/zsh)
      # Activation must be sourced by the new interactive shell, after user
      # startup files. Running it here in this parent process loses shell hooks.
      init_dir=$(mktemp -d "${TMPDIR:-/tmp}/nemo-dev-shell.XXXXXX") || exit $?
      trap 'rm -rf "$init_dir"' EXIT
      case "$shell" in
        bash|*/bash)
          cat > "$init_dir/bashrc" <<'EOF'
if [ -f "$HOME/.bashrc" ]; then . "$HOME/.bashrc"; fi
if ! typeset -f _mise_hook >/dev/null; then eval "$(mise activate bash)"; fi
EOF
          MISE_SHELL=bash "$shell" --rcfile "$init_dir/bashrc" -i
          ;;
        zsh|*/zsh)
          cat > "$init_dir/.zshenv" <<'EOF'
if [ "$NHX_DEV_ZDOTDIR_SET" = x ]; then export ZDOTDIR="$NHX_DEV_ZDOTDIR"; else unset ZDOTDIR; fi
if [ -f "${ZDOTDIR-$HOME}/.zshenv" ]; then . "${ZDOTDIR-$HOME}/.zshenv"; fi
NHX_DEV_ZDOTDIR_SET=${ZDOTDIR+x}; NHX_DEV_ZDOTDIR=${ZDOTDIR-}
# macOS /etc/zshrc derives history and Terminal session paths from ZDOTDIR.
# Defer it until our .zshrc restores the real directory; otherwise history
# lands in the temporary directory and is deleted when the shell exits.
NHX_DEV_SOURCE_GLOBAL_ZSHRC=0
if [[ $OSTYPE == darwin* && -o globalrcs ]]; then
  NHX_DEV_SOURCE_GLOBAL_ZSHRC=1
  unsetopt globalrcs
fi
export ZDOTDIR="$NHX_DEV_INIT_DIR"
EOF
          cat > "$init_dir/.zshrc" <<'EOF'
if [ "$NHX_DEV_ZDOTDIR_SET" = x ]; then export ZDOTDIR="$NHX_DEV_ZDOTDIR"; else unset ZDOTDIR; fi
if [ "$NHX_DEV_SOURCE_GLOBAL_ZSHRC" = 1 ]; then
  setopt globalrcs
  if [ -f /etc/zshrc ]; then . /etc/zshrc; fi
fi
unset NHX_DEV_SOURCE_GLOBAL_ZSHRC
unset NHX_DEV_ZDOTDIR_SET NHX_DEV_ZDOTDIR NHX_DEV_INIT_DIR
if [[ -o rcs && -f ${ZDOTDIR-$HOME}/.zshrc ]]; then . "${ZDOTDIR-$HOME}/.zshrc"; fi
if ! typeset -f _mise_hook >/dev/null; then eval "$(mise activate zsh)"; fi
EOF
          # Capture the original ZDOTDIR before overriding it for the child.
          env NHX_DEV_ZDOTDIR_SET="${ZDOTDIR+x}" NHX_DEV_ZDOTDIR="${ZDOTDIR-}" \
            NHX_DEV_INIT_DIR="$init_dir" ZDOTDIR="$init_dir" MISE_SHELL=zsh "$shell" -i
          ;;
      esac
      exit $?
      ;;
  esac
fi
case "$shell" in
  fish|*/fish)
    if [ "$TOOLCHAIN" = "mise" ]; then
      exec "$shell" --interactive --init-command='if not functions -q __mise_env_eval; mise activate fish | source; end'
    fi
    exec "$shell" --interactive --init-command='source .venv/bin/activate.fish'
    ;;
esac
export VIRTUAL_ENV="$repo_root/.venv"
export PATH="$VIRTUAL_ENV/bin:$PATH"
if [ "$TOOLCHAIN" = "mise" ]; then
  mise run prepare-dev || exit $?
  exec mise en
fi
exec "$shell"
