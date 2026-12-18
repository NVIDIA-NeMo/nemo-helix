// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { KVPair } from '@nemo/common/src/components/KVPair';
import type { PromptData } from '@nemo/sdk/generated/platform/schema';
import { CodeSnippet, Divider, Stack, Text } from '@nvidia/foundations-react-core';
import { getInferenceDefaultFields } from '@studio/routes/ModelDetailRoute/DetailsTab/fields';
import { fieldsToRows } from '@studio/routes/ModelDetailRoute/DetailsTab/layout/rows';
import type { FC } from 'react';

export interface SavedPromptDefaultsProps {
  prompt: PromptData | undefined;
}

/** Fields the chat starts from on its own, so only the rest are listed here. */
const EDITABLE_FIELDS = new Set(['Temperature', 'Max Tokens']);

/** What the model saves beyond the editable settings: shown, not editable, and not sent. */
export const SavedPromptDefaults: FC<SavedPromptDefaultsProps> = ({ prompt }) => {
  const rows = fieldsToRows(
    getInferenceDefaultFields(prompt?.inference_params).filter(
      (field) => !EDITABLE_FIELDS.has(field.label)
    )
  );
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
