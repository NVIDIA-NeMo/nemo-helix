// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { ParamsDropdown } from '@nemo/common/src/components/ModelSelectV2/ParamsDropdown';
import type { VirtualModel } from '@nemo/sdk/generated/platform/schema';
import { useGetVirtualModel } from '@nemo/sdk/generated/platform/virtual-models';
import { Block, Flex, Stack } from '@nvidia/foundations-react-core';
import {
  CHAT_INFERENCE_PARAM_FIELDS,
  chatParamDefaults,
  chatParamMetadataWithMaxTokens,
  mergeChatParams,
} from '@studio/components/chat/params';
import { useChatReasoning } from '@studio/components/chat/useChatReasoning';
import { ModelChat } from '@studio/components/ModelChat';
import { ROUTE_PARAMS } from '@studio/constants/routes';
import { useWorkspaceFromPath } from '@studio/hooks/useWorkspaceFromPath';
import { useRequiredPathParams } from '@studio/util/hooks/useRequiredPathParams';
import { type FC, useMemo, useState } from 'react';

const PARAM_METADATA = chatParamMetadataWithMaxTokens(4096);

const routableModels = (virtualModel: VirtualModel | undefined): string[] => {
  const models = [
    virtualModel?.default_model_entity,
    ...(virtualModel?.models ?? []).map((entry) => entry.model),
  ];
  return [...new Set(models.filter((model): model is string => Boolean(model)))];
};

export const VirtualModelChatTab: FC = () => {
  const workspace = useWorkspaceFromPath();
  const { virtualModelName } = useRequiredPathParams([ROUTE_PARAMS.virtualModelName]);

  const [inferenceParams, setInferenceParams] = useState(() => chatParamDefaults(PARAM_METADATA));
  const { data: virtualModel } = useGetVirtualModel(workspace, virtualModelName);
  const routedModels = useMemo(() => routableModels(virtualModel), [virtualModel]);
  const { selectProps: reasoningSelectProps, reasoning } = useChatReasoning({
    modelUrns: routedModels,
    resetKey: `${workspace}/${virtualModelName}`,
    maxTokens: inferenceParams.max_tokens ?? PARAM_METADATA.max_tokens.default,
  });

  return (
    <Stack className="min-h-0 flex-1">
      <Flex align="center" justify="end" className="shrink-0 border-b border-base pb-3">
        <ParamsDropdown
          inferenceParams={inferenceParams}
          onInferenceParamsChange={(next) =>
            setInferenceParams((prev) => mergeChatParams(prev, next))
          }
          fields={CHAT_INFERENCE_PARAM_FIELDS}
          fieldMetadata={PARAM_METADATA}
          reasoning={reasoningSelectProps}
        />
      </Flex>
      <Block className="h-full min-h-0 pt-4">
        <ModelChat
          key={`${workspace}/${virtualModelName}`}
          model={virtualModelName}
          workspace={workspace}
          assistantName={virtualModelName}
          promptData={{ inference_params: inferenceParams }}
          reasoning={reasoning}
        />
      </Block>
    </Stack>
  );
};
