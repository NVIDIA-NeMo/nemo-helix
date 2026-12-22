# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Run the host's flat reply contract against the image's Gym collector without a deployment."""

import asyncio
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

# Gym and OmegaConf are supplied by the image only.
from nemo_gym.client.server_client import BaseServerConfig, ServerClient  # ty: ignore[unresolved-import]
from nemo_gym.rollouts.rollout_collection import (  # ty: ignore[unresolved-import]
    RolloutCollectionConfig,
    RolloutCollectionHelper,
)
from nemo_gym.rollouts.rollout_outcomes import RolloutFailureRecord  # ty: ignore[unresolved-import]
from nemo_gym.rollouts.rollout_recovery import IncompleteEvaluationError  # ty: ignore[unresolved-import]
from omegaconf import OmegaConf  # ty: ignore[unresolved-import]
from sandboxed_gym.runtime import gym_host_runtime as host

FIXTURES = Path(os.environ.get("GYM_FIXTURES", "packages/sandboxed_gym/tests/fixtures"))
CASES = json.loads((FIXTURES / "flat_replies.json").read_text())


class Response:
    ok = True
    status = 200
    headers = {}

    def __init__(self, reply):
        self.reply = reply

    async def read(self):
        if isinstance(self.reply, bytes):
            return self.reply
        return json.dumps(self.reply).encode()

    def release(self):
        pass


class Transport:
    global_config_dict = OmegaConf.create(
        {
            "agent": {"responses_api_agents": {"simple_agent": {}}},
            "env": {
                "environment_servers": {
                    "legacy_agent": {"agent_server": {"type": "responses_api_agents", "name": "agent"}}
                }
            },
            "environment_server_routes": {"native": "env"},
        }
    )

    async def post(self, *, json, **kwargs):
        if "episode_id" in json:
            return Response(
                {
                    "episode_id": json["episode_id"],
                    "task_id": json["task"]["task_id"],
                    "result": {"answer": "native"},
                    "_ng_no_persist": True,
                }
            )
        case = CASES[int(json["responses_create_params"]["input"])]
        return Response(case["raw_body"].encode() if "raw_body" in case else case["reply"])


class Collector(RolloutCollectionHelper):
    def setup_server_client(self, head_server_config=None):
        return Transport()


def example(index):
    return {"responses_create_params": {"input": str(index)}, "agent_ref": {"name": "agent"}}


async def collect(root, rows, **options):
    root.mkdir(exist_ok=True)
    (root / "input.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows))
    config = RolloutCollectionConfig(
        input_jsonl_fpath=str(root / "input.jsonl"),
        output_jsonl_fpath=str(root / "rollouts.jsonl"),
        disable_aggregation=True,
        num_samples_in_parallel=1,
        dispatch_reservation_interval_s=0,
        **options,
    )
    await Collector().run_from_config(config)


def check_records(records):
    assert sorted(r["_ng_task_index"] for r in records) == list(range(len(CASES)))
    for record in records:
        case = CASES[record["_ng_task_index"]]
        assert record.get("_ng_failure_class", "completed") == case["class"], (case, record)
        assert record.get("_ng_failure_counts_as_zero") is case.get("zero"), record
        if case["class"] == "environment_protocol_violation":
            assert record["_ng_failure_type"] == case.get("error_type", "InvalidRolloutResult")
            assert record["_ng_failure_terminal"] is True
            if "raw_body" in case:
                assert record["_ng_failure_http_status"] == 200 and record["_ng_failure_message"]
        if case["class"] == "skipped":
            assert record["_ng_omitted"] and "reward" not in record and "response" not in record
        if case["class"] == "model_request_error":
            assert record["_ng_failure_legacy_class"] == "agent_run_error"
            assert not record.get("_ng_omitted_rollout") and record["_ng_failure_response_body"] == "detail"


async def check_single_delivery(root):
    """A recorded /run whose reply is lost after acceptance runs once, through Gym's real HTTP client."""
    accepted = []

    async def agent(reader, writer):
        head = await reader.readuntil(b"\r\n\r\n")
        length = next(int(line[15:]) for line in head.split(b"\r\n") if line.lower().startswith(b"content-length:"))
        index = json.loads(await reader.readexactly(length))["_ng_task_index"]
        accepted.append(index)
        # Answer a replay too, so the count below reports it instead of a timeout.
        if index == 1 or accepted.count(index) > 1:
            body = json.dumps({"response": {"output": []}, "reward": 1.0}).encode()
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\n"
                b"Content-Length: %d\r\n\r\n%s" % (len(body), body)
            )
            await writer.drain()
        writer.close()

    server = await asyncio.start_server(agent, "127.0.0.1", 0)
    address = {"host": "127.0.0.1", "port": server.sockets[0].getsockname()[1]}

    class LiveCollector(RolloutCollectionHelper):
        def setup_server_client(self, head_server_config=None):
            live = {"env": {"environment_servers": {"legacy_agent": address}}}
            return ServerClient(
                head_server_config=BaseServerConfig(**address),
                global_config_dict=OmegaConf.merge(Transport.global_config_dict, live),
            )

    os.environ.update(NHX_GYM_RECORD_ROLLOUTS="1", NHX_WORK_PATH=str(root))
    try:
        async with server, asyncio.timeout(30):
            (lost,), (completed,) = [
                await host._collect_rollout_results(
                    [{**example(0), "_ng_task_index": index, "_ng_rollout_index": 0}],
                    None,
                    LiveCollector(),
                    route_failures_to_sidecar=True,
                )
                for index in range(2)
            ]
    finally:
        del os.environ["NHX_GYM_RECORD_ROLLOUTS"], os.environ["NHX_WORK_PATH"]
    assert accepted == [0, 1], f"/run was replayed: {accepted}"
    for source in (lost, lost["_nhx_collector_record"]):
        assert source["_ng_failure_record"]["delivery"] == "possibly_delivered" and "reward" not in source, source
    # The worker reuses a slot only when these match.
    for key in ("_ng_task_index", "_ng_rollout_index", "_ng_rollout_id", "reward"):
        assert completed[key] == completed["_nhx_collector_record"][key], (key, completed)


async def check_failure_reports(root):
    """Gym saves report fields set directly on a result unchecked, so the host must mark the invalid ones."""
    event = {"event_id": "a", "boundary": "agent", "failure_kind": "agent_run_error"}
    zero = {
        "_ng_failure_class": "agent_run_error",
        "_ng_failure_terminal": True,
        "_ng_failure_counts_as_zero": True,
        "response": {"output": []},
        "reward": 0.0,
    }
    success = {"response": {"output": []}, "reward": 1.0}
    cases = [
        (zero, False),
        (zero | {"_ng_failure_id": "a", "_ng_failure_events": {"a": event}}, False),
        (zero | {"_ng_failure_id": "missing"}, True),
        (zero | {"_ng_failure_id": "missing", "_ng_failure_events": {}}, True),
        (zero | {"_ng_failure_events": {"a": {"unknown": 1}}}, True),
        (zero | {"_ng_failure_events": {"a": event | {"cause_id": "missing"}}}, True),
        (success | {"_ng_failure_events": {"a": event}}, False),
        (success | {"_ng_failure_events": {"a": {"unknown": 1}}}, True),
    ]

    class ReportTransport(Transport):
        async def post(self, *, json, **kwargs):
            return Response(cases[json["_ng_task_index"]][0])

    class ReportCollector(RolloutCollectionHelper):
        def setup_server_client(self, head_server_config=None):
            return ReportTransport()

    os.environ.update(NHX_GYM_RECORD_ROLLOUTS="1", NHX_WORK_PATH=str(root))
    try:
        for index, (reply, invalid) in enumerate(cases):
            (result,) = await host._collect_rollout_results(
                [{**example(0), "_ng_task_index": index, "_ng_rollout_index": 0}],
                None,
                ReportCollector(),
                route_failures_to_sidecar=True,
            )
            record = result["_nhx_collector_record"]
            assert record.get("_ng_failure_events_omitted", False) is invalid, (reply, record)
            assert record.get("_ng_failure_counts_as_zero") is reply.get("_ng_failure_counts_as_zero"), record
    finally:
        del os.environ["NHX_GYM_RECORD_ROLLOUTS"], os.environ["NHX_WORK_PATH"]


async def main(root):
    await check_single_delivery(root / "single_delivery")
    await check_failure_reports(root / "failure_reports")
    collector = Collector()
    rows = [example(i) for i in range(len(CASES))]
    for task in collector.run_outcomes(collector.preprocess_examples(rows)):
        row, outcome = await task
        case = CASES[row["_ng_task_index"]]
        if isinstance(outcome, RolloutFailureRecord):
            expected = outcome.sidecar_failure_class
        else:
            expected = "skipped" if outcome.get("_ng_no_persist") else "completed"
        assert expected == case["class"], (case, outcome)

    results = await host._collect_rollout_results(rows, None, collector, route_failures_to_sidecar=True)
    check_records(results)
    (root / "host.json").write_text(json.dumps(results))
    await collect(root, rows, route_failures_to_sidecar=True)
    check_records(
        [
            json.loads(line)
            for name in ("rollouts", "rollouts_failures")
            for line in (root / f"{name}.jsonl").read_text().splitlines()
        ]
    )

    native = collector.preprocess_examples(
        [{"task_id": {"taskset": "native", "task_id": "one"}, "task_input": {}}],
        global_config_dict=Transport.global_config_dict,
    )
    assert host._native_task(native[0])
    (task,) = collector.run_outcomes(native)
    _, outcome = await task
    assert outcome["answer"] == "native" and "_ng_no_persist" not in outcome, outcome

    invalid = [row for row, case in zip(rows, CASES, strict=True) if case["class"] == "environment_protocol_violation"][
        :4
    ]
    omitted = [row for row, case in zip(rows, CASES, strict=True) if case["class"] == "skipped"]
    for i, (batch, options, reason) in enumerate(
        [
            (invalid, {}, "answered 3 of 3"),
            (invalid[:2], {}, "answered 2 of 2"),
            (invalid, {"environment_protocol_violation_stop_after": 0}, "None of the 4"),
            (omitted, {}, "None of the 1"),
        ]
    ):
        try:
            await collect(root / str(i), batch, route_failures_to_sidecar=True, **options)
        except IncompleteEvaluationError as error:
            assert reason in str(error), error
        else:
            raise AssertionError(f"Expected collection to stop: {reason}")
    try:
        await collect(root / "unrouted", invalid, route_failures_to_sidecar=False)
    except ValueError as error:
        assert type(error).__name__ == "InvalidRolloutResult", error
    else:
        raise AssertionError("Unrouted protocol violations must stop collection")


if __name__ == "__main__":
    with TemporaryDirectory() as tmp:
        asyncio.run(main(Path(os.environ.get("GYM_RESULTS", tmp))))
