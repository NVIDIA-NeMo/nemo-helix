// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { isConflictError, isNotFoundError } from '@nemo/common/src/api/common/utils';
import { toValidEntityName } from '@nemo/common/src/utils/entityName';
import { createExperiment, getExperiment } from '@nemo/sdk/generated/platform/experiments';
import type { ExperimentResponse } from '@nemo/sdk/generated/platform/schema';
import { bareName } from '@studio/components/evaluation/submitEvaluationJob';

export const DEFAULT_EXPERIMENT_AGENT_KEY = 'studio_default_for_agent';

export const defaultExperimentName = (agent: string): string =>
  toValidEntityName(`${bareName(agent)}-experiment`, 'agent-experiment');

export const isDefaultExperiment = (experiment: Pick<ExperimentResponse, 'metadata'>): boolean =>
  !!experiment.metadata?.[DEFAULT_EXPERIMENT_AGENT_KEY];

const ownsDefault = (experiment: ExperimentResponse, agent: string): boolean =>
  experiment.metadata?.[DEFAULT_EXPERIMENT_AGENT_KEY] === bareName(agent);

const findOrCreateDefault = async (
  workspace: string,
  agent: string,
  name: string,
  signal?: AbortSignal
): Promise<ExperimentResponse | undefined> => {
  try {
    const existing = await getExperiment(workspace, name, signal);
    return ownsDefault(existing, agent) ? existing : undefined;
  } catch (err) {
    if (!isNotFoundError(err)) {
      throw err;
    }
  }
  try {
    return await createExperiment(
      workspace,
      {
        name,
        description: `Runs of ${bareName(agent)}`,
        type: 'agent',
        metadata: { [DEFAULT_EXPERIMENT_AGENT_KEY]: bareName(agent) },
      },
      signal
    );
  } catch (err) {
    if (!isConflictError(err)) {
      throw err;
    }
    const winner = await getExperiment(workspace, name, signal);
    return ownsDefault(winner, agent) ? winner : undefined;
  }
};

export const ensureDefaultExperiment = async (
  workspace: string,
  agent: string,
  signal?: AbortSignal
): Promise<ExperimentResponse> => {
  const base = defaultExperimentName(agent);
  for (const name of [base, toValidEntityName(`${base}-default`, 'agent-experiment-default')]) {
    const experiment = await findOrCreateDefault(workspace, agent, name, signal);
    if (experiment) {
      return experiment;
    }
  }
  throw new Error(`Could not resolve a default experiment for ${bareName(agent)}`);
};
