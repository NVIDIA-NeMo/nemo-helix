// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import * as DataView from '@nemo/common/src/components/DataView';
import { StudioDataViewLayoutToggle } from '@nemo/common/src/components/StudioDataView/components/StudioDataViewLayoutToggle';
import { Flex, Stack, Text } from '@nvidia/foundations-react-core';
import type { Meta, StoryObj } from '@storybook/react';
import { type ComponentProps, useCallback } from 'react';

interface Agent {
  id: string;
  name: string;
  model: string;
}

const AGENTS: Agent[] = [
  { id: 'a-1', name: 'customer-support-agent', model: 'nvidia/llama-3.3-nemotron-super-49b' },
  { id: 'a-2', name: 'sql-analyst', model: 'meta/llama-3.1-70b-instruct' },
  { id: 'a-3', name: 'research-assistant', model: 'nvidia/nemotron-3-nano-30b-a3b' },
  { id: 'a-4', name: 'code-review-bot', model: 'qwen/qwen3-coder-30b-a3b-instruct' },
];

const meta: Meta<typeof StudioDataViewLayoutToggle> = {
  component: StudioDataViewLayoutToggle,
  title: 'Studio Common/StudioDataViewLayoutToggle',
  parameters: { layout: 'padded' },
};

export default meta;

function LayoutToggleDemo({ defaultDisplayMode }: { defaultDisplayMode: 'table' | 'card' }) {
  const state = DataView.useDataViewState({ displayMode: defaultDisplayMode });
  const makeColumns: ComponentProps<typeof DataView.Root<Agent>>['makeColumns'] = useCallback(
    ({ accessor }) => [
      accessor('name', { header: 'Name', enableSorting: false }),
      accessor('model', { header: 'Model', enableSorting: false }),
    ],
    []
  );

  return (
    <DataView.Root
      dataMode="manual"
      state={state}
      data={AGENTS}
      totalCount={AGENTS.length}
      makeColumns={makeColumns}
    >
      <Stack gap="density-lg" className="w-full">
        <Flex justify="between" align="center">
          <Text kind="label/regular/md">Display mode: {state.displayMode.state}</Text>
          <StudioDataViewLayoutToggle />
        </Flex>
        <DataView.TableContent />
        <DataView.CustomContent<Agent> value="card">
          {({ rows }) => (
            <div className="grid grid-cols-[repeat(auto-fill,minmax(240px,1fr))] gap-3">
              {rows.map((row) => (
                <Stack
                  key={row.id}
                  gap="density-xs"
                  className="p-density-lg border border-base rounded-lg bg-surface-raised"
                >
                  <Text kind="label/bold/md">{row.original.name}</Text>
                  <Text kind="body/regular/sm">{row.original.model}</Text>
                </Stack>
              ))}
            </div>
          )}
        </DataView.CustomContent>
      </Stack>
    </DataView.Root>
  );
}

export const Default: StoryObj<typeof LayoutToggleDemo> = {
  name: 'Table and card views',
  args: { defaultDisplayMode: 'table' },
  argTypes: {
    defaultDisplayMode: { control: 'inline-radio', options: ['table', 'card'] },
  },
  render: (args) => <LayoutToggleDemo key={args.defaultDisplayMode} {...args} />,
};
