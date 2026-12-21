// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  budgetBelowMaxTokens,
  offeredReasoning,
  reasoningChoices,
  type ReasoningSelectProps,
  type ReasoningSetting,
} from '@nemo/common/src/components/ReasoningSelect';
import { getPartsFromReference } from '@nemo/common/src/namedEntity';
import { getModelsGetModelQueryOptions } from '@nemo/sdk/generated/platform/models';
import type { ModelEntity } from '@nemo/sdk/generated/platform/schema';
import { useQueries, type UseQueryResult } from '@tanstack/react-query';
import { useMemo, useState } from 'react';

const combineReasoning = (results: UseQueryResult<ModelEntity>[]) => ({
  controlsPerModel: results.map((result) => result.data?.metadata?.reasoning ?? undefined),
  loading: results.some((result) => result.isLoading),
});

interface UseChatReasoningOptions {
  modelUrns: readonly string[];
  resetKey: string;
  maxTokens: number;
}

interface ChatReasoning {
  selectProps: Omit<ReasoningSelectProps, 'disabled'>;
  reasoning?: ReasoningSetting;
}

export const useChatReasoning = ({
  modelUrns,
  resetKey,
  maxTokens,
}: UseChatReasoningOptions): ChatReasoning => {
  const [choice, setChoice] = useState<{ resetKey: string; setting?: ReasoningSetting }>({
    resetKey,
  });
  if (choice.resetKey !== resetKey) {
    setChoice({ resetKey });
  }
  const chosen = choice.resetKey === resetKey ? choice.setting : undefined;

  const { controlsPerModel, loading } = useQueries({
    queries: modelUrns.map((urn) => {
      const { workspace, name } = getPartsFromReference(urn);
      return getModelsGetModelQueryOptions(workspace, name, undefined, {
        query: { enabled: Boolean(workspace && name) },
      });
    }),
    combine: combineReasoning,
  });
  const sharedChoices = useMemo(() => reasoningChoices(controlsPerModel), [controlsPerModel]);
  const choices = useMemo(
    () => budgetBelowMaxTokens(sharedChoices, maxTokens),
    [sharedChoices, maxTokens]
  );
  const reasoning = useMemo(() => offeredReasoning(chosen, choices), [chosen, choices]);
  const selectProps = useMemo(
    () => ({
      choices,
      loading,
      value: reasoning ? chosen : undefined,
      onChange: (setting?: ReasoningSetting) => setChoice({ resetKey, setting }),
    }),
    [choices, chosen, loading, reasoning, resetKey]
  );

  return { selectProps, reasoning };
};
