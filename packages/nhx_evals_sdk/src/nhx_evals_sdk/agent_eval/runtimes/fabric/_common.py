# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Shared pieces of the NeMo Fabric agent-eval runtime.

:class:`~nhx_evals_sdk.agent_eval.runtimes.fabric.runtime.FabricAgentRuntime` runs a Fabric
config either in-process on the host or inside a sandbox
(:mod:`~nhx_evals_sdk.agent_eval.runtimes.fabric._sandbox_execution`). Both paths hand their
outcome back through the types here, so one trial-mapping step serves both.

Trajectory capture is built from ``nemo_fabric``'s own typed config objects (a hard dependency), so
Fabric owns the schema: a breaking Fabric change fails construction here rather than silently
producing a block Fabric ignores.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast
from urllib.parse import quote_plus

from nhx_evals_sdk.agent_eval.runtimes.fabric.otlp_writer import otlp_endpoint_fields
from nhx_evals_sdk.agent_eval.runtimes.fabric.skills import SkillProvenance
from nhx_evals_sdk.agent_eval.runtimes.trace_evidence import (
    ArtifactView,
    declared_artifacts,
    register_trace_evidence,
)
from nhx_evals_sdk.agent_eval.tasks import AgentEvalTask
from nhx_evals_sdk.agent_eval.trials import AgentEvalTrial, AgentEvalTrialStatus, TrialError, TrialMeasurements
from nhx_evals_sdk.values.evidence import (
    EVIDENCE_FORMAT_ATIF,
    EVIDENCE_FORMAT_OTLP,
    EVIDENCE_TRACE,
    CandidateEvidence,
    EvidenceDescriptor,
    final_agent_message,
    read_atif,
    read_otlp_spans,
)
from nhx_evals_sdk.values.otlp import final_output_text
from pydantic import JsonValue

# The file-exporter output names we choose (Relay accepts these as inputs).
ATIF_FILENAME_TEMPLATE = "trajectory-{session_id}.atif.json"
ATOF_FILENAME = "events.atof.jsonl"
#: ATIF ``agent.version``. Reports the agent *framework* rather than a real version; the resolved
#: nemo-fabric version would be the better answer.
FABRIC_AGENT_VERSION = "fabric"
#: How much of a failure's text ``TrialError.message`` keeps. A sandbox failure quotes the harness's whole
#: stderr, and the message is printed in the run summary and sent to Intake. ``error.json`` has the full text.
_MAX_ERROR_MESSAGE_CHARS = 8192
#: A shorter value stays in a failure's text. It is a placeholder such as ``x``, and replacing it would cut up
#: ordinary words.
_MIN_SECRET_CHARS = 4


def to_mapping(config: Any) -> dict[str, Any]:
    """Normalize a typed Fabric config or a plain mapping to a plain dict."""
    # A typed Fabric config exposes ``to_mapping()``; a plain mapping is used as-is. Both are
    # str-keyed at runtime, but the getattr + optional (unresolved) ``FabricConfig`` type defeat static
    # narrowing, so cast the known-good source before building the dict.
    to_mapping_method = getattr(config, "to_mapping", None)
    source = to_mapping_method() if callable(to_mapping_method) else config
    return dict(cast(Mapping[str, Any], source))


def safe_path_name(value: str) -> str:
    """Filesystem-safe rendering of an arbitrary id (alnum/``._-`` kept, else ``-``; trimmed to 120)."""
    return "".join(char if char.isalnum() or char in "._-" else "-" for char in value).strip(".-")[:120]


def task_subdir_name(index: int, task_id: str) -> str:
    """Deterministic per-task evidence subdir name (``000000-<safe-id>``)."""
    safe = safe_path_name(task_id)
    return f"{index:06d}-{safe}" if safe else f"task-{index:06d}"


#: Mapping keys a Fabric adapter puts its final message under, in precedence order.
_TEXT_KEYS = ("response", "output_text", "text", "message")


def extract_output_text(output: object) -> str | None:
    """Pull the user-visible message out of a Fabric output value (already unwrapped from the result).

    Harness outputs vary; adapters commonly nest the final message under ``response`` (the codex-cli
    adapter does). Prefer a string ``response``/``output_text``/``text``/``message``, else stringify.

    An envelope carrying no text at all yields ``None`` rather than its own serialization: an
    adapter that always emits ``{"response": null}`` has produced no answer, and returning
    ``'{"response": null}'`` would both read as an answer and mask the trace evidence that holds
    the real one. A payload with no text key (``{"answer": 42}``) still stringifies, since that is
    the whole of what the harness returned.
    """
    if output is None:
        return None
    if isinstance(output, str):
        return output
    if isinstance(output, Mapping):
        if not output:
            return None
        explicitly_absent = False
        for key in _TEXT_KEYS:
            value = output.get(key)
            if isinstance(value, str):
                return value
            if value is None and key in output:
                explicitly_absent = True
        if explicitly_absent:
            return None
    return json.dumps(output, default=str)


def trace_answer_text(descriptors: Mapping[str, EvidenceDescriptor]) -> str | None:
    """The agent's answer read back from a trial's trace evidence, OTLP first and ATIF second.

    The harness ``RunResult`` is the primary source; this is the fallback for adapters that report
    the answer only through Relay telemetry, so a Fabric trial fills ``output.output_text`` on the
    same terms as a Harbor one.

    A blank answer is no answer, in either format. The format readers return a trace's last agent
    text verbatim, whitespace included, because "what did the agent say" and "did the agent answer"
    are different questions; this asks the second, and holds the trace to the same presence rule the
    caller applies to the harness output.
    """
    otlp = descriptors.get(f"{EVIDENCE_TRACE}:{EVIDENCE_FORMAT_OTLP}")
    if otlp is not None and otlp.ref is not None:
        spans = read_otlp_spans(Path(otlp.ref))
        if spans is not None:
            answer = _nonblank(final_output_text(spans))
            if answer is not None:
                return answer
    atif = descriptors.get(f"{EVIDENCE_TRACE}:{EVIDENCE_FORMAT_ATIF}")
    if atif is None or atif.ref is None:
        return None
    return _nonblank(final_agent_message(read_atif(Path(atif.ref))))


def _nonblank(text: str | None) -> str | None:
    """``text`` unchanged when it carries visible characters, else ``None``."""
    return text if text is not None and text.strip() else None


def normalize_output(output: Any) -> JsonValue:
    """Unwrap a Fabric ``RunResult.output`` into the plain JSON value the trial response stores.

    Fabric wraps object outputs in a ``RunOutput`` mapping; copy it into a plain dict. Raw JSON
    outputs pass through unchanged.
    """
    if isinstance(output, Mapping):
        return dict(output)
    return cast(JsonValue, output)


@dataclass(frozen=True)
class ResultView:
    """A Fabric ``RunResult`` read the same way however it arrived.

    On the host the result is the SDK object; in a sandbox it is the JSON the in-sandbox driver
    printed. Trial mapping only ever sees this view, so both modes produce one trial shape.
    """

    payload: Mapping[str, Any]
    status: str
    output: JsonValue
    error: Mapping[str, Any] | None
    harness: str | None
    adapter_id: str | None
    adapter_kind: str | None
    invocation_id: str | None
    artifacts: tuple[ArtifactView, ...]
    telemetry: tuple[dict[str, Any], ...]
    events: tuple[dict[str, Any], ...]

    @classmethod
    def from_result(cls, result: Any) -> ResultView:
        """View a ``nemo_fabric.RunResult`` (or anything with its attributes)."""
        error = result.error
        return cls(
            payload=result.to_mapping(),
            status=str(result.status),
            output=normalize_output(result.output),
            error=None if error is None else {"stage": error.stage, "code": error.code, "message": error.message},
            harness=result.harness,
            adapter_id=result.adapter_id,
            adapter_kind=result.adapter_kind,
            invocation_id=result.invocation_id,
            artifacts=tuple(
                ArtifactView(
                    name=artifact.name, kind=artifact.kind, path=str(artifact.path), media_type=artifact.media_type
                )
                for artifact in result.artifacts.artifacts
            ),
            telemetry=tuple(
                {"provider": ref.provider, "kind": ref.kind, "uri": ref.uri, "trace_id": ref.trace_id}
                for ref in result.telemetry
            ),
            events=tuple({"kind": event.kind, "message": event.message} for event in result.events),
        )

    @classmethod
    def from_mapping(
        cls, payload: Mapping[str, Any], *, artifact_path: Callable[[str], str | None] = lambda path: path
    ) -> ResultView:
        """View the ``RunResult.to_mapping()`` JSON a sandbox driver printed.

        ``artifact_path`` maps each artifact's in-sandbox path to where it now lives on the host;
        returning ``None`` drops an artifact that was not brought across.
        """
        error = payload.get("error")
        return cls(
            payload=payload,
            status=str(payload.get("status")),
            output=normalize_output(payload.get("output")),
            error={"stage": error.get("stage"), "code": error.get("code"), "message": error.get("message")}
            if isinstance(error, Mapping)
            else None,
            harness=_optional_str(payload.get("harness")),
            adapter_id=_optional_str(payload.get("adapter_id")),
            adapter_kind=_optional_str(payload.get("adapter_kind")),
            invocation_id=_optional_str(payload.get("invocation_id")),
            artifacts=declared_artifacts(payload, artifact_path=artifact_path),
            telemetry=tuple(
                {key: ref.get(key) for key in ("provider", "kind", "uri", "trace_id")}
                for ref in _mapping_list(payload.get("telemetry"))
            ),
            events=tuple(
                {key: event.get(key) for key in ("kind", "message")} for event in _mapping_list(payload.get("events"))
            ),
        )

    def failure(self) -> Mapping[str, Any]:
        """The error mapping a non-``succeeded`` result is graded from."""
        if self.error is None:
            return {"code": self.status, "message": "Fabric run did not succeed"}
        return self.error


@dataclass
class TaskRun:
    """What one execution mode hands back for one task: a result, or the exception that stopped it.

    Paths are on the host. The sandbox mode downloads its ``/out`` tree into the evidence dir first,
    so ``workspace_dir`` and ``relay_dir`` sit in the same place for both modes.
    """

    workspace_dir: Path
    relay_dir: Path
    #: The values of the credentials the run declares, which a failure's text must not repeat.
    secrets: tuple[str, ...] = field(default=(), repr=False)
    skill_provenances: list[SkillProvenance] = field(default_factory=list)
    #: Workspace-relative skill bundles copied in for a workspace-rooted harness; removed after the run.
    relocated_skills: list[str] = field(default_factory=list)
    result: ResultView | None = None
    error: Exception | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


def _optional_str(value: object) -> str | None:
    return str(value) if value is not None else None


def _mapping_list(value: object) -> list[Mapping[str, Any]]:
    if not isinstance(value, list):
        return []
    return [cast(Mapping[str, Any], item) for item in value if isinstance(item, Mapping)]


def model_key_values(config: Mapping[str, Any]) -> tuple[str, ...]:
    """The values of the variables that the models' ``api_key_env`` names, from the config's own environment and ours."""
    configured = (config.get("environment") or {}).get("env") or {}
    names = [role.get("api_key_env") for role in config.get("models", {}).values()]
    return tuple(str(env[name]) for name in names for env in (configured, os.environ) if name and name in env)


def _redact(text: str, secrets: Iterable[str]) -> str:
    """Replace the secrets in ``text``, also where a URL, JSON or a Python repr changed how they look.

    A client refuses a key that ends in a line break and prints the break escaped, so each value is looked for
    without the whitespace around it. Which characters are percent-encoded in a URL depends on the client, so each
    character is looked for every way.
    """
    values = {stripped for secret in secrets if len(stripped := secret.strip()) >= _MIN_SECRET_CHARS}
    # Longest first, so a secret that contains a shorter one is removed whole.
    for value in sorted(values, key=len, reverse=True):
        text = re.sub("".join(map(_any_form, value)), "<redacted>", text)
    return text


def _any_form(char: str) -> str:
    """A pattern for a character as it is, as a URL has it, or escaped as in JSON or a Python repr."""
    # An environment variable can hold a byte that is not UTF-8, which Python reads as a surrogate escape.
    raw = char.encode(errors="surrogateescape")
    forms = {
        char,
        quote_plus(char, safe="", errors="surrogateescape"),  # a space as ``+``
        json.dumps(char)[1:-1],
        # A repr escapes an apostrophe only when the text also has a double quote, so add one and cut it off again.
        repr(char + '"')[1:-2],
        repr(raw + b'"')[2:-2],
    }
    # A client may percent-encode any character, and write ``%2b`` or ``%2B``.
    percent_encoded = "".join(f"%(?i:{byte:02x})" for byte in raw)
    return f"(?:{'|'.join([*map(re.escape, forms), percent_encoded])})"


def _shorten(text: str) -> str:
    """Cut a long text in the middle: an exception names itself first, and a harness's stderr ends with the cause."""
    omitted = len(text) - _MAX_ERROR_MESSAGE_CHARS
    if omitted <= 0:
        return text
    half = _MAX_ERROR_MESSAGE_CHARS // 2
    return f"{text[:half]}\n... ({omitted} characters omitted) ...\n{text[-half:]}"


def build_failed_trial(
    task: AgentEvalTask,
    evidence_dir: Path,
    error: Exception | Mapping[str, Any],
    *,
    runtime_name: str,
    trial_id_suffix: str,
    extra_metadata: Mapping[str, Any] | None = None,
    measurements: TrialMeasurements | None = None,
    atif: Path | None = None,
    otlp: Path | None = None,
    secrets: Iterable[str] = (),
) -> AgentEvalTrial:
    """Persist ``error.json`` and build a FAILED trial with the standard error evidence + metadata.

    ``error`` is either a raised exception or a Fabric error mapping (``stage``/``code``/``message``).
    ``atif`` and ``otlp`` are the traces the run left behind, filed as they are for a completed trial:
    an agent that stopped early has usually recorded what it did up to that point.
    ``secrets`` are values the harness was given and may have printed. They are taken out of the error's text,
    which the run summary and Intake show.
    """
    if isinstance(error, Mapping):
        # A trial error needs a non-blank type, and a blank code must not cost the whole batch.
        error_type = str(error.get("code") or error.get("stage") or "").strip() or "FabricError"
        error_message = str(error.get("message") or error)
    else:
        error_type = error.__class__.__name__
        error_message = str(error)
    error_message = _redact(error_message, secrets)
    error_path = evidence_dir / "error.json"
    error_path.write_text(json.dumps({"error_type": error_type, "error": error_message}) + "\n", encoding="utf-8")
    descriptors = {"error": EvidenceDescriptor(kind="error", format="json", ref=str(error_path))}
    register_trace_evidence(descriptors, atif=atif, otlp=otlp)
    return AgentEvalTrial(
        id=f"{task.id}:{trial_id_suffix}",
        task_id=task.id,
        status=AgentEvalTrialStatus.FAILED,
        output=None,
        evidence=CandidateEvidence(descriptors=descriptors, metadata={"runtime": runtime_name}),
        error=TrialError(type=error_type, message=_shorten(error_message) or None),
        measurements=measurements if measurements is not None else TrialMeasurements(),
        metadata={
            **(dict(extra_metadata) if extra_metadata else {}),
            "runtime": runtime_name,
            "error_type": error_type,
            "error": error_message,
            # A failed trial did not complete its agent phase; stamp it explicitly so
            # AgentPhaseSuccessMetric scores it False rather than by omission.
            "agent_ok": False,
        },
    )


def relay_observability(
    *,
    relay_dir: str,
    agent_name: str,
    agent_version: str,
    extra: Mapping[str, Any] | None = None,
    otlp_endpoint: str | None = None,
) -> Any:
    """Relay's ATIF/ATOF file-exporter observability config, as ``nemo_fabric.RelayObservabilityConfig``.

    Built from Fabric's own typed relay models rather than ``nemo_relay``'s: Fabric is what has to
    accept the block, so a breaking change there fails construction here instead of being silently
    dropped from a config Fabric no longer understands.

    ``nemo_fabric`` is imported here rather than at module scope: it is a native extension, and this
    module is reachable from the evals plugin's job imports, so an eager import would charge every
    consumer for trajectory capture they may never use.
    """
    from nemo_fabric import (
        RelayAtifConfig,
        RelayAtofConfig,
        RelayAtofFileSinkConfig,
        RelayObservabilityConfig,
        RelayOpenTelemetryConfig,
        RelayOpenTelemetryEndpointConfig,
    )

    opentelemetry = None
    if otlp_endpoint is not None:
        fields = otlp_endpoint_fields(endpoint=otlp_endpoint, service_name=agent_name)
        opentelemetry = RelayOpenTelemetryConfig(enabled=True, endpoints=[RelayOpenTelemetryEndpointConfig(**fields)])
    return RelayObservabilityConfig(
        opentelemetry=opentelemetry,
        atif=RelayAtifConfig(
            enabled=True,
            output_directory=relay_dir,
            filename_template=ATIF_FILENAME_TEMPLATE,
            agent_name=agent_name,
            agent_version=agent_version,
            extra=dict(extra) if extra else None,
        ),
        atof=RelayAtofConfig(
            enabled=True,
            sinks=[
                RelayAtofFileSinkConfig(
                    output_directory=relay_dir,
                    filename=ATOF_FILENAME,
                    mode="overwrite",
                )
            ],
        ),
    )


def relay_telemetry_fragment(
    config: Mapping[str, Any],
    *,
    relay_dir: str,
    agent_name: str,
    agent_version: str,
    extra: Mapping[str, Any] | None = None,
    otlp_endpoint: str | None = None,
) -> dict[str, Any]:
    """The Fabric config keys that enable Relay's file exporter, serialized by Fabric itself.

    ``config`` supplies only the identity Fabric requires to validate (metadata + harness/workflow);
    nothing else about it is carried over. Returning Fabric's own serialization of the keys, rather
    than a hand-written envelope, is what keeps the block in whatever shape Fabric currently reads —
    a config Fabric does not recognize is ignored rather than rejected, so a drifted envelope
    produces a run with no trajectory at all and no error.
    """
    from nemo_fabric import FabricConfig

    probe = FabricConfig.from_mapping(config)
    probe.enable_relay(
        output_dir=relay_dir,
        observability=relay_observability(
            relay_dir=relay_dir,
            agent_name=agent_name,
            agent_version=agent_version,
            extra=extra,
            otlp_endpoint=otlp_endpoint,
        ),
    )
    mapping = probe.to_mapping()
    return {key: mapping[key] for key in ("telemetry", "relay")}
