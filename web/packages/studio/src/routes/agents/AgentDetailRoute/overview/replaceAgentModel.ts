// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { AgentConfig } from '@nemo/common/src/utils/agents';
import type { UpdateAgentRequestConfig } from '@nemo/sdk/generated/agents/schema/UpdateAgentRequestConfig';

const patchMatching = <T>(
  entries: Record<string, T> | undefined,
  matches: (entry: T) => boolean,
  patch: object
) =>
  Object.fromEntries(
    Object.entries(entries ?? {})
      .filter(([, entry]) => matches(entry))
      .map(([key]) => [key, patch])
  );

export const replaceAgentModel = (
  config: AgentConfig | undefined,
  from: string,
  to: string
): UpdateAgentRequestConfig => {
  const patch = {
    llms: patchMatching(config?.llms, (llm) => llm.model_name === from, { model_name: to }),
    models: patchMatching(config?.models, (model) => model?.model === from, { model: to }),
    harnesses: patchMatching(config?.harnesses, (harness) => harness?.model?.model === from, {
      model: { model: to },
    }),
  };
  return Object.fromEntries(
    Object.entries(patch).filter(([, entries]) => Object.keys(entries).length > 0)
  );
};
