// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { MockToastProvider } from '@nemo/common/src/tests/MockToastProvider';
import type { FilesetOutput } from '@nemo/sdk/generated/platform/schema';
import { NewModelFilesetButton } from '@studio/components/NewModelFilesetButton';
import { PLATFORM_BASE_URL } from '@studio/constants/environment';
import { ROUTE_PARAMS } from '@studio/constants/routes';
import { server } from '@studio/mocks/node';
import { FilesetDetailTab } from '@studio/routes/FilesetDetailRoute/constants';
import { getFilesetDetailRoute } from '@studio/routes/utils';
import { mockUseNavigate, mockUseParams } from '@studio/tests/util/mockUseParams';
import { render, screen } from '@studio/tests/util/render';
import { waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';

const WS = 'default';
const FILESETS_URL = `${PLATFORM_BASE_URL}/apis/files/v2/workspaces/:workspace/filesets`;
const HF_URL = 'https://huggingface.co/Qwen/Qwen2.5-0.5B-Instruct';

describe('NewModelFilesetButton', () => {
  const navigate = vi.fn();
  let createBody: Partial<FilesetOutput> | undefined;

  beforeEach(() => {
    navigate.mockReset();
    createBody = undefined;
    mockUseParams({ [ROUTE_PARAMS.workspace]: WS });
    mockUseNavigate(navigate);
    server.use(
      http.get(FILESETS_URL, () =>
        HttpResponse.json({
          data: [],
          pagination: {
            page: 1,
            page_size: 1,
            current_page_size: 0,
            total_pages: 1,
            total_results: 0,
          },
        })
      ),
      http.post(FILESETS_URL, async ({ request }) => {
        createBody = (await request.json()) as Partial<FilesetOutput>;
        return HttpResponse.json({
          id: `fs-${createBody.name}`,
          workspace: WS,
          description: '',
          metadata: {},
          custom_fields: {},
          project: WS,
          created_at: '2026-01-01T00:00:00Z',
          updated_at: '2026-01-01T00:00:00Z',
          ...createBody,
        });
      })
    );
  });

  it('opens and closes with only onOpenChange passed, and reports each change', async () => {
    const user = userEvent.setup();
    const onOpenChange = vi.fn();
    render(
      <MockToastProvider>
        <NewModelFilesetButton onOpenChange={onOpenChange} />
      </MockToastProvider>
    );

    await user.click(screen.getByRole('button', { name: 'Create Model Fileset' }));
    const panel = await screen.findByRole('dialog');
    expect(onOpenChange).toHaveBeenLastCalledWith(true);

    await user.click(within(panel).getByRole('button', { name: 'Cancel' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
    expect(onOpenChange).toHaveBeenLastCalledWith(false);
  });

  it('creates a model fileset in the panel and opens it', async () => {
    const user = userEvent.setup();
    render(
      <MockToastProvider>
        <NewModelFilesetButton />
      </MockToastProvider>
    );

    await user.click(screen.getByRole('button', { name: 'Create Model Fileset' }));
    const panel = await screen.findByRole('dialog');
    expect(within(panel).getByText('New Model Fileset')).toBeInTheDocument();

    await user.click(within(panel).getByRole('textbox', { name: 'HuggingFace URL' }));
    await user.paste(HF_URL);
    await waitFor(() =>
      expect(within(panel).getByRole('textbox', { name: 'Name' })).toHaveValue(
        'qwen2.5-0.5b-instruct'
      )
    );
    await user.click(within(panel).getByRole('button', { name: 'Create Model Fileset' }));

    await waitFor(() => expect(navigate).toHaveBeenCalledTimes(1));
    expect(createBody?.purpose).toBe('model');
    expect(navigate).toHaveBeenCalledWith(
      getFilesetDetailRoute(WS, 'qwen2.5-0.5b-instruct', { tab: FilesetDetailTab.Card })
    );
  });
});
