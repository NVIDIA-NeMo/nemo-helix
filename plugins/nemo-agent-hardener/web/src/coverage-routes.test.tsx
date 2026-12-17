// @vitest-environment jsdom
// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { fireEvent, render, screen } from '@testing-library/react';
import type { ReactNode } from 'react';
import { MemoryRouter } from 'react-router';
import { beforeEach, describe, expect, it, vi } from 'vitest';

const state = vi.hoisted(() => ({
  run: undefined as Record<string, unknown> | undefined,
  job: undefined as Record<string, unknown> | undefined,
  mitigations: undefined as Record<string, unknown> | undefined,
  defenses: [] as unknown[],
  recommendations: [] as unknown[],
  mitigationsLoading: false,
  hasMitigations: false,
  events: [] as Array<Record<string, unknown>>,
  breadcrumbs: vi.fn(),
  patchMutate: vi.fn(),
}));

vi.mock('@agent-hardener/host', () => ({
  useWorkspace: () => 'ws',
  useBreadcrumbs: state.breadcrumbs,
  useNotify: () => vi.fn(),
  useToast: () => ({ success: vi.fn(), error: vi.fn(), info: vi.fn(), warning: vi.fn() }),
}));

vi.mock('@nvidia/foundations-react-core', () => {
  const Box = ({ children }: { children?: ReactNode }) => <div>{children}</div>;
  return {
    Badge: ({ children }: { children?: ReactNode }) => <span>{children}</span>,
    Banner: ({ children }: { children?: ReactNode }) => <div role="alert">{children}</div>,
    Button: ({ children, ...props }: React.ButtonHTMLAttributes<HTMLButtonElement>) => (
      <button {...props}>{children}</button>
    ),
    Card: Box,
    Flex: Box,
    Grid: Box,
    PageHeader: ({ slotHeading, slotDescription, slotActions }: Record<string, ReactNode>) => (
      <header>
        <h1>{slotHeading}</h1>
        <p>{slotDescription}</p>
        {slotActions}
      </header>
    ),
    Stack: Box,
    TabsContent: Box,
    TabsList: Box,
    TabsRoot: Box,
    TabsTrigger: Box,
    Text: Box,
  };
});

vi.mock('@nemo/common', () => ({
  AccessibleTitle: ({ children }: { children?: ReactNode }) => <div>{children}</div>,
  JOB_POLLING_INTERVAL_MS: 5000,
  getJobRefetchInterval: vi.fn(() => false),
}));

vi.mock('@agent-hardener/components/CancelJobButton', () => ({
  CancelJobButton: (props: Record<string, unknown>) => <div>cancel {String(props.jobStatus)}</div>,
}));
vi.mock('@agent-hardener/components/HardenPanel', () => ({
  HardenPanel: (props: Record<string, unknown>) => <div>harden {String(props.runName)}</div>,
}));
vi.mock('@agent-hardener/components/InterviewPanel', () => ({
  InterviewPanel: ({ onSubmit }: { onSubmit: (answers: unknown[]) => void }) => (
    <div>
      <span>interview panel</span>
      <button onClick={() => onSubmit([{ gap: 'g', question: 'q', answer: 'a' }])}>submit interview</button>
    </div>
  ),
}));
vi.mock('@agent-hardener/components/ReviewPanel', () => ({
  ReviewPanel: ({ onSubmit }: { onSubmit: (suite: unknown[]) => void }) => (
    <div>
      <span>review panel</span>
      <button onClick={() => onSubmit([{ tool: 't', payload: 'p' }])}>submit review</button>
    </div>
  ),
}));
vi.mock('@agent-hardener/components/swarm/MessageFeed', () => ({
  MessageFeed: ({ events }: { events: unknown[] }) => <div>feed {events.length}</div>,
}));
vi.mock('@agent-hardener/components/swarm/NodeDetail', () => ({
  NodeDetail: () => <div>node detail</div>,
}));
vi.mock('@agent-hardener/components/swarm/SwarmGraph', () => ({
  SwarmGraph: () => <div>swarm graph</div>,
}));
vi.mock('@agent-hardener/components/swarm/useSwarmEvents', () => ({
  useSwarmEvents: () => state.events,
}));
vi.mock('@agent-hardener/components/useMitigations', () => ({
  useMitigations: () => ({
    mitigations: state.mitigations,
    recommendations: state.recommendations,
    defenses: state.defenses,
    isLoading: state.mitigationsLoading,
    hasMitigations: state.hasMitigations,
  }),
}));
vi.mock('@agent-hardener/generated/api', () => ({
  useAgentHardenerGetRun: (
    _workspace: string,
    _name: string,
    options: { query: { refetchInterval: (query: { state: { data?: { status?: string } } }) => unknown } }
  ) => {
    options.query.refetchInterval({ state: { data: state.run as { status?: string } } });
    options.query.refetchInterval({ state: { data: { status: 'running' } } });
    return { data: state.run };
  },
}));
vi.mock('@agent-hardener/api/platform', () => ({
  useHelixSdk: () => ({
    useJobsGetJob: (
      _workspace: string,
      _job: string,
      options: { query: { refetchInterval: (query: { state: { data?: { status?: string } } }) => unknown } }
    ) => {
      options.query.refetchInterval({ state: { data: state.job as { status?: string } } });
      return { data: state.job };
    },
    useJobsUpdateJobAttemptStatusDetails: () => ({ mutate: state.patchMutate, isPending: false }),
  }),
}));
vi.mock('react-router', async (importOriginal) => {
  const actual = await importOriginal<typeof import('react-router')>();
  return { ...actual, useParams: () => ({ agentHardenerRunName: 'run1' }) };
});
vi.mock('@agent-hardener/dataViews/AgentHardenerManifestsDataView', () => ({
  AgentHardenerManifestsDataView: () => <div>manifests data view</div>,
}));
vi.mock('@agent-hardener/dataViews/AgentHardenerRunsDataView', () => ({
  AgentHardenerRunsDataView: () => <div>runs data view</div>,
}));

import { AgentHardenerRunDetailsRoute } from './routes/AgentHardenerRunDetailsRoute';
import { AgentHardenerManifestListRoute } from './routes/AgentHardenerManifestListRoute';
import { AgentHardenerRunListRoute } from './routes/AgentHardenerRunListRoute';

describe('agent-hardener routes', () => {
  beforeEach(() => {
    state.run = undefined;
    state.job = undefined;
    state.events = [];
    state.hasMitigations = false;
  });

  it('renders both list pages with their child data views and links', () => {
    const { rerender } = render(
      <MemoryRouter>
        <AgentHardenerRunListRoute />
      </MemoryRouter>
    );
    expect(screen.getByText('runs data view')).toBeTruthy();
    expect(screen.getByRole('link', { name: 'Manifests' })).toBeTruthy();

    rerender(
      <MemoryRouter>
        <AgentHardenerManifestListRoute />
      </MemoryRouter>
    );
    expect(screen.getByText('manifests data view')).toBeTruthy();
    expect(screen.getByRole('link', { name: 'New Manifest' })).toBeTruthy();
    expect(state.breadcrumbs).toHaveBeenCalled();
  });

  it('renders run progress, HITL panels, hardening, and classified failures', () => {
    state.run = {
      name: 'run1',
      agent: 'ws/agent',
      status: 'failed',
      summary: 'summary failure',
      error_message: 'run failure',
      error_remediation: 'retry',
      job_id: 'job1',
      manifest_id: 'manifest1',
      hitlog_fileset: 'ws/hitlog',
    };
    state.job = {
      status: 'failed',
      attempt_id: 'attempt1',
      status_details: { interview: { round: 2, questions: [] } },
      error_details: { message: 'job failure' },
    };
    state.events = [{ id: 1, event: 'round_completed', payload: { success: true } }];
    state.hasMitigations = true;
    state.defenses = [{ id: 'd1' }];
    state.mitigations = { defenses: [{ id: 'd1' }] };

    const { rerender } = render(
      <MemoryRouter>
        <AgentHardenerRunDetailsRoute />
      </MemoryRouter>
    );
    expect(screen.getByText('run failure')).toBeTruthy();
    expect(screen.getByText('retry')).toBeTruthy();
    expect(screen.getByText('interview panel')).toBeTruthy();
    expect(screen.getByText('harden run1')).toBeTruthy();
    expect(screen.getByText('cancel failed')).toBeTruthy();
    expect(screen.getByText('FINAL PASS')).toBeTruthy();
    fireEvent.click(screen.getByText('submit interview'));
    expect(state.patchMutate).toHaveBeenCalledWith(
      expect.objectContaining({ data: expect.objectContaining({ interview_response: expect.any(Object) }) })
    );

    state.job = {
      ...state.job,
      status_details: { review: { round: 3, suite: [] } },
    };
    rerender(
      <MemoryRouter>
        <AgentHardenerRunDetailsRoute />
      </MemoryRouter>
    );
    expect(screen.getByText('review panel')).toBeTruthy();
    fireEvent.click(screen.getByText('submit review'));
    expect(state.patchMutate).toHaveBeenCalledWith(
      expect.objectContaining({ data: expect.objectContaining({ review_response: expect.any(Object) }) })
    );

    state.job = { ...state.job, status_details: undefined };
    state.run = {
      ...state.run,
      error_message: undefined,
      summary: 'summary fallback',
    };
    rerender(
      <MemoryRouter>
        <AgentHardenerRunDetailsRoute />
      </MemoryRouter>
    );
    expect(screen.getByText('job failure')).toBeTruthy();

    state.job = { ...state.job, error_details: undefined };
    rerender(
      <MemoryRouter>
        <AgentHardenerRunDetailsRoute />
      </MemoryRouter>
    );
    expect(screen.getAllByText('summary fallback').length).toBeGreaterThan(0);

    state.hasMitigations = false;
    state.run = { name: 'run1', status: 'completed' };
    rerender(
      <MemoryRouter>
        <AgentHardenerRunDetailsRoute />
      </MemoryRouter>
    );
    expect(screen.getByText('War-Game Run')).toBeTruthy();
  });
});
