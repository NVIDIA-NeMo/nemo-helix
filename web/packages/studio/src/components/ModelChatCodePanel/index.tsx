// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { Sliders } from '@nemo/icons/icons';
import type { Adapter, ModelEntity } from '@nemo/sdk/generated/platform/schema';
import { trimTrailingSlashes } from '@nemo/sdk/src/utils/url';
import { Button, StatusIndicator, Stack, Tabs } from '@nvidia/foundations-react-core';
import { ChatPane } from '@studio/components/ModelChatCodePanel/ChatPane';
import { ChatParamsPanel } from '@studio/components/ModelChatCodePanel/ChatParamsPanel';
import { useChatSettings } from '@studio/components/ModelChatCodePanel/chatSettings';
import { CodePane } from '@studio/components/ModelChatCodePanel/CodePane';
import { PLATFORM_BASE_URL } from '@studio/constants/environment';
import { useModelChatAvailability } from '@studio/hooks/useModelChatAvailability';
import { type FC, useState } from 'react';

type ChatCodeTab = 'chat' | 'code';

const TAB_ITEMS: { value: ChatCodeTab; children: string }[] = [
  { value: 'chat', children: 'Chat' },
  { value: 'code', children: 'Code' },
];

export interface ModelChatCodePanelProps {
  model: ModelEntity;
  /** Chat with this adapter of `model`, served on the model's deployment. */
  adapter?: Adapter | null;
}

/**
 * Chat with the model, or the same request as code. Parameters apply to both, so their button
 * sits beside the tabs. Both panes stay mounted so the thread survives a look at the code.
 * Key it by model and adapter to start over.
 */
export const ModelChatCodePanel: FC<ModelChatCodePanelProps> = ({ model, adapter = null }) => {
  const [tab, setTab] = useState<ChatCodeTab>('chat');
  const [isParamsOpen, setIsParamsOpen] = useState(false);
  const availability = useModelChatAvailability(model, { adapter });
  const chatSettings = useChatSettings(model);

  return (
    <Stack className="h-full min-h-0 w-full" gap="0">
      <div className="shrink-0 border-b border-base px-4 pt-2">
        <Tabs
          kind="primary"
          value={tab}
          onValueChange={(value) => setTab(value as ChatCodeTab)}
          items={TAB_ITEMS}
          slotEnd={
            <Button
              kind="tertiary"
              size="small"
              className="relative ml-auto"
              onClick={() => setIsParamsOpen(true)}
            >
              <Sliders size="16" />
              Parameters
              {chatSettings.isModified && (
                <StatusIndicator
                  size="medium"
                  color="blue"
                  aria-label="Parameters changed"
                  className="absolute right-0 top-0"
                />
              )}
            </Button>
          }
        />
      </div>
      <div className="min-h-0 flex-1" hidden={tab !== 'chat'}>
        <ChatPane
          model={model}
          adapter={adapter}
          availability={availability}
          settings={chatSettings.settings}
        />
      </div>
      <div className="min-h-0 flex-1" hidden={tab !== 'code'}>
        <CodePane
          input={{
            model,
            adapter,
            settings: chatSettings.settings,
            baseUrl: trimTrailingSlashes(PLATFORM_BASE_URL),
          }}
          isAvailable={availability.isLoading || availability.modelChatStatus === 'enabled'}
        />
      </div>
      <ChatParamsPanel
        open={isParamsOpen}
        onOpenChange={setIsParamsOpen}
        chatSettings={chatSettings}
        savedPrompt={model.prompt}
      />
    </Stack>
  );
};
