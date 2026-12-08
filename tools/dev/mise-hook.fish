# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

# Source this in Fish; do not run it as a task or child process. PATH,
# VIRTUAL_ENV, prompt functions and hook-env bookkeeping must change in the
# interactive shell so activation and restoration on exit work.
switch $argv[1]
    case enter cd
        # Homebrew also activates Mise in noninteractive Fish (including SSH Match exec).
        if status is-interactive
            # Mise may run ancestor cd hooks inside nested worktrees and skip
            # the parent's enter hook on return. Only prepare the effective root.
            set -l checkout (git rev-parse --show-toplevel 2>/dev/null)
            or set checkout "$MISE_PROJECT_ROOT"
            if test "$checkout" != "$MISE_PROJECT_ROOT"
                return
            end
            if test "$__nemo_helix_active_root" != "$MISE_PROJECT_ROOT"
                # Do not export: each shell needs its own preparation. Record
                # failed transitions too; retry explicitly with sync-python.
                set -g __nemo_helix_active_root "$MISE_PROJECT_ROOT"
                if MISE_NO_HOOKS=1 mise -C "$MISE_PROJECT_ROOT" run prepare-dev
                    # Source in this shell to track activation and exit restoration.
                    MISE_NO_HOOKS=1 mise hook-env --force --shell fish | source
                end
            end
        end
        # Prompt frameworks can replace fish_prompt after early startup activation.
        if status is-interactive; and not functions -q __nemo_helix_update_prompt
            function __nemo_helix_update_prompt --on-event fish_prompt
                if not functions -q __nemo_helix_fish_prompt
                    functions -c fish_prompt __nemo_helix_fish_prompt
                    function fish_prompt
                        set -l prompt (__nemo_helix_fish_prompt)
                        if set -q VIRTUAL_ENV
                            printf '(NeMo Helix) '
                        end
                        string join -- \n $prompt
                    end
                end
            end
        end
    case leave
        if test "$__nemo_helix_active_root" = "$MISE_PROJECT_ROOT"
            set -e __nemo_helix_active_root
            functions -e __nemo_helix_update_prompt
            if functions -q __nemo_helix_fish_prompt
                functions -e fish_prompt
                functions -c __nemo_helix_fish_prompt fish_prompt
                functions -e __nemo_helix_fish_prompt
            end
        end
end
