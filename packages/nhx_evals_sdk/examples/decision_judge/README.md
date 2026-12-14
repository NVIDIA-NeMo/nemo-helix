<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Judge with a decision model, and escalate unsure rows to an LLM judge

`run_decision_judge_cascade.py` routes twelve support tickets to a team with `DecisionJudgeMetric`. A decision model scores every ticket. A ticket it is unsure about is scored again by an LLM judge. Use it as a starting point when an LLM judge is too slow or too costly to run on every row.

## How it works

A decision model does not write text. You send it a state and typed questions, and it returns a typed answer with a probability for every label and a confidence. The example asks one `choice` question: which team should handle this ticket?

Setting `fallback` and `confidence_threshold` turns the metric into a cascade:

1. The decision model answers the question for every row.
2. A row whose confidence is at or above the threshold keeps that answer.
3. A row below the threshold goes to the fallback `LLMJudgeMetric`, and the fallback's score replaces the decision model's.

The fallback must be able to stand in for the decision model, so it defines a score with the same name, labels and values as the question. The example shares one `TEAMS` rubric between the two.

## Prerequisites

- An endpoint that serves the System One API for a decision model. The metric posts to `<decision-url>/systemone`.
- An OpenAI-compatible chat endpoint for the fallback judge.
- An API key for each endpoint that needs one, each in its own environment variable. `--decision-api-key-env` and `--judge-api-key-env` name those variables. Omit an option for an endpoint that needs no key, for example a local decision model. Without `--decision-api-key-env` the decision request has no `Authorization` header. Without `--judge-api-key-env` the judge request carries the SDK's placeholder bearer token, because its chat client always sends one. The OpenAI client that makes the judge request also adds any headers set in `OPENAI_CUSTOM_HEADERS`, so unset that variable if it holds credentials for another provider.

## Run

From the repository root:

```bash
export DECISION_API_KEY=<decision-endpoint-key>
export JUDGE_API_KEY=<judge-endpoint-key>
uv run python packages/nhx_evals_sdk/examples/decision_judge/run_decision_judge_cascade.py \
  --decision-url https://<decision-model-endpoint>/v1 --decision-model <decision-model-name> \
  --decision-api-key-env DECISION_API_KEY \
  --judge-url https://<chat-endpoint>/v1 --judge-model <chat-model-name> \
  --judge-api-key-env JUDGE_API_KEY
```

Each endpoint gets the key from the variable you name for it. Give the two variables names that differ by more than case, because a name that is not set is also looked up in upper case. When one provider serves both models, name the same variable for both options:

```bash
export NVIDIA_API_KEY=<key>
uv run python packages/nhx_evals_sdk/examples/decision_judge/run_decision_judge_cascade.py \
  --decision-url https://<provider>/v1 --decision-model <decision-model-name> \
  --decision-api-key-env NVIDIA_API_KEY \
  --judge-url https://<provider>/v1 --judge-model <chat-model-name> \
  --judge-api-key-env NVIDIA_API_KEY
```

`--threshold` sets the confidence below which a row escalates. The default is `0.9`.

## What to look for

The summary lists these outputs for each row:

| Output | Meaning |
| --- | --- |
| `route` | The value of the chosen team: `0` billing, `1` technical support, `2` sales |
| `route.label` | The chosen team |
| `route.confidence` | The decision model's confidence, including on rows that escalated |
| `escalated` | Whether the LLM judge scored the row |

The last line prints the escalation rate, which is the mean of `escalated`.

The first six tickets are clear and the last six mix topics or say too little. In a run on 2026-12-10 against a served Nemotron decision model, with `meta/llama-3.3-70b-instruct` as the fallback and a `0.9` threshold:

- All six clear tickets and one mixed ticket kept the decision model's answer, at a confidence of 0.92 to 0.998.
- Five tickets escalated, at a confidence of 0.62 to 0.89, for an escalation rate of 42%.
- The LLM judge changed the answer on two of those five.
- The decision model used about 180 input tokens a row. The LLM judge used about 110 tokens for each row that escalated, not counting its structured-output probes. Those run once, on the first row that escalates, so a run with no escalations makes none.

Your numbers depend on the models and the threshold. Twelve hand-written tickets show how the cascade behaves; they do not measure how accurate either judge is.

## Choose the threshold and the fallback

- A higher threshold escalates more rows. That costs more and follows the LLM judge more closely. Choose it on labeled rows from your own workload.
- The fallback is there to catch the rows the decision model gets wrong, so use the strongest judge you are willing to pay for.
- A reasoning model can spend its whole `max_tokens` on reasoning and return no answer, which raises an error. Give it a larger `max_tokens` through `inference`, or set `ignore_request_failure=True` on the fallback to mark those rows `NaN`.
