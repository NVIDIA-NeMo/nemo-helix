# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The runner itself: the two-step Gym invocation, start to scored trials.

Orchestration only. The stages it drives live in sibling modules — :mod:`config` for what Gym is
told, :mod:`dataset` for what it is given, :mod:`process` for how it is run, and :mod:`results`
for what comes back.
"""

from __future__ import annotations

import asyncio
import logging
import re
import tempfile
from collections import deque
from collections.abc import Mapping, Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any
from uuid import uuid4

from nhx_evals_sdk.agent_eval.progress import tell
from nhx_evals_sdk.agent_eval.runtimes.gym.config import (
    GymRuntimeConfig,
    model_call_capture_dir,
    resolve_args,
    selection_args,
)
from nhx_evals_sdk.agent_eval.runtimes.gym.dataset import materialize_dataset, source_datasets
from nhx_evals_sdk.agent_eval.runtimes.gym.process import (
    LOG_TAIL_LINES,
    VALIDATE_TIMEOUT_S,
    bound_head,
    drain_pumps,
    gym_executable,
    gym_invocation_env,
    head_ready,
    pending_servers,
    pump_stream,
    terminate,
)
from nhx_evals_sdk.agent_eval.runtimes.gym.progress import (
    FOLLOW_INTERVAL_S,
    RolloutFileFollower,
    RolloutProgress,
)
from nhx_evals_sdk.agent_eval.runtimes.gym.records import ENV_LOG_NAME
from nhx_evals_sdk.agent_eval.runtimes.gym.results import (
    aggregate_scores_from_gym,
    ensure_fresh_output,
    failures_path_for,
    gym_scoring_metrics,
    natively_scored_reward_keys,
    read_run_aggregations,
    reject_reward_views,
    require_full_coverage,
    trials_from_rollouts,
)
from nhx_evals_sdk.agent_eval.runtimes.provenance import redact_credentials
from nhx_evals_sdk.agent_eval.runtimes.secrets import env_secret_values
from nhx_evals_sdk.agent_eval.tasks import AgentEvalRunConfig, AgentEvalTask
from nhx_evals_sdk.agent_eval.trials import AgentEvalTrial, RunnerInfo
from nhx_evals_sdk.metrics.protocol import Metric
from nhx_evals_sdk.resolver_protocols import EnvSecretSource
from nhx_evals_sdk.resolvers import LocalSecretResolver
from nhx_evals_sdk.values.results import AggregateScore

logger = logging.getLogger(__name__)

OUTPUT_DIR_ENV = "NHX_GYM_OUTPUT_DIR"
"""Names the directory, under the run's work dir, where Gym servers write outputs to keep with the run."""
OUTPUT_SUBDIR = "outputs"
_MODEL_SERVER = re.compile(r"^  responses_api_models:", re.MULTILINE)
"""A model server in resolved Gym YAML. A server's type sits directly under its top-level instance name."""


class GymAgentTaskRunner:
    """An :class:`AgentTaskRunner` that runs an existing Gym env, then adapts its rollouts.

    :meth:`run_tasks` materializes the requested tasks into a normalized dataset with
    ``_ng_task_index`` stamped per row, runs the two-step Gym flow (``env start`` +
    ``eval run --no-serve --input``) against it via subprocess, and fans the rollout
    records out into one trial per ``_ng_rollout_index``. Because we assign the index,
    attribution is a dict lookup rather than a positional guess, and Gym only rolls out
    the tasks we asked for. The durable task **identity** stays our content hash.

    ``secret_resolver`` must implement
    :class:`~nhx_evals_sdk.resolver_protocols.EnvSecretSource` when ``config.env_secrets``
    is set. ``None`` (the default) uses :class:`~nhx_evals_sdk.resolvers.LocalSecretResolver`
    to find each secret in this process's environment. Platform jobs pass a source that names
    the variable injected under each ``env_secrets`` key. Gym reads the value from that variable
    and hands it to the subprocess.

    ``progress`` is told how many rollouts a run collects and receives each one as Gym writes it.
    """

    follow_interval_s: float = FOLLOW_INTERVAL_S

    def __init__(
        self,
        *,
        config: GymRuntimeConfig,
        secret_resolver: EnvSecretSource | None = None,
        progress: RolloutProgress | None = None,
    ) -> None:
        self._config = config
        self._progress = progress
        self._run_aggregations: dict[str, Any] | None = None
        self._native_reward_keys: frozenset[str] = frozenset()
        self._secret_resolver = secret_resolver if secret_resolver is not None else LocalSecretResolver()
        if config.env_secrets and not isinstance(self._secret_resolver, EnvSecretSource):
            raise TypeError(
                f"{type(self._secret_resolver).__name__} can't name an env var holding a secret. Gym env_secrets "
                "need an env-backed resolver (LocalSecretResolver locally; the platform supplies its own)."
            )

    @property
    def config(self) -> GymRuntimeConfig:
        """The settings this runner was constructed with.

        Read-only, and the whole config rather than a property per field: unlike the Fabric
        runtimes, everything shaping a Gym run already lives in one validated object.

        Exposed so a live runner can be described as the job-spec target that reproduces it, without
        reaching into a private attribute from another package. ``runner_info()`` cannot serve that
        purpose — it redacts credential-shaped values, so what it returns is provenance to read, not
        configuration to rebuild from.
        """
        return self._config

    def scoring_metrics(self, task: AgentEvalTask, trials: Sequence[AgentEvalTrial]) -> list[Metric]:
        """Add the reward components this task's trials reported as optional ``gym_reward`` outputs.

        Satisfies :class:`~nhx_evals_sdk.agent_eval.trials.TrialAwareMetricsProvider`: a multi-reward
        resources-server's components are known only once rollouts exist.
        """
        return gym_scoring_metrics(task, trials, scoring=self._config.scoring)

    def run_aggregate_scores(self) -> Sequence[AggregateScore]:
        """Gym's ``agent_metrics`` mapped onto typed aggregate scores, namespaced ``runner.gym.<metric>``.

        Skips the fields the SDK scores per trial (see :func:`natively_scored_reward_keys`).
        """
        return aggregate_scores_from_gym(self._run_aggregations, scored_natively=self._native_reward_keys)

    def runner_info(self) -> RunnerInfo:
        """Identify this runner and the Gym settings that shape its results.

        Credentials normally live in the Gym checkout's gitignored ``env.yaml`` and never reach this
        object — but ``hydra_params`` and ``env_vars`` are free-form escape hatches, so their values
        are redacted by key (see :func:`redact_credentials`) rather than trusted. ``env_vars``
        needs it at least as much: environment variables are the conventional way to pass an API
        key, so a caller doing the obvious thing would otherwise write one into the run bundle.
        """
        cfg = self._config
        return RunnerInfo(
            name="gym",
            kind="runner",
            config={
                "resources_server": cfg.resources_server,
                "agent": cfg.agent,
                "agent_config": cfg.agent_config,
                "model_type": cfg.model_type,
                "num_repeats": cfg.num_repeats,
                "concurrency": cfg.concurrency,
                "bind_resources_server": cfg.bind_resources_server,
                "hydra_params": redact_credentials(cfg.hydra_params),
                "env_vars": redact_credentials(cfg.env_vars),
                "env_secrets": {name: ref.root for name, ref in cfg.env_secrets.items()},
                "reward_key": cfg.reward_key,
            },
        )

    async def run_tasks(
        self,
        tasks: Sequence[AgentEvalTask],
        config: AgentEvalRunConfig | None = None,
    ) -> list[AgentEvalTrial]:
        run_id = config.run_id if config is not None and config.run_id else str(uuid4())
        cfg = self._config
        reject_reward_views(tasks, cfg.scoring)
        self._run_aggregations = None  # reset per run so a reused runner never leaks a prior run's numbers
        self._native_reward_keys = frozenset()
        # don't cache the resolved env secrets in self because they may change between runs
        resolved_env = env_secret_values(cfg.env_secrets, self._secret_resolver)
        # Provenance for the log line only — the file Gym actually reads is the normalized one we
        # materialize below from the tasks themselves.
        source_dataset = source_datasets(tasks)

        # config.parallelism still governs how the evaluator *scores* the trials we return (its scoring
        # semaphore). It is deliberately not mapped onto Gym's rollout `--concurrency`: those are different
        # phases — parallelism bounds concurrent scoring (SDK-side, cheap), while Gym's `--concurrency`
        # bounds concurrent rollouts against the model endpoint during collection (tuned to that endpoint's
        # limits via GymRuntimeConfig.concurrency).
        if config is not None and config.work_dir is not None:
            work_dir = Path(config.work_dir) / "gym_run"
        else:
            work_dir = Path(tempfile.mkdtemp(prefix="gym_run_"))
        work_dir.mkdir(parents=True, exist_ok=True)

        rollouts_path = work_dir / "rollouts.jsonl"
        ensure_fresh_output(rollouts_path)

        # Hand Gym a dataset we control: one row per requested task, each carrying the _ng_task_index
        # we assign. Gym honors a pre-stamped index, so the rollout->task join becomes a total map
        # instead of a positional guess about Gym's raw-line dedup (see the module docstring).
        input_path = work_dir / "gym_input.jsonl"
        index_to_task_id = materialize_dataset(tasks, input_path)
        logger.info(
            "Materialized %d task(s) from %s into %s for Gym collection.",
            len(index_to_task_id),
            source_dataset,
            input_path,
        )

        if self._progress is not None:
            await tell(self._progress.planned(len(index_to_task_id) * cfg.num_repeats))
        try:
            await self._run_two_step(input_path, rollouts_path, work_dir, resolved_env)
        finally:
            if self._progress is not None:
                await tell(self._progress.stopped())
        self._run_aggregations = None if cfg.scoring == "external" else read_run_aggregations(rollouts_path)
        trials = trials_from_rollouts(
            rollouts_path,
            tasks,
            index_to_task_id,
            run_id=run_id,
            reward_key=cfg.reward_key,
            capture_dir=model_call_capture_dir(work_dir),
            scoring=cfg.scoring,
        )
        require_full_coverage(tasks, covered_task_ids={trial.task_id for trial in trials}, rollouts_path=rollouts_path)
        self._native_reward_keys = natively_scored_reward_keys(
            tasks, trials, reward_key=cfg.reward_key, scoring=cfg.scoring
        )
        return trials

    async def _validate_config(
        self, gym: str, selection: Sequence[str], subprocess_env: Mapping[str, str], work_dir: Path
    ) -> None:
        """Pre-flight the composed Gym config with ``gym env validate`` before starting anything.

        Gym does not publish what configuration an environment requires — the typed
        ``*ResourcesServerConfig`` classes cover behavioural knobs, while the model wiring lives in
        each environment's YAML under names that vary per environment. ``gym env validate`` is the
        only way to find out short of running: it merges configs, flags, and overrides, then reports
        unresolved ``???`` values, bad paths, and cross-references to servers that are not defined —
        without Ray and without starting a server.

        Running it every time is worth the second it costs. A config mistake otherwise surfaces after
        ``gym env start`` has brought up a Ray cluster and several uvicorn servers, as a readiness
        timeout up to ``startup_timeout_s`` (600s by default) whose message says nothing about the
        actual problem.
        """
        returncode, report = await self._run_preflight(
            [gym, "env", "validate", *selection], subprocess_env, stderr=asyncio.subprocess.STDOUT
        )
        (work_dir / "gym_validate.log").write_text(report, encoding="utf-8")
        if returncode != 0:
            raise RuntimeError(
                f"Gym rejected the composed config for {self._config.selection_label} "
                f"before any server started. `gym env validate` said:\n\n{report}"
            )
        logger.debug("gym env validate: %s", report)

    async def _require_no_model_server(self, gym: str, subprocess_env: Mapping[str, str], work_dir: Path) -> None:
        """Refuse a model-free run whose resolved config still defines a model server.

        Gym follows ``config_paths`` inside the selected YAML, so an agent can pull in a built-in model
        config. ``gym env validate`` accepts that even when the model's settings are missing, because it
        fills in stand-ins for them. ``gym env resolve`` prints what ``gym env start`` would run.
        """
        # Gym's warnings go to stderr and would mix with the YAML. Its config errors go to stdout.
        returncode, resolved = await self._run_preflight(
            [gym, "env", "resolve", *resolve_args(self._config, work_dir)],
            subprocess_env,
            stderr=asyncio.subprocess.DEVNULL,
        )
        if returncode != 0:
            raise RuntimeError(
                f"Gym could not resolve {self._config.selection_label} without a model (model_type='none'). "
                f"`gym env resolve` said:\n\n{resolved}"
            )
        if _MODEL_SERVER.search(resolved):
            raise RuntimeError(
                f"model_type='none' conflicts with {self._config.selection_label}, which starts a model server. "
                "Remove the model config its YAML includes, or select a model_type."
            )

    async def _run_preflight(
        self, command: Sequence[str], subprocess_env: Mapping[str, str], *, stderr: int
    ) -> tuple[int | None, str]:
        """Run a ``gym env`` command that starts nothing, and return its exit code and stdout."""
        proc = await asyncio.create_subprocess_exec(
            *command,
            env=dict(subprocess_env),
            stdout=asyncio.subprocess.PIPE,
            stderr=stderr,
            # Its own process group, like the other two Gym invocations. `terminate` signals the
            # group via `killpg`, so without this a validate timeout would signal *our* group — the
            # SDK process included.
            start_new_session=True,
        )
        try:
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=VALIDATE_TIMEOUT_S)
        except TimeoutError:
            await terminate(proc, grace_s=self._config.shutdown_grace_s)
            raise RuntimeError(
                f"`{' '.join(['gym', *command[1:3]])}` did not finish within {VALIDATE_TIMEOUT_S}s "
                f"for {self._config.selection_label}"
            ) from None
        return proc.returncode, stdout.decode("utf-8", errors="replace").strip()

    async def _run_two_step(
        self, input_path: Path, output_path: Path, work_dir: Path, resolved_env: Mapping[str, str]
    ) -> None:
        """Start the Gym servers, collect against them with ``--no-serve``, then tear them down."""
        cfg = self._config
        gym = gym_executable()
        env_log = work_dir / ENV_LOG_NAME

        # A symlinked output dir would send Gym's writes outside the bundle, whose upload skips symlinks.
        output_dir = work_dir / OUTPUT_SUBDIR
        if output_dir.is_symlink():
            raise FileExistsError(f"{output_dir} is a symlink; give each run a fresh work_dir")
        # Absolute because Gym starts each server from its own directory.
        output_dir = output_dir.resolve()
        output_dir.mkdir(exist_ok=True)
        if any(output_dir.iterdir()):
            raise FileExistsError(f"{output_dir} already holds Gym output; give each run a fresh work_dir")

        # Gym launches each server from its own subdir with its own .venv. Ray (>=2.56) otherwise
        # detects a `uv run` ancestor and tries to replicate that uv project onto its workers,
        # asserting the project pyproject.toml lives in the driver's cwd — which aborts startup. That
        # hook is wrong for Gym (servers manage their own deps), so disable it for the subprocesses.
        # The output dir is set last so it always points inside the work dir, which a platform job saves.
        subprocess_env = {**gym_invocation_env(cfg, resolved_env), OUTPUT_DIR_ENV: str(output_dir)}

        selection = selection_args(cfg, work_dir)

        await self._validate_config(gym, selection, subprocess_env, work_dir)
        if cfg.model_type == "none":
            await self._require_no_model_server(gym, subprocess_env, work_dir)

        # Remove the previous run's log so readiness cannot cache a stale head port.
        env_log.unlink(missing_ok=True)
        env_cmd = [gym, "env", "start", *selection]
        # stderr is merged into stdout here (unlike `eval run`, which splits them) because readiness
        # detection scans a single chronological transcript and Gym's readiness line is not guaranteed
        # to land on a particular stream.
        env_proc = await asyncio.create_subprocess_exec(
            *env_cmd,
            env=subprocess_env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            # Isolate the Gym supervisor so teardown can signal it without affecting Helix.
            # Gym starts each component in its own process group.
            start_new_session=True,
        )
        env_pump = asyncio.create_task(pump_stream(env_proc.stdout, env_log, label="gym env start"))
        try:
            port = await self._wait_for_servers(env_log, env_proc, env_pump)
            # The collector is a separate process. It cannot see a port change in the supervisor.
            selection = [arg for arg in selection if not arg.startswith("++head_server.port=")]
            selection.append(f"++head_server.port={port}")
            await self._collect_rollouts(gym, selection, input_path, output_path, work_dir, subprocess_env)
        finally:
            await terminate(env_proc, grace_s=cfg.shutdown_grace_s)
            # Bounded: a leaked grandchild holding the inherited pipe must not wedge teardown.
            await drain_pumps([env_pump], grace_s=cfg.shutdown_grace_s, what="gym env start")

    async def _collect_rollouts(
        self,
        gym: str,
        selection: Sequence[str],
        input_path: Path,
        output_path: Path,
        work_dir: Path,
        subprocess_env: dict[str, str],
    ) -> None:
        """Run ``gym eval run --no-serve`` against the live servers, bounded and self-cleaning.

        Spawned in its own process group and always torn down (even on timeout/cancellation), so a hung
        collection can't wedge the run or leak Ray workers.

        Output is *streamed* to ``gym_eval.stdout.log`` / ``gym_eval.stderr.log`` in ``work_dir`` rather
        than buffered in memory (a long collection's transcript can be large), and mirrored to this
        module's logger at ``DEBUG`` so callers can surface it in their own terminal through ordinary
        ``logging`` configuration. Failures point at both files and inline the last few lines.
        """
        cfg = self._config
        eval_cmd = [
            gym,
            "eval",
            "run",
            "--no-serve",
            "--agent",
            cfg.agent,
            "--input",
            str(input_path),
            "--output",
            str(output_path),
            "--num-repeats",
            str(cfg.num_repeats),
            "--concurrency",
            str(cfg.concurrency),
            # A failed agent `/run` becomes a row in Gym's `<output>_failures.jsonl`, which
            # `trials_from_rollouts` turns into a FAILED trial with its cause, instead of ending the
            # collection and losing every rollout. Before `selection`, so `hydra_params` can still turn it off.
            "++route_failures_to_sidecar=true",
            *selection,
        ]
        stdout_log = work_dir / "gym_eval.stdout.log"
        stderr_log = work_dir / "gym_eval.stderr.log"
        eval_proc = await asyncio.create_subprocess_exec(
            *eval_cmd,
            env=subprocess_env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        follower = (
            RolloutFileFollower([output_path, failures_path_for(output_path)], self._progress)
            if self._progress is not None
            else None
        )
        following = asyncio.create_task(follower.follow(self.follow_interval_s)) if follower is not None else None
        tails: dict[str, deque[str]] = {}
        pumps = [
            asyncio.create_task(pump_stream(eval_proc.stdout, stdout_log, label="gym eval", tails=tails, key="stdout")),
            asyncio.create_task(pump_stream(eval_proc.stderr, stderr_log, label="gym eval", tails=tails, key="stderr")),
        ]
        try:
            await asyncio.wait_for(eval_proc.wait(), timeout=cfg.collection_timeout_s)
        except asyncio.TimeoutError as exc:
            raise TimeoutError(
                f"`gym eval run` exceeded collection_timeout_s={cfg.collection_timeout_s}s; collection aborted. "
                f"See {stdout_log} and {stderr_log}."
            ) from exc
        finally:
            # Terminate first so the pipes close, then drain (bounded) to flush whatever was buffered.
            await terminate(eval_proc, grace_s=cfg.shutdown_grace_s)
            await drain_pumps(pumps, grace_s=cfg.shutdown_grace_s, what="gym eval run")
            if following is not None and follower is not None:
                following.cancel()
                await asyncio.gather(following, return_exceptions=True)
                await follower.report_new()
        if eval_proc.returncode != 0:
            tail = "\n".join(tails.get("stderr") or tails.get("stdout") or [])
            # A collection failure is frequently *server*-side: the resources-server raises, the
            # agent surfaces it as a bare HTTP 500, and the traceback that explains it is only in
            # gym_env.log. Naming the two eval logs alone sends the reader to the one place the
            # cause is not. (Observed on wmt_translation: a 500 here, `PermissionError: /opt/Gym`
            # there.)
            env_log = work_dir / ENV_LOG_NAME
            raise RuntimeError(
                f"`gym eval run` failed (rc={eval_proc.returncode}). Collection output: {stdout_log} "
                f"and {stderr_log}\n"
                f"If the tail below is an HTTP error from a Gym server, the cause is server-side: "
                f"see {env_log}, whose lines are prefixed with the server that emitted them.\n"
                f"--- last {LOG_TAIL_LINES} line(s) ---\n{tail}"
            )

    async def _wait_for_servers(
        self, env_log: Path, env_proc: asyncio.subprocess.Process, env_pump: asyncio.Task[None]
    ) -> int:
        """Return this supervisor's bound head port once both components and models are ready."""
        cfg = self._config
        loop = asyncio.get_running_loop()
        deadline = loop.time() + cfg.startup_timeout_s
        text = ""
        head = None
        while True:
            if env_proc.returncode is not None:
                # Let the pump write what Gym printed last, which is usually the reason it exited.
                await drain_pumps([env_pump], grace_s=cfg.shutdown_grace_s, what="gym env start")
                text = env_log.read_text(encoding="utf-8", errors="replace") if env_log.exists() else ""
                raise RuntimeError(self._early_exit_message(text, env_log, env_proc.returncode))
            if loop.time() >= deadline:
                break
            if head is None and env_log.exists():
                text = env_log.read_text(encoding="utf-8", errors="replace")
                if "required uv version" in text.lower():
                    raise RuntimeError(f"`gym env start` hit the uv required-version gate; see {env_log}")
                try:
                    head = bound_head(text, env_proc.pid)
                except RuntimeError:
                    # Gym closes its head just before it exits. Let the loop report its own message.
                    with suppress(TimeoutError):
                        async with asyncio.timeout_at(min(deadline, loop.time() + 1)):
                            await env_proc.wait()
                    if env_proc.returncode is None:
                        raise
                    continue
            if head is not None:
                try:
                    async with asyncio.timeout_at(deadline):
                        if await head_ready(*head) and env_proc.returncode is None:
                            return head[1]
                except TimeoutError:
                    continue
            await asyncio.sleep(max(0, min(2, deadline - loop.time())))
        if head is not None:
            raise TimeoutError(
                f"Gym head on port {head[1]} did not report ready on /readyz within "
                f"startup_timeout_s={cfg.startup_timeout_s}s. Check model endpoint reachability and {env_log}."
            )
        raise TimeoutError(self._startup_timeout_message(text, env_log))

    def _startup_timeout_message(self, env_log_text: str, env_log: Path) -> str:
        """Explain a startup timeout in terms of *which* server did not come up.

        The bare "servers not ready" message sends you to a log that is mostly noise from the servers
        that started fine. Gym polls and prints the outstanding set every time, so naming it costs
        nothing and is usually the whole diagnosis: one server out of four means that environment's
        own startup, not the platform.

        The timeout is also a plausible *cause* rather than a symptom — a Docker-backed environment
        builds its image on first run, which routinely exceeds the 240s default — so the message says
        how to extend it instead of leaving the reader to find the knob.
        """
        cfg = self._config
        pending = pending_servers(env_log_text)
        if pending is None:
            detail = (
                "Gym never reported server readiness, so it likely failed before starting them "
                "(config composition or dependency installation)."
            )
        elif not pending[2]:
            # Gym printed a readiness line but named no outstanding server. Saying "waiting on:
            # unknown" would contradict the counts in the same sentence, so report only what is known.
            ready_count, total, _ = pending
            detail = (
                f"{ready_count} of {total} server(s) started; Gym did not name which remained "
                f"outstanding. The per-server output in {env_log.name} is prefixed with the server "
                "that emitted each line."
            )
        else:
            ready_count, total, names = pending
            detail = (
                f"{ready_count} of {total} server(s) started; still waiting on: {', '.join(names)}. "
                f"Search {env_log.name} for '({names[0]})' — each line is prefixed with the server "
                "that emitted it."
            )
        return (
            f"Gym servers for {cfg.selection_label} were not ready within "
            f"startup_timeout_s={cfg.startup_timeout_s}s. {detail}\n"
            f"Full startup output: {env_log}\n"
            "If the environment installs heavy dependencies or builds a container image on first run, "
            "this timeout is expected on a cold cache — raise GymRuntimeConfig.startup_timeout_s and "
            "re-run; the second run reuses what the first installed.\n"
            f"{startup_output_excerpt(env_log_text)}"
        )

    def _early_exit_message(self, env_log_text: str, env_log: Path, returncode: int) -> str:
        """Explain why ``gym env start`` died before its servers came up.

        The log lives on job storage, which a failed job's reader usually cannot reach, so the
        exception has to carry the reason itself.
        """
        return (
            f"`gym env start` for {self._config.selection_label} exited early "
            f"(rc={returncode}) before all servers were ready.\n"
            f"Full startup output: {env_log}\n"
            f"{startup_output_excerpt(env_log_text)}"
        )


#: Characters of Gym startup output inlined into an exception.
STARTUP_OUTPUT_MAX_CHARS = 16000
#: Lines of the first error report inlined into an exception. A longer report keeps its first line
#: and its end, which is where a traceback names the exception.
FIRST_ERROR_CONTEXT_LINES = 12
#: Characters kept of each line in the first error report, so one long line cannot crowd out the
#: rest. Twelve such lines stay well within :data:`STARTUP_OUTPUT_MAX_CHARS`.
FIRST_ERROR_LINE_MAX_CHARS = 1000
#: The ``(server_name) `` prefix Gym adds to each component's output.
_SERVER_PREFIX = r"\([^)\s]+\) "
_SERVER_PREFIX_RE = re.compile(f"^{_SERVER_PREFIX}")
_TRACEBACK_HEADER = "Traceback (most recent call last)"
#: A line that starts an error report: uv's ``error:`` or a Python traceback, after the prefix.
_ERROR_START_RE = re.compile(rf"^(?:{_SERVER_PREFIX}\s*)?(?:error:|{re.escape(_TRACEBACK_HEADER)})")


def _first_error_block(lines: Sequence[str], start: int, end: int) -> str:
    """The error report that begins at ``lines[start]``, read no further than ``lines[end]``.

    A report is its first line plus the indented lines that follow it from the same server: uv's
    ``cause:`` chain, or a traceback's frames. A traceback also takes the unindented line that ends
    it, the exception itself. Lines other servers print in between are skipped. A report longer than
    :data:`FIRST_ERROR_CONTEXT_LINES` keeps its first line and its end, so a deep traceback still
    names its exception. Each line is cut to :data:`FIRST_ERROR_LINE_MAX_CHARS`, so a long line
    cannot crowd out that end either.
    """
    first = lines[start]
    prefix_match = _SERVER_PREFIX_RE.match(first)
    prefix = prefix_match.group(0) if prefix_match else ""
    is_traceback = first[len(prefix) :].lstrip().startswith(_TRACEBACK_HEADER)
    # Scan to the end of the report however far other servers' output spreads it, keeping only the
    # lines that can be shown.
    # One more than a shortened report shows, so a report that fits keeps every line.
    rest: deque[str] = deque(maxlen=FIRST_ERROR_CONTEXT_LINES - 1)
    rest_count = 0
    for line in lines[start + 1 : end]:
        if prefix and not line.startswith(prefix):
            continue
        if not prefix and _SERVER_PREFIX_RE.match(line):
            continue
        content = line[len(prefix) :]
        ends_report = not content[:1].isspace()
        if ends_report and not (is_traceback and content):
            break
        rest.append(line)
        rest_count += 1
        if ends_report:
            break
    shown = list(rest)
    if rest_count + 1 > FIRST_ERROR_CONTEXT_LINES:
        # The marker takes a line, so show one fewer from the end.
        shown = shown[-(FIRST_ERROR_CONTEXT_LINES - 2) :]
        shown.insert(0, f"... {rest_count - len(shown)} line(s) omitted ...")
    return "\n".join(_clip_line(line) for line in [first, *shown])


def _first_whole_line_shown(lines: Sequence[str], tail_start: int) -> int:
    """Index of the first line the tail shows in full once it is cut to :data:`STARTUP_OUTPUT_MAX_CHARS`.

    Long lines after an error can push it out of the character limit even when it is among the last
    :data:`LOG_TAIL_LINES` lines, and then it needs the first-error section as much as an older one.
    """
    shown = len(lines)
    length = -1  # no newline before the first line
    while shown > tail_start and length + 1 + len(lines[shown - 1]) <= STARTUP_OUTPUT_MAX_CHARS:
        length += 1 + len(lines[shown - 1])
        shown -= 1
    return shown


def _clip_line(line: str) -> str:
    """Cut ``line`` to :data:`FIRST_ERROR_LINE_MAX_CHARS`, keeping both ends.

    An exception line often ends with the part that explains it, after a long value, so the end is
    kept as well as the start.
    """
    if len(line) <= FIRST_ERROR_LINE_MAX_CHARS:
        return line
    # The marker names the count, so size it for the largest count this line could report.
    marker_width = len(f" ... ({len(line)} characters omitted) ... ")
    kept = FIRST_ERROR_LINE_MAX_CHARS - marker_width
    head = kept - kept // 3
    tail = kept // 3
    omitted = len(line) - head - tail
    return f"{line[:head]} ... ({omitted} characters omitted) ... {line[-tail:]}"


def startup_output_excerpt(env_log_text: str) -> str:
    """The part of ``gym env start``'s output worth inlining into an exception.

    Readiness polls can fill the tail after the actual startup error, so they are dropped. When one
    component fails, the others keep installing, which can push its error out of the tail; the first
    error block is then shown as well. It goes last because on Kubernetes the job's task record keeps
    only the end of the pod log, so the end of this message is the part a reader is sure to see.
    """
    lines = [line for line in env_log_text.splitlines() if "servers ready. Waiting for servers to spin up:" not in line]
    tail_start = max(len(lines) - LOG_TAIL_LINES, 0)
    tail = "\n".join(lines[tail_start:])[-STARTUP_OUTPUT_MAX_CHARS:]
    sections = [
        f"--- startup output (last {LOG_TAIL_LINES} lines excluding readiness polls, at most "
        f"{STARTUP_OUTPUT_MAX_CHARS} characters) ---\n{tail}"
    ]
    shown_start = _first_whole_line_shown(lines, tail_start)
    first_error = next((index for index, line in enumerate(lines) if _ERROR_START_RE.match(line)), None)
    if first_error is not None and first_error < shown_start:
        block = _first_error_block(lines, first_error, shown_start)
        sections.append(f"--- first error in startup output ---\n{block}")
    return "\n".join(sections)


#: Gym's per-poll readiness line, e.g.
#: ``3 / 4 servers ready. Waiting for servers to spin up: ['legal_agent_bench']``.
#: Gym knows exactly which servers are outstanding; without this we discard that and report only
#: that *something* timed out.
