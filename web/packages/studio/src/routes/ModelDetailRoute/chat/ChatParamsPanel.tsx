// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { KVPair } from '@nemo/common/src/components/KVPair';
import { InferenceParameters } from '@nemo/common/src/components/ModelSelectV2/InferenceParameters';
import type { PromptData } from '@nemo/sdk/generated/platform/schema';
import {
  Button,
  CodeSnippet,
  Divider,
  Flex,
  SidePanel,
  Stack,
  Text,
  TextArea,
} from '@nvidia/foundations-react-core';
import {
  CHAT_INFERENCE_PARAM_FIELDS,
  CHAT_INFERENCE_PARAM_METADATA,
  mergeChatParams,
} from '@studio/components/chat/params';
import type { UseChatSettingsResult } from '@studio/routes/ModelDetailRoute/chat/chatSettings';
import {
  getInferenceDefaultFields,
  hasDetailValue,
} from '@studio/routes/ModelDetailRoute/DetailsTab/fields';
import type { FC } from 'react';

export interface ChatParamsPanelProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  chatSettings: UseChatSettingsResult;
  /** The prompt saved on the model, shown read-only beneath the editable settings. */
  savedPrompt?: PromptData;
}

/** Sampling params and the system prompt for this chat. They last for the session, never saved. */
/** What the model saves beyond the editable settings. Shown, not editable, and not all of it is sent. */
const SavedDefaults: FC<{ prompt?: PromptData }> = ({ prompt }) => {
  const fields = getInferenceDefaultFields(prompt?.inference_params).filter(
    (field) => ['Top P', 'Stop Sequences'].includes(field.label) && hasDetailValue(field.value)
  );
  const fewShot = prompt?.icl_few_shot_examples;
  if (!fewShot && fields.length === 0) return null;
  return (
    <Stack gap="density-md">
      <Divider />
      <Text kind="label/bold/md">Saved defaults</Text>
      {fields.map((field) => (
        <KVPair
          key={field.label}
          label={field.label}
          value={String(field.value)}
          size="narrow"
          orientation="horizontal"
        />
      ))}
      {fewShot && (
        <Stack gap="density-xs">
          <Text kind="label/regular/sm" className="text-secondary">
            Few-shot Examples
          </Text>
          <CodeSnippet value={fewShot} language="text" kind="block" copyButton="inline" rows={6} />
        </Stack>
      )}
      <Text kind="body/regular/sm" className="text-secondary">
        Saved on the model and read-only here. This chat sends only the system prompt, temperature
        and max tokens.
      </Text>
    </Stack>
  );
};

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
        <SavedDefaults prompt={savedPrompt} />
      </Stack>
    </SidePanel>
  );
};
