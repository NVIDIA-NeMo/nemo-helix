# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

# Source this in Bash/Zsh; do not run it as a task or child process. PATH,
# VIRTUAL_ENV and PS1 changes must reach the interactive shell, as must the
# hook-env bookkeeping that restores the previous environment on exit.
case "$1" in
  enter|cd)
    case $- in
      *i*)
        # Mise can call an ancestor's cd hook inside a nested worktree and
        # skip its enter hook on return. Only prepare the effective checkout.
        __nemo_helix_checkout=$(git rev-parse --show-toplevel 2>/dev/null) || __nemo_helix_checkout=$MISE_PROJECT_ROOT
        if [ "$__nemo_helix_checkout" = "$MISE_PROJECT_ROOT" ] &&
          [ "${__nemo_helix_active_root:-}" != "$MISE_PROJECT_ROOT" ]; then
          # Keep this shell-local: a new child shell needs its own preparation.
          # Record the transition even on failure; retry explicitly with sync-python.
          __nemo_helix_active_root=$MISE_PROJECT_ROOT
          if MISE_NO_HOOKS=1 mise -C "$MISE_PROJECT_ROOT" run prepare-dev; then
            eval "$(MISE_NO_HOOKS=1 mise hook-env --force --shell "$2")"
          fi
        fi
        if [ "$__nemo_helix_checkout" = "$MISE_PROJECT_ROOT" ] && [ -n "${VIRTUAL_ENV:-}" ]; then
          case ${PS1:-} in
            '(NeMo Helix) '*) ;;
            *) PS1="(NeMo Helix) ${PS1-}" ;;
          esac
        fi
        unset __nemo_helix_checkout
        ;;
    esac
    ;;
  leave)
    if [ "${__nemo_helix_active_root:-}" = "$MISE_PROJECT_ROOT" ]; then
      unset __nemo_helix_active_root
      PS1=${PS1#"(NeMo Helix) "}
    fi
    ;;
esac
