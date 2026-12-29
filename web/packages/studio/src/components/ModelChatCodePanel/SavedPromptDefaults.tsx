// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { KVPair } from '@nemo/common/src/components/KVPair';
import type { PromptData } from '@nemo/sdk/generated/platform/schema';
import { CodeSnippet, Divider, Stack, Text } from '@nvidia/foundations-react-core';
import type { FC } from 'react';

export interface SavedPromptDefaultsProps {
  prompt: PromptData | undefined;
}

/**
 * What the model saves beyond the editable settings: shown, not editable, and not sent.
 * Temperature and max tokens are left out, since the panel above edits them.
 */
export const SavedPromptDefaults: FC<SavedPromptDefaultsProps> = ({ prompt }) => {
  const params = prompt?.inference_params;
  const stopSequences = params?.stop?.join(', ');
  const rows = [
    ...(params?.top_p != null ? [{ label: 'Top P', value: String(params.top_p) }] : []),
    ...(stopSequences ? [{ label: 'Stop Sequences', value: stopSequences }] : []),
  ];
  const fewShot = prompt?.icl_few_shot_examples;

  if (!fewShot && rows.length === 0) {
    return null;
  }

  return (
    <Stack gap="density-md">
      <Divider />
      <Text kind="label/bold/md">Saved defaults</Text>
      {rows.map((row) => (
        <KVPair
          key={row.label}
          label={row.label}
          value={row.value}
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
