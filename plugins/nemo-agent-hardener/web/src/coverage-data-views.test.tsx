// @vitest-environment jsdom
// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import type { ReactNode } from 'react';
import { MemoryRouter } from 'react-router';
import { beforeEach, describe, expect, it, vi } from 'vitest';

const state = vi.hoisted(() => ({
  manifestResponse: undefined as Record<string, unknown> | undefined,
  runResponse: undefined as Record<string, unknown> | undefined,
  manifestLoading: false,
  runLoading: false,
  navigate: vi.fn(),
  toast: { success: vi.fn(), error: vi.fn() },
  notify: vi.fn(),
  invalidateQueries: vi.fn(),
  runWarGame: { mutate: vi.fn(), isPending: false },
  deleteManifest: { mutateAsync: vi.fn(async () => ({})), isPending: false },
  cancelConfig: null as Record<string, unknown> | null,
  queryConfigs: [] as Array<Record<string, unknown>>,
}));

vi.mock('@agent-hardener/host', () => ({
  useWorkspace: () => 'ws',
  useToast: () => state.toast,
  useNotify: () => state.notify,
}));
vi.mock('@agent-hardener/components/useRunWarGame', () => ({
  useRunWarGame: () => state.runWarGame,
}));
vi.mock('@agent-hardener/api/runJobs', () => ({
  cancelRunJob: vi.fn(async () => ({})),
  deleteRunWithJob: vi.fn(async () => ({})),
}));
vi.mock('@agent-hardener/generated/api', () => ({
  getAgentHardenerListManifestsQueryKey: () => ['manifests'],
  useAgentHardenerDeleteManifest: () => state.deleteManifest,
  useAgentHardenerListManifests: (_w: string, _params: unknown, config: Record<string, unknown>) => {
    state.queryConfigs.push(config);
    return { data: state.manifestResponse, isLoading: state.manifestLoading };
  },
  getAgentHardenerListRunsQueryKey: () => ['runs'],
  useAgentHardenerListRuns: (_w: string, _params: unknown, config: Record<string, unknown>) => {
    state.queryConfigs.push(config);
    return { data: state.runResponse, isLoading: state.runLoading };
  },
}));
vi.mock('@tanstack/react-query', () => ({
  keepPreviousData: Symbol('keepPreviousData'),
  useQueryClient: () => ({ invalidateQueries: state.invalidateQueries }),
  useMutation: (config: Record<string, unknown>) => {
    state.cancelConfig = config;
    return { mutate: vi.fn(), mutateAsync: vi.fn() };
  },
}));
vi.mock('react-router', async (importOriginal) => {
  const actual = await importOriginal<typeof import('react-router')>();
  return { ...actual, useNavigate: () => state.navigate };
});
vi.mock('@nvidia/foundations-react-core', () => ({
  Button: ({ children, ...props }: React.ButtonHTMLAttributes<HTMLButtonElement>) => (
    <button {...props}>{children}</button>
  ),
  Text: ({ children }: { children?: ReactNode }) => <span>{children}</span>,
}));
vi.mock('@nemo/common', () => {
  const StudioDataView = ({
    makeColumns,
    attributes,
    onRowClick,
  }: {
    makeColumns: (helpers: Record<string, unknown>, extras: Record<string, unknown>) => Array<Record<string, any>>;
    attributes: Record<string, any>;
    onRowClick: (row: Record<string, unknown>) => void;
  }) => {
    const columns = makeColumns(
      { accessor: (id: string, options: Record<string, unknown> = {}) => ({ id, ...options }) },
      { rowActionsColumn: (options: Record<string, unknown>) => ({ id: 'actions', ...options }) }
    );
    const rows = attributes.DataViewRoot.data as Array<Record<string, unknown>>;
    return (
      <div>
        {attributes.DataViewTableContent.renderEmptyState()}
        {rows.map((row, rowIndex) => (
          <div key={String(row.id ?? rowIndex)} data-testid={`row-${rowIndex}`}>
            {columns.map((column) =>
              column.cell ? <div key={column.id}>{column.cell({ row: { original: row } })}</div> : null
            )}
            <button onClick={() => onRowClick(row)}>open row {rowIndex}</button>
          </div>
        ))}
      </div>
    );
  };
  return {
    JOB_POLLING_INTERVAL_MS: 5000,
    StudioDataView,
    DeleteConfirmationModal: ({
      open,
      onClose,
      onDelete,
      title,
    }: {
      open: boolean;
      onClose: () => void;
      onDelete: () => Promise<boolean>;
      title: string;
    }) =>
      open ? (
        <div>
          <h2>{title}</h2>
          <button onClick={onClose}>close delete</button>
          <button onClick={() => void onDelete()}>confirm delete</button>
        </div>
      ) : null,
    QuickActionsMenuRoot: ({ actions }: { actions: Array<{ label: string; onSelect: () => void }> }) => (
      <div>
        {actions.map((action) => (
          <button key={action.label} onClick={action.onSelect}>{action.label}</button>
        ))}
      </div>
    ),
    RelativeTime: ({ datetime }: { datetime: string }) => <time>{datetime}</time>,
    StatusBadge: ({ status }: { status: string }) => <span>status {status}</span>,
    TableEmptyState: ({ header }: { header: string }) => <div>empty {header}</div>,
    getSortParam: () => '-created_at',
    useStudioDataViewState: () => ({
      sorting: { state: [] },
      pagination: { state: { pageIndex: 0, pageSize: 20 } },
      apiFilter: { filter: {}, searchText: 'agent' },
    }),
    withOperators: (value: unknown) => value,
  };
});

import { AgentHardenerManifestsDataView } from './dataViews/AgentHardenerManifestsDataView';
import { AgentHardenerRunsDataView } from './dataViews/AgentHardenerRunsDataView';
import { cancelRunJob, deleteRunWithJob } from './api/runJobs';

describe('agent-hardener data views', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    state.manifestResponse = undefined;
    state.runResponse = undefined;
    state.manifestLoading = false;
    state.runLoading = false;
  });

  it('renders manifest cells, actions, empty state, navigation, deletion, and missing names', async () => {
    state.manifestResponse = {
      data: [
        { id: 'm1', name: 'with-suite', agent: 'ws/a', created_at: '2025-01-01', benign_suite: [{}] },
        { name: 'no-suite', agent: '', created_at: undefined },
        { agent: 'ws/empty' },
      ],
      pagination: { total_results: 3 },
    };
    render(
      <MemoryRouter>
        <AgentHardenerManifestsDataView />
      </MemoryRouter>
    );
    expect(screen.getByText('empty No manifests yet')).toBeTruthy();
    expect(screen.getAllByText('-').length).toBeGreaterThan(0);

    const runButtons = screen.getAllByText('Run war-game');
    fireEvent.click(runButtons[0]);
    expect(state.runWarGame.mutate).toHaveBeenCalled();
    fireEvent.click(runButtons[1]);
    expect(state.toast.error).toHaveBeenCalled();
    expect(state.navigate).toHaveBeenCalledWith('/workspaces/ws/plugin/agent-hardener/manifests/no-suite');
    fireEvent.click(runButtons[2]);

    const editButtons = screen.getAllByText('Edit');
    fireEvent.click(editButtons[0]);
    fireEvent.click(editButtons[2]);
    fireEvent.click(screen.getByText('open row 0'));
    fireEvent.click(screen.getByText('open row 2'));

    fireEvent.click(screen.getAllByText('Delete')[0]);
    fireEvent.click(screen.getByText('close delete'));
    fireEvent.click(screen.getAllByText('Delete')[0]);
    fireEvent.click(screen.getByText('close delete'));
    fireEvent.click(screen.getAllByText('Delete')[0]);
    fireEvent.click(screen.getByText('confirm delete'));
    await waitFor(() => expect(state.deleteManifest.mutateAsync).toHaveBeenCalled());
    expect(state.invalidateQueries).toHaveBeenCalled();

    fireEvent.click(screen.getAllByText('Delete')[2]);
    fireEvent.click(screen.getByText('confirm delete'));
    await waitFor(() => expect(state.deleteManifest.mutateAsync).toHaveBeenCalledTimes(1));

    const manifestQuery = state.queryConfigs.at(-1) as { query: { refetchOnMount: string } };
    expect(manifestQuery.query.refetchOnMount).toBe('always');
  });

  it('renders run status variants and handles cancel, delete, and row navigation', async () => {
    state.runResponse = {
      data: [
        { id: 'r1', name: 'run1', agent: 'ws/a', status: 'running', job_id: 'job1', created_at: '2025-01-01' },
        { name: 'run2', agent: '', status: 'failed', error_message: 'failure', created_at: undefined },
        { agent: 'ws/c' },
      ],
      pagination: { total_results: 3 },
    };
    render(
      <MemoryRouter>
        <AgentHardenerRunsDataView />
      </MemoryRouter>
    );
    expect(screen.getByText('empty No war-game runs yet')).toBeTruthy();
    expect(screen.getByText('status running')).toBeTruthy();
    expect(screen.getByText('status failed')).toBeTruthy();

    fireEvent.click(screen.getByText('Cancel'));
    expect(state.cancelConfig).toBeTruthy();
    (state.cancelConfig?.onSuccess as () => void)();
    (state.cancelConfig?.onError as () => void)();
    expect(state.toast.success).toHaveBeenCalled();
    expect(state.toast.error).toHaveBeenCalled();

    fireEvent.click(screen.getByText('open row 0'));
    fireEvent.click(screen.getByText('open row 2'));
    expect(state.navigate).toHaveBeenCalledWith('/workspaces/ws/plugin/agent-hardener/run1');

    fireEvent.click(screen.getAllByText('Delete')[0]);
    fireEvent.click(screen.getByText('close delete'));
    fireEvent.click(screen.getAllByText('Delete')[0]);
    fireEvent.click(screen.getByText('confirm delete'));
    await waitFor(() => expect(deleteRunWithJob).toHaveBeenCalledWith('ws', { name: 'run1', job_id: 'job1' }));

    fireEvent.click(screen.getAllByText('Delete')[2]);
    fireEvent.click(screen.getByText('confirm delete'));
    expect(deleteRunWithJob).toHaveBeenCalledTimes(1);

    const mutationFn = state.cancelConfig?.mutationFn as (...args: unknown[]) => unknown;
    await mutationFn({ workspace: 'ws', name: 'job1' });
    expect(cancelRunJob).toHaveBeenCalled();
    expect(state.queryConfigs.at(-1)?.query).toEqual(
      expect.objectContaining({ refetchOnMount: 'always', retry: false })
    );
  });
});
