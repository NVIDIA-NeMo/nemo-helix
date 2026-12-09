<!-- SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# ng_trajectory_otlp

Converts NeMo-Gym rollout records into OTLP spans.

Gym writes one JSONL record per rollout: an OpenAI Responses API request/response pair plus the
reward and the indices that join it back to the input dataset. The converter emits an AGENT span for the rollout, LLM spans for the model calls, and a TOOL
span per function call. When a call ID uniquely matches a Gym tool observation, the TOOL span
carries its recorded timestamps. The root span includes the measured tool and model intervals.

```python
from nhx_evals_sdk.ng_trajectory_otlp import rollout_to_resource_spans

# A record is one line of the rollouts JSONL Gym wrote; this is the smallest one that converts.
record = {"response": {"output_text": "Answer."}}
resource_spans = rollout_to_resource_spans(record, run_id="run-1", rollout_id="task-1:0", task_id="task-1")
```

It returns generated `ResourceSpans` messages.

```python
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

request = ExportTraceServiceRequest(resource_spans=resource_spans)
```

The Gym runtime renders the message to JSON only to store it, because an `EvidenceDescriptor` holds
JSON; `OTLPTraceHandle` parses it straight back.

## Keep it liftable

It lives here because the Gym runtime is its only caller, not because it belongs to this SDK. It
imports nothing from the rest of `nhx_evals_sdk` and depends only on `opentelemetry-proto`, so
it can be extracted into its own distribution the day a producer outside the evaluator wants it. Its
tests import only this subpackage, which is what keeps that honest. Adding an SDK import here would
quietly take it away.

`run_id` and `rollout_id` are load-bearing. Span ids are derived from their structural pair so that converting a record twice yields
the same ids and a re-publish replaces spans rather than duplicating them — which means two rollouts
sharing both ids collide, and a consumer keyed on span identity keeps only the last. A task id is not
enough: one task can be attempted repeatedly, and Gym does not always record which attempt a record
belongs to.

## What it does not do

* **Invent timings.** A tool span without a uniquely matched observation has no start time. A consumer that needs one
  supplies it (the evaluator's publish path fills in the run's start time).
* **Reconstruct concurrency.** One rollout is one linear exchange as recorded; parallel tool calls
  are not distinguishable in the source.
* **Report usage Gym did not state.** Absent token counts stay absent rather than becoming zero.

Independent executions must use distinct run IDs. Publication preserves retained OTLP IDs.
