// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { getPartsFromReference } from '@nemo/common/src/namedEntity';
import { getAgentGatewayModels, type AgentConfig } from '@nemo/common/src/utils/agents';
import {
  getProviderChatStatus,
  toInferenceModelEntityId,
  type ProviderChatStatus,
} from '@nemo/common/src/utils/models';
import { getModelsGetModelQueryKey, modelsGetModel } from '@nemo/sdk/generated/platform/models';
import type { ModelProvider } from '@nemo/sdk/generated/platform/schema';
import {
  getGetVirtualModelQueryKey,
  getVirtualModel,
} from '@nemo/sdk/generated/platform/virtual-models';
import { NOT_READY_REFETCH_MS, providerQueryOptions } from '@studio/hooks/useServedModel';
import { useQueries } from '@tanstack/react-query';
import { useMemo } from 'react';

const isNotFound = (error: unknown): boolean =>
  (error as { response?: { status?: number } } | null)?.response?.status === 404;

const queryRef = (ref: string) => {
  const { workspace, name } = getPartsFromReference(ref);
  return { workspace, name };
};

/**
 * Whether every model an agent calls exists and has a healthy provider. Only models routed through
 * the Inference Gateway can be checked; `extraRefs` adds `workspace/name` models the config names
 * some other way, such as the model bound to `${NEMO_DEFAULT_MODEL}`.
 */
export function useAgentModelsChatStatus(
  config: AgentConfig | undefined,
  extraRefs: readonly string[] = []
): ProviderChatStatus {
  // Keyed on the content so a caller's fresh array each render does not restart the queries.
  const extraKey = extraRefs.join('\n');
  const refs = useMemo(
    () => [
      ...new Set([
        ...getAgentGatewayModels(config),
        ...(extraKey ? extraKey.split('\n') : []).filter((ref) => ref.includes('/')),
      ]),
    ],
    [config, extraKey]
  );

  const virtualModels = useQueries({
    queries: refs.map((ref) => {
      const { workspace, name } = queryRef(ref);
      return {
        queryKey: getGetVirtualModelQueryKey(workspace, name),
        queryFn: () => getVirtualModel(workspace, name),
        retry: false,
      };
    }),
  });
  const entityRefs = virtualModels.flatMap(({ data }) =>
    data?.default_model_entity && !data.request_middleware?.length
      ? [data.default_model_entity]
      : []
  );

  const entities = useQueries({
    queries: entityRefs.map((ref) => {
      const { workspace, name } = queryRef(ref);
      return {
        queryKey: getModelsGetModelQueryKey(workspace, name),
        queryFn: () => modelsGetModel(workspace, name),
        retry: false,
      };
    }),
  });
  const providerRefs = [...new Set(entities.flatMap(({ data }) => data?.model_providers ?? []))];

  const entityIds = entities.flatMap(({ data }) => (data ? [toInferenceModelEntityId(data)] : []));
  const providers = useQueries({
    queries: providerRefs.map((ref) => ({
      ...providerQueryOptions(ref, entityIds),
      refetchInterval: ({ state }: { state: { data?: ModelProvider } }) =>
        state.data && getProviderChatStatus(state.data).status !== 'enabled'
          ? NOT_READY_REFETCH_MS
          : false,
    })),
  });

  const missing = refs.find((_, index) => isNotFound(virtualModels[index]?.error));
  if (missing) {
    return { status: 'disabled', reason: `Model ${missing} does not exist.` };
  }
  const statuses = entities.flatMap(({ data: entity }) => {
    if (!entity) {
      return [];
    }
    const entityId = toInferenceModelEntityId(entity);
    const referenced = (entity.model_providers ?? []).flatMap((ref) => {
      const data = providers[providerRefs.indexOf(ref)]?.data;
      return data ? [data] : [];
    });
    const serving = referenced.find((candidate) =>
      candidate.served_models?.some(({ model_entity_id }) => model_entity_id === entityId)
    );
    return (serving ? [serving] : referenced).map(getProviderChatStatus);
  });
  return (
    statuses.find(({ status }) => status === 'disabled') ??
    statuses.find(({ status }) => status === 'pending') ?? { status: 'enabled' }
  );
}
