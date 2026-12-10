# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
# /// script
# requires-python = ">=3.11"
# dependencies = ["httpx>=0.27"]
# ///
"""Copy NeMo Helix workspace data between deployments through the public REST APIs.

Copies, per workspace and in dependency order:

    workspace -> insights -> experiments -> evaluations (+pins, parents)
    -> spans -> evaluator results -> annotations -> experiment baselines

Why this order: Intake evaluation rollups only count spans / evaluator results whose *ingest* time
is after the evaluation entity's ``created_at``. Evaluations must therefore exist on the target
before their spans and scores are ingested, or the evaluation shows zero runs.

Identity handling:
  * span_id / trace_id / session_id / source are preserved verbatim, so insight evidence, evaluator
    results, and annotations keep pointing at the right spans.
  * Entity ids (insights, experiments, evaluations) are assigned by the target; this script remaps
    insight_id, experiment_ids, and parent_evaluation_id and records the maps in --state-dir so a
    re-run resumes instead of duplicating.

Usage (run with uv so httpx is provisioned):

    export SRC_TOKEN=...   # optional; omit for unauthenticated deployments
    export DST_TOKEN=...
    uv run migrate_workspaces.py copy \
        --src-url https://old.example.com --dst-url https://new.example.com \
        --workspace team-a --workspace team-b \
        --dst-name-template '{name}' --state-dir ./migration-state

    # Long copies with short-lived OIDC tokens: re-mint the target token on 401 instead.
    uv run migrate_workspaces.py copy ... --dst-token-command ./helix_token.sh

    uv run migrate_workspaces.py verify  (same arguments)

    uv run migrate_workspaces.py inventory --src-url https://old.example.com --all-workspaces
"""

from __future__ import annotations

import argparse
import concurrent.futures as cf
import json
import os
import random
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

import httpx

# Target-side Intake (0.11.x) rejects direct span ingest older than this and ClickHouse TTLs it away.
DEFAULT_SPAN_RETENTION_DAYS = 90
SPAN_RETENTION_SAFETY_DAYS = 1
MAX_SORTED_EVALUATIONS = 1000

# Read-model semantic field -> canonical source attribute accepted by /ingest/spans.
SEMANTIC_TO_SOURCE_KEY = {
    "model": "gen_ai.request.model",
    "provider": "gen_ai.system",
    "prompt_id": "prompt.id",
    "agent_id": "gen_ai.agent.id",
    "agent_name": "gen_ai.agent.name",
    "tool_name": "gen_ai.tool.name",
    "project": "project.name",
    "error_type": "exception.type",
    "error_message": "exception.message",
    "input_tokens": "llm.token_count.prompt",
    "output_tokens": "llm.token_count.completion",
    "cached_tokens": "llm.token_count.cached",
    "total_tokens": "llm.token_count.total",
    "cost_total_usd": "llm.cost.total",
    "cost_input_usd": "llm.cost.prompt",
    "cost_output_usd": "llm.cost.completion",
}
EVALUATION_CONTEXT_TO_SOURCE_KEY = {
    "evaluation_name": "nemo.evaluation.name",
    "test_case_name": "nemo.test_case.name",
}
EXPERIMENT_CREATE_FIELDS = (
    "name",
    "description",
    "insight_id",
    "summary",
    "metadata",
    "default_sort",
    "pareto",
    "column_layout",
    "is_favorite",
    "show_evaluations_over_time",
)
EVALUATION_CREATE_FIELDS = (
    "name",
    "experiment_ids",
    "dataset_name",
    "dataset_version",
    "source_link",
    "metadata",
    "description",
    "status",
    "root_cause",
)
INSIGHT_CREATE_FIELDS = (
    "title",
    "agent",
    "description",
    "status",
    "severity",
    "confidence",
    "updated_date",
    "evidence",
)
ANNOTATION_INPUT_FIELDS = {
    "feedback": ("span_id", "session_id", "kind", "value"),
    "note": ("span_id", "session_id", "kind", "text"),
    "metadata": ("span_id", "session_id", "kind", "metadata"),
    "label": ("span_id", "session_id", "kind", "value_type", "value", "name"),
}
EVALUATOR_RESULT_INPUT_FIELDS = (
    "span_id",
    "session_id",
    "name",
    "value",
    "string_value",
    "data_type",
    "status",
    "comment",
)


def log(message: str) -> None:
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {message}", flush=True)


class ApiError(RuntimeError):
    def __init__(self, response: httpx.Response):
        self.status_code = response.status_code
        self.body = response.text[:2000]
        super().__init__(f"{response.request.method} {response.request.url} -> {response.status_code}: {self.body}")


class Api:
    """Small retrying JSON client for one deployment."""

    def __init__(
        self,
        base_url: str,
        token: str | None,
        *,
        timeout: float = 120.0,
        attempts: int = 6,
        label: str,
        token_command: str | None = None,
    ):
        headers = {"Accept": "application/json"}
        if token_command and not token:
            token = self._run_token_command(token_command)
        if token:
            headers["Authorization"] = f"Bearer {token}"
        self.label = label
        self.attempts = attempts
        self.token_command = token_command
        self._token_lock = threading.Lock()
        self.client = httpx.Client(base_url=base_url.rstrip("/"), headers=headers, timeout=timeout)

    def request(
        self,
        method: str,
        path: str,
        *,
        params: Any = None,
        body: Any = None,
        ok: tuple[int, ...] = (),
        attempts: int | None = None,
    ) -> Any:
        attempts = attempts or self.attempts
        for attempt in range(attempts):
            try:
                response = self.client.request(method, path, params=params, json=body)
            except httpx.TransportError as exc:
                if attempt == attempts - 1:
                    raise
                log(f"{self.label}: transport error {exc!r}; retrying")
                time.sleep(2**attempt + random.random())
                continue
            if response.status_code in ok:
                return None
            if response.status_code == 401 and self.token_command and attempt < attempts - 1:
                self._refresh_token(response.request.headers.get("Authorization"))
                continue
            if response.status_code in (429, 502, 503, 504) and attempt < attempts - 1:
                time.sleep(2**attempt + random.random())
                continue
            if response.status_code >= 400:
                raise ApiError(response)
            if not response.content:
                return None
            return response.json()
        raise AssertionError("unreachable")

    @staticmethod
    def _run_token_command(command: str) -> str:
        result = subprocess.run(command, shell=True, capture_output=True, text=True, timeout=300)
        token = result.stdout.strip().splitlines()[-1].strip() if result.stdout.strip() else ""
        if result.returncode != 0 or not token:
            raise RuntimeError(f"token command failed (exit {result.returncode}): {result.stderr.strip()[:500]}")
        return token

    def _refresh_token(self, rejected_header: str | None) -> None:
        """Re-run the token command once per expiry, even when many threads hit 401 together."""
        with self._token_lock:
            if self.client.headers.get("Authorization") != rejected_header:
                return  # another thread already refreshed
            log(f"{self.label}: 401 from server; refreshing token")
            self.client.headers["Authorization"] = f"Bearer {self._run_token_command(self.token_command or '')}"

    def get(self, path: str, params: Any = None, *, missing_ok: bool = False, attempts: int | None = None) -> Any:
        return self.request("GET", path, params=params, ok=(404,) if missing_ok else (), attempts=attempts)

    def post(self, path: str, body: Any) -> Any:
        return self.request("POST", path, body=body)

    def put(self, path: str, body: Any) -> Any:
        return self.request("PUT", path, body=body)

    def paginate(self, path: str, params: dict[str, Any] | None = None, *, page_size: int = 100) -> Iterator[dict]:
        page = 1
        while True:
            data = self.get(path, {**(params or {}), "page": page, "page_size": page_size})
            yield from data["data"]
            pagination = data.get("pagination") or {}
            if page >= (pagination.get("total_pages") or 0):
                return
            page += 1

    def total(self, path: str, params: dict[str, Any] | None = None, *, attempts: int | None = None) -> int:
        data = self.get(path, {**(params or {}), "page": 1, "page_size": 1}, attempts=attempts)
        return int(data["pagination"]["total_results"])


def intake(workspace: str, suffix: str) -> str:
    return f"/apis/intake/v2/workspaces/{workspace}/{suffix}"


def compass(workspace: str, suffix: str) -> str:
    return f"/apis/compass/v2/workspaces/{workspace}/{suffix}"


def parse_ts(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


@dataclass
class State:
    """Old-id -> new-id maps persisted per source workspace so runs can resume."""

    path: Path
    insights: dict[str, str] = field(default_factory=dict)
    experiments: dict[str, str] = field(default_factory=dict)
    evaluations: dict[str, str] = field(default_factory=dict)
    span_cursor: str | None = None
    spans_done: bool = False
    evaluator_results_done: bool = False
    annotations_done: bool = False

    @classmethod
    def load(cls, path: Path) -> State:
        if path.exists():
            return cls(path=path, **json.loads(path.read_text()))
        return cls(path=path)

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {k: v for k, v in self.__dict__.items() if k != "path"}
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, indent=2, sort_keys=True))
        tmp.replace(self.path)


@dataclass
class Rejects:
    path: Path

    def write(self, kind: str, record: Any, error: str) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a") as handle:
            handle.write(json.dumps({"kind": kind, "error": error[:2000], "record": record}) + "\n")


# --------------------------------------------------------------------------------------------- reads


def list_insights(api: Api, workspace: str) -> list[dict]:
    return list(api.paginate(compass(workspace, "insights"), {"sort": "created_at"}))


def list_experiments(api: Api, workspace: str) -> list[dict]:
    return list(api.paginate(intake(workspace, "experiments"), {"sort": "created_at"}))


def list_evaluations(api: Api, workspace: str, experiments: list[dict]) -> list[dict]:
    """All live evaluations; per-experiment when the workspace exceeds the server's sort cap."""
    path = intake(workspace, "evaluations")
    try:
        if api.total(path, attempts=1) <= MAX_SORTED_EVALUATIONS:
            return list(api.paginate(path, {"sort": "created_at"}))
    except ApiError as exc:
        if exc.status_code not in (400, 413, 422):
            raise
    except httpx.TransportError:
        # Workspace-wide listing computes rollups for every evaluation and can time out on big
        # workspaces; per-experiment pages are much smaller.
        log(f"[{workspace}] workspace-wide evaluation list timed out; listing per experiment")
    by_id: dict[str, dict] = {}
    for experiment in experiments:
        for evaluation in api.paginate(path, {"sort": "created_at", "filter[experiment_id]": experiment["id"]}):
            by_id[evaluation["id"]] = evaluation
    return sorted(by_id.values(), key=lambda item: item.get("created_at") or "")


def _second(value: str) -> datetime:
    return parse_ts(value).replace(microsecond=0)


def iter_spans(
    api: Api,
    workspace: str,
    *,
    since: datetime | None,
    cursor: str | None,
    page_size: int,
    until: datetime | None = None,
) -> Iterator[tuple[list[dict], str]]:
    """See _iter_spans; additionally stops at ``until`` (exclusive) so time slices can run in parallel."""
    for rows, resume in _iter_spans(api, workspace, since=since, cursor=cursor, page_size=page_size, until=until):
        if until is not None:
            kept = [row for row in rows if parse_ts(row["started_at"]) < until]
            if kept:
                yield kept, resume
            if len(kept) < len(rows):
                return
        else:
            yield rows, resume


def _iter_spans(
    api: Api, workspace: str, *, since: datetime | None, cursor: str | None, page_size: int, until: datetime | None
) -> Iterator[tuple[list[dict], str]]:
    """Keyset pagination on started_at (ascending) in whole-second buckets.

    The span list's started_at filters compare at *second* precision (sub-second parts of gte/lte
    are dropped server-side), so the cursor is always a whole second. Each page yields only the
    seconds it fully covers; the trailing, possibly partial second is re-read from its start. A
    second holding more than a page of spans is drained with offset pages, which are stable because
    the server breaks started_at ties by step id and then span hash id.

    Yields (spans, resume_cursor) where resume_cursor is safe to persist after the spans are written.
    """
    path = intake(workspace, "spans")
    lower = parse_ts(cursor) if cursor else (since.replace(microsecond=0) if since else None)
    base: dict[str, Any] = {"sort": "started_at", "page_size": page_size, "mode": "detailed"}
    while True:
        params = dict(base, page=1)
        if lower is not None:
            params["filter[started_at][gte]"] = iso(lower)
        if until is not None:
            if lower is not None and lower >= until:
                return
            # Server truncates to whole seconds and is inclusive; the wrapper drops rows >= until.
            params["filter[started_at][lte]"] = iso(until)
        rows = api.get(path, params)["data"]
        if not rows:
            return
        if len(rows) < page_size:
            yield rows, rows[-1]["started_at"]
            return
        first_sec, last_sec = _second(rows[0]["started_at"]), _second(rows[-1]["started_at"])
        if last_sec > first_sec:
            complete = [row for row in rows if _second(row["started_at"]) < last_sec]
            yield complete, iso(last_sec)
            lower = last_sec
            continue
        # The whole page is one second: drain that second with offset pages, then move past it.
        bucket_end = first_sec + timedelta(seconds=1)
        page, batch = 1, rows
        while True:
            in_bucket = [row for row in batch if _second(row["started_at"]) == first_sec]
            if in_bucket:
                yield in_bucket, iso(first_sec)
            if len(batch) < page_size or len(in_bucket) < len(batch):
                break
            page += 1
            batch = api.get(
                path,
                dict(
                    base,
                    page=page,
                    **{"filter[started_at][gte]": iso(first_sec), "filter[started_at][lte]": iso(bucket_end)},
                ),
            )["data"]
        lower = bucket_end


# ------------------------------------------------------------------------------------------ mapping


def span_to_direct_input(span: dict, *, agent_version_by_evaluation: dict[str, str]) -> dict:
    attributes: dict[str, Any] = {}
    raw = span.get("raw_attributes")
    if raw:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            attributes.update(parsed)
    for read_key, source_key in SEMANTIC_TO_SOURCE_KEY.items():
        if span.get(read_key) is not None:
            attributes[source_key] = span[read_key]
    for read_key, value in (span.get("usage_details") or {}).items():
        attributes[f"llm.token_count.{read_key}"] = value
    context = span.get("evaluation_context") or {}
    for read_key, source_key in EVALUATION_CONTEXT_TO_SOURCE_KEY.items():
        if context.get(read_key):
            attributes[source_key] = context[read_key]
    evaluation_name = context.get("evaluation_name")
    if evaluation_name and evaluation_name in agent_version_by_evaluation and "agent.version" not in attributes:
        # The span read model does not expose agent.version; restore it from the evaluation facet
        # when that evaluation had exactly one version so the target rollup matches.
        attributes["agent.version"] = agent_version_by_evaluation[evaluation_name]
    body: dict[str, Any] = {
        "span_id": span["span_id"],
        "trace_id": span.get("trace_id") or span["session_id"],
        "session_id": span["session_id"],
        "name": span.get("name") or "",
        "kind": span["kind"],
        "status": span["status"],
        "started_at": iso(parse_ts(span["started_at"])),
        "attributes": attributes,
    }
    if span.get("parent_span_id"):
        body["parent_span_id"] = span["parent_span_id"]
    if span.get("ended_at"):
        body["ended_at"] = iso(parse_ts(span["ended_at"]))
    if span.get("input") is not None:
        body["input"] = span["input"]
    if span.get("output") is not None:
        body["output"] = span["output"]
    return body


def local_span_problem(body: dict) -> str | None:
    if body.get("parent_span_id") == body["span_id"]:
        return "parent_span_id equals span_id"
    if body.get("ended_at") and body["ended_at"] < body["started_at"]:
        return "ended_at before started_at"
    for key in ("span_id", "trace_id", "session_id"):
        if not body.get(key) or len(body[key]) > 1024:
            return f"{key} empty or longer than 1024"
    if len(body.get("name") or "") > 1024:
        return "name longer than 1024"
    return None


def pick(record: dict, fields: tuple[str, ...]) -> dict:
    return {key: record[key] for key in fields if key in record and record[key] is not None}


# --------------------------------------------------------------------------------------------- copy


@dataclass
class Options:
    src: Api
    dst: Api
    state_dir: Path
    since: datetime | None
    span_page_size: int
    until: datetime | None
    span_batch_size: int
    concurrency: int
    phases: set[str]
    allow_existing: bool
    dry_run: bool


def ensure_workspace(opts: Options, src_ws: str, dst_ws: str) -> None:
    existing = opts.dst.get(f"/apis/entities/v2/workspaces/{dst_ws}", missing_ok=True)
    if existing is not None:
        if not opts.allow_existing:
            populated = [
                name
                for name, path in (
                    ("spans", intake(dst_ws, "spans")),
                    ("experiments", intake(dst_ws, "experiments")),
                    ("insights", compass(dst_ws, "insights")),
                )
                if opts.dst.total(path) > 0
            ]
            state_exists = (opts.state_dir / f"{src_ws}.json").exists()
            if populated and not state_exists:
                raise SystemExit(
                    f"Target workspace {dst_ws!r} already has {', '.join(populated)} and no resume state; "
                    "refusing to write. Use a new --dst-name-template or pass --allow-existing."
                )
        log(f"[{src_ws}] target workspace {dst_ws!r} exists; resuming")
        return
    source = opts.src.get(f"/apis/entities/v2/workspaces/{src_ws}")
    body = {"name": dst_ws, "description": source.get("description") or f"Migrated from {src_ws}"}
    if opts.dry_run:
        log(f"[{src_ws}] DRY RUN would create workspace {dst_ws!r}")
        return
    opts.dst.post("/apis/entities/v2/workspaces", body)
    log(f"[{src_ws}] created workspace {dst_ws!r}")


def copy_insights(opts: Options, state: State, src_ws: str, dst_ws: str) -> None:
    insights = list_insights(opts.src, src_ws)
    existing = (
        {(item["agent"], item["title"]): item["id"] for item in list_insights(opts.dst, dst_ws)}
        if not opts.dry_run
        else {}
    )
    for insight in insights:
        if insight["id"] in state.insights:
            continue
        key = (insight["agent"], insight["title"])
        if key in existing:
            state.insights[insight["id"]] = existing[key]
            continue
        body = pick(insight, INSIGHT_CREATE_FIELDS)
        body["evidence"] = [
            {
                "trace_id": item["trace_id"],
                **({"url": item["url"]} if item.get("url") else {}),
                "spans": [
                    {"span_id": s["span_id"], **({"url": s["url"]} if s.get("url") else {})}
                    for s in item.get("spans") or []
                ],
            }
            for item in insight.get("evidence") or []
        ]
        if opts.dry_run:
            state.insights[insight["id"]] = f"dry-run:{insight['id']}"
            continue
        created = opts.dst.post(compass(dst_ws, "insights"), body)
        state.insights[insight["id"]] = created["id"]
        state.save()
    log(f"[{src_ws}] insights: {len(insights)} source, {len(state.insights)} mapped")


def copy_experiments(opts: Options, state: State, src_ws: str, dst_ws: str, rejects: Rejects) -> list[dict]:
    experiments = list_experiments(opts.src, src_ws)
    for experiment in experiments:
        if experiment["id"] in state.experiments:
            continue
        found = (
            None if opts.dry_run else opts.dst.get(intake(dst_ws, f"experiments/{experiment['name']}"), missing_ok=True)
        )
        if found is not None:
            state.experiments[experiment["id"]] = found["id"]
            continue
        body = experiment_body(experiment, state)
        if opts.dry_run:
            state.experiments[experiment["id"]] = f"dry-run:{experiment['id']}"
            continue
        try:
            created = opts.dst.post(intake(dst_ws, "experiments"), body)
        except ApiError as exc:
            if exc.status_code != 422:
                raise
            # Layout fields drifted between builds; keep the experiment, drop the cosmetic settings.
            rejects.write("experiment_layout_dropped", body, str(exc))
            body.pop("column_layout", None)
            body.pop("pareto", None)
            created = opts.dst.post(intake(dst_ws, "experiments"), body)
        state.experiments[experiment["id"]] = created["id"]
        state.save()
    log(f"[{src_ws}] experiments: {len(experiments)} source, {len(state.experiments)} mapped")
    return experiments


def experiment_body(experiment: dict, state: State) -> dict:
    body = pick(experiment, EXPERIMENT_CREATE_FIELDS)
    if body.get("insight_id"):
        mapped = state.insights.get(body["insight_id"])
        if mapped:
            body["insight_id"] = mapped
        else:
            body.pop("insight_id")
    return body


def copy_evaluations(
    opts: Options, state: State, src_ws: str, dst_ws: str, experiments: list[dict], rejects: Rejects
) -> list[dict]:
    evaluations = list_evaluations(opts.src, src_ws, experiments)
    for evaluation in evaluations:
        if evaluation["id"] in state.evaluations:
            continue
        found = (
            None if opts.dry_run else opts.dst.get(intake(dst_ws, f"evaluations/{evaluation['name']}"), missing_ok=True)
        )
        if found is not None:
            state.evaluations[evaluation["id"]] = found["id"]
            continue
        body = pick(evaluation, EVALUATION_CREATE_FIELDS)
        old_experiment_ids = evaluation.get("experiment_ids") or (
            [evaluation["experiment_group_id"]] if evaluation.get("experiment_group_id") else []
        )
        body["experiment_ids"] = [state.experiments[i] for i in old_experiment_ids if i in state.experiments]
        if not body["experiment_ids"]:
            rejects.write("evaluation_without_live_experiment", evaluation, "no mapped experiment")
            continue
        body["metadata"] = {
            str(k): v if isinstance(v, str) else json.dumps(v) for k, v in (body.get("metadata") or {}).items()
        }
        if opts.dry_run:
            state.evaluations[evaluation["id"]] = f"dry-run:{evaluation['id']}"
            continue
        created = opts.dst.post(intake(dst_ws, "evaluations"), body)
        state.evaluations[evaluation["id"]] = created["id"]
        if evaluation.get("pinned_at"):
            opts.dst.post(intake(dst_ws, f"evaluations/{evaluation['name']}/pin"), None)
        state.save()
    # Parents can be created after children, so link them in a second pass.
    for evaluation in evaluations:
        parent = evaluation.get("parent_evaluation_id")
        if not parent or opts.dry_run or evaluation["id"] not in state.evaluations:
            continue
        mapped = state.evaluations.get(parent)
        if mapped is None:
            rejects.write(
                "evaluation_parent_unmapped", {"name": evaluation["name"], "parent": parent}, "parent not copied"
            )
            continue
        opts.dst.request(
            "PATCH", intake(dst_ws, f"evaluations/{evaluation['name']}"), body={"parent_evaluation_id": mapped}
        )
    log(f"[{src_ws}] evaluations: {len(evaluations)} source, {len(state.evaluations)} mapped")
    return evaluations


def copy_spans(
    opts: Options, state: State, src_ws: str, dst_ws: str, evaluations: list[dict], rejects: Rejects
) -> None:
    if state.spans_done:
        log(f"[{src_ws}] spans already copied")
        return
    single_versions = {
        e["name"]: e["agent_versions"][0] for e in evaluations if len(e.get("agent_versions") or []) == 1
    }
    path = intake(dst_ws, "ingest/spans")
    copied = skipped = 0
    started = time.monotonic()

    def send(source: str, spans: list[dict]) -> None:
        nonlocal copied
        if opts.dry_run:
            copied += len(spans)
            return
        try:
            opts.dst.request("POST", path, body={"source": source, "spans": spans})
            copied += len(spans)
        except ApiError as exc:
            if exc.status_code != 422 or len(spans) == 1:
                if exc.status_code == 422:
                    rejects.write("span", spans[0], str(exc))
                    return
                raise
            middle = len(spans) // 2
            send(source, spans[:middle])
            send(source, spans[middle:])

    for page, resume_cursor in iter_spans(
        opts.src, src_ws, since=opts.since, cursor=state.span_cursor, page_size=opts.span_page_size, until=opts.until
    ):
        by_source: dict[str, dict[tuple[str, str], dict]] = {}
        for span in page:
            body = span_to_direct_input(span, agent_version_by_evaluation=single_versions)
            problem = local_span_problem(body)
            if problem:
                rejects.write("span", body, problem)
                skipped += 1
                continue
            by_source.setdefault(span["source"], {})[(body["trace_id"], body["span_id"])] = body
        for source, spans in by_source.items():
            items = list(spans.values())
            for offset in range(0, len(items), opts.span_batch_size):
                send(source, items[offset : offset + opts.span_batch_size])
        state.span_cursor = resume_cursor
        if not opts.dry_run:
            state.save()
        rate = copied / max(time.monotonic() - started, 1e-6)
        log(f"[{src_ws}] spans: {copied} sent, {skipped} rejected locally, cursor {state.span_cursor} ({rate:.0f}/s)")
    state.spans_done = not opts.dry_run
    state.save() if not opts.dry_run else None


def copy_evaluator_results(opts: Options, state: State, src_ws: str, dst_ws: str, rejects: Rejects) -> None:
    if state.evaluator_results_done:
        return
    path = intake(dst_ws, "evaluator-results")
    total = 0

    def send(result: dict) -> None:
        body = pick(result, EVALUATOR_RESULT_INPUT_FIELDS)
        try:
            opts.dst.post(path, body)
        except ApiError as exc:
            if exc.status_code != 422:
                raise
            rejects.write("evaluator_result", result, str(exc))

    with cf.ThreadPoolExecutor(opts.concurrency) as pool:
        batch: list[dict] = []
        for result in opts.src.paginate(intake(src_ws, "evaluator-results"), {"sort": "created_at"}, page_size=1000):
            batch.append(result)
            if len(batch) >= 1000:
                if not opts.dry_run:
                    list(pool.map(send, batch))
                total += len(batch)
                batch = []
                log(f"[{src_ws}] evaluator results: {total} sent")
        if batch and not opts.dry_run:
            list(pool.map(send, batch))
        total += len(batch)
    log(f"[{src_ws}] evaluator results: {total} sent")
    if not opts.dry_run:
        state.evaluator_results_done = True
        state.save()


def copy_annotations(opts: Options, state: State, src_ws: str, dst_ws: str, rejects: Rejects) -> None:
    if state.annotations_done:
        return
    path = intake(dst_ws, "annotations")
    annotations = list(opts.src.paginate(intake(src_ws, "annotations"), {"sort": "created_at"}, page_size=1000))

    def send(annotation: dict) -> None:
        fields = ANNOTATION_INPUT_FIELDS.get(annotation.get("kind", ""))
        if fields is None:
            rejects.write("annotation", annotation, "unknown kind")
            return
        try:
            opts.dst.post(path, pick(annotation, fields))
        except ApiError as exc:
            if exc.status_code != 422:
                raise
            rejects.write("annotation", annotation, str(exc))

    if not opts.dry_run:
        with cf.ThreadPoolExecutor(opts.concurrency) as pool:
            list(pool.map(send, annotations))
        state.annotations_done = True
        state.save()
    log(f"[{src_ws}] annotations: {len(annotations)} sent")


def copy_baselines(opts: Options, state: State, dst_ws: str, experiments: list[dict]) -> None:
    for experiment in experiments:
        baseline = experiment.get("baseline_evaluation_name")
        if not baseline or opts.dry_run:
            continue
        body = experiment_body(experiment, state) | {"baseline_evaluation_name": baseline}
        target = opts.dst.get(intake(dst_ws, f"experiments/{experiment['name']}"))
        body = {**pick(target, EXPERIMENT_CREATE_FIELDS), **body}
        opts.dst.put(intake(dst_ws, f"experiments/{experiment['name']}"), body)


def copy_workspace(opts: Options, src_ws: str, dst_ws: str) -> None:
    state = State.load(opts.state_dir / f"{src_ws}.json")
    rejects = Rejects(opts.state_dir / f"{src_ws}.rejects.jsonl")
    log(f"[{src_ws}] -> {dst_ws} (phases: {', '.join(sorted(opts.phases))})")
    ensure_workspace(opts, src_ws, dst_ws)
    if "insights" in opts.phases:
        copy_insights(opts, state, src_ws, dst_ws)
    experiments: list[dict] = []
    evaluations: list[dict] = []
    evaluations_cache = opts.state_dir / f"{src_ws}.src_evaluations.json"
    if opts.phases & {"experiments", "evaluations"}:
        experiments = copy_experiments(opts, state, src_ws, dst_ws, rejects)
        evaluations = copy_evaluations(opts, state, src_ws, dst_ws, experiments, rejects)
        evaluations_cache.write_text(json.dumps(evaluations))
    elif "spans" in opts.phases:
        # Spans only need the source evaluations' agent_versions; reuse the main run's listing so
        # parallel span slices don't each re-list every evaluation on the source.
        if evaluations_cache.exists():
            evaluations = json.loads(evaluations_cache.read_text())
        else:
            evaluations = list_evaluations(opts.src, src_ws, list_experiments(opts.src, src_ws))
    if "spans" in opts.phases:
        copy_spans(opts, state, src_ws, dst_ws, evaluations, rejects)
    if "evaluator-results" in opts.phases:
        copy_evaluator_results(opts, state, src_ws, dst_ws, rejects)
    if "annotations" in opts.phases:
        copy_annotations(opts, state, src_ws, dst_ws, rejects)
    if "experiments" in opts.phases:
        copy_baselines(opts, state, dst_ws, experiments)
    log(f"[{src_ws}] done; state {state.path}; rejects {rejects.path if rejects.path.exists() else 'none'}")


# ------------------------------------------------------------------------------------------- verify


def verify_workspace(opts: Options, src_ws: str, dst_ws: str, samples: int) -> bool:
    state = State.load(opts.state_dir / f"{src_ws}.json")
    ok = True

    def check(label: str, src_value: Any, dst_value: Any) -> None:
        nonlocal ok
        status = "OK " if src_value == dst_value else "BAD"
        ok = ok and src_value == dst_value
        log(f"[{src_ws}] {status} {label}: src={src_value} dst={dst_value}")

    span_filter = {"filter[started_at][gte]": iso(opts.since)} if opts.since else {}
    check("insights", opts.src.total(compass(src_ws, "insights")), opts.dst.total(compass(dst_ws, "insights")))
    check("experiments", opts.src.total(intake(src_ws, "experiments")), opts.dst.total(intake(dst_ws, "experiments")))
    src_experiments = list_experiments(opts.src, src_ws)
    src_evals = list_evaluations(opts.src, src_ws, src_experiments)
    dst_evals = {e["name"]: e for e in list_evaluations(opts.dst, dst_ws, list_experiments(opts.dst, dst_ws))}
    check("evaluations", len(src_evals), len(dst_evals))
    check(
        "spans (in window)",
        opts.src.total(intake(src_ws, "spans"), span_filter),
        opts.dst.total(intake(dst_ws, "spans"), span_filter),
    )
    trace_filter = {"filter[started_at][gte]": iso(opts.since)} if opts.since else {}
    check(
        "traces (in window)",
        opts.src.total(intake(src_ws, "traces"), trace_filter),
        opts.dst.total(intake(dst_ws, "traces"), trace_filter),
    )
    check(
        "evaluator results",
        opts.src.total(intake(src_ws, "evaluator-results")),
        opts.dst.total(intake(dst_ws, "evaluator-results")),
    )
    check("annotations", opts.src.total(intake(src_ws, "annotations")), opts.dst.total(intake(dst_ws, "annotations")))

    # Insight evidence resolves and experiment links are remapped.
    dst_insights = {i["id"]: i for i in list_insights(opts.dst, dst_ws)}
    for insight in list_insights(opts.src, src_ws):
        target = dst_insights.get(state.insights.get(insight["id"], ""))
        if target is None:
            check(f"insight {insight['title'][:50]!r} exists", True, False)
            continue
        fields_equal = all(
            insight.get(k) == target.get(k)
            for k in ("title", "description", "agent", "status", "severity", "confidence")
        )
        check(f"insight {insight['id']} fields", True, fields_equal)
        check(f"insight {insight['id']} evidence", _evidence_key(insight), _evidence_key(target))
        check(
            f"insight {insight['id']} experiment_group_count",
            insight.get("experiment_group_count"),
            target.get("experiment_group_count"),
        )
        missing = [
            e["trace_id"]
            for e in target.get("evidence") or []
            if opts.dst.get(intake(dst_ws, f"traces/{e['trace_id']}"), missing_ok=True) is None
        ]
        src_missing = [
            e["trace_id"]
            for e in insight.get("evidence") or []
            if opts.src.get(intake(src_ws, f"traces/{e['trace_id']}"), missing_ok=True) is None
        ]
        check(f"insight {insight['id']} unresolvable evidence traces", len(src_missing), len(missing))

    # Evaluation rollups (scores, runs, facets) match.
    for evaluation in src_evals:
        target = dst_evals.get(evaluation["name"])
        if target is None:
            continue
        for key in ("run_count", "test_case_count", "evaluator_names", "model_names", "agent_names", "agent_versions"):
            if evaluation.get(key) != target.get(key):
                check(f"evaluation {evaluation['name']} {key}", evaluation.get(key), target.get(key))
        src_scores = {k: v.get("mean") for k, v in (evaluation.get("aggregate_scores") or {}).items()}
        dst_scores = {k: v.get("mean") for k, v in (target.get("aggregate_scores") or {}).items()}
        if src_scores != dst_scores:
            check(f"evaluation {evaluation['name']} aggregate means", src_scores, dst_scores)
        if bool(evaluation.get("pinned_at")) != bool(target.get("pinned_at")):
            check(
                f"evaluation {evaluation['name']} pinned",
                bool(evaluation.get("pinned_at")),
                bool(target.get("pinned_at")),
            )

    # Field-level span samples.
    sample_rows = opts.src.get(
        intake(src_ws, "spans"), {**span_filter, "page_size": max(samples * 5, 50), "page": 1, "mode": "detailed"}
    )["data"]
    random.shuffle(sample_rows)
    mismatches = 0
    for span in sample_rows[:samples]:
        target = opts.dst.get(intake(dst_ws, f"spans/{span['span_id']}"), missing_ok=True)
        diff = _span_diff(span, target)
        if diff:
            mismatches += 1
            log(f"[{src_ws}]   span {span['span_id']} differs: {diff}")
    check(f"sampled spans identical ({samples})", 0, mismatches)
    return ok


def _evidence_key(insight: dict) -> list:
    return sorted(
        (e["trace_id"], tuple(sorted(s["span_id"] for s in e.get("spans") or [])))
        for e in insight.get("evidence") or []
    )


IGNORED_SPAN_FIELDS = {"workspace", "ingested_at"}


def _span_diff(src: dict, dst: dict | None) -> dict:
    if dst is None:
        return {"missing": True}
    diff = {}
    for key in set(src) | set(dst):
        if key in IGNORED_SPAN_FIELDS:
            continue
        a, b = src.get(key), dst.get(key)
        if key == "raw_attributes":
            a, b = json.loads(a) if a else {}, json.loads(b) if b else {}
            a.pop("agent.version", None)
            b.pop("agent.version", None)
        if a != b:
            diff[key] = {"src": a, "dst": b}
    return diff


# ---------------------------------------------------------------------------------------- inventory


def inventory(src: Api, workspaces: list[str], since: datetime | None) -> None:
    columns = (
        "insights",
        "experiments",
        "evaluations",
        "spans",
        "spans_in_window",
        "eval_results",
        "annotations",
        "oldest_span",
    )
    print("workspace," + ",".join(columns))
    for workspace in workspaces:
        row: list[Any] = []
        for label, path, params in (
            ("insights", compass(workspace, "insights"), {}),
            ("experiments", intake(workspace, "experiments"), {}),
            ("evaluations", intake(workspace, "evaluations"), {}),
            ("spans", intake(workspace, "spans"), {}),
            ("spans_in_window", intake(workspace, "spans"), {"filter[started_at][gte]": iso(since)} if since else {}),
            ("eval_results", intake(workspace, "evaluator-results"), {}),
            ("annotations", intake(workspace, "annotations"), {}),
        ):
            try:
                row.append(src.total(path, params))
            except ApiError as exc:
                row.append(f"err{exc.status_code}")
            except httpx.TransportError:
                row.append("timeout")
        try:
            oldest = src.get(intake(workspace, "spans"), {"page_size": 1, "sort": "started_at", "mode": "summary"})[
                "data"
            ]
            row.append(oldest[0]["started_at"][:10] if oldest else "")
        except (ApiError, httpx.TransportError):
            row.append("err")
        print(workspace + "," + ",".join(str(v) for v in row), flush=True)


# ------------------------------------------------------------------------------------------------ cli


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("copy", "verify", "inventory"))
    parser.add_argument("--src-url", required=True)
    parser.add_argument("--dst-url")
    parser.add_argument("--src-token-env", default="SRC_TOKEN", help="Env var holding the source bearer token.")
    parser.add_argument("--dst-token-env", default="DST_TOKEN", help="Env var holding the target bearer token.")
    parser.add_argument(
        "--dst-token-command",
        help=(
            "Shell command that prints a fresh target bearer token; re-run on 401 so long copies survive "
            "token expiry, e.g. 'nemo auth refresh >/dev/null && nemo auth token'."
        ),
    )
    parser.add_argument("--workspace", action="append", default=[], help="Source workspace (repeatable).")
    parser.add_argument("--all-workspaces", action="store_true")
    parser.add_argument("--exclude-workspace", action="append", default=["system"])
    parser.add_argument("--dst-name-template", default="{name}", help="Target workspace name, e.g. 'migtest-{name}'.")
    parser.add_argument("--state-dir", type=Path, default=Path("migration-state"))
    parser.add_argument(
        "--since",
        help=(
            "Only copy spans started at/after this ISO timestamp. Defaults to the target's retention "
            f"window ({DEFAULT_SPAN_RETENTION_DAYS}d minus {SPAN_RETENTION_SAFETY_DAYS}d); pass 'all' to attempt everything."
        ),
    )
    parser.add_argument(
        "--phases",
        default="insights,experiments,evaluations,spans,evaluator-results,annotations",
        help="Comma-separated subset to run.",
    )
    parser.add_argument(
        "--until",
        help="Only copy spans started before this ISO timestamp (exclusive). Use with --since to run time slices in parallel, each with its own --state-dir.",
    )
    parser.add_argument("--span-page-size", type=int, default=500)
    parser.add_argument("--span-batch-size", type=int, default=500)
    parser.add_argument("--concurrency", type=int, default=8)
    parser.add_argument("--timeout", type=float, default=300.0, help="Per-request HTTP timeout in seconds.")
    parser.add_argument("--samples", type=int, default=25, help="verify: spans to compare field-by-field.")
    parser.add_argument("--allow-existing", action="store_true", help="Write into a non-empty target workspace.")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    src = Api(args.src_url, os.environ.get(args.src_token_env), timeout=args.timeout, label="src")
    if args.since == "all":
        since = None
    elif args.since:
        since = parse_ts(args.since)
    else:
        since = datetime.now(timezone.utc) - timedelta(days=DEFAULT_SPAN_RETENTION_DAYS - SPAN_RETENTION_SAFETY_DAYS)

    workspaces = list(args.workspace)
    if args.all_workspaces:
        workspaces = [w["name"] for w in src.paginate("/apis/entities/v2/workspaces", page_size=100)]
    workspaces = [w for w in workspaces if w not in set(args.exclude_workspace)]
    if not workspaces:
        parser.error("pass --workspace or --all-workspaces")

    if args.command == "inventory":
        inventory(src, workspaces, since)
        return 0
    if not args.dst_url:
        parser.error("--dst-url is required for copy/verify")
    dst = Api(
        args.dst_url,
        os.environ.get(args.dst_token_env),
        timeout=args.timeout,
        label="dst",
        token_command=args.dst_token_command,
    )
    opts = Options(
        src=src,
        dst=dst,
        state_dir=args.state_dir,
        since=since,
        span_page_size=args.span_page_size,
        until=parse_ts(args.until) if args.until else None,
        span_batch_size=args.span_batch_size,
        concurrency=args.concurrency,
        phases={p.strip() for p in args.phases.split(",") if p.strip()},
        allow_existing=args.allow_existing,
        dry_run=args.dry_run,
    )
    log(f"span window: {'all' if since is None else iso(since) + ' onward'}")
    all_ok = True
    for workspace in workspaces:
        dst_ws = args.dst_name_template.format(name=workspace)
        if args.command == "copy":
            copy_workspace(opts, workspace, dst_ws)
        else:
            all_ok = verify_workspace(opts, workspace, dst_ws, args.samples) and all_ok
    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(main())
