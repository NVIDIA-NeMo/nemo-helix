# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

# Source this in Bash/Zsh; do not run it as a task or child process. PATH,
# VIRTUAL_ENV and PS1 changes must reach the interactive shell, as must the
# hook-env bookkeeping that restores the previous environment on exit.
case "$1" in
  enter)
    case $- in
      *i*)
        if MISE_NO_HOOKS=1 mise -C "$MISE_PROJECT_ROOT" run prepare-dev; then
          eval "$(MISE_NO_HOOKS=1 mise hook-env --force --shell "$2")"
          case ${PS1:-} in
            '(NeMo Helix) '*) ;;
            *) PS1="(NeMo Helix) ${PS1-}" ;;
          esac
        fi
        ;;
    esac
    ;;
  cd)
    case $- in
      *i*)
        if [ -n "${VIRTUAL_ENV:-}" ]; then
          case ${PS1:-} in
            '(NeMo Helix) '*) ;;
            *) PS1="(NeMo Helix) ${PS1-}" ;;
          esac
        fi
        ;;
    esac
    ;;
  leave)
    PS1=${PS1#"(NeMo Helix) "}
    ;;
esac
