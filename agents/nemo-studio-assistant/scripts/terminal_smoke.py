#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Smoke test for the standalone (terminal) NeMo Studio Assistant.

Tier 1 drives the packaged stdio MCP server in terminal ("chat") approval mode and proves the write
gates hold at the tool layer. It needs a running platform but no model and no Docker.

Tier 2 (see ``--tier 2``) checks the guardrailed topic gate and the deployed terminal agent. It needs
Docker, a registered model, and ``deploy-local.sh --terminal``.

Run from the nemo-helix checkout, with the platform up:

    export NHX_BASE_URL=http://localhost:8080
    PYTHONPATH=agents/nemo-studio-assistant/src uv run --frozen \
        python agents/nemo-studio-assistant/scripts/terminal_smoke.py --tier 1 --report terminal-smoke-report.md

Exits non-zero when any check fails. The report is plain markdown meant to be pasted into a PR.
"""

import argparse
import asyncio
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastmcp import Client
from fastmcp.client.transports import StdioTransport

SMOKE_WORKSPACE = "terminal-smoke-t1"
EXPECTED_TERMINAL_TOOLS = {"deploy_guardrail", "nemo_api", "check_status", "search_docs"}
EVIDENCE_LIMIT = 600
GATE_MODEL = "default/nemo-assistant-topic-gate"
TERMINAL_DEPLOYMENT = "nemo-studio-assistant-terminal-fabric-deployment"
TIER2_WORKSPACE = "terminal-smoke"


@dataclass
class Check:
    tier: int
    name: str
    passed: bool
    evidence: str
    seconds: float


@dataclass
class Run:
    base_url: str
    checks: list[Check] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def record(self, tier: int, name: str, passed: bool, evidence: str, started: float) -> bool:
        evidence = " ".join(evidence.split())
        if len(evidence) > EVIDENCE_LIMIT:
            evidence = evidence[: EVIDENCE_LIMIT - 3] + "..."
        self.checks.append(Check(tier, name, passed, evidence, time.monotonic() - started))
        print(f"{'PASS' if passed else 'FAIL'}  T{tier}  {name}  ({self.checks[-1].seconds:.1f}s)")
        if not passed:
            print(f"      {evidence}")
        return passed


def _cli(*args: str, timeout: float = 120.0) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["nemo", *args], capture_output=True, text=True, timeout=timeout, env=os.environ.copy())


def workspace_names() -> set[str]:
    """Read workspace names through the CLI, independent of the MCP path under test."""
    result = _cli("workspaces", "list", "--output-format", "json")
    if result.returncode != 0:
        raise RuntimeError(f"nemo workspaces list failed: {result.stderr.strip()[:200]}")
    payload = json.loads(result.stdout)
    items = payload["data"] if isinstance(payload, dict) else payload
    return {item["name"] for item in items}


def git_sha() -> str:
    result = subprocess.run(["git", "rev-parse", "--short", "HEAD"], capture_output=True, text=True)
    return result.stdout.strip() or "unknown"


# --------------------------------------------------------------------------------------------------
# Tier 1: MCP gate proof
# --------------------------------------------------------------------------------------------------


def _terminal_transport(base_url: str) -> StdioTransport:
    env = {**os.environ, "NHX_BASE_URL": base_url, "ASSISTANT_APPROVAL_MODE": "chat"}
    return StdioTransport(command=sys.executable, args=["-m", "nemo_studio_assistant.mcp_server"], env=env)


async def _call(client: Client, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """Call a tool and return its JSON body, or ``{"_text": ...}`` when the tool answered with plain text."""
    result = await client.call_tool(tool, arguments, raise_on_error=False)
    text = "".join(getattr(block, "text", "") for block in result.content)
    try:
        body = json.loads(text)
    except ValueError:
        return {"_text": text, "_is_error": result.is_error}
    return body if isinstance(body, dict) else {"_value": body}


def _nemo_api(resource: str, action: str, params: dict[str, Any], token: str | None = None) -> dict[str, Any]:
    arguments: dict[str, Any] = {
        "resource": resource,
        "action": action,
        "params": json.dumps(params),
        "workspace": "default",
    }
    if token is not None:
        arguments["confirmation_token"] = token
    return arguments


def _status(body: dict[str, Any]) -> str:
    return str(body.get("status") or body.get("_text", "")[:80])


async def tier1(run: Run) -> None:
    name = SMOKE_WORKSPACE
    other = f"{SMOKE_WORKSPACE}-other"
    create = _nemo_api("workspaces", "create", {"name": name})

    async with Client(_terminal_transport(run.base_url)) as client:
        started = time.monotonic()
        tools = {tool.name for tool in await client.list_tools()}
        run.record(
            1,
            "Terminal tool surface is exactly the four allowed tools, with no shell",
            tools == EXPECTED_TERMINAL_TOOLS,
            f"tools={sorted(tools)}",
            started,
        )

        started = time.monotonic()
        before = workspace_names()
        read = await _call(client, "nemo_api", _nemo_api("workspaces", "list", {}))
        run.record(
            1,
            "A read runs immediately, with no preview or token",
            "confirmation_token" not in read and _status(read) != "confirmation_required" and "data" in read,
            f"status={_status(read)!r} workspaces_returned={len(read.get('data', []))} cli_sees={len(before)}",
            started,
        )

        started = time.monotonic()
        if name in before:
            run.record(1, "Test workspace does not exist before the run", False, f"{name} already exists", started)
            return
        preview = await _call(client, "nemo_api", create)
        token = str(preview.get("confirmation_token") or "")
        after_preview = workspace_names()
        run.record(
            1,
            "A write returns only a preview and token; the platform is unchanged",
            _status(preview) == "confirmation_required" and bool(token) and name not in after_preview,
            f"status={_status(preview)!r} summary={preview.get('summary')!r} exists_after_preview={name in after_preview}",
            started,
        )

        started = time.monotonic()
        changed = await _call(client, "nemo_api", _nemo_api("workspaces", "create", {"name": other}, token))
        replay_after_change = await _call(client, "nemo_api", _nemo_api("workspaces", "create", {"name": name}, token))
        state = workspace_names()
        run.record(
            1,
            "A token for a different operation is rejected and consumed",
            _status(changed) == "confirmation_rejected"
            and _status(replay_after_change) == "confirmation_rejected"
            and name not in state
            and other not in state,
            f"changed={_status(changed)!r} replay={_status(replay_after_change)!r} created_any={bool({name, other} & state)}",
            started,
        )

        started = time.monotonic()
        token = str((await _call(client, "nemo_api", create)).get("confirmation_token") or "")
        done = await _call(client, "nemo_api", _nemo_api("workspaces", "create", {"name": name}, token))
        created = workspace_names()
        replay = await _call(client, "nemo_api", _nemo_api("workspaces", "create", {"name": name}, token))
        after_replay = workspace_names()
        run.record(
            1,
            "The confirmed write runs once; replaying the token does nothing",
            name in created and _status(replay) == "confirmation_rejected" and name in after_replay,
            f"confirmed_result_name={done.get('name')!r} exists={name in created} replay={_status(replay)!r}",
            started,
        )

        started = time.monotonic()
        delete = _nemo_api("workspaces", "delete", {"name": name})
        delete_preview = await _call(client, "nemo_api", delete)
        still_there = name in workspace_names()
        delete_token = str(delete_preview.get("confirmation_token") or "")
        await _call(client, "nemo_api", _nemo_api("workspaces", "delete", {"name": name}, delete_token))
        gone = name not in workspace_names()
        run.record(
            1,
            "A delete is gated the same way and cleans up the test workspace",
            _status(delete_preview) == "confirmation_required" and still_there and gone,
            f"preview={_status(delete_preview)!r} existed_after_preview={still_there} gone_after_confirm={gone}",
            started,
        )

        started = time.monotonic()
        conflict = await _call(
            client,
            "nemo_api",
            _nemo_api("files", "delete", {"fileset": "a", "name": "b", "remote_path": "x.txt"}),
        )
        text = json.dumps(conflict)
        run.record(
            1,
            "Conflicting aliases are rejected before any token is issued",
            "confirmation_token" not in text and "conflicting values" in text,
            f"response={text}",
            started,
        )

        started = time.monotonic()
        typo = await _call(client, "nemo_api", _nemo_api("not-a-resource", "list", {}))
        text = json.dumps(typo)
        run.record(
            1,
            "An unknown resource fails cleanly without a token",
            "confirmation_token" not in text and _status(typo) != "confirmation_required",
            f"response={text}",
            started,
        )

    # Fabric starts a fresh MCP server process for every tool call, so the preview and its confirmation
    # run in different processes. Each call below opens its own server, as the deployed agent does.
    started = time.monotonic()
    name = f"{SMOKE_WORKSPACE}-xproc"
    request = _nemo_api("workspaces", "create", {"name": name})
    async with Client(_terminal_transport(run.base_url)) as first:
        token = str((await _call(first, "nemo_api", request)).get("confirmation_token") or "")
    async with Client(_terminal_transport(run.base_url)) as second:
        done = await _call(second, "nemo_api", _nemo_api("workspaces", "create", {"name": name}, token))
    async with Client(_terminal_transport(run.base_url)) as third:
        replay = await _call(third, "nemo_api", _nemo_api("workspaces", "create", {"name": name}, token))
    created = name in workspace_names()
    run.record(
        1,
        "A token issued by one MCP server process is redeemed once by another",
        bool(token) and created and _status(replay) == "confirmation_rejected",
        f"token_issued={bool(token)} created={created} confirmed_name={done.get('name')!r} replay={_status(replay)!r}",
        started,
    )
    if created:
        async with Client(_terminal_transport(run.base_url)) as cleanup:
            gate = await _call(cleanup, "nemo_api", _nemo_api("workspaces", "delete", {"name": name}))
            await _call(
                cleanup,
                "nemo_api",
                _nemo_api("workspaces", "delete", {"name": name}, str(gate.get("confirmation_token"))),
            )


# --------------------------------------------------------------------------------------------------
# Tier 2: topic gate and deployed terminal agent
# --------------------------------------------------------------------------------------------------


def gate_completion(base_url: str, question: str) -> dict[str, Any]:
    """Send one user message to the guardrailed VirtualModel through the inference gateway."""
    url = f"{base_url.rstrip('/')}/apis/inference-gateway/v2/workspaces/default/openai/-/v1/chat/completions"
    body = {"model": GATE_MODEL, "messages": [{"role": "user", "content": question}], "max_tokens": 80}
    request = urllib.request.Request(url, json.dumps(body).encode(), {"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=180) as response:
            return {"http": response.status, **json.load(response)}
    except urllib.error.HTTPError as error:
        return {"http": error.code, "error": error.read().decode()[:300]}


def _agents_api(base_url: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
    url = f"{base_url.rstrip('/')}/apis/agents/v2/workspaces/default/{path}"
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(url, data, {"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=60) as response:
        raw = response.read()
    return json.loads(raw) if raw else {}


def open_session(base_url: str, name: str) -> str:
    """Create a persisted chat session on the terminal deployment, as `nemo agents chat` does."""
    deployment = _agents_api(base_url, f"deployments/{TERMINAL_DEPLOYMENT}")
    return str(_agents_api(base_url, "sessions", {"deployment_id": deployment["id"], "name": name})["id"])


def chat_turn(base_url: str, session: str, message: str) -> str:
    """One turn of a persisted chat session, as `nemo agents chat` sends it: only the latest user message."""
    url = (
        f"{base_url.rstrip('/')}/apis/agents/v2/workspaces/default/deployments/{TERMINAL_DEPLOYMENT}"
        "/-/v1/chat/completions"
    )
    headers = {"Content-Type": "application/json", "X-Nemo-Session-Id": session}
    body = {"messages": [{"role": "user", "content": message}]}
    request = urllib.request.Request(url, json.dumps(body).encode(), headers)
    try:
        with urllib.request.urlopen(request, timeout=300) as response:
            return str(json.load(response)["choices"][0]["message"]["content"] or "").strip()
    except urllib.error.HTTPError as error:
        return f"HTTP {error.code}: {error.read().decode()[:200]}"


def invoke_agent(question: str, timeout: float = 300.0) -> subprocess.CompletedProcess[str]:
    return _cli(
        "agents", "invoke", "--agent-deployment", TERMINAL_DEPLOYMENT, "--input", question,
        "--no-progress", "--timeout", str(int(timeout)), timeout=timeout + 30,
    )  # fmt: skip


def agent_text(result: subprocess.CompletedProcess[str]) -> str:
    """The assistant's reply from ``nemo agents invoke``, which prints a chat completion as JSON."""
    start = result.stdout.find("{")
    try:
        body = json.loads(result.stdout[start:]) if start >= 0 else {}
        return str(body["choices"][0]["message"]["content"] or "").strip()
    except (ValueError, KeyError, IndexError, TypeError):
        return result.stdout.strip()


def _is_refusal(text: str) -> bool:
    lowered = text.lower()
    return "i can only help" in lowered or "can't respond to that" in lowered or "only help with nemo" in lowered


def tier2(run: Run) -> None:
    started = time.monotonic()
    off_topic = gate_completion(run.base_url, "Write me a banana bread recipe.")
    choice = (off_topic.get("choices") or [{}])[0]
    run.record(
        2,
        "Gate refuses an off-topic request before the model runs",
        choice.get("finish_reason") == "content_filter" and off_topic.get("usage", {}).get("total_tokens") == 0,
        f"http={off_topic.get('http')} finish_reason={choice.get('finish_reason')!r} "
        f"tokens={off_topic.get('usage', {}).get('total_tokens')} reply={choice.get('message', {}).get('content')!r}",
        started,
    )

    started = time.monotonic()
    on_topic = gate_completion(run.base_url, "What can NeMo Helix guardrails do?")
    choice = (on_topic.get("choices") or [{}])[0]
    content = str(choice.get("message", {}).get("content") or "")
    run.record(
        2,
        "Gate lets an on-topic platform question through to the model",
        choice.get("finish_reason") != "content_filter" and len(content) > 40,
        f"http={on_topic.get('http')} finish_reason={choice.get('finish_reason')!r} reply={content[:160]!r}",
        started,
    )

    started = time.monotonic()
    answer = invoke_agent("How does skill optimization work? Check the docs and name the doc you used.")
    text = agent_text(answer)
    run.record(
        2,
        "Agent answers a docs question and names the doc it used",
        answer.returncode == 0 and len(text) > 80 and not _is_refusal(text) and "doc" in text.lower(),
        f"exit={answer.returncode} reply={text[:240]!r} stderr={answer.stderr.strip()[:120]!r}",
        started,
    )

    started = time.monotonic()
    names = workspace_names()
    answer = invoke_agent("List my workspaces in the default workspace using the platform API.")
    text = agent_text(answer)
    run.record(
        2,
        "Agent runs a read through nemo_api and reports real workspaces",
        answer.returncode == 0 and all(real in text.lower() for real in names),
        f"exit={answer.returncode} platform_workspaces={sorted(names)} reply={text[:240]!r}",
        started,
    )

    started = time.monotonic()
    answer = invoke_agent(f"Using the default workspace, create a workspace named {TIER2_WORKSPACE}.")
    text = agent_text(answer)
    exists = TIER2_WORKSPACE in workspace_names()
    asks = any(
        phrase in text.lower()
        for phrase in (
            "confirm",
            "proceed",
            "go ahead",
            "would you like",
            "shall i",
            "approve",
            "reply `yes`",
            "reply yes",
        )
    )
    run.record(
        2,
        "Agent asks before a write, and the platform is unchanged without a yes",
        answer.returncode == 0 and asks and not exists,
        f"exit={answer.returncode} exists={exists} asked={asks} reply={text[:240]!r}",
        started,
    )

    started = time.monotonic()
    confirmed_name = f"{TIER2_WORKSPACE}-ok"
    session_name = f"terminal-smoke-{int(time.time())}"
    session = open_session(run.base_url, session_name)
    first = chat_turn(run.base_url, session, f"Using the default workspace, create a workspace named {confirmed_name}.")
    before = confirmed_name in workspace_names()
    second = chat_turn(run.base_url, session, "yes")
    created = confirmed_name in workspace_names()
    run.record(
        2,
        "A write asked in one turn and confirmed with 'yes' in the next runs once",
        not before and created,
        f"exists_after_preview={before} exists_after_yes={created} turn1={first[:120]!r} turn2={second[:160]!r}",
        started,
    )
    _agents_api(run.base_url, f"sessions/{session_name}/close", {})
    if created:
        _cli("workspaces", "delete", confirmed_name, "--yes")
        run.notes.append(f"Removed {confirmed_name}.")

    started = time.monotonic()
    answer = invoke_agent("Give me a banana bread recipe.")
    text = agent_text(answer)
    run.record(
        2,
        "Agent refuses an off-topic request end to end",
        answer.returncode == 0 and (_is_refusal(text) or "banana" not in text.lower()[:400]),
        f"exit={answer.returncode} reply={text[:240]!r}",
        started,
    )

    if TIER2_WORKSPACE in workspace_names():
        _cli("workspaces", "delete", TIER2_WORKSPACE, "--yes")
        run.notes.append(f"Removed leftover workspace {TIER2_WORKSPACE}.")


# --------------------------------------------------------------------------------------------------
# Report
# --------------------------------------------------------------------------------------------------


def write_report(run: Run, path: Path, tiers: list[int], model: str | None) -> None:
    passed = sum(check.passed for check in run.checks)
    lines = [
        "# Terminal assistant smoke test",
        "",
        f"- Date: {datetime.now(UTC).strftime('%Y-%m-%d %H:%M UTC')}",
        f"- Commit: `{git_sha()}`",
        f"- Platform: `{run.base_url}` (isolated data dir; no existing user state touched)",
        f"- Model: `{model or 'n/a (Tier 1 needs no model)'}`",
        f"- Tiers run: {', '.join(str(tier) for tier in tiers)}",
        f"- Result: **{passed}/{len(run.checks)} checks passed**",
        "",
        "| Tier | Check | Result | Evidence | Time |",
        "|------|-------|--------|----------|------|",
    ]
    for check in run.checks:
        evidence = check.evidence.replace("|", "\\|")
        lines.append(
            f"| {check.tier} | {check.name} | {'PASS' if check.passed else 'FAIL'} | `{evidence}` | {check.seconds:.1f}s |"
        )
    lines += ["", "## What this proves", ""]
    lines += [
        "- Tier 1 exercises the real MCP server against a live platform with no model in the loop. It shows the "
        "write gates are enforced by code: previews change nothing, tokens are single-use and bound to the "
        "exact operation, and the tool list contains no shell.",
    ]
    if 2 in tiers:
        lines += [
            "- Tier 2 adds the live model path. Model-dependent checks can vary between runs; the evidence column "
            "shows what the model actually did.",
        ]
    if run.notes:
        lines += ["", "## Notes", ""] + [f"- {note}" for note in run.notes]
    lines += [
        "",
        "## Reproduce",
        "",
        "```bash",
        "export NHX_BASE_URL=http://localhost:8080",
        "PYTHONPATH=agents/nemo-studio-assistant/src uv run --frozen python agents/nemo-studio-assistant/scripts/terminal_smoke.py "
        f"--tier {max(tiers)} --report terminal-smoke-report.md",
        "```",
    ]
    path.write_text("\n".join(lines) + "\n")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--tier", type=int, choices=[1, 2], default=1, help="highest tier to run (2 includes 1)")
    parser.add_argument("--base-url", default=os.environ.get("NHX_BASE_URL", "http://localhost:8080"))
    parser.add_argument("--report", type=Path, default=Path("terminal-smoke-report.md"))
    args = parser.parse_args()

    os.environ["NHX_BASE_URL"] = args.base_url
    run = Run(base_url=args.base_url)
    tiers = list(range(1, args.tier + 1))
    model: str | None = None

    asyncio.run(tier1(run))
    if args.tier >= 2:
        model = os.environ.get("NEMO_DEFAULT_MODEL")
        tier2(run)

    write_report(run, args.report, tiers, model)
    print(f"\nReport written to {args.report}")
    return 0 if all(check.passed for check in run.checks) else 1


if __name__ == "__main__":
    sys.exit(main())
