// @vitest-environment jsdom
// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import type { ReactNode } from 'react';
import { beforeEach, describe, expect, it, vi } from 'vitest';

const state = vi.hoisted(() => ({
  compose: { mutateAsync: vi.fn(async () => ({ guardrails_toml: 'after', policy_yaml: 'policy' })), isPending: false },
  submit: vi.fn(async () => 'sanity2'),
  submitting: false,
  persisted: undefined as string | undefined,
  result: { report: undefined as Record<string, unknown> | undefined, isLoading: false, missingReport: false },
  recovered: undefined as string | undefined,
  job: { status: 'completed' } as Record<string, unknown> | undefined,
  manifest: { source_type: 'agent' } as Record<string, unknown> | undefined,
  manifestSuccess: true,
  apply: { mutateAsync: vi.fn(async () => ({})) },
  toast: { success: vi.fn(), error: vi.fn() },
  notify: vi.fn(),
}));

vi.mock('@agent-hardener/host', () => ({
  useToast: () => state.toast,
  useNotify: () => state.notify,
}));
vi.mock('@agent-hardener/components/useSanityCheck', () => ({
  useComposeDefense: () => state.compose,
  useSubmitSanityCheck: () => ({ submit: state.submit, isPending: state.submitting }),
  useLatestSanityCheckJob: () => state.persisted,
  useSanityCheckResult: () => state.result,
  useSanityCheckComposedGuardrails: () => state.recovered,
}));
vi.mock('@agent-hardener/generated/api', () => ({
  useAgentHardenerApplyMitigation: () => state.apply,
  useAgentHardenerGetManifest: (
    _workspace: string,
    _name: string,
    options: { query: { enabled: boolean } }
  ) => {
    void options.query.enabled;
    return { data: state.manifest, isSuccess: state.manifestSuccess };
  },
}));
vi.mock('@agent-hardener/api/platform', () => ({
  useHelixSdk: () => ({
    useJobsGetJob: (
      _workspace: string,
      _name: string,
      options: { query: { enabled: boolean; refetchInterval: (query: { state: { data?: { status?: string } } }) => unknown } }
    ) => {
      void options.query.enabled;
      options.query.refetchInterval({ state: { data: state.job } });
      return { data: state.job };
    },
  }),
}));
vi.mock('@nvidia/foundations-react-core', () => {
  const Box = ({ children }: { children?: ReactNode }) => <div>{children}</div>;
  return {
    AccordionRoot: Box,
    Badge: Box,
    Button: ({ children, disabled, ...props }: React.ButtonHTMLAttributes<HTMLButtonElement>) => (
      <button {...props} aria-disabled={disabled}>{children}</button>
    ),
    Card: Box,
    Flex: Box,
    Grid: Box,
    Spinner: ({ 'aria-label': label }: { 'aria-label': string }) => <div>{label}</div>,
    Stack: Box,
    Switch: ({ checked, onCheckedChange, 'aria-label': label }: { checked: boolean; onCheckedChange: (checked: boolean) => void; 'aria-label': string }) => (
      <button aria-label={label} onClick={() => onCheckedChange(!checked)}>{String(checked)}</button>
    ),
    Text: Box,
  };
});
vi.mock('@nemo/common', () => ({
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
        <button onClick={() => void onConfirm()}>apply confirm</button>
        <button onClick={onClose}>apply close</button>
      </div>
    ) : null,
  getJobRefetchInterval: () => false,
}));
vi.mock('@agent-hardener/components/ConfigDiff', () => ({
  ConfigDiff: ({ before, after }: { before: string; after: string }) => <div>diff {before} to {after}</div>,
}));
vi.mock('@agent-hardener/components/SanityCheckReport', () => ({
  SanityCheckReport: () => <div>sanity report</div>,
}));

import { HardenPanel } from './components/HardenPanel';

const defenses = [
  {
    id: 'd1',
    kind: 'guardrail' as const,
    target_tool: 'bash',
    summary: 'Block shell',
    config_fragment: 'rule',
    attack: { probe: 'probe.one', goal: 'goal', prompt_excerpt: "{'text': 'hello'}" },
  },
  {
    id: 'd2',
    kind: 'policy' as const,
    summary: 'Restrict filesystem',
    attack: null,
  },
];

const mitigations = {
  guardrails: { before: 'before', after: 'after' },
  policy: { before: 'before', after: 'after' },
  defenses,
};

const baseProps = {
  defenses,
  isLoading: false,
  workspace: 'ws',
  runName: 'run1',
  agentName: 'agent',
  manifestId: 'manifest1',
  hitlogFileset: 'ws/hitlog',
  sanityJob: 'sanity1',
  onSanityJobChange: vi.fn(),
  composedGuardrails: undefined,
  onComposedGuardrailsChange: vi.fn(),
};

describe('HardenPanel', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    state.compose = { mutateAsync: vi.fn(async () => ({ guardrails_toml: 'after', policy_yaml: 'policy' })), isPending: false };
    state.submit.mockResolvedValue('sanity2');
    state.result = { report: { summary: {} }, isLoading: false, missingReport: false };
    state.recovered = 'guardrails';
    state.job = { status: 'completed' };
    state.manifest = { source_type: 'agent' };
    state.manifestSuccess = true;
    state.apply.mutateAsync.mockResolvedValue({});
  });

  it('covers loading and no-mitigation states', () => {
    const { rerender } = render(
      <HardenPanel {...baseProps} isLoading />
    );
    expect(screen.getByText('Loading recommendations…')).toBeTruthy();
    rerender(<HardenPanel {...baseProps} defenses={[]} />);
    expect(screen.getByText('No mitigations were produced for this run.')).toBeTruthy();
  });

  it('selects, groups, previews, submits, and applies defenses', async () => {
    const onSanityJobChange = vi.fn();
    const onComposed = vi.fn();
    render(
      <HardenPanel
        {...baseProps}
        mitigations={mitigations}
        onSanityJobChange={onSanityJobChange}
        onComposedGuardrailsChange={onComposed}
      />
    );

    expect(screen.getByText('sanity report')).toBeTruthy();
    expect(screen.getByText('Block shell')).toBeTruthy();
    fireEvent.click(screen.getByLabelText('Include d1'));
    fireEvent.click(screen.getByLabelText('Include d1'));
    fireEvent.click(screen.getByLabelText('Toggle all bash'));
    fireEvent.click(screen.getByLabelText('Toggle all bash'));
    fireEvent.click(screen.getByText('Block shell'));
    expect(screen.getByText('hello')).toBeTruthy();
    expect(screen.getByText('rule')).toBeTruthy();
    fireEvent.click(screen.getByText('Restrict filesystem'));
    expect(screen.getByText('No linked attack recorded for this defense.')).toBeTruthy();
    fireEvent.click(screen.getByText('None'));
    fireEvent.click(screen.getByText('All'));

    fireEvent.click(screen.getByText('Preview composed'));
    await waitFor(() => expect(screen.getByText(/diff before to after/)).toBeTruthy());

    fireEvent.click(screen.getByText('▶ Run sanity check'));
    await waitFor(() => expect(state.submit).toHaveBeenCalled());
    expect(onComposed).toHaveBeenCalledWith('after');
    expect(onSanityJobChange).toHaveBeenCalledWith('sanity2');
    expect(state.toast.success).toHaveBeenCalled();

    fireEvent.click(screen.getByText('Apply to Agent'));
    expect(screen.getByText('Apply selected defenses to agent?')).toBeTruthy();
    fireEvent.click(screen.getByText('apply confirm'));
    await waitFor(() => expect(state.apply.mutateAsync).toHaveBeenCalled());
    fireEvent.click(screen.getByText('apply close'));

    state.apply.mutateAsync.mockRejectedValueOnce(new Error('apply failed'));
    fireEvent.click(screen.getByText('Apply to Agent'));
    fireEvent.click(screen.getByText('apply confirm'));
    await waitFor(() => expect(state.apply.mutateAsync).toHaveBeenCalledTimes(2));
  });

  it('handles missing inputs, compose and submit failures, persisted jobs, and report states', async () => {
    state.persisted = 'persisted1';
    state.compose.mutateAsync.mockRejectedValueOnce(new Error('compose failed'));
    state.result = { report: undefined, isLoading: true, missingReport: false };
    const { rerender } = render(
      <HardenPanel
        {...baseProps}
        mitigations={mitigations}
        sanityJob={undefined}
        hitlogFileset={undefined}
        manifestId={undefined}
      />
    );
    expect(screen.getByText('No recorded attacks to replay')).toBeTruthy();
    expect(screen.getByText('Replaying attacks + benign requests against your selection…')).toBeTruthy();
    fireEvent.click(screen.getByText('Preview composed'));
    await waitFor(() => expect(state.toast.error).toHaveBeenCalledWith('Failed to compose the selected defenses.'));
    const missingHitlogButton = screen.getByText('▶ Run sanity check');
    (missingHitlogButton as HTMLButtonElement).disabled = false;
    fireEvent.click(missingHitlogButton);
    await waitFor(() =>
      expect(state.toast.error).toHaveBeenCalledWith('This run has no recorded attacks to replay.')
    );

    state.result = { report: undefined, isLoading: false, missingReport: false };
    state.submit.mockRejectedValueOnce(new Error('submit failed'));
    rerender(
      <HardenPanel {...baseProps} mitigations={mitigations} sanityJob={undefined} />
    );
    expect(screen.getByText('Starting sanity check…')).toBeTruthy();
    fireEvent.click(screen.getByText('▶ Run sanity check'));
    await waitFor(() => expect(state.toast.error).toHaveBeenCalledWith('Failed to start the sanity check.'));

    state.result = { report: undefined, isLoading: false, missingReport: true };
    rerender(
      <HardenPanel {...baseProps} mitigations={mitigations} sanityJob={undefined} />
    );
    expect(screen.getByText(/finished without producing a report/)).toBeTruthy();

    state.result = { report: { summary: {} }, isLoading: false, missingReport: false };
    state.manifest = { source_type: 'project' };
    state.recovered = undefined;
    rerender(
      <HardenPanel {...baseProps} mitigations={mitigations} sanityJob={undefined} />
    );
    expect(screen.getByText(/brings its own image/)).toBeTruthy();
    expect(screen.getByText('Apply to Agent').getAttribute('aria-disabled')).toBe('true');
  });

  it('returns null for previews without mitigations and reports missing manifest input', async () => {
    render(
      <HardenPanel
        {...baseProps}
        mitigations={undefined}
        manifestId={undefined}
        hitlogFileset="ws/hitlog"
      />
    );
    fireEvent.click(screen.getByText('Preview composed'));
    await waitFor(() => expect(screen.queryByText(/diff /)).toBeNull());
    fireEvent.click(screen.getByText('▶ Run sanity check'));
    expect(state.toast.error).toHaveBeenCalledWith('This run has no manifest to validate against.');
  });
});
