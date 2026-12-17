// @vitest-environment jsdom
// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';

const state = vi.hoisted(() => ({
  mutateAsync: vi.fn(async () => ({ name: 'secret' })),
  validateAsync: vi.fn(async () => ({ ok: true, reason: 'ok', available: [] as string[], detail: '' })),
  toast: { success: vi.fn(), error: vi.fn(), info: vi.fn(), warning: vi.fn() },
  invalidateQueries: vi.fn(),
  createSecret: { mutateAsync: vi.fn(async () => ({ name: 'created-secret' })), isPending: false, error: null as Error | null },
  queryConfigs: [] as Array<Record<string, unknown>>,
}));

vi.mock('@nvidia/foundations-react-core', () => ({
  Button: (props: React.ButtonHTMLAttributes<HTMLButtonElement>) => <button {...props} />,
  Flex: ({ children }: { children?: React.ReactNode }) => <div>{children}</div>,
  Stack: ({ children }: { children?: React.ReactNode }) => <div>{children}</div>,
  Text: ({ children }: { children?: React.ReactNode }) => <span>{children}</span>,
  FormField: ({ children }: { children?: React.ReactNode }) => <div>{children}</div>,
  TextInput: (props: React.InputHTMLAttributes<HTMLInputElement>) => <input {...props} />,
  SelectRoot: ({ children, onValueChange }: { children?: React.ReactNode; onValueChange: (value: string) => void }) => (
    <div>
      {children}
      <button onClick={() => onValueChange('secret')}>select secret</button>
      <button onClick={() => onValueChange('')}>select none</button>
      <button onClick={() => onValueChange('__create__')}>select create secret</button>
    </div>
  ),
  SelectTrigger: (props: Record<string, unknown>) => <button {...props}>select</button>,
  SelectContent: ({ children }: { children?: React.ReactNode }) => <div>{children}</div>,
  SelectListbox: ({ children }: { children?: React.ReactNode }) => <div>{children}</div>,
  SelectItem: ({ children }: { children?: React.ReactNode }) => <div>{children}</div>,
}));

vi.mock('@nemo/common', () => ({
  CJobCancellableStatuses: ['running'],
  getErrorMessage: (error: Error, fallback: string) => error.message || fallback,
  FormModal: ({ open, title, children, onSubmit }: {
    open: boolean;
    title: string;
    children?: React.ReactNode;
    onSubmit: (event: { preventDefault: () => void }) => void;
  }) =>
    open ? (
      <form onSubmit={(event) => { event.preventDefault(); onSubmit(event); }}>
        <h2>{title}</h2>
        {children}
        <button type="submit">Submit</button>
      </form>
    ) : null,
  CreateSecretModal: ({ open, onCreate, onClose, onNotify, errorText }: { open: boolean; onCreate: (data: unknown) => Promise<void>; onClose: () => void; onNotify: (message: string, type?: string) => void; errorText?: string }) =>
    open ? (
      <div>
        {errorText ? <span>{errorText}</span> : null}
        <button onClick={() => void onCreate({})}>create secret</button>
        <button onClick={onClose}>close secret</button>
        <button onClick={() => onNotify('secret notice', 'success')}>notify secret</button>
      </div>
    ) : null,
}));

vi.mock('@agent-hardener/host', () => ({ useToast: () => state.toast }));
vi.mock('@tanstack/react-query', () => ({
  useQueryClient: () => ({ invalidateQueries: state.invalidateQueries }),
  useQuery: (config: Record<string, unknown>) => {
    state.queryConfigs.push(config);
    return { data: { data: [{ name: 'secret' }] }, refetch: vi.fn() };
  },
}));
vi.mock('@agent-hardener/api/platform', () => ({
  useHelixSdk: () => ({
    useJobsCancelJob: () => ({ mutateAsync: state.mutateAsync, isPending: false }),
    getJobsGetJobQueryKey: () => ['job'],
    getJobsListJobsQueryKey: () => ['jobs'],
    secretsListSecrets: vi.fn(async () => ({ data: [{ name: 'secret' }] })),
    useSecretsCreateSecret: () => state.createSecret,
  }),
}));
vi.mock('@agent-hardener/generated/api', () => ({
  useAgentHardenerValidateModelConfig: () => ({ mutateAsync: state.validateAsync, isPending: false }),
}));

import { CancelJobButton } from './components/CancelJobButton';
import { ModelGroupFields } from './components/ModelGroupFields';

describe('agent-hardener interactive components', () => {
  it('cancels a cancellable job through the confirmation modal', async () => {
    const { rerender } = render(<CancelJobButton workspace="ws" jobName="job" jobStatus="completed" />);
    expect(screen.queryByText('Cancel Job')).toBeNull();
    rerender(<CancelJobButton workspace="ws" jobName="job" jobStatus="running" />);
    fireEvent.click(screen.getByText('Cancel Job'));
    expect(screen.getByText('Cancel job')).toBeTruthy();
    fireEvent.click(screen.getByText('Submit'));
    await waitFor(() => expect(state.mutateAsync).toHaveBeenCalledWith({ workspace: 'ws', name: 'job' }));
  });

  it('renders model groups, tests a connection, and handles validation failures', async () => {
    const onChange = vi.fn();
    const { rerender } = render(
      <ModelGroupFields
        workspace="ws"
        value={{ attack: { model: 'm' } }}
        onChange={onChange}
        defaults={{
          attack: { model: 'a', base_url: 'http://a' },
          analysis: { model: 'b', base_url: 'http://b' },
          safety: { model: 'c', base_url: 'http://c' },
        } as never}
      />,
    );
    fireEvent.change(screen.getAllByRole('textbox')[0], { target: { value: 'm2' } });
    expect(onChange).toHaveBeenCalled();
    fireEvent.click(screen.getAllByText('Test connection')[0]);
    await waitFor(() => expect(state.validateAsync).toHaveBeenCalled());
    expect(await screen.findByText('Connection OK.')).toBeTruthy();

    state.validateAsync.mockResolvedValueOnce({ ok: false, reason: 'auth', available: [], detail: 'bad' });
    rerender(
      <ModelGroupFields
        workspace="ws"
        value={{ attack: { model: 'm' } }}
        onChange={onChange}
      />,
    );
    fireEvent.click(screen.getAllByText('Test connection')[0]);
    expect(await screen.findByText(/Credentials rejected/)).toBeTruthy();
  });

  it('edits endpoints, selects and creates secrets, and formats every validation result', async () => {
    state.validateAsync
      .mockResolvedValueOnce({ ok: false, reason: 'unreachable', available: [], detail: 'timeout' })
      .mockResolvedValueOnce({ ok: false, reason: 'unknown_model', available: ['a', 'b', 'c', 'd', 'e', 'f', 'g', 'h', 'i'], detail: '' })
      .mockResolvedValueOnce({ ok: false, reason: 'other', available: [], detail: '' })
      .mockRejectedValueOnce(new Error('offline'));
    const onChange = vi.fn();
    const { rerender } = render(
      <ModelGroupFields
        workspace="ws"
        value={{ attack: { model: 'm' }, safety: { api_key_secret: 'new-secret' } }}
        onChange={onChange}
      />
    );
    fireEvent.change(screen.getAllByRole('textbox')[1], { target: { value: 'http://custom' } });
    fireEvent.click(screen.getAllByText('select secret')[0]);
    fireEvent.click(screen.getAllByText('select none')[0]);
    fireEvent.click(screen.getAllByText('select create secret')[0]);
    fireEvent.click(screen.getByText('create secret'));
    await waitFor(() => expect(state.createSecret.mutateAsync).toHaveBeenCalled());
    expect(onChange).toHaveBeenCalledWith(expect.objectContaining({ attack: expect.objectContaining({ api_key_secret: 'created-secret' }) }));
    fireEvent.click(screen.getAllByText('select create secret')[0]);
    fireEvent.click(screen.getByText('notify secret'));
    fireEvent.click(screen.getByText('close secret'));

    const queryFn = state.queryConfigs.at(-1)?.queryFn as (ctx: { signal: AbortSignal }) => Promise<unknown>;
    await queryFn({ signal: new AbortController().signal });

    for (const expected of [/Endpoint unreachable/, /Model not found/, /Validation failed/]) {
      fireEvent.click(screen.getAllByText('Test connection')[0]);
      expect(await screen.findByText(expected)).toBeTruthy();
    }
    fireEvent.click(screen.getAllByText('Test connection')[0]);
    expect(await screen.findByText('Could not reach the validation service.')).toBeTruthy();

    state.createSecret.error = new Error('secret error');
    rerender(
      <ModelGroupFields workspace="ws" value={{ attack: { model: 'm' } }} onChange={onChange} />
    );
    fireEvent.click(screen.getAllByText('select create secret')[0]);
    expect(screen.getByText('secret error')).toBeTruthy();
    fireEvent.click(screen.getByText('close secret'));
  });
});
