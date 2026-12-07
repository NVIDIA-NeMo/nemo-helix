// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  getSubtleToolGroupActions,
  groupRepeatedSubtleToolActions,
} from '@nemo/common/src/components/AssistantChat/toolCall/helpers';
import { RepeatedToolCallsStep } from '@nemo/common/src/components/AssistantChat/work/RepeatedToolCallsStep';
import { ToolCallStep } from '@nemo/common/src/components/AssistantChat/work/ToolCallStep';
import { ToastProvider } from '@nemo/common/src/providers/toast/ToastProvider';
import { Stack, Text, TooltipProvider } from '@nvidia/foundations-react-core';
import type { Meta, StoryObj } from '@storybook/react';
import type { ComponentProps } from 'react';

type ToolCallStepProps = ComponentProps<typeof ToolCallStep>;

const meta = {
  component: ToolCallStep,
  title: 'UI/AssistantChat/ToolCallStep',
  decorators: [
    (Story) => (
      <ToastProvider>
        <TooltipProvider>
          <div className="max-w-[560px]">
            <Story />
          </div>
        </TooltipProvider>
      </ToastProvider>
    ),
  ],
  args: {
    toolName: 'mcp__browser__web_search',
    args: { query: 'kaizen ui collapsible' },
    result: { results: 3 },
  },
} satisfies Meta<typeof ToolCallStep>;

export default meta;
type Story = StoryObj<typeof meta>;

/** Labels each step with the tool name it was called with, so the matched step reads against it. */
const LabeledSteps = ({ steps }: { readonly steps: readonly ToolCallStepProps[] }) => (
  <Stack gap="density-lg">
    {steps.map((step) => (
      <Stack key={step.toolName} gap="density-xs">
        <Text kind="mono/sm" className="text-subtle">
          {step.toolName}
        </Text>
        <ToolCallStep {...step} />
      </Stack>
    ))}
  </Stack>
);

const NAMING_VARIANTS: readonly ToolCallStepProps[] = [
  { toolName: 'WebSearch', args: { query: 'kaizen ui' } },
  { toolName: 'web_search', args: { query: 'kaizen ui' } },
  { toolName: 'search-web', args: { query: 'kaizen ui' } },
  { toolName: 'mcp__browser__web_search', args: { query: 'kaizen ui' } },
  { toolName: 'read_file', args: { path: 'web/packages/studio/src/App.tsx' } },
  { toolName: 'mcp__filesystem__read_file', args: { path: 'README.md' } },
  { toolName: 'list_directory', args: { path: 'web/packages' } },
  { toolName: 'run_command', args: { command: 'ls -la' } },
  { toolName: 'fetch_url', args: { url: 'https://docs.nvidia.com' } },
];

/** Edit any field in Controls, such as `toolName`, to see which step a name matches. */
export const Playground: Story = {};

/** Naming styles, MCP prefixes, and aliases that match a built-in tool's step. */
export const NamingVariants: Story = {
  render: () => <LabeledSteps steps={NAMING_VARIANTS} />,
};

export const RunningNamingVariants: Story = {
  render: () => (
    <LabeledSteps steps={NAMING_VARIANTS.map((step) => ({ ...step, running: true }))} />
  ),
};

/** Aliased write and edit tools render as file changes; a failed write keeps its error. */
export const AliasedFileChanges: Story = {
  render: () => (
    <LabeledSteps
      steps={[
        {
          toolName: 'mcp__filesystem__write_file',
          args: { path: 'notes/todo.md', content: '- Review tool steps\n- Ship it\n' },
        },
        {
          toolName: 'edit_file',
          args: {
            file_path: 'src/config.ts',
            old_string: 'const retries = 1;\n',
            new_string: 'const retries = 3;\nconst backoffMs = 500;\n',
          },
        },
        {
          toolName: 'write_file',
          args: { path: 'notes/todo.md', content: 'Pick up milk' },
          isError: true,
          result: 'EACCES: permission denied',
        },
      ]}
    />
  ),
};

const EDIT_STEPS: readonly ToolCallStepProps[] = [
  {
    toolName: 'Edit',
    defaultOpen: true,
    args: {
      file_path: 'src/config.ts',
      old_string: 'const retries = 1;\n',
      new_string: 'const retries = 3;\nconst backoffMs = 500;\n',
    },
  },
  {
    toolName: 'MultiEdit',
    defaultOpen: true,
    args: {
      file_path: 'src/limits.ts',
      edits: [
        { old_string: 'const max = 10;', new_string: 'const max = 20;' },
        { old_string: 'const min = 1;', new_string: 'const min = 0;' },
      ],
    },
  },
];

/**
 * An Edit shows what it replaced and what it put there as a side-by-side diff; a MultiEdit shows
 * one numbered diff per edit. The wide container matches the full-page assistant thread.
 */
export const EditBeforeAfter: Story = {
  render: () => (
    <div className="w-[680px]">
      <LabeledSteps steps={EDIT_STEPS} />
    </div>
  ),
};

/** Below the container's `@xl` width the panels stack, as in the compact assistant chat. */
export const EditBeforeAfterNarrow: Story = {
  render: () => (
    <div className="w-[360px]">
      <LabeledSteps steps={EDIT_STEPS} />
    </div>
  ),
};

const LONG_FUNCTION_BEFORE = [
  'export const formatDuration = (ms: number): string => {',
  '  const seconds = Math.floor(ms / 1000);',
  '  const minutes = Math.floor(seconds / 60);',
  '  const hours = Math.floor(minutes / 60);',
  '  const days = Math.floor(hours / 24);',
  '  const label = `${seconds} seconds elapsed since the request was first accepted by the gateway`;',
  '  if (days > 0) {',
  '    return `${days}d ${hours % 24}h`;',
  '  }',
  '  if (hours > 0) {',
  '    return `${hours}h ${minutes % 60}m`;',
  '  }',
  '  return `${minutes}m ${seconds % 60}s`;',
  '};',
].join('\n');

const LONG_FUNCTION_AFTER = LONG_FUNCTION_BEFORE.replace(
  '    return `${days}d ${hours % 24}h`;',
  '    return `${days}d ${hours % 24}h ${minutes % 60}m`;'
)
  .replace('  if (hours > 0) {', '  if (hours > 0 || days > 0) {')
  .replace(
    '  return `${minutes}m ${seconds % 60}s`;',
    '  if (minutes > 0) {\n    return `${minutes}m ${seconds % 60}s`;\n  }\n  return `${seconds}s`;'
  );

/**
 * A larger edit: only a few unchanged lines stay around each change (the rest fold into a gap row),
 * long lines scroll inside their panel, and an addition or a deletion shows a single panel.
 */
export const EditDiffLargeEdit: Story = {
  render: () => (
    <div className="w-[680px]">
      <LabeledSteps
        steps={[
          {
            toolName: 'Edit',
            defaultOpen: true,
            args: {
              file_path: 'src/formatDuration.ts',
              old_string: LONG_FUNCTION_BEFORE,
              new_string: LONG_FUNCTION_AFTER,
            },
          },
          {
            toolName: 'edit_file',
            defaultOpen: true,
            args: {
              file_path: 'src/added.ts',
              old_string: '',
              new_string: 'export const added = true;\nexport const alsoAdded = 1;\n',
            },
          },
          {
            toolName: 'str_replace',
            defaultOpen: true,
            args: {
              file_path: 'src/removed.ts',
              old_string: 'export const removed = true;\n',
              new_string: '',
            },
          },
        ]}
      />
    </div>
  ),
};

/** Variants of one tool fold into a single repeated step. */
export const GroupedVariants: Story = {
  render: () => {
    const actions = getSubtleToolGroupActions({
      actions: [
        { toolCallId: 'a', toolName: 'read_file', args: { path: 'src/a.ts' } },
        { toolCallId: 'b', toolName: 'mcp__fs__Read', args: { path: 'src/b.ts' } },
        { toolCallId: 'c', toolName: 'Read', args: { file_path: 'src/c.ts' } },
      ],
    });
    return (
      <>
        {groupRepeatedSubtleToolActions(actions).map((group) => (
          <RepeatedToolCallsStep
            key={group.actions[0].toolCallId}
            title={group.repeatedTitle ?? ''}
            toolName={group.actions[0].toolName}
          >
            {group.actions.map((action) => (
              <ToolCallStep key={action.toolCallId} args={action.args} toolName={action.toolName} />
            ))}
          </RepeatedToolCallsStep>
        ))}
      </>
    );
  },
};

/** Names that match no built-in tool keep the generic Used step. */
export const UnmatchedNames: Story = {
  render: () => (
    <LabeledSteps
      steps={[
        { toolName: 'get_weather', args: { city: 'Paris' }, result: { forecast: 'Light rain' } },
        { toolName: 'save_note', args: { file_path: 'MEMORY.md', content: 'Pick up milk' } },
        { toolName: 'read_files_batch', args: { paths: ['a.ts', 'b.ts'] } },
      ]}
    />
  ),
};
