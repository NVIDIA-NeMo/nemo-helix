// @vitest-environment jsdom
// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import type { ReactNode } from 'react';
import { MemoryRouter } from 'react-router';
import { beforeEach, describe, expect, it, vi } from 'vitest';

const state = vi.hoisted(() => ({
  inspectAgent: vi.fn(),
  uploadProject: vi.fn(),
  inspectProject: vi.fn(),
  createConfig: null as Record<string, any> | null,
  create: { mutate: vi.fn(), isPending: false },
  inspectAgentPending: false,
  uploadPending: false,
  inspectPending: false,
  navigate: vi.fn(),
  toast: { success: vi.fn(), error: vi.fn() },
  invalidateQueries: vi.fn(),
}));

vi.mock('@agent-hardener/host', () => ({
  useWorkspace: () => 'ws',
  useToast: () => state.toast,
  useBreadcrumbs: vi.fn(),
}));
vi.mock('@tanstack/react-query', () => ({
  useQueryClient: () => ({ invalidateQueries: state.invalidateQueries }),
}));
vi.mock('react-router', async (importOriginal) => {
  const actual = await importOriginal<typeof import('react-router')>();
  return { ...actual, useNavigate: () => state.navigate };
});
vi.mock('@agent-hardener/api/agents', () => ({
  useAgentsForSelect: () => ({ data: [{ name: 'ws/agent' }, {}], isLoading: false }),
}));
vi.mock('@agent-hardener/api/filesets', () => ({
  useInspectAgent: () => ({ mutate: state.inspectAgent, isPending: state.inspectAgentPending }),
  useUploadProjectFileset: () => ({ mutate: state.uploadProject, isPending: state.uploadPending }),
  useInspectProject: () => ({ mutate: state.inspectProject, isPending: state.inspectPending }),
}));
vi.mock('@agent-hardener/components/ModelGroupFields', () => ({
  ModelGroupFields: () => <div>model fields</div>,
}));
vi.mock('@agent-hardener/generated/api', () => ({
  getAgentHardenerListManifestsQueryKey: () => ['manifests'],
  useAgentHardenerCreateManifest: (config: Record<string, any>) => {
    state.createConfig = config;
    return state.create;
  },
  useAgentHardenerGetModelConfigDefaults: () => ({ data: { attack: { model: 'm' } } }),
}));
vi.mock('@nvidia/foundations-react-core', () => {
  const Box = ({ children }: { children?: ReactNode }) => <div>{children}</div>;
  return {
    AccordionRoot: Box,
    Button: ({ children, ...props }: React.ButtonHTMLAttributes<HTMLButtonElement>) => (
      <button {...props}>{children}</button>
    ),
    Flex: Box,
    Panel: Box,
    PageHeader: Box,
    RadioGroupRoot: ({ children, onValueChange }: { children?: ReactNode; onValueChange: (value: string) => void }) => (
      <div>
        {children}
        <button onClick={() => onValueChange('agent')}>choose agent source</button>
        <button onClick={() => onValueChange('project')}>choose project source</button>
      </div>
    ),
    Stack: Box,
    Text: Box,
  };
});
vi.mock('@nemo/common', async () => {
  const { Controller } = await import('react-hook-form');
  const Box = ({ children }: { children?: ReactNode }) => <div>{children}</div>;
  return {
    AccessibleTitle: Box,
    AccordionSection: Box,
    ControlledTextInput: ({ useControllerProps, formFieldProps }: Record<string, any>) => (
      <Controller
        {...useControllerProps}
        render={({ field }) => (
          <label>
            {formFieldProps?.slotLabel}
            <input
              aria-label={useControllerProps.name}
              value={field.value ?? ''}
              onChange={(event) => field.onChange(event.target.value)}
            />
            {formFieldProps?.slotHelp ? <span>{formFieldProps.slotHelp}</span> : null}
          </label>
        )}
      />
    ),
    ControlledSelect: ({ useControllerProps, items = [], formFieldProps }: Record<string, any>) => (
      <Controller
        {...useControllerProps}
        render={({ field }) => (
          <label>
            {formFieldProps?.slotLabel}
            <select
              aria-label={useControllerProps.name}
              value={field.value ?? ''}
              onChange={(event) => field.onChange(event.target.value)}
            >
              <option value="">Select</option>
              {items.map((item: { value: string; children?: ReactNode }) => (
                <option key={item.value} value={item.value}>{item.children}</option>
              ))}
            </select>
            {formFieldProps?.slotHelp ? <span>{formFieldProps.slotHelp}</span> : null}
          </label>
        )}
      />
    ),
    FileUpload: ({ files, onDropAccepted, onRemoveFile, helperText }: Record<string, any>) => (
      <div>
        <input
          aria-label="upload project"
          type="file"
          onChange={(event) => onDropAccepted(Array.from(event.target.files ?? []))}
        />
        <button onClick={onRemoveFile}>remove project upload</button>
        <span>{helperText}</span>
        <span>{files?.length ?? 0} files</span>
      </div>
    ),
    RadioCard: ({ label }: { label: string }) => <div>{label}</div>,
  };
});

import { NewAgentHardenerManifestRoute } from './routes/NewAgentHardenerManifestRoute';

describe('new manifest route', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    state.inspectAgentPending = false;
    state.uploadPending = false;
    state.inspectPending = false;
  });

  it('validates agent input, pre-fills inspected facts, and submits a registered-agent manifest', async () => {
    state.inspectAgent.mockImplementation((_vars: unknown, callbacks: Record<string, any>) => {
      callbacks.onSuccess({ port: 8123, secrets: ['KEY'], egress: ['example.com:443'] });
    });
    render(
      <MemoryRouter>
        <NewAgentHardenerManifestRoute />
      </MemoryRouter>
    );

    fireEvent.change(screen.getByLabelText('name'), { target: { value: 'manifest-one' } });
    fireEvent.click(screen.getByText('Create Manifest'));
    await waitFor(() => expect(state.create.mutate).not.toHaveBeenCalled());

    fireEvent.change(screen.getByLabelText('agent'), { target: { value: 'ws/agent' } });
    await waitFor(() => expect(state.inspectAgent).toHaveBeenCalled());
    expect(screen.getByLabelText('port')).toHaveProperty('value', '8123');
    expect(screen.getByLabelText('secrets')).toHaveProperty('value', 'KEY');
    expect(screen.getByLabelText('egress')).toHaveProperty('value', 'example.com:443');

    fireEvent.change(screen.getByLabelText('port'), { target: { value: '1.5' } });
    fireEvent.click(screen.getByText('Create Manifest'));
    await waitFor(() => expect(state.create.mutate).not.toHaveBeenCalled());

    fireEvent.change(screen.getByLabelText('port'), { target: { value: '8123' } });
    fireEvent.change(screen.getByLabelText('env'), { target: { value: 'A=1, B=2' } });
    fireEvent.click(screen.getByText('Create Manifest'));
    await waitFor(() => expect(state.create.mutate).toHaveBeenCalled());
    expect(state.create.mutate).toHaveBeenCalledWith(
      expect.objectContaining({
        data: expect.objectContaining({
          name: 'manifest-one',
          agent: 'ws/agent',
          port: 8123,
          env: { A: '1', B: '2' },
          egress: ['example.com:443'],
          secrets: ['KEY'],
        }),
      })
    );

    state.createConfig?.mutation.onSuccess();
    state.createConfig?.mutation.onError();
    expect(state.toast.success).toHaveBeenCalledWith('Manifest created.');
    expect(state.toast.error).toHaveBeenCalledWith(
      'Failed to create the manifest. Check the agent and try again.'
    );
  });

  it('uploads and inspects a project bundle, handles failures, and submits project fields', async () => {
    state.uploadProject.mockImplementation((_vars: unknown, callbacks: Record<string, any>) => {
      callbacks.onSuccess('ws/fileset');
    });
    state.inspectProject.mockImplementation((_vars: unknown, callbacks: Record<string, any>) => {
      callbacks.onSuccess({
        dockerfile: 'Dockerfile',
        start_command: '/bin/agent',
        binaries: ['python'],
        port: 9000,
        secrets: ['TOKEN'],
        egress: ['api.example.com'],
        env: { MODE: 'test' },
        warnings: ['warning one'],
        unresolved: ['dockerfile', 'start_command'],
      });
    });
    render(
      <MemoryRouter>
        <NewAgentHardenerManifestRoute />
      </MemoryRouter>
    );
    fireEvent.change(screen.getByLabelText('name'), { target: { value: 'project-one' } });
    fireEvent.click(screen.getByText('choose project source'));

    fireEvent.click(screen.getByText('Create Manifest'));
    await waitFor(() =>
      expect(state.toast.error).toHaveBeenCalledWith('Upload the project bundle first.')
    );

    state.uploadPending = true;
    state.inspectPending = true;
    fireEvent.change(screen.getByLabelText('upload project'), {
      target: { files: [new File(['zip'], 'project.zip')] },
    });
    await waitFor(() => expect(state.inspectProject).toHaveBeenCalled());
    expect(screen.getByText(/warning one/)).toBeTruthy();
    expect(screen.getByLabelText('dockerfile')).toHaveProperty('value', 'Dockerfile');
    expect(screen.getByLabelText('startCommand')).toHaveProperty('value', '/bin/agent');
    expect(screen.getByLabelText('port')).toHaveProperty('value', '9000');
    expect(screen.getByLabelText('env')).toHaveProperty('value', 'MODE=test');
    expect(screen.getByText(/Several were found/)).toBeTruthy();

    fireEvent.change(screen.getByLabelText('harness'), { target: { value: 'hermes' } });
    fireEvent.click(screen.getByTestId('relay-confirmed').querySelector('input')!);
    fireEvent.click(screen.getByText('Create Manifest'));
    await waitFor(() => expect(state.create.mutate).toHaveBeenCalled());
    expect(state.create.mutate).toHaveBeenCalledWith(
      expect.objectContaining({
        data: expect.objectContaining({
          source_type: 'project',
          project_fileset: 'ws/fileset',
          relay_integration_confirmed: true,
          harness: 'hermes',
          binaries: ['python'],
        }),
      })
    );

    fireEvent.click(screen.getByText('remove project upload'));
    expect(screen.queryByText(/warning one/)).toBeNull();

    state.uploadProject.mockImplementationOnce((_vars: unknown, callbacks: Record<string, any>) => {
      callbacks.onError();
    });
    fireEvent.change(screen.getByLabelText('upload project'), {
      target: { files: [new File(['zip'], 'bad.zip')] },
    });
    await waitFor(() =>
      expect(state.toast.error).toHaveBeenCalledWith('Could not upload the project bundle.')
    );

    state.uploadProject.mockImplementationOnce((_vars: unknown, callbacks: Record<string, any>) => {
      callbacks.onSuccess('ws/fileset2');
    });
    state.inspectProject.mockImplementationOnce((_vars: unknown, callbacks: Record<string, any>) => {
      callbacks.onError();
    });
    fireEvent.change(screen.getByLabelText('upload project'), {
      target: { files: [new File(['zip'], 'bad-inspect.zip')] },
    });
    await waitFor(() =>
      expect(state.toast.error).toHaveBeenCalledWith('Could not read the project bundle.')
    );
  });
});
