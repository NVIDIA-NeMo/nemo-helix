// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  budgetBelowMaxTokens,
  capReasoningBudget,
  sharedReasoningControls,
  type ReasoningSelectProps,
  type ReasoningSetting,
} from '@nemo/common/src/components/ReasoningSelect';
import { getPartsFromReference } from '@nemo/common/src/namedEntity';
import { getModelsGetModelQueryOptions } from '@nemo/sdk/generated/platform/models';
import { useQueries } from '@tanstack/react-query';
import { useMemo, useState } from 'react';

interface UseChatReasoningOptions {
  /** URNs of the models a request can reach; the choices offered are the ones all of them accept. */
  modelUrns: readonly string[];
  /** Clears the choice when it changes, since the options depend on the model. */
  resetKey: string;
  /** The request's max_tokens, which the reasoning budget is kept below. */
  maxTokens: number;
}

interface ChatReasoning {
  selectProps: Omit<ReasoningSelectProps, 'disabled'>;
  /** The setting to send, with its budget kept below max_tokens. */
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
  const chosen = choice.resetKey === resetKey ? choice.setting : undefined;

  const entities = useQueries({
    queries: modelUrns.map((urn) => {
      const { workspace, name } = getPartsFromReference(urn);
      return getModelsGetModelQueryOptions(workspace, name, undefined, {
        query: { enabled: Boolean(workspace && name) },
      });
    }),
  });
  const loading = entities.some((entity) => entity.isLoading);
  const sharedControls = sharedReasoningControls(
    entities.map((entity) => entity.data?.metadata?.reasoning ?? undefined)
  );
  const controls = budgetBelowMaxTokens(sharedControls, maxTokens);
  const budgetMinimum = sharedControls?.budget?.minimum ?? undefined;
  const reasoning = useMemo(
    () => capReasoningBudget(chosen, maxTokens, budgetMinimum),
    [chosen, maxTokens, budgetMinimum]
  );

  return {
    selectProps: {
      controls,
      loading,
      value: reasoning,
      onChange: (setting) => setChoice({ resetKey, setting }),
    },
    reasoning,
  };
};
