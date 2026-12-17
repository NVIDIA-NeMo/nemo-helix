// @vitest-environment jsdom
// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import type { ReactNode } from 'react';
import { beforeEach, describe, expect, it, vi } from 'vitest';

const state = vi.hoisted(() => ({
  runs: { data: [{ name: 'prior', hitlog_fileset: 'ws/last-hitlog' }] },
  defaults: { attack: { model: 'default-model' } },
  uploadHitlog: { mutateAsync: vi.fn(async () => 'ws/hitlog'), isPending: false },
  uploadBenign: { mutateAsync: vi.fn(async () => 'ws/benign'), isPending: false },
  toast: { error: vi.fn(), success: vi.fn(), info: vi.fn(), warning: vi.fn() },
}));

vi.mock('@agent-hardener/api/filesets', () => ({
  useUploadHitlogFileset: () => state.uploadHitlog,
  useUploadBenignSuiteFileset: () => state.uploadBenign,
}));
vi.mock('@agent-hardener/components/ModelGroupFields', () => ({
  ModelGroupFields: () => <div>model group fields</div>,
}));
vi.mock('@agent-hardener/generated/api', () => ({
  useAgentHardenerGetModelConfigDefaults: () => ({ data: state.defaults }),
  useAgentHardenerListRuns: (
    _workspace: string,
    _params: unknown,
    options: { query: { enabled: boolean } }
  ) => {
    void options.query.enabled;
    return { data: state.runs };
  },
}));
vi.mock('@agent-hardener/host', () => ({ useToast: () => state.toast }));
vi.mock('@nvidia/foundations-react-core', () => {
  const Box = ({ children }: { children?: ReactNode }) => <div>{children}</div>;
  return {
    AccordionRoot: Box,
    Button: ({ children, ...props }: React.ButtonHTMLAttributes<HTMLButtonElement>) => (
      <button {...props}>{children}</button>
    ),
    Checkbox: ({ checked, onCheckedChange, attributes }: Record<string, any>) => (
      <input
        type="checkbox"
        aria-label={attributes?.CheckboxInput?.['aria-label']}
        checked={checked}
        onChange={(event) => onCheckedChange(event.target.checked)}
      />
    ),
    Flex: Box,
    FormField: ({ name, children }: { name: string; children?: ReactNode }) => (
      <div data-field={name}>{children}</div>
    ),
    SegmentedControl: ({ value, onValueChange }: { value: string; onValueChange: (value: string) => void }) => (
      <div data-field="mode">
        <button onClick={() => onValueChange('live')}>live {String(value === 'live')}</button>
        <button onClick={() => onValueChange('replay')}>replay {String(value === 'replay')}</button>
      </div>
    ),
    SelectContent: Box,
    SelectItem: Box,
    SelectListbox: Box,
    SelectRoot: ({ value, onValueChange, children }: { value: string; onValueChange: (value: string) => void; children?: ReactNode }) => (
      <div data-current={value}>
        {children}
        {['Light', 'Standard', 'Thorough', 'Manifest default', 'Upload CSV', 'Last run', 'Upload hitlog'].map((choice) => (
          <button key={choice} data-choice={choice} onClick={() => onValueChange(choice)}>{choice}</button>
        ))}
      </div>
    ),
    SelectTrigger: Box,
    Stack: Box,
    Text: Box,
    TextInput: (props: React.InputHTMLAttributes<HTMLInputElement>) => <input {...props} />,
  };
});
vi.mock('@nemo/common', () => ({
  AccordionSection: ({ children }: { children?: ReactNode }) => <div>{children}</div>,
  FileUpload: ({ label, files, onDropAccepted, onRemoveFile, helperText }: Record<string, any>) => (
    <div data-upload={label}>
      <input
        aria-label={`upload ${label}`}
        type="file"
        onChange={(event) => onDropAccepted(Array.from(event.target.files ?? []))}
      />
      <button onClick={onRemoveFile}>remove {label}</button>
      <span>{helperText}</span>
      <span>{files?.length ?? 0} files</span>
    </div>
  ),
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
        <button type="submit">Start</button>
        <button type="button" onClick={onClose}>close run</button>
      </form>
    ) : null,
}));

import { RunWarGameDialog } from './components/RunWarGameDialog';

const manifest = {
  port: 8123,
  defenders: ['guardrails'],
  attack_intensity: 'thorough',
  rounds: 3,
  models: { attack: { model: 'm' } },
} as never;

describe('RunWarGameDialog', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    state.uploadHitlog.mutateAsync.mockResolvedValue('ws/hitlog');
    state.uploadBenign.mutateAsync.mockResolvedValue('ws/benign');
  });

  it('seeds, edits, validates, uploads, and launches live and replay runs', async () => {
    const onStart = vi.fn();
    const onSaveDefault = vi.fn();
    const { rerender } = render(
      <RunWarGameDialog
        open={false}
        onClose={vi.fn()}
        workspace="ws"
        manifestName="manifest1"
        manifest={manifest}
        starting={false}
        savingDefault={false}
        onStart={onStart}
        onSaveDefault={onSaveDefault}
      />
    );
    rerender(
      <RunWarGameDialog
        open
        onClose={vi.fn()}
        workspace="ws"
        manifestName="manifest1"
        manifest={manifest}
        starting={false}
        savingDefault={false}
        onStart={onStart}
        onSaveDefault={onSaveDefault}
      />
    );

    expect((screen.getByDisplayValue('8123') as HTMLInputElement).value).toBe('8123');
    fireEvent.change(screen.getByDisplayValue('8123'), { target: { value: '80a90' } });
    fireEvent.change(screen.getByDisplayValue('3'), { target: { value: '2x' } });
    fireEvent.click(document.querySelector('[data-field="intensity"] [data-choice="Light"]')!);

    fireEvent.click(screen.getByLabelText('OpenShell policy defender'));
    fireEvent.click(screen.getByLabelText('Guardrails defender'));
    fireEvent.click(screen.getByLabelText('OpenShell policy defender'));
    fireEvent.click(screen.getByText('Start'));
    expect(state.toast.error).toHaveBeenCalledWith('Select at least one defender.');
    fireEvent.click(screen.getByLabelText('Guardrails defender'));
    fireEvent.click(screen.getByLabelText('OpenShell policy defender'));

    fireEvent.click(screen.getByText('Start'));
    await waitFor(() => expect(onStart).toHaveBeenCalled());
    expect(onStart).toHaveBeenLastCalledWith(
      expect.objectContaining({ defenders: ['guardrails', 'openshell'], attack_intensity: 'light', rounds: 2, port: 8090 })
    );
    fireEvent.click(screen.getByText('Save as default'));
    expect(onSaveDefault).toHaveBeenCalled();

    fireEvent.click(document.querySelector('[data-field="mode"] button:nth-child(2)')!);
    expect(screen.getByText(/Replays this manifest/)).toBeTruthy();
    const beforeReplay = onStart.mock.calls.length;
    fireEvent.click(screen.getByText('Start'));
    await waitFor(() => expect(onStart.mock.calls.length).toBeGreaterThan(beforeReplay));
    expect(onStart).toHaveBeenLastCalledWith(expect.objectContaining({ replay_hitlog_fileset: 'ws/last-hitlog' }));

    fireEvent.click(document.querySelector('[data-field="replaySource"] [data-choice="Upload hitlog"]')!);
    fireEvent.click(screen.getByText('Start'));
    expect(state.toast.error).toHaveBeenCalledWith('Upload a hitlog file to replay first.');

    fireEvent.change(screen.getByLabelText('upload Hitlog'), {
      target: { files: [new File(['hit'], 'hit.jsonl')] },
    });
    await waitFor(() => expect(state.uploadHitlog.mutateAsync).toHaveBeenCalled());
    expect(screen.getByText('Uploaded — ready to replay.')).toBeTruthy();
    const beforeUploadedHitlog = onStart.mock.calls.length;
    fireEvent.click(screen.getByText('Start'));
    await waitFor(() => expect(onStart.mock.calls.length).toBeGreaterThan(beforeUploadedHitlog));
    expect(onStart).toHaveBeenLastCalledWith(expect.objectContaining({ replay_hitlog_fileset: 'ws/hitlog' }));

    state.uploadHitlog.mutateAsync.mockRejectedValueOnce(new Error('hitlog failed'));
    fireEvent.change(screen.getByLabelText('upload Hitlog'), {
      target: { files: [new File(['hit'], 'bad.jsonl')] },
    });
    await waitFor(() => expect(state.toast.error).toHaveBeenCalledWith('Failed to upload the hitlog file.'));
    fireEvent.click(screen.getByText('remove Hitlog'));
    fireEvent.change(screen.getByLabelText('upload Hitlog'), { target: { files: [] } });

    fireEvent.click(document.querySelector('[data-field="replaySource"] [data-choice="Last run"]')!);
    fireEvent.click(document.querySelector('[data-field="benignSource"] [data-choice="Upload CSV"]')!);
    fireEvent.click(screen.getByText('Start'));
    expect(state.toast.error).toHaveBeenCalledWith('Upload a benign suite CSV first.');
    fireEvent.change(screen.getByLabelText('upload Benign suite'), {
      target: { files: [new File(['csv'], 'suite.csv')] },
    });
    await waitFor(() => expect(state.uploadBenign.mutateAsync).toHaveBeenCalled());
    const beforeUploadedBenign = onStart.mock.calls.length;
    fireEvent.click(screen.getByText('Start'));
    await waitFor(() => expect(onStart.mock.calls.length).toBeGreaterThan(beforeUploadedBenign));
    expect(onStart).toHaveBeenLastCalledWith(expect.objectContaining({ benign_suite_fileset: 'ws/benign' }));

    state.uploadBenign.mutateAsync.mockRejectedValueOnce(new Error('benign failed'));
    fireEvent.change(screen.getByLabelText('upload Benign suite'), {
      target: { files: [new File(['csv'], 'bad.csv')] },
    });
    await waitFor(() => expect(state.toast.error).toHaveBeenCalledWith('Failed to upload the benign suite file.'));
    fireEvent.click(screen.getByText('remove Benign suite'));
    fireEvent.change(screen.getByLabelText('upload Benign suite'), { target: { files: [] } });
  });

  it('handles no prior hitlog, missing manifest, and close', () => {
    state.runs = { data: [] };
    const onClose = vi.fn();
    render(
      <RunWarGameDialog
        open
        onClose={onClose}
        workspace="ws"
        manifestName="manifest1"
        starting={false}
        savingDefault
        onStart={vi.fn()}
        onSaveDefault={vi.fn()}
      />
    );
    expect((screen.getByDisplayValue('1') as HTMLInputElement).value).toBe('1');
    fireEvent.click(document.querySelector('[data-field="mode"] button:nth-child(2)')!);
    expect(screen.getByText(/No previous run of this manifest/)).toBeTruthy();
    fireEvent.click(screen.getByText('Start'));
    expect(state.toast.error).toHaveBeenCalledWith(
      'No previous run of this manifest has recorded hits — run a live attack once, or upload a hitlog.'
    );
    fireEvent.click(screen.getByText('close run'));
    expect(onClose).toHaveBeenCalled();
  });
});
