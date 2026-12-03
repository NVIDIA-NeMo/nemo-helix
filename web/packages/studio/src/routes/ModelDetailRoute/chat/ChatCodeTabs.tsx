// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { Sliders } from '@nemo/icons/icons';
import type { Adapter, ModelEntity } from '@nemo/sdk/generated/platform/schema';
import { Button, StatusIndicator, Stack, Tabs } from '@nvidia/foundations-react-core';
import { PLATFORM_BASE_URL } from '@studio/constants/environment';
import { useModelChatAvailability } from '@studio/hooks/useModelChatAvailability';
import { ChatParamsPanel } from '@studio/routes/ModelDetailRoute/chat/ChatParamsPanel';
import { useChatSettings } from '@studio/routes/ModelDetailRoute/chat/chatSettings';
import { CodePane } from '@studio/routes/ModelDetailRoute/chat/CodePane';
import { ModelChatPane } from '@studio/routes/ModelDetailRoute/ChatPane';
import { useState, type FC } from 'react';

type PlaygroundTab = 'chat' | 'code';

export interface ChatCodeTabsProps {
  model: ModelEntity;
  adapter: Adapter | null;
}

const TABS: { value: PlaygroundTab; label: string }[] = [
  { value: 'chat', label: 'Chat' },
  { value: 'code', label: 'Code' },
];

/**
 * The gut-check surface: chat with the model, or the same chat as code. Parameters apply to
 * both, so the button sits beside the tabs. Both panes stay mounted so a thread survives
 * a look at the code.
 */
export const ChatCodeTabs: FC<ChatCodeTabsProps> = ({ model, adapter }) => {
  const [tab, setTab] = useState<PlaygroundTab>('chat');
  const [paramsOpen, setParamsOpen] = useState(false);
  const availability = useModelChatAvailability(model, { adapter });
  const chatSettings = useChatSettings(model, adapter);
  const { settings, defaults } = chatSettings;

  const unavailableNote =
    !availability.isLoading && availability.modelChatStatus !== 'enabled'
      ? 'This model isn’t available for chat yet, so this code will fail until it is deployed.'
      : undefined;

  return (
    <Stack className="h-full min-h-0 w-full" gap="0">
      <div className="shrink-0 border-b border-base px-4 pt-2">
        <Tabs
          kind="primary"
          value={tab}
          onValueChange={(value) => setTab(value as PlaygroundTab)}
          items={TABS.map(({ value, label }) => ({ value, children: label }))}
          slotEnd={
            <Button
              kind="tertiary"
              size="small"
              className="relative ml-auto"
              onClick={() => setParamsOpen(true)}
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
        <ModelChatPane
          model={model}
          adapter={adapter}
          availability={availability}
          settings={settings}
        />
      </div>
      <div className="min-h-0 flex-1" hidden={tab !== 'code'}>
        <CodePane
          input={{
            model,
            adapter,
            settings,
            defaults,
            baseUrl: PLATFORM_BASE_URL || window.location.origin,
          }}
          unavailableNote={unavailableNote}
        />
      </div>
      <ChatParamsPanel
        open={paramsOpen}
        onOpenChange={setParamsOpen}
        chatSettings={chatSettings}
        savedPrompt={model.prompt}
      />
    </Stack>
  );
};
