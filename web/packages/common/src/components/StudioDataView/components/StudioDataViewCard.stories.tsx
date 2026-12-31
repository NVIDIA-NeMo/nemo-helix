// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import * as DataView from '@nemo/common/src/components/DataView';
import { QuickActionsMenuRoot } from '@nemo/common/src/components/QuickActionsMenu/QuickActionsMenuRoot';
import { StudioDataViewCard } from '@nemo/common/src/components/StudioDataView/components/StudioDataViewCard';
import { Badge, Text } from '@nvidia/foundations-react-core';
import type { Meta, StoryObj } from '@storybook/react';
import { type ComponentProps, useCallback, useEffect } from 'react';

interface Agent {
  id: string;
  name: string;
  description?: string;
  model: string;
  deployments: string;
  status: 'healthy' | 'deploying' | 'none';
  created_at: string;
}

const AGENTS: Agent[] = [
  {
    id: 'a-1',
    name: 'customer-support-agent',
    description: 'Answers billing and account questions using the support knowledge base.',
    model: 'nvidia/llama-3.3-nemotron-super-49b-v1.5',
    deployments: '2/3 Healthy',
    status: 'healthy',
    created_at: '2026-12-14T10:30:00Z',
  },
  {
    id: 'a-2',
    name: 'sql-analyst',
    description: 'Translates natural-language questions into SQL.',
    model: 'meta/llama-3.1-70b-instruct',
    deployments: '1/1 Healthy',
    status: 'healthy',
    created_at: '2026-12-03T08:15:00Z',
  },
  {
    id: 'a-3',
    name: 'research-assistant',
    description: 'Multi-step web research with citations.',
    model: 'nvidia/nemotron-3-nano-30b-a3b',
    deployments: 'Deploying…',
    status: 'deploying',
    created_at: '2026-11-26T14:00:00Z',
  },
  {
    id: 'a-4',
    name: 'hr-policy-qa',
    model: 'meta/llama-3.1-8b-instruct',
    deployments: 'No Deployments',
    status: 'none',
    created_at: '2026-10-17T09:45:00Z',
  },
  {
    id: 'a-5',
    name: 'incident-triage-and-postmortem-drafting-agent-for-platform-on-call',
    description:
      'Groups related alerts, drafts incident summaries, links the runbooks that apply, and prepares a postmortem outline for the on-call engineer to review.',
    model: 'qwen/qwen3-coder-30b-a3b-instruct',
    deployments: '1/2 Healthy',
    status: 'healthy',
    created_at: '2026-11-12T11:00:00Z',
  },
];

const STATUS_COLORS: Record<Agent['status'], 'green' | 'blue' | 'gray'> = {
  healthy: 'green',
  deploying: 'blue',
  none: 'gray',
};

function formatDate(iso: string) {
  return new Date(iso).toLocaleDateString('en-US', {
    month: 'short',
    day: 'numeric',
    year: 'numeric',
  });
}

const NO_IDS: string[] = [];

interface CardGridDemoProps {
  selectable?: boolean;
  withActions?: boolean;
  hiddenColumns?: string[];
  selectedIds?: string[];
  agents?: Agent[];
}

function CardGridDemo({
  selectable = true,
  withActions = true,
  hiddenColumns = NO_IDS,
  selectedIds = NO_IDS,
  agents = AGENTS,
}: CardGridDemoProps) {
  const state = DataView.useDataViewState({
    displayMode: 'card',
    columnVisibility: Object.fromEntries(hiddenColumns.map((id) => [id, false])),
  });
  const setRowSelection = state.rowSelection.set;
  useEffect(() => {
    setRowSelection(Object.fromEntries(selectedIds.map((id) => [id, true])));
  }, [setRowSelection, selectedIds]);
  const makeColumns: ComponentProps<typeof DataView.Root<Agent>>['makeColumns'] = useCallback(
    ({ accessor }, { rowSelectionColumn, rowActionsColumn }) => [
      ...(selectable ? [rowSelectionColumn<Agent>()] : []),
      accessor('name', { header: 'Name', enableSorting: false, meta: { cardTitle: true } }),
      accessor('description', {
        header: 'Description',
        enableSorting: false,
        cell: ({ getValue }) => getValue() ?? '-',
      }),
      accessor('model', { header: 'Model', enableSorting: false }),
      accessor('deployments', {
        header: 'Deployments',
        enableSorting: false,
        cell: ({ row }) => (
          <Badge color={STATUS_COLORS[row.original.status]}>{row.original.deployments}</Badge>
        ),
      }),
      accessor('created_at', {
        header: 'Created',
        enableSorting: false,
        cell: ({ getValue }) => formatDate(getValue()),
      }),
      ...(withActions
        ? [
            rowActionsColumn<Agent>({
              cell: ({ row }) => (
                <QuickActionsMenuRoot
                  actions={[{ label: 'Chat', onSelect: () => alert(`Chat: ${row.original.name}`) }]}
                  deleteAction={{ onSelect: () => alert(`Delete: ${row.original.name}`) }}
                />
              ),
            }),
          ]
        : []),
    ],
    [selectable, withActions]
  );

  return (
    <DataView.Root
      dataMode="manual"
      state={state}
      data={agents}
      totalCount={agents.length}
      makeColumns={makeColumns}
    >
      <div className="w-full grid grid-cols-[repeat(auto-fill,minmax(280px,1fr))] gap-3">
        <DataView.CustomContent<Agent> value="card">
          {({ rows }) => (
            <>
              {rows.map((row) => (
                <StudioDataViewCard key={row.id} row={row} />
              ))}
            </>
          )}
        </DataView.CustomContent>
      </div>
      <Text kind="body/regular/sm" className="mt-density-lg text-secondary">
        Selected: {Object.keys(state.rowSelection.state).join(', ') || 'none'}
      </Text>
    </DataView.Root>
  );
}

const meta: Meta<typeof CardGridDemo> = {
  component: CardGridDemo,
  title: 'Studio Common/DataView/StudioDataViewCard',
  parameters: { layout: 'padded' },
};

export default meta;

type Story = StoryObj<typeof CardGridDemo>;

export const Default: Story = {
  name: 'Selection and actions (Agents)',
};

export const Selected: Story = {
  name: 'Selected cards',
  args: { selectedIds: ['a-2', 'a-3'] },
};

export const HiddenColumns: Story = {
  name: 'Hidden columns',
  args: { hiddenColumns: ['description', 'created_at'] },
};

export const NoSelectionOrActions: Story = {
  name: 'Without selection or actions',
  args: { selectable: false, withActions: false },
};

export const TitleOnly: Story = {
  name: 'Title only',
  args: { hiddenColumns: ['description', 'model', 'deployments', 'created_at'] },
};
