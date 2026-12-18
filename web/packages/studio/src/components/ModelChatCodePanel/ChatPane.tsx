// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { toInferenceModelName } from '@nemo/common/src/utils/models';
import type { Adapter, ModelEntity } from '@nemo/sdk/generated/platform/schema';
import { Block } from '@nvidia/foundations-react-core';
import { Loading } from '@studio/components/Layouts/Loading';
import { ModelChat } from '@studio/components/ModelChat';
import type { ChatSettings } from '@studio/components/ModelChatCodePanel/chatSettings';
import type { ModelChatAvailability } from '@studio/hooks/useModelChatAvailability';
import type { FC } from 'react';

export interface ChatPaneProps {
  model: ModelEntity;
  adapter: Adapter | null;
  availability: ModelChatAvailability;
  settings: ChatSettings;
}

const ADAPTER_UNSERVED_STATE = {
  slotHeading: 'Adapter is not currently served',
  slotSubheading:
    'No provider lists this adapter among its served models, so it cannot be chatted with yet. It becomes available once the deployment serving its base model has loaded the adapter.',
};

/**
 * One chat thread with the model or adapter. While it can't be chatted with, the thread stays
 * mounted, disabled, and explains why. Changing the settings does not clear the thread.
 */
export const ChatPane: FC<ChatPaneProps> = ({ model, adapter, availability, settings }) => {
  const { modelChatStatus, unavailableReason, isLoading, isAdapterUnserved } = availability;

  if (isLoading) {
    return <Loading />;
  }

  return (
    <Block className="h-full min-h-0" padding="4">
      <ModelChat
        // An adapter goes on the wire as the composite the gateway resolves, never its bare name.
        model={toInferenceModelName(model, adapter)}
        workspace={model.workspace}
        disabled={isAdapterUnserved || undefined}
        modelChatStatus={modelChatStatus}
        unavailableReason={unavailableReason}
        deployModelRef={`${model.workspace}/${model.name}`}
        deployModelLabel={adapter ? 'Deploy base model' : undefined}
        emptyState={isAdapterUnserved ? ADAPTER_UNSERVED_STATE : undefined}
        promptData={{
          ...model.prompt,
          system_prompt: settings.systemPrompt || undefined,
          inference_params: settings.params,
        }}
      />
    </Block>
  );
};
