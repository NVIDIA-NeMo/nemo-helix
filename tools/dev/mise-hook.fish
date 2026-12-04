# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

# Source this in Fish; do not run it as a task or child process. PATH,
# VIRTUAL_ENV, prompt functions and hook-env bookkeeping must change in the
# interactive shell so activation and restoration on exit work.
switch $argv[1]
    case enter
        # Homebrew also activates Mise in noninteractive Fish (including SSH Match exec).
        if status is-interactive
            if MISE_NO_HOOKS=1 mise -C "$MISE_PROJECT_ROOT" run prepare-dev
                # Track the new venv so leaving the checkout also restores the environment.
                MISE_NO_HOOKS=1 mise hook-env --force --shell fish | source
            end
        end
    case cd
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
        functions -e __nemo_helix_update_prompt
        if functions -q __nemo_helix_fish_prompt
            functions -e fish_prompt
            functions -c __nemo_helix_fish_prompt fish_prompt
            functions -e __nemo_helix_fish_prompt
        end
end
