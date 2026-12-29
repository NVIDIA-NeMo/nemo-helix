// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { Banner, CodeSnippet, SegmentedControl, Stack } from '@nvidia/foundations-react-core';
import {
  buildSnippet,
  SNIPPET_LANGUAGES,
  type SnippetInput,
  type SnippetLanguage,
} from '@studio/components/ModelChatCodePanel/codeSnippets';
import { type FC, useState } from 'react';

export interface CodePaneProps {
  input: SnippetInput;
  /** Whether the model can be chatted with now; if not, the snippet would fail. */
  isAvailable: boolean;
}

/** The chat as code, in the CLI, Python and cURL, reflecting the current parameters. */
export const CodePane: FC<CodePaneProps> = ({ input, isAvailable }) => {
  const [language, setLanguage] = useState<SnippetLanguage>('cli');
  const { syntax } = SNIPPET_LANGUAGES.find((item) => item.value === language) ?? {};

  return (
    <Stack gap="density-lg" className="h-full min-h-0 overflow-y-auto p-4">
      {!isAvailable && (
        <Banner kind="inline" status="warning">
          This model isn’t available for chat yet, so this code will fail until it is deployed.
        </Banner>
      )}
      <CodeSnippet
        value={buildSnippet(language, input)}
        language={syntax}
        kind="block"
        slotActions={
          // The snippet brings its own copy button, so the toolbar only adds the language switch.
          <SegmentedControl
            size="small"
            className="mr-auto"
            value={language}
            onValueChange={(value) => setLanguage(value as SnippetLanguage)}
            items={SNIPPET_LANGUAGES.map(({ value, label }) => ({ value, children: label }))}
          />
        }
      />
    </Stack>
  );
};
