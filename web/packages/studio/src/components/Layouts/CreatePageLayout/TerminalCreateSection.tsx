// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  CodeSnippet,
  Flex,
  Panel,
  SegmentedControl,
  Stack,
  Text,
} from '@nvidia/foundations-react-core';
import { IconCycleAvatar } from '@studio/components/Layouts/CreatePageLayout/IconCycleAvatar';
import type { TerminalCreateSectionProps } from '@studio/components/Layouts/CreatePageLayout/types';
import { type FC, useState } from 'react';

type TerminalMode = 'agent' | 'cli';

const WRAP_CODE = '[&_code]:whitespace-pre-wrap [&_code]:break-words [&_pre]:whitespace-pre-wrap';

const isTerminalMode = (value: string): value is TerminalMode =>
  value === 'agent' || value === 'cli';

/** The monospace tag on the left of a snippet's header, saying what the snippet is for. */
const headerTag = (label: string) => (
  <Text kind="mono/md" className="mr-auto text-secondary">
    {label}
  </Text>
);

/** "Create <entity> from your terminal": a prompt for a local coding agent, or the CLI steps. */
export const TerminalCreateSection: FC<TerminalCreateSectionProps> = ({
  entity,
  cliSnippets,
  agentPrompt,
}) => {
  const [mode, setMode] = useState<TerminalMode>('agent');

  return (
    <Panel elevation="low" density="standard" slotHeading={`Create ${entity} from your terminal`}>
      <Stack gap="density-lg">
        <SegmentedControl
          size="medium"
          value={mode}
          onValueChange={(next: string) => {
            if (isTerminalMode(next)) setMode(next);
          }}
          items={[
            {
              value: 'agent',
              children: (
                <Flex align="center" gap="2">
                  <IconCycleAvatar size="small" paused={mode !== 'agent'} />
                  Use a coding agent
                </Flex>
              ),
            },
            { value: 'cli', children: 'Use the NeMo CLI' },
          ]}
        />

        {mode === 'agent' ? (
          <Stack gap="density-xs">
            <Text kind="body/regular/md" className="text-secondary">
              Paste this into your coding agent.
            </Text>
            <CodeSnippet
              language="text"
              kind="block"
              collapsible
              value={agentPrompt}
              slotActions={headerTag('Agent')}
              attributes={{ CodeSnippetCode: { className: WRAP_CODE } }}
            />
          </Stack>
        ) : (
          <Stack gap="density-lg">
            {cliSnippets.map((snippet) => (
              <Stack key={snippet.code} gap="density-xs">
                {snippet.label ? (
                  <Text kind="body/regular/md" className="text-secondary">
                    {snippet.label}
                  </Text>
                ) : null}
                <CodeSnippet
                  language="bash"
                  kind="block"
                  value={snippet.code}
                  slotActions={headerTag('Shell')}
                  attributes={{ CodeSnippetCode: { className: WRAP_CODE } }}
                />
              </Stack>
            ))}
          </Stack>
        )}
      </Stack>
    </Panel>
  );
};
