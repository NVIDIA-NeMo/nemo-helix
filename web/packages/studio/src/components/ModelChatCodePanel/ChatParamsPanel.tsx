// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { InferenceParameters } from '@nemo/common/src/components/ModelSelectV2/InferenceParameters';
import type { PromptData } from '@nemo/sdk/generated/platform/schema';
import { Button, Flex, SidePanel, Stack, Text, TextArea } from '@nvidia/foundations-react-core';
import {
  CHAT_INFERENCE_PARAM_FIELDS,
  CHAT_INFERENCE_PARAM_METADATA,
  mergeChatParams,
} from '@studio/components/chat/params';
import type { ChatSettingsState } from '@studio/components/ModelChatCodePanel/chatSettings';
import { SavedPromptDefaults } from '@studio/components/ModelChatCodePanel/SavedPromptDefaults';
import type { FC } from 'react';

export interface ChatParamsPanelProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  chatSettings: ChatSettingsState;
  /** The prompt saved on the model, shown read-only beneath the editable settings. */
  savedPrompt?: PromptData;
}

/** Sampling params and the system prompt for this chat. They last as long as the chat. */
export const ChatParamsPanel: FC<ChatParamsPanelProps> = ({
  open,
  onOpenChange,
  chatSettings,
  savedPrompt,
}) => {
  const { settings, isModified, setSettings, reset } = chatSettings;

  return (
    <SidePanel
      open={open}
      onOpenChange={onOpenChange}
      side="right"
      bordered
      // Modal, like Studio's other footed side panels: otherwise page-level fixed elements,
      // such as the header's user menu, draw over it.
      modal
      className="w-[360px]"
      slotHeading={<Text kind="label/bold/lg">Parameters</Text>}
      slotFooter={
        <Flex justify="between" align="center" className="w-full">
          <Text kind="body/regular/sm" className="text-secondary">
            Applies to this chat only.
          </Text>
          <Button kind="secondary" size="small" disabled={!isModified} onClick={reset}>
            Reset
          </Button>
        </Flex>
      }
    >
      <Stack gap="density-xl" className="w-full">
        <InferenceParameters
          value={settings.params}
          onChange={(next) =>
            setSettings({ ...settings, params: mergeChatParams(settings.params, next) })
          }
          fields={CHAT_INFERENCE_PARAM_FIELDS}
          fieldMetadata={CHAT_INFERENCE_PARAM_METADATA}
        />
        <Stack gap="density-xs">
          <Text kind="label/regular/sm" className="text-secondary">
            System Prompt
          </Text>
          <TextArea
            value={settings.systemPrompt}
            onValueChange={(systemPrompt) => setSettings({ ...settings, systemPrompt })}
            rows={8}
            attributes={{ TextAreaElement: { 'aria-label': 'System prompt' } }}
          />
        </Stack>
        <SavedPromptDefaults prompt={savedPrompt} />
      </Stack>
    </SidePanel>
  );
};
