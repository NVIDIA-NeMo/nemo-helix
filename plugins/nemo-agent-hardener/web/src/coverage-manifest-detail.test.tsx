// @vitest-environment jsdom
// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import type { ReactNode } from 'react';
import { MemoryRouter } from 'react-router';
import { beforeEach, describe, expect, it, vi } from 'vitest';

const state = vi.hoisted(() => ({
  manifest: undefined as Record<string, unknown> | undefined,
  loading: false,
  gen: {} as Record<string, unknown>,
  generated: undefined as (() => void) | undefined,
  updateConfigs: [] as Array<Record<string, any>>,
  update: { mutate: vi.fn(), mutateAsync: vi.fn(async () => ({})), isPending: false },
  clear: { mutate: vi.fn(), mutateAsync: vi.fn(async () => ({})), isPending: false },
  refresh: { mutateAsync: vi.fn(async () => ({})), isPending: false },
  runWarGame: { mutate: vi.fn(), isPending: false },
  toast: { success: vi.fn(), error: vi.fn() },
  notify: vi.fn(),
  invalidateQueries: vi.fn(),
  triggerDownload: vi.fn(),
}));

vi.mock('@agent-hardener/host', () => ({
  useWorkspace: () => 'ws',
  useToast: () => state.toast,
  useNotify: () => state.notify,
  useBreadcrumbs: vi.fn(),
}));
vi.mock('@tanstack/react-query', () => ({
  useQueryClient: () => ({ invalidateQueries: state.invalidateQueries }),
}));
vi.mock('react-router', async (importOriginal) => {
  const actual = await importOriginal<typeof import('react-router')>();
  return { ...actual, useParams: () => ({ agentHardenerManifestName: 'manifest1' }) };
});
vi.mock('@agent-hardener/components/useGenerateBenignSuite', () => ({
  useGenerateBenignSuite: (_w: string, _m: string, onComplete: () => void) => {
    state.generated = onComplete;
    return state.gen;
  },
}));
vi.mock('@agent-hardener/components/useRunWarGame', () => ({
  useRunWarGame: () => state.runWarGame,
}));
vi.mock('@agent-hardener/routes/AgentHardenerManifestDetailRoute/utils', () => ({
  toRequestsCsv: () => 'tool,payload\ncalc,1+1',
}));
vi.mock('@agent-hardener/generated/api', () => ({
  getAgentHardenerGetManifestQueryKey: () => ['manifest'],
  useAgentHardenerGetManifest: () => ({ data: state.manifest, isLoading: state.loading }),
  useAgentHardenerUpdateManifest: (config?: Record<string, unknown>) => {
    if (config) {
      state.updateConfigs.push(config);
      return state.update;
    }
    return state.clear;
  },
  useAgentHardenerRefreshManifest: () => state.refresh,
}));
vi.mock('@nvidia/foundations-react-core', () => {
  const Box = ({ children }: { children?: ReactNode }) => <div>{children}</div>;
  return {
    AccordionRoot: Box,
    Button: ({ children, ...props }: React.ButtonHTMLAttributes<HTMLButtonElement>) => (
      <button {...props}>{children}</button>
    ),
    Flex: Box,
    FormField: Box,
    PageHeader: ({ slotActions }: { slotActions?: ReactNode }) => <header>{slotActions}</header>,
    Panel: Box,
    Stack: Box,
    Text: Box,
    TextInput: (props: React.InputHTMLAttributes<HTMLInputElement>) => <input {...props} />,
  };
});
vi.mock('@nemo/common', () => ({
  AccessibleTitle: ({ children }: { children?: ReactNode }) => <div>{children}</div>,
  AccordionSection: ({ children }: { children?: ReactNode }) => <div>{children}</div>,
  ConfirmationModal: ({
    open,
    title,
    onConfirm,
    onClose,
  }: {
    open: boolean;
    title: string;
    onConfirm: () => Promise<boolean>;
    onClose: () => void;
  }) =>
    open ? (
      <div>
        <h2>{title}</h2>
        <button onClick={onClose}>close confirm</button>
        <button onClick={() => void onConfirm()}>confirm action</button>
      </div>
    ) : null,
  FormModal: ({
    open,
    title,
    children,
    onSubmit,
    onClose,
  }: {
    open: boolean;
    title: string;
    children?: ReactNode;
    onSubmit: (event: { preventDefault: () => void }) => void;
    onClose: () => void;
  }) =>
    open ? (
      <form onSubmit={(event) => { event.preventDefault(); onSubmit(event); }}>
        <h2>{title}</h2>
        {children}
        <button type="submit">submit modal</button>
        <button type="button" onClick={onClose}>close modal</button>
      </form>
    ) : null,
  triggerDownload: state.triggerDownload,
}));
vi.mock('@agent-hardener/components/BenignInterviewCard', () => ({
  BenignInterviewCard: () => <div>interview history</div>,
}));
vi.mock('@agent-hardener/components/BenignSuiteTable', () => ({
  BenignSuiteTable: ({ onChange }: { onChange: (rows: unknown[]) => void }) => (
    <button onClick={() => onChange([{ tool: 't', payload: 'p' }])}>edit suite</button>
  ),
}));
vi.mock('@agent-hardener/components/InterviewPanel', () => ({
  InterviewPanel: () => <div>generation interview</div>,
}));
vi.mock('@agent-hardener/components/ReviewPanel', () => ({
  ReviewPanel: () => <div>generation review</div>,
}));
vi.mock('@agent-hardener/components/ReconChecklist', () => ({
  ReconChecklist: () => <div>recon</div>,
}));
vi.mock('@agent-hardener/components/TargetPanel', () => ({
  TargetPanel: ({ onRefresh, onEditEnv }: { onRefresh: () => void; onEditEnv: () => void }) => (
    <div>
      <button onClick={onRefresh}>refresh target</button>
      <button onClick={onEditEnv}>edit env</button>
    </div>
  ),
}));
vi.mock('@agent-hardener/components/RunWarGameDialog', () => ({
  RunWarGameDialog: ({
    open,
    onStart,
    onSaveDefault,
    onClose,
  }: {
    open: boolean;
    onStart: (launch: Record<string, unknown>) => void;
    onSaveDefault: (config: Record<string, unknown>) => void;
    onClose: () => void;
  }) =>
    open ? (
      <div>
        <button onClick={() => onStart({ defenders: ['guardrails'], rounds: 2 })}>start run</button>
        <button onClick={() => onSaveDefault({ defenders: ['openshell'], rounds: 3 })}>save run default</button>
        <button onClick={onClose}>close run dialog</button>
      </div>
    ) : null,
}));

import { AgentHardenerManifestDetailRoute } from './routes/AgentHardenerManifestDetailRoute';

describe('manifest detail route', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    state.manifest = undefined;
    state.loading = false;
    state.updateConfigs = [];
    state.update.mutateAsync.mockResolvedValue({});
    state.clear.mutateAsync.mockResolvedValue({});
    state.refresh.mutateAsync.mockResolvedValue({});
    state.gen = {
      active: false,
      starting: false,
      interview: null,
      review: null,
      recon: [],
      activity: '',
      isResponding: false,
      start: vi.fn(),
      submitInterview: vi.fn(),
      submitReview: vi.fn(),
    };
  });

  it('drives generation, suite persistence, launch defaults, clear, env, and refresh flows', async () => {
    state.manifest = {
      agent: 'ws/agent',
      env: { A: '1', B: '2' },
      benign_suite: [{ tool: 'calc', payload: '1+1' }],
      benign_interview: [{ question: 'Q', answer: 'A' }],
    };
    state.gen = {
      ...state.gen,
      active: true,
      interview: { round: 1, questions: [] },
    };
    const { rerender } = render(
      <MemoryRouter>
        <AgentHardenerManifestDetailRoute />
      </MemoryRouter>
    );

    expect(screen.getByText('generation interview')).toBeTruthy();
    expect(screen.getByText('interview history')).toBeTruthy();
    state.generated?.();
    expect(state.toast.success).toHaveBeenCalledWith('Benign suite generated.');

    fireEvent.click(screen.getByText('Run war-game'));
    fireEvent.click(screen.getByText('start run'));
    expect(state.runWarGame.mutate).toHaveBeenCalled();
    fireEvent.click(screen.getByText('Run war-game'));
    fireEvent.click(screen.getByText('save run default'));
    expect(state.update.mutate).toHaveBeenCalledWith(
      expect.objectContaining({ data: { defenders: ['openshell'], rounds: 3 } })
    );
    fireEvent.click(screen.getByText('Run war-game'));
    fireEvent.click(screen.getByText('close run dialog'));

    fireEvent.click(screen.getByText('edit suite'));
    expect(state.update.mutate).toHaveBeenCalledWith(
      expect.objectContaining({ data: { benign_suite: [{ tool: 't', payload: 'p', label: '', persona: '', rationale: '' }] } })
    );

    fireEvent.click(screen.getByText('Download'));
    expect(state.triggerDownload).toHaveBeenCalled();

    fireEvent.click(screen.getByText('Clear benign requests'));
    fireEvent.click(screen.getAllByText('confirm action').at(-1)!);
    await waitFor(() => expect(state.clear.mutateAsync).toHaveBeenCalled());

    fireEvent.click(screen.getByText('edit env'));
    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'C=3, BAD, =x' } });
    fireEvent.click(screen.getByText('submit modal'));
    await waitFor(() =>
      expect(state.clear.mutateAsync).toHaveBeenCalledWith(
        expect.objectContaining({ data: { env: { C: '3' } } })
      )
    );

    fireEvent.click(screen.getByText('refresh target'));
    fireEvent.click(screen.getAllByText('confirm action').at(-1)!);
    await waitFor(() => expect(state.refresh.mutateAsync).toHaveBeenCalled());

    const firstUpdate = state.updateConfigs[0];
    (firstUpdate.mutation.onSuccess as () => void)();
    (firstUpdate.mutation.onError as () => void)();
    expect(state.toast.success).toHaveBeenCalledWith('Manifest saved.');
    expect(state.toast.error).toHaveBeenCalledWith('Failed to save the manifest.');

    state.gen = { ...state.gen, active: false, interview: null };
    rerender(
      <MemoryRouter>
        <AgentHardenerManifestDetailRoute />
      </MemoryRouter>
    );
    fireEvent.click(screen.getByText('edit suite'));
    fireEvent.click(screen.getByText('Regenerate benign suite'));
    expect((state.gen.start as () => void)).toHaveBeenCalled();

    fireEvent.click(screen.getAllByText('close confirm')[0]);
    fireEvent.click(screen.getAllByText('close confirm').at(-1)!);
    fireEvent.click(screen.getByText('edit env'));
    fireEvent.click(screen.getByText('close modal'));
  });

  it('covers failure, loading, review, and no-suite branches', async () => {
    state.loading = true;
    const { rerender } = render(
      <MemoryRouter>
        <AgentHardenerManifestDetailRoute />
      </MemoryRouter>
    );
    expect(screen.getByText('Loading…')).toBeTruthy();
    fireEvent.click(screen.getByText('Run war-game'));
    expect(state.toast.error).toHaveBeenCalledWith(
      'No benign suite yet — generate it first, then run the war-game.'
    );

    state.manifest = { agent: 'ws/agent', env: {}, benign_suite: [] };
    state.gen = { ...state.gen, active: true, review: { round: 2, suite: [] } };
    state.clear.mutateAsync.mockRejectedValueOnce(new Error('clear failed'));
    state.refresh.mutateAsync.mockRejectedValueOnce(new Error('refresh failed'));
    rerender(
      <MemoryRouter>
        <AgentHardenerManifestDetailRoute />
      </MemoryRouter>
    );
    expect(screen.getByText('generation review')).toBeTruthy();

    fireEvent.click(screen.getByText('edit suite'));
    fireEvent.click(screen.getByText('Clear benign requests'));
    fireEvent.click(screen.getAllByText('confirm action').at(-1)!);
    fireEvent.click(screen.getByText('refresh target'));
    fireEvent.click(screen.getAllByText('confirm action').at(-1)!);
    await waitFor(() => expect(state.refresh.mutateAsync).toHaveBeenCalled());

    state.gen = { ...state.gen, active: true, review: null, starting: true };
    rerender(
      <MemoryRouter>
        <AgentHardenerManifestDetailRoute />
      </MemoryRouter>
    );
    expect(screen.getByText('Starting the sandbox and probing the agent…')).toBeTruthy();

    state.clear.mutateAsync.mockRejectedValueOnce(new Error('env failed'));
    fireEvent.click(screen.getByText('edit env'));
    fireEvent.click(screen.getByText('submit modal'));
    await waitFor(() =>
      expect(state.toast.error).toHaveBeenCalledWith('Failed to save the environment variables.')
    );
  });
});
