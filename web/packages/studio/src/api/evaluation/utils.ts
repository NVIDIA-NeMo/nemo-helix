// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { asNonEmptyString } from '@nemo/common/src/utils/asString';
import type { HelixJobResponse } from '@nemo/sdk/generated/platform/schema';
import { agentNameForTarget } from '@studio/api/evaluation/agentTarget';
import { type EvalRunOutcome, evalRunOutcomeOf } from '@studio/api/evaluation/runOutcome';
import {
  getAgentEvaluationDetailRoute,
  getEvaluationResultDetailsRoute,
} from '@studio/routes/utils';
import { asRecord } from '@studio/util/guards';

export type EvalJobKind = 'task' | 'dataset';

export interface EvalJobRow {
  id: string;
  name: string;
  status?: string;
  created_at?: string;
  updated_at?: string;
  kind: EvalJobKind;
  agentName: string | null;
  configLabel: string | null;
  /** Intake Evaluation the run publishes to, when it asked to. The join key between a job and its
   *  published results — absent for a run submitted without `publication.intake`. */
  evaluationName: string | null;
  /** The evaluator's run rollup from the job's status details; null for jobs that predate it. */
  outcome: EvalRunOutcome | null;
  /** Input plus output tokens the job reports spending, when it reports any. */
  totalTokens?: number;
}

const jobTotalTokens = (job: HelixJobResponse): number | undefined => {
  const details = asRecord(job.status_details);
  const counts = [details?.input_tokens, details?.output_tokens].filter(
    (count): count is number => typeof count === 'number' && Number.isFinite(count)
  );
  return counts.length > 0 ? counts.reduce((sum, count) => sum + count, 0) : undefined;
};

const specOf = (job: HelixJobResponse): Record<string, unknown> => job.spec ?? {};

export const evalJobKind = (job: HelixJobResponse): EvalJobKind =>
  specOf(job).dataset !== undefined ? 'dataset' : 'task';

const publishedAgentName = (job: HelixJobResponse): string | undefined => {
  const intake = asRecord(asRecord(specOf(job).publication)?.intake);
  const name = asNonEmptyString(intake?.agent_name);
  const prefix = `${job.workspace}/`;
  return name?.startsWith(prefix) ? name.slice(prefix.length) : name;
};

/** The agent a job's results publish under: an explicit ``publication.intake.agent_name`` first,
 *  as the evaluator itself prefers it, else the registered agent its target names. */
export const targetNameForEvalJob = (job: HelixJobResponse): string | null =>
  publishedAgentName(job) ?? agentNameForTarget(specOf(job).target, job.workspace);

export const evalJobConfigLabel = (job: HelixJobResponse): string | null => {
  const spec = specOf(job);
  if (evalJobKind(job) === 'dataset') {
    const dataset = asNonEmptyString(spec.dataset);
    if (!dataset) {
      return null;
    }
    const [filesetRef] = dataset.split('#');
    return filesetRef.split('/').pop() || filesetRef;
  }
  return asNonEmptyString(asRecord(spec.benchmark)?.eval_config_fileset) ?? null;
};

export const evalJobDetailRoute = (workspace: string, row: EvalJobRow): string =>
  row.kind === 'dataset'
    ? getEvaluationResultDetailsRoute(workspace, row.name)
    : getAgentEvaluationDetailRoute(workspace, row.name);

/** Metadata key the evaluator stamps the run's wall-clock seconds under, at publish time. */
export const EVAL_DURATION_METADATA_KEY = 'eval_duration_sec';

/** How long the published run took, in milliseconds, or undefined when it was never recorded.
 *  Metadata values are strings server-side, so a non-numeric one reads the same as an absent one. */
export const evalDurationMs = (metadata?: Record<string, string> | null): number | undefined => {
  const raw = metadata?.[EVAL_DURATION_METADATA_KEY];
  // Metadata is free-form and hand-editable, so treat anything that is not a non-negative number as
  // absent. `Number('')` is 0, which would otherwise render as a confident "0ms".
  if (raw == null || raw.trim() === '') {
    return undefined;
  }
  const seconds = Number(raw);
  return Number.isFinite(seconds) && seconds >= 0 ? seconds * 1000 : undefined;
};

/** The Evaluation a spec's `publication.intake` names. Specs stored before `evaluation_id` was
 *  renamed to `evaluation_name` still carry the old key, so both are read. */
export const intakeEvaluationName = (intake: unknown): string | undefined => {
  const record = asRecord(intake);
  return asNonEmptyString(record?.evaluation_name) ?? asNonEmptyString(record?.evaluation_id);
};

export const publishedEvaluationName = (job: HelixJobResponse): string | null =>
  intakeEvaluationName(asRecord(specOf(job).publication)?.intake) ?? null;

export const toEvalJobRow = (job: HelixJobResponse): EvalJobRow => ({
  id: job.id || job.name,
  name: job.name,
  status: job.status,
  created_at: job.created_at,
  updated_at: job.updated_at,
  kind: evalJobKind(job),
  agentName: targetNameForEvalJob(job),
  configLabel: evalJobConfigLabel(job),
  evaluationName: publishedEvaluationName(job),
  outcome: evalRunOutcomeOf(job.status_details),
  totalTokens: jobTotalTokens(job),
});

/** Task result shape with metrics and scores for evaluation results. */
interface EvaluationResultTasks {
  [taskName: string]: {
    metrics?: Record<string, { scores?: Record<string, { value?: unknown }> }>;
  };
}

interface MetricWithScore {
  task: string;
  metric: string;
  key: string;
  value: string;
}

export const getMetricsAsList = (tasks?: EvaluationResultTasks): MetricWithScore[] => {
  const metricsAsList: MetricWithScore[] = [];

  if (!tasks) {
    return metricsAsList;
  }

  for (const [taskName, task] of Object.entries(tasks)) {
    const t = task as EvaluationResultTasks[string];
    if (!t?.metrics) {
      continue;
    }

    for (const [metricName, metricValue] of Object.entries(t.metrics)) {
      const mv = metricValue as { scores?: Record<string, { value?: unknown }> };
      if (!mv?.scores) {
        continue;
      }

      for (const [key, valueObj] of Object.entries(mv.scores)) {
        const vo = valueObj as { value?: unknown };
        if (vo?.value == null) {
          continue;
        }

        metricsAsList.push({
          task: taskName,
          metric: metricName,
          key,
          value: String(vo.value).substring(0, 5),
        });
      }
    }
  }

  return metricsAsList;
};
