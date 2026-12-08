// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { getListExperimentsQueryKey } from '@nemo/sdk/generated/platform/experiments';
import type { ExperimentResponse } from '@nemo/sdk/generated/platform/schema';
import { ExperimentCreateModal } from '@studio/components/ExperimentCreateModal';
import { mockApiUrl } from '@studio/mocks/mockApiUrl';
import { server } from '@studio/mocks/node';
import { render, screen } from '@studio/tests/util/render';
import { waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';

const WORKSPACE = 'test-workspace';

describe('ExperimentCreateModal type', () => {
  /** Stubs the create call, and returns what it was sent. */
  const stubCreate = () => {
    const sent: { body?: Record<string, unknown> } = {};
    server.use(
      http.post(mockApiUrl(getListExperimentsQueryKey, ':workspace'), async ({ request }) => {
        sent.body = (await request.json()) as Record<string, unknown>;
        const response: ExperimentResponse = {
          id: 'new-id',
          workspace: WORKSPACE,
          default_sort: '-created_at',
          name: String(sent.body.name),
          type: sent.body.type as ExperimentResponse['type'],
        };
        return HttpResponse.json(response, { status: 201 });
      })
    );
    return sent;
  };

  const create = async (name: string) => {
    await userEvent.type(await screen.findByRole('textbox', { name: 'Name' }), name);
    await userEvent.click(screen.getByRole('button', { name: 'Create' }));
  };

  it('opens on the type the caller says the experiment is for', async () => {
    render(
      <ExperimentCreateModal open onClose={vi.fn()} workspace={WORKSPACE} defaultType="model" />
    );
    expect(await screen.findByRole('radio', { name: 'Model' })).toBeChecked();
    expect(screen.getByRole('radio', { name: 'Agent' })).not.toBeChecked();
  });

  it('is unspecified when the caller gives no type', async () => {
    render(<ExperimentCreateModal open onClose={vi.fn()} workspace={WORKSPACE} />);
    expect(await screen.findByRole('radio', { name: 'Not specified' })).toBeChecked();
  });

  it('sends the chosen type, and hands the created experiment back before closing', async () => {
    const sent = stubCreate();
    const onCreated = vi.fn();
    const onClose = vi.fn();
    render(
      <ExperimentCreateModal
        open
        onClose={onClose}
        onCreated={onCreated}
        workspace={WORKSPACE}
        defaultType="model"
      />
    );

    await userEvent.click(await screen.findByRole('radio', { name: 'Agent' }));
    await create('my-experiment');

    await waitFor(() => expect(onCreated).toHaveBeenCalledTimes(1));
    expect(sent.body).toMatchObject({ name: 'my-experiment', type: 'agent' });
    expect(onCreated).toHaveBeenCalledWith(
      expect.objectContaining({ name: 'my-experiment', type: 'agent' })
    );
    expect(onClose).toHaveBeenCalled();
  });

  it('sends an explicit null type when none is chosen', async () => {
    const sent = stubCreate();
    render(<ExperimentCreateModal open onClose={vi.fn()} workspace={WORKSPACE} />);

    await create('untyped-experiment');

    await waitFor(() => expect(sent.body).toBeDefined());
    expect(sent.body).toHaveProperty('type', null);
  });
});
