// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { ImportTracesModal } from '@studio/components/ImportTracesModal';
import { ingestTraceFiles } from '@studio/components/ImportTracesModal/ingestTraceFiles';
import { workspace1 } from '@studio/mocks/entity-store/projects';
import { mockAnalysisConfig } from '@studio/mocks/handlers/insights';
import { server } from '@studio/mocks/node';
import { renderRoute, screen, within } from '@studio/tests/util/render';
import { waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { useState } from 'react';

vi.mock('@studio/components/ImportTracesModal/ingestTraceFiles', async (importOriginal) => ({
  ...(await importOriginal<object>()),
  ingestTraceFiles: vi.fn(),
}));

const ingest = vi.mocked(ingestTraceFiles);

const workspace = workspace1.workspace;

/** What the model pickers show for the stored pair: the reference without its workspace. */
const storedModel = mockAnalysisConfig.default_model.split('/')[1] as string;

const renderModal = (onClose = () => {}) =>
  renderRoute(
    <ImportTracesModal open onClose={onClose} workspace={workspace} agent="email-triage" />
  );

const jsonFile = (name: string, value: unknown) =>
  new File([JSON.stringify(value)], name, { type: 'application/json' });

const atifFile = jsonFile('trace.json', {
  schema_version: 'ATIF-v1.5',
  agent: { name: 'email-triage' },
  steps: [],
});

const spansFile = jsonFile('spans.json', [
  { span_id: 's1', trace_id: 't1', started_at: '2026-01-01T00:00:00Z' },
]);

const choose = async (...files: File[]) => {
  await userEvent.setup().upload(await screen.findByTestId('dropzone'), files);
};

/** Takes the files tab, picks `files`, and turns the insights trigger off. */
const startImport = async (user: ReturnType<typeof userEvent.setup>, ...files: File[]) => {
  await user.click(await screen.findByRole('tab', { name: 'Select files' }));
  await choose(...files);
  await user.click(await screen.findByRole('checkbox', { name: /Run insights analysis/ }));
  await user.click(screen.getByRole('button', { name: /Import/ }));
};

beforeEach(() => {
  ingest.mockReset();
  ingest.mockResolvedValue({ results: [], agents: [] });
});

describe('ImportTracesModal', () => {
  it('opens on the skill handoff, with no import action to take from Studio', async () => {
    renderModal();

    expect(await screen.findByText('Coding agent prompt')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /^Import$/ })).not.toBeInTheDocument();
    expect(screen.queryByLabelText('Trace files')).not.toBeInTheDocument();
  });

  it('switches to the file picker when files are chosen as the method', async () => {
    const user = userEvent.setup();
    renderModal();

    await user.click(await screen.findByRole('tab', { name: 'Select files' }));

    expect(await screen.findByLabelText('Trace files')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /Import/ })).toBeDisabled();
    expect(screen.queryByText('Coding agent prompt')).not.toBeInTheDocument();
  });

  it('does not offer pasting trace JSON', async () => {
    const user = userEvent.setup();
    renderModal();

    await user.click(await screen.findByRole('tab', { name: 'Select files' }));

    expect(screen.queryByRole('textbox', { name: /paste/i })).not.toBeInTheDocument();
    expect(screen.queryByText(/Or paste JSON/)).not.toBeInTheDocument();
  });

  it('tags each chosen file with the format detected for it', async () => {
    const user = userEvent.setup();
    renderModal();

    await user.click(await screen.findByRole('tab', { name: 'Select files' }));
    await choose(atifFile, spansFile);

    const selected = await screen.findByRole('list', { name: 'Selected files' });
    const items = within(selected).getAllByRole('listitem');
    expect(items).toHaveLength(2);
    expect(within(items[0]).getByText('trace.json')).toBeInTheDocument();
    expect(within(items[0]).getByText('ATIF')).toBeInTheDocument();
    expect(within(items[1]).getByText('spans.json')).toBeInTheDocument();
    expect(within(items[1]).getByText('Spans')).toBeInTheDocument();
    expect(screen.queryByText('Drop files or click to select files')).not.toBeInTheDocument();
  });

  it('removes a single file when its tag is clicked, leaving the rest', async () => {
    const user = userEvent.setup();
    renderModal();

    await user.click(await screen.findByRole('tab', { name: 'Select files' }));
    await choose(atifFile, spansFile);

    await user.click(await screen.findByRole('button', { name: 'Remove file trace.json' }));

    await waitFor(() => expect(screen.queryByText('trace.json')).not.toBeInTheDocument());
    expect(screen.getByText('spans.json')).toBeInTheDocument();
  });

  it('explains a file it cannot route, and refuses to import it', async () => {
    const user = userEvent.setup();
    renderModal();

    await user.click(await screen.findByRole('tab', { name: 'Select files' }));
    await choose(jsonFile('otlp.json', { resourceSpans: [] }));

    expect(await screen.findByText(/OTLP JSON cannot be uploaded/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /Import/ })).toBeDisabled();
  });

  it('asks for a span source only once a spans file is chosen', async () => {
    const user = userEvent.setup();
    renderModal();

    await user.click(await screen.findByRole('tab', { name: 'Select files' }));
    await choose(atifFile);
    expect(screen.queryByLabelText('Span source')).not.toBeInTheDocument();

    await choose(spansFile);
    expect(await screen.findByLabelText('Span source')).toHaveValue('studio-upload');
  });

  it('closes itself once everything imported', async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    ingest.mockResolvedValue({
      results: [{ label: 'trace.json', status: 'success', message: '1 trajectory imported.' }],
      agents: ['email-triage'],
    });
    renderModal(onClose);

    await startImport(user, atifFile);

    await waitFor(() => expect(onClose).toHaveBeenCalled());
  });

  it('stays open on a failure so its reason can be read', async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    ingest.mockResolvedValue({
      results: [{ label: 'trace.json', status: 'error', message: 'Intake rejected step 2.' }],
      agents: [],
    });
    renderModal(onClose);

    await startImport(user, atifFile);

    expect(await screen.findByText('Intake rejected step 2.')).toBeInTheDocument();
    expect(onClose).not.toHaveBeenCalled();
  });

  it.each(['default_model', 'fast_model'] as const)(
    'opens options for %s Lightning and shows its warning with the model fields',
    async (role) => {
      server.use(
        http.get('*/analysis-configs/:agent', () =>
          HttpResponse.json({
            ...mockAnalysisConfig,
            [role]: 'default/nvidia_nemotron_3_5_lightning_30b',
          })
        )
      );
      const user = userEvent.setup();
      renderModal();
      await user.click(await screen.findByRole('tab', { name: 'Select files' }));
      const checkbox = screen.getByRole('checkbox', { name: /Run insights analysis/ });
      expect(checkbox).toBeChecked();
      expect(await screen.findByText(/known tool-calling failures/)).toBeVisible();
      expect(screen.getAllByText(/known tool-calling failures/)).toHaveLength(1);
      await waitFor(() => expect(screen.getByText('Default model')).toBeVisible());
      await user.click(screen.getByText('Insights options'));
      await waitFor(() => expect(screen.queryByText('Default model')).not.toBeVisible());
      expect(screen.queryByText(/known tool-calling failures/)).not.toBeVisible();
      expect(checkbox).toBeVisible();
      await user.click(checkbox);
      expect(screen.queryByText(/known tool-calling failures/)).not.toBeInTheDocument();
      expect(screen.queryByText('Insights options')).not.toBeInTheDocument();
      await user.click(checkbox);
      await waitFor(() => expect(screen.getByText('Default model')).toBeVisible());
    }
  );

  it('keeps the stored model pair after the modal is closed and reopened', async () => {
    const user = userEvent.setup();

    /** Owns `open` the way the routes that host the modal do. */
    const Harness = () => {
      const [open, setOpen] = useState(true);
      return (
        <>
          <button onClick={() => setOpen(true)}>Reopen</button>
          <ImportTracesModal
            open={open}
            onClose={() => setOpen(false)}
            workspace={workspace}
            agent="email-triage"
          />
        </>
      );
    };
    renderRoute(<Harness />);

    /** The model pair lives behind the accordion, so it has to be opened to be read. */
    const showModels = async () => {
      await user.click(await screen.findByRole('tab', { name: 'Select files' }));
      await user.click(await screen.findByText('Insights options'));
    };

    await showModels();
    await waitFor(() => expect(screen.getAllByText(storedModel)).toHaveLength(2));

    await user.click(screen.getByRole('button', { name: 'Cancel' }));
    await user.click(await screen.findByRole('button', { name: 'Reopen' }));
    await showModels();

    await waitFor(() => expect(screen.getAllByText(storedModel)).toHaveLength(2));
    expect(screen.queryByText('Select a default model')).not.toBeInTheDocument();
    expect(screen.queryByText('Select a fast model')).not.toBeInTheDocument();
  });

  it('drops a file whose read finishes after the modal was closed', async () => {
    const user = userEvent.setup();
    const Harness = () => {
      const [open, setOpen] = useState(true);
      return (
        <>
          <button onClick={() => setOpen(true)}>Reopen</button>
          <ImportTracesModal open={open} onClose={() => setOpen(false)} workspace={workspace} />
        </>
      );
    };
    renderRoute(<Harness />);

    let finishRead = () => {};
    const slowFile = jsonFile('slow.json', {});
    slowFile.text = () =>
      new Promise((resolve) => {
        finishRead = () => resolve(JSON.stringify({ schema_version: 'ATIF-v1.5', steps: [] }));
      });

    await user.click(await screen.findByRole('tab', { name: 'Select files' }));
    await choose(slowFile);
    await user.click(screen.getByRole('button', { name: 'Cancel' }));
    await user.click(await screen.findByRole('button', { name: 'Reopen' }));
    await user.click(await screen.findByRole('tab', { name: 'Select files' }));
    finishRead();

    expect(await screen.findByText(/Drop files or click/)).toBeInTheDocument();
    expect(screen.queryByText(/slow\.json/)).not.toBeInTheDocument();
  });

  /** The workspace-wide Traces page opens the same modal with no agent to attribute to. */
  describe('without an agent', () => {
    const renderWorkspaceModal = (onClose = () => {}) =>
      renderRoute(<ImportTracesModal open onClose={onClose} workspace={workspace} />);

    it('offers no insights trigger, because analysis is enabled one agent at a time', async () => {
      const user = userEvent.setup();
      renderWorkspaceModal();

      await user.click(await screen.findByRole('tab', { name: 'Select files' }));

      expect(await screen.findByLabelText('Trace files')).toBeInTheDocument();
      expect(screen.queryByText('Insights options')).not.toBeInTheDocument();
      expect(
        screen.queryByRole('checkbox', { name: /Run insights analysis/ })
      ).not.toBeInTheDocument();
    });

    it('imports without queueing analysis for the agents the files named', async () => {
      const user = userEvent.setup();
      const onClose = vi.fn();
      ingest.mockResolvedValue({
        results: [{ label: 'trace.json', status: 'success', message: '1 trajectory imported.' }],
        agents: ['email-triage'],
      });
      renderWorkspaceModal(onClose);

      await user.click(await screen.findByRole('tab', { name: 'Select files' }));
      await choose(atifFile);
      await user.click(screen.getByRole('button', { name: /Import/ }));

      await waitFor(() => expect(onClose).toHaveBeenCalled());
      expect(screen.queryByText('Insights')).not.toBeInTheDocument();
    });
  });
});
