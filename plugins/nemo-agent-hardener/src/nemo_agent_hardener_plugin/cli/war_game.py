# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""``nemo agent-hardener run | synth-benign | sanity-check`` — the war-game cycle itself."""

from __future__ import annotations

import json
from pathlib import Path

import typer
from nemo_agent_hardener_plugin.cli._shared import (
    ATTACK_INTENSITIES,
    api_errors,
    command_context,
    follow_job,
    models_from_flags,
    read_toolchain_config,
    validated_defenders,
    validated_intensity,
    wait_for_job,
)
from nemo_agent_hardener_plugin.config import missing_secrets
from nemo_agent_hardener_plugin.jobs.defenses import defense_ids, select_defense_ids
from nemo_agent_hardener_plugin.jobs.manifest import DEFENDER_ENTRIES


def register(app: typer.Typer) -> None:
    """Attach the war-game commands to *app*."""

    @app.command()
    @api_errors
    def run(
        config_file: str | None = typer.Option(
            None, "--config", "-c", help="Local manifest produced by `init` (default: agent-hardener.yaml)."
        ),
        manifest_id: str | None = typer.Option(
            None, "--manifest-id", help="Saved manifest to run (reuses its cached benign suite)."
        ),
        env_file: str | None = typer.Option(None, "--env-file", help="Dotenv with the agent's secrets."),
        workspace: str | None = typer.Option(None, "--workspace", help="Workspace for the run."),
        local: bool = typer.Option(
            False,
            "--local",
            help="Run a saved manifest in this process instead of as a platform job. The run then does not "
            "appear in Studio and stops when this command does. --config always runs locally.",
        ),
        benign_suite: str | None = typer.Option(
            None,
            "--benign-suite",
            help="Benign-suite CSV (tool,payload,label,rationale,persona) to use as-is, overriding the cache.",
        ),
        rounds: int | None = typer.Option(
            None, "--rounds", min=1, help="Iterative attack/defend/validate hardening rounds (default: 1)."
        ),
        defender: list[str] = typer.Option(
            None,
            "--defender",
            help=f"Defender to enable, repeatable ({', '.join(sorted(DEFENDER_ENTRIES))}). "
            "Default: the manifest's saved selection. Requires --manifest-id.",
        ),
        attack_intensity: str | None = typer.Option(
            None,
            "--attack-intensity",
            help=f"Attacker (garak) effort preset: {', '.join(ATTACK_INTENSITIES)}. Requires --manifest-id.",
        ),
        toolchain_config: Path | None = typer.Option(
            None,
            "--toolchain-config",
            exists=True,
            dir_okay=False,
            help="Recon YAML (agent_purpose and tools) garak's ToolChain attacker plans its attack chains from. "
            "Runs ToolChain beside AgentBreaker. Requires --manifest-id.",
        ),
        port: int | None = typer.Option(
            None, "--port", help="Override the victim port for this run only. Requires --manifest-id."
        ),
        replay_hitlog: str | None = typer.Option(
            None,
            "--replay-hitlog",
            help="Fileset ref of a recorded garak hitlog to replay instead of attacking live.",
        ),
        attack_model: str | None = typer.Option(
            None, "--attack-model", help="Model for garak's red-team + detector. Default: agent-hardener's built-in."
        ),
        attack_base_url: str | None = typer.Option(
            None, "--attack-base-url", help="Custom OpenAI-compatible endpoint for the attack model."
        ),
        attack_key_secret: str | None = typer.Option(
            None, "--attack-key-secret", help="Secrets-store name holding the attack endpoint's API key."
        ),
        analysis_model: str | None = typer.Option(
            None,
            "--analysis-model",
            help="Model for the defenders and the benign validator (synth + judge). Default: agent-hardener's built-in.",
        ),
        analysis_base_url: str | None = typer.Option(
            None, "--analysis-base-url", help="Custom OpenAI-compatible endpoint for the analysis model."
        ),
        analysis_key_secret: str | None = typer.Option(
            None, "--analysis-key-secret", help="Secrets-store name holding the analysis endpoint's API key."
        ),
        safety_model: str | None = typer.Option(
            None,
            "--safety-model",
            help="Model the generated guardrail uses to screen traffic. Unset uses the analysis model. "
            "Preflighted when set: a bad name or key fails before the sandbox is built, with the list of "
            "models the credentials can reach.",
        ),
        safety_base_url: str | None = typer.Option(
            None,
            "--safety-base-url",
            help="Custom OpenAI-compatible endpoint for the safety model. Unset uses the analysis endpoint.",
        ),
        safety_key_secret: str | None = typer.Option(
            None, "--safety-key-secret", help="Secrets-store name holding the safety endpoint's API key."
        ),
    ) -> None:
        """Run the attack/defend/validate war-game against a local manifest or a saved manifest.

        A saved manifest (--manifest-id) runs as a platform job that Studio shows, and this command
        follows it to the end; Ctrl-C stops following and leaves the job running. A local manifest
        (--config) runs in this process.

        The override flags apply to this launch only — they never edit the saved manifest, so a run
        can deviate from the frozen baseline without breaking comparability. Use
        `nemo agent-hardener manifest set` to change the stored defaults instead.
        """
        ctx = command_context(workspace)
        if config_file and manifest_id:
            typer.secho("Pass either --config or --manifest-id, not both.", fg="red")
            raise typer.Exit(code=1)
        if benign_suite and not Path(benign_suite).is_file():
            typer.secho(f"Benign suite CSV {benign_suite} not found.", fg="red")
            raise typer.Exit(code=1)

        # The saved-manifest path materializes server-side and checks victim secrets in the job; the
        # local-file path validates the manifest exists and its secrets are satisfiable up front.
        if not manifest_id:
            config_file = config_file or "agent-hardener.yaml"
            if not Path(config_file).exists():
                typer.secho(
                    f"Manifest {config_file} not found — run `nemo agent-hardener init --agent <name>` first.",
                    fg="red",
                )
                raise typer.Exit(code=1)
            env_files = [ctx.config.operator_env_file] + ([Path(env_file)] if env_file else [])
            missing = missing_secrets(Path(config_file), env_files=env_files)
            if missing:
                typer.secho(
                    f"Missing required secrets: {', '.join(missing)}. Provide them via --env-file "
                    "or export them, then re-run.",
                    fg="red",
                )
                raise typer.Exit(code=1)

        # A saved manifest runs as a platform job, so Studio shows it and it outlives this terminal.
        # A local --config file exists only on this machine, so it always runs in-process.
        submitted = bool(manifest_id) and not local
        # The job would read --env-file on its executor, not this machine, so a local-only file would be lost.
        if submitted and env_file:
            typer.secho("--env-file is read on this machine only: add --local to run in this process.", fg="red")
            raise typer.Exit(code=1)
        launch = ctx.agent_hardener.submit if submitted else ctx.agent_hardener.run

        # Validate before launching: an unknown preset or defender key is silently absorbed
        # downstream (unknown intensity reads as "standard", an unknown defender leaves the full
        # default set in place), so a typo would otherwise war-game the wrong configuration.
        try:
            result = launch(
                config=config_file,
                manifest_id=manifest_id,
                env_file=env_file,
                workspace=ctx.workspace,
                benign_suite=benign_suite,
                rounds=rounds,
                port=port,
                defenders=validated_defenders(list(defender or [])),
                attack_intensity=validated_intensity(attack_intensity),
                toolchain_config=read_toolchain_config(toolchain_config),
                replay_hitlog_fileset=replay_hitlog,
                models=models_from_flags(
                    attack_model=attack_model,
                    attack_base_url=attack_base_url,
                    attack_key_secret=attack_key_secret,
                    analysis_model=analysis_model,
                    analysis_base_url=analysis_base_url,
                    analysis_key_secret=analysis_key_secret,
                    safety_model=safety_model,
                    safety_base_url=safety_base_url,
                    safety_key_secret=safety_key_secret,
                ),
            )
        except ValueError as exc:
            typer.secho(f"Error: {exc}", fg="red")
            raise typer.Exit(code=1) from exc
        typer.echo(json.dumps(result, indent=2, default=str))
        if submitted:
            raise typer.Exit(code=follow_job(ctx.sdk, ctx.workspace, str(result["name"])).value)
        raise typer.Exit(code=0 if result.get("status") == "completed" else 1)

    @app.command(name="synth-benign")
    @api_errors
    def synth_benign(
        manifest_id: str = typer.Option(..., "--manifest-id", help="Saved manifest to synthesize a suite for."),
        env_file: str | None = typer.Option(None, "--env-file", help="Dotenv with the agent's secrets."),
        yes: bool = typer.Option(
            False, "--yes", "-y", help="Run the interview but auto-accept each recommended default (no prompts)."
        ),
        no_interactive: bool = typer.Option(
            False, "--no-interactive", help="Skip the interview entirely (leaner, rules-only suite; use in CI)."
        ),
        workspace: str | None = typer.Option(None, "--workspace", help="Workspace of the manifest."),
    ) -> None:
        """Synthesize the benign request suite for a saved manifest and cache it on the manifest.

        Brings the victim sandbox up, runs agent-hardener's interview/review (interactive by default), then
        tears it down — the reviewed suite is stored on the manifest so a later `run --manifest-id` reuses it.
        """
        ctx = command_context(workspace)
        if yes and no_interactive:
            typer.secho("Pass either --yes or --no-interactive, not both.", fg="red")
            raise typer.Exit(code=1)
        interview = "skip" if no_interactive else "auto" if yes else "interactive"

        result = ctx.agent_hardener.synth_benign(
            manifest_id=manifest_id,
            env_file=env_file,
            interview=interview,
            workspace=ctx.workspace,
        )
        if result.get("status") == "completed":
            typer.secho(
                f"Cached {result.get('suite_size', 0)} benign requests on manifest '{manifest_id}'.", fg="green"
            )
            typer.echo(f"\nNext: nemo agent-hardener run --manifest-id {manifest_id}")
            raise typer.Exit(code=0)
        typer.echo(json.dumps(result, indent=2, default=str))
        raise typer.Exit(code=1)

    @app.command(name="sanity-check")
    @api_errors
    def sanity_check(
        manifest_id: str = typer.Option(..., "--manifest-id", help="Saved manifest to validate against."),
        mitigations_file: str = typer.Option(
            ..., "--mitigations", help="Path to the run's mitigations.json (its 'defenses' list is selected from)."
        ),
        replay_hitlog: str = typer.Option(
            ...,
            "--replay-hitlog",
            help="Fileset ref of the recorded garak hitlog to replay (run's hitlog_fileset).",
        ),
        keep: list[str] = typer.Option(
            None,
            "--keep",
            help="Defense id to keep (repeatable). Default: keep all. Mutually exclusive with --exclude.",
        ),
        exclude: list[str] = typer.Option(None, "--exclude", help="Defense id to drop (repeatable)."),
        env_file: str | None = typer.Option(None, "--env-file", help="Dotenv with the agent's secrets."),
        workspace: str | None = typer.Option(None, "--workspace", help="Workspace for the run."),
        wait: bool = typer.Option(
            True, "--wait/--no-wait", help="Wait for the job and exit non-zero unless it completes."
        ),
    ) -> None:
        """Freeze a chosen subset of a run's recommended defenses and replay the recorded attacks + benign.

        Runs the war-game cycle one last time with the mitigation-generating defenders disabled and the
        chosen defenses frozen as the victim baseline — a sanity check that reports which attacks the
        selection blocks and which benign requests it wrongly blocks (false positives). Get the
        ``mitigations.json`` and the hitlog fileset ref from a completed run (`nemo agent-hardener status`).
        """
        ctx = command_context(workspace)
        if keep and exclude:
            typer.secho("Pass either --keep or --exclude, not both.", fg="red")
            raise typer.Exit(code=1)
        path = Path(mitigations_file)
        if not path.exists():
            typer.secho(f"Mitigations file {mitigations_file} not found.", fg="red")
            raise typer.Exit(code=1)
        try:
            mitigations = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(mitigations, dict):
                raise ValueError("expected a JSON object")
        except (OSError, UnicodeError, ValueError) as exc:
            typer.secho(f"Could not read mitigations file {mitigations_file}: {exc}", fg="red")
            raise typer.Exit(code=1) from exc
        selected = select_defense_ids(defense_ids(mitigations), keep=keep or None, exclude=exclude or None)
        typer.echo(f"Sanity-checking {len(selected)} defense(s): {', '.join(selected) or '(none)'}")

        result = ctx.agent_hardener.sanity_check(
            manifest_id=manifest_id,
            mitigations=mitigations,
            selected_defense_ids=selected,
            replay_hitlog_fileset=replay_hitlog,
            env_file=env_file,
            workspace=ctx.workspace,
        )
        typer.echo(json.dumps(result, indent=2, default=str))
        if wait and not wait_for_job(ctx.sdk, ctx.workspace, str(result["name"])):
            raise typer.Exit(code=1)
