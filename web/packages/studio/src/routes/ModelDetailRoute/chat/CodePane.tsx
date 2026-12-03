// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { Banner, CodeSnippet, SegmentedControl, Stack } from '@nvidia/foundations-react-core';
import {
  buildSnippet,
  SNIPPET_LANGUAGES,
  type SnippetInput,
  type SnippetLanguage,
} from '@studio/routes/ModelDetailRoute/chat/codeSnippets';
import { useState, type FC } from 'react';

export interface CodePaneProps {
  input: SnippetInput;
  /** Set while the model can't be chatted with, so the snippet isn't read as guaranteed to work. */
  unavailableNote?: string;
}

/** The chat as code, in the CLI, Python and cURL, reflecting the current parameters. */
export const CodePane: FC<CodePaneProps> = ({ input, unavailableNote }) => {
  const [language, setLanguage] = useState<SnippetLanguage>('cli');
  const snippet = buildSnippet(language, input);
  const syntax = SNIPPET_LANGUAGES.find((item) => item.value === language)?.syntax ?? 'bash';

  return (
    <Stack gap="density-lg" className="h-full min-h-0 overflow-y-auto p-4">
      {unavailableNote && (
        <Banner kind="inline" status="warning">
          {unavailableNote}
        </Banner>
      )}
      <CodeSnippet
        value={snippet}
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
