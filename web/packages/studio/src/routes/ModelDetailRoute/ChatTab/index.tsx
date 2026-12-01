// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { toInferenceModelName } from '@nemo/common/src/utils/models';
import type { Adapter, ModelEntity } from '@nemo/sdk/generated/platform/schema';
import { Block, Stack } from '@nvidia/foundations-react-core';
import { Loading } from '@studio/components/Layouts/Loading';
import { ModelChat } from '@studio/components/ModelChat';
import { ChatUnavailable } from '@studio/components/ModelChat/ChatUnavailable';
import { ComparePlayground } from '@studio/components/ModelCompareChat/ComparePlayground';
import { useCompareModels } from '@studio/hooks/useCompareModels';
import { useModelChatAvailability } from '@studio/hooks/useModelChatAvailability';
import type { FC } from 'react';

export interface ChatTabProps {
  model: ModelEntity;
  adapter: Adapter | null;
}

/**
 * The Playground's compare view, with this model locked in as the baseline. Until it can be
 * chatted with, explains what has to be deployed instead.
 */
export const ChatTab: FC<ChatTabProps> = ({ model, adapter }) => {
  const { modelChatStatus, unavailableReason, isLoading, isAdapterUnserved } =
    useModelChatAvailability(model, { adapter });
  const { models, addModel, removeModel, setModel } = useCompareModels([
    {
      modelURN: `${model.workspace}/${model.name}`,
      adapter: adapter?.name ?? null,
      locked: true,
      promptData: model.prompt,
    },
  ]);

  if (isLoading) {
    return <Loading />;
  }

  if (isAdapterUnserved) {
    return (
      <Stack justify="center" align="center" className="w-full flex-1">
        <ChatUnavailable
          status={modelChatStatus}
          isAdapterUnserved
          deployModelRef={`${model.workspace}/${model.name}`}
        />
      </Stack>
    );
  }

  if (modelChatStatus !== 'enabled') {
    return (
      <Block className="h-full w-full">
        <ModelChat
          model={toInferenceModelName(model, adapter)}
          workspace={model.workspace}
          promptData={model.prompt}
          modelChatStatus={modelChatStatus}
          unavailableReason={unavailableReason}
          deployModelRef={`${model.workspace}/${model.name}`}
          deployModelLabel={adapter ? 'Deploy base model' : undefined}
        />
      </Block>
    );
  }

  return (
    <div className="h-full w-full">
      <ComparePlayground
        workspace={model.workspace}
        models={models}
        onRemoveModel={removeModel}
        onSetModel={setModel}
        onAddModel={addModel}
      />
    </div>
  );
};
