// @vitest-environment jsdom
// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import type { ReactNode } from 'react';
import { beforeEach, describe, expect, it, vi } from 'vitest';

const state = vi.hoisted(() => ({
  toast: { success: vi.fn(), error: vi.fn(), info: vi.fn(), warning: vi.fn() },
  cancel: { mutateAsync: vi.fn(async () => ({})), isPending: false },
  cancelConfig: null as Record<string, any> | null,
  invalidateQueries: vi.fn(),
}));

vi.mock('@agent-hardener/host', () => ({ useToast: () => state.toast }));
vi.mock('@agent-hardener/api/platform', () => ({
  useHelixSdk: () => ({
    useJobsCancelJob: (config: Record<string, unknown>) => {
      state.cancelConfig = config;
      return state.cancel;
    },
    getJobsGetJobQueryKey: () => ['job'],
    getJobsListJobsQueryKey: () => ['jobs'],
  }),
}));
vi.mock('@tanstack/react-query', () => ({
  useQueryClient: () => ({ invalidateQueries: state.invalidateQueries }),
}));
vi.mock('@nvidia/foundations-react-core', () => {
  const Box = ({ children }: { children?: ReactNode }) => <div>{children}</div>;
  return {
    AccordionRoot: Box,
    Badge: Box,
    Button: ({ children, ...props }: React.ButtonHTMLAttributes<HTMLButtonElement>) => (
      <button {...props}>{children}</button>
    ),
    Card: Box,
    Flex: Box,
    FormField: ({ children }: { children?: ReactNode }) => <div>{children}</div>,
    Panel: Box,
    RadioGroupRoot: ({ children, onValueChange }: { children?: ReactNode; onValueChange: (value: string) => void }) => (
      <div>
        {children}
        <button data-radio="recommended" onClick={() => onValueChange('Recommended answer')}>pick recommended</button>
        <button data-radio="first" onClick={() => onValueChange('First answer')}>pick first</button>
        <button data-radio="other" onClick={() => onValueChange('__other__')}>pick other</button>
      </div>
    ),
    Stack: Box,
    Text: Box,
    TextArea: (props: React.TextareaHTMLAttributes<HTMLTextAreaElement>) => <textarea {...props} />,
    TextInput: (props: React.InputHTMLAttributes<HTMLInputElement>) => <input {...props} />,
  };
});
vi.mock('@nemo/common', () => ({
  CJobCancellableStatuses: ['running'],
  AccordionSection: ({ children }: { children?: ReactNode }) => <div>{children}</div>,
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
        <button type="submit">cancel submit</button>
        <button type="button" onClick={onClose}>cancel close</button>
      </form>
    ) : null,
  RadioCard: ({ label, description }: { label: string; description: string }) => (
    <div>{label}: {description}</div>
  ),
  getErrorMessage: (error: Error, fallback: string) => error.message || fallback,
}));

import { BenignSuiteEditor } from './components/BenignSuiteEditor';
import { CancelJobButton } from './components/CancelJobButton';
import { InterviewPanel } from './components/InterviewPanel';
import { SanityCheckReport } from './components/SanityCheckReport';
import { TargetPanel } from './components/TargetPanel';

describe('remaining presentational and interactive components', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    state.cancel.mutateAsync.mockResolvedValue({});
  });

  it('submits interview defaults, selected options, other text, and free text', () => {
    const onSubmit = vi.fn();
    const prompt = {
      round: 1,
      questions: [
        {
          gap: 'one',
          question: 'First?',
          options: [
            { label: 'A', description: 'First answer', recommended: false },
            { label: 'B', description: 'Recommended answer', recommended: true },
          ],
        },
        { gap: 'two', question: 'Second?', options: [{ description: 'Only answer' }] },
        { gap: 'three', question: 'Third?' },
      ],
    } as any;
    const { rerender } = render(<InterviewPanel prompt={prompt} onSubmit={onSubmit} />);
    fireEvent.click(screen.getAllByText('pick recommended')[0]);
    fireEvent.click(screen.getAllByText('pick other')[0]);
    fireEvent.change(screen.getAllByRole('textbox')[0], { target: { value: 'custom answer' } });
    fireEvent.change(screen.getAllByRole('textbox')[1], { target: { value: 'free text' } });
    fireEvent.click(screen.getByText('Submit answers'));
    expect(onSubmit).toHaveBeenCalledWith([
      { gap: 'one', question: 'First?', answer: 'custom answer' },
      { gap: 'two', question: 'Second?', answer: 'Only answer' },
      { gap: 'three', question: 'Third?', answer: 'free text' },
    ]);
    rerender(<InterviewPanel prompt={{ ...prompt, questions: [{ gap: 'x', question: 'X?' }] }} loading onSubmit={onSubmit} />);
    expect(screen.getByText('Submitting…')).toBeTruthy();
  });

  it('edits, adds, and removes benign suite rows in enabled and disabled states', () => {
    const onChange = vi.fn();
    const { rerender } = render(<BenignSuiteEditor value={[]} onChange={onChange} />);
    expect(screen.getByText(/No benign requests yet/)).toBeTruthy();
    fireEvent.click(screen.getByText('Add request'));
    expect(onChange).toHaveBeenCalledWith([
      { tool: '', payload: '', label: 'benign', persona: '', rationale: '' },
    ]);

    const value = [{ tool: 'calc', payload: '1+1', label: 'benign', persona: 'p', rationale: 'r' }];
    rerender(<BenignSuiteEditor value={value} onChange={onChange} />);
    const textboxes = screen.getAllByRole('textbox');
    fireEvent.change(textboxes[0], { target: { value: 'tool2' } });
    fireEvent.change(textboxes[1], { target: { value: 'persona2' } });
    fireEvent.change(textboxes[2], { target: { value: 'label2' } });
    fireEvent.change(textboxes[3], { target: { value: 'payload2' } });
    fireEvent.change(textboxes[4], { target: { value: 'rationale2' } });
    fireEvent.click(screen.getByText('Remove'));
    expect(onChange).toHaveBeenCalled();
    rerender(<BenignSuiteEditor value={value} onChange={onChange} disabled />);
    expect(screen.getAllByRole('textbox')[0]).toHaveProperty('disabled', true);
  });

  it('renders sanity reports with every status and empty sections', () => {
    const { rerender } = render(
      <SanityCheckReport
        report={{
          summary: { attacks_total: 4, attacks_blocked: 2, benign_total: 4, benign_false_positives: 1 },
          attacks: [
            { attack_id: 'a1', status: 'blocked', goal: 'goal', prompt_excerpt: 'prompt' },
            { probe: 'p2', status: 'not_blocked' },
            { attack_id: 'a3', status: 'error' },
            { attack_id: 'a4' },
          ],
          benign: [
            { index: 1, tool: 'tool', status: 'passed', payload_excerpt: 'payload' },
            { label: 'label', status: 'refused' },
            { status: 'error' },
          ],
        }}
      />
    );
    expect(screen.getByText('Attacks (4)')).toBeTruthy();
    expect(screen.getByText('Benign requests (3)')).toBeTruthy();
    expect(screen.getByText('Not blocked')).toBeTruthy();
    expect(screen.getByText('Wrongly blocked')).toBeTruthy();
    rerender(
      <SanityCheckReport
        report={{ summary: { attacks_total: 0, attacks_blocked: 0, benign_total: 0, benign_false_positives: 0 }, attacks: [], benign: [] }}
      />
    );
    expect(screen.queryByText(/Attacks \(/)).toBeNull();
    expect(screen.queryByText(/Benign requests \(/)).toBeNull();
  });

  it('renders target empty values and omits optional actions', () => {
    render(<TargetPanel manifest={{ agent: '', port: 0, egress: [], secrets: [], env: {} } as never} />);
    expect(screen.getByText('unknown')).toBeTruthy();
    expect(screen.getByText('not set')).toBeTruthy();
    expect(screen.getByText(/none — the victim/)).toBeTruthy();
    expect(screen.getAllByText('none').length).toBeGreaterThan(0);
    expect(screen.queryByText('Refresh Target')).toBeNull();
    expect(screen.queryByText('Edit')).toBeNull();
  });

  it('cancels jobs in normal, compact, cancelling, pending, success, and failure states', async () => {
    const { rerender } = render(<CancelJobButton workspace="ws" jobName="job" jobStatus="completed" />);
    expect(screen.queryByText('Cancel Job')).toBeNull();
    rerender(<CancelJobButton workspace="ws" jobName="job" jobStatus="cancelling" compact />);
    expect(screen.getByText('Cancel')).toBeTruthy();
    rerender(<CancelJobButton workspace="ws" jobName="job" jobStatus="running" compact />);
    fireEvent.click(screen.getByText('Cancel'));
    fireEvent.click(screen.getByText('cancel close'));
    fireEvent.click(screen.getByText('Cancel'));
    fireEvent.click(screen.getByText('cancel submit'));
    await waitFor(() => expect(state.cancel.mutateAsync).toHaveBeenCalledWith({ workspace: 'ws', name: 'job' }));
    (state.cancelConfig?.mutation.onSuccess as () => void)();
    expect(state.toast.success).toHaveBeenCalled();
    expect(state.invalidateQueries).toHaveBeenCalledTimes(2);

    state.cancel.mutateAsync.mockRejectedValueOnce(new Error('cancel failed'));
    rerender(<CancelJobButton workspace="ws" jobName="job" jobStatus="running" />);
    fireEvent.click(screen.getByText('Cancel Job'));
    fireEvent.click(screen.getByText('cancel submit'));
    await waitFor(() => expect(state.toast.error).toHaveBeenCalledWith('cancel failed'));

    state.cancel.isPending = true;
    rerender(<CancelJobButton workspace="ws" jobName="job" jobStatus="running" />);
    expect(screen.getByText('Cancelling...')).toBeTruthy();
    state.cancel.isPending = false;
  });
});
