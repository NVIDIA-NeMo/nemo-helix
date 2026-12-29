// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { Agent } from '@nemo/sdk/generated/agents/schema/Agent';
import { PLATFORM_BASE_URL } from '@studio/constants/environment';
import { server } from '@studio/mocks/node';
import { AgentFilesetRow } from '@studio/routes/agents/AgentDetailRoute/overview/AgentFilesetRow';
import { render, screen } from '@studio/tests/util/render';
import { http, HttpResponse } from 'msw';

const FILESET_URL = `${PLATFORM_BASE_URL}/apis/files/v2/workspaces/:workspace/filesets/:name`;
const PINNED = 'a'.repeat(40);
const LOCAL = { type: 'local', path: '/data' };

const serveFilesets = (filesets: Record<string, object>) =>
  server.use(
    http.get(FILESET_URL, ({ params }) => {
      const { workspace, name } = params;
      const storage = filesets[`${workspace}/${name}`];
      return storage
        ? HttpResponse.json({ workspace, name, storage })
        : HttpResponse.json({ detail: 'Not found' }, { status: 404 });
    })
  );

const renderRow = (fileset?: string) =>
  render(
    <AgentFilesetRow
      workspace="ws"
      agent={{ name: 'calc', workspace: 'ws', reference: { fileset } } as Agent}
    />
  );

describe('AgentFilesetRow', () => {
  it('links to the ethos fileset when the agent has no reference', async () => {
    serveFilesets({ 'ws/calc-ethos': LOCAL });
    renderRow();

    expect(await screen.findByRole('link', { name: 'calc-ethos' })).toHaveAttribute(
      'href',
      '/workspaces/ws/filesets/calc-ethos'
    );
  });

  it('prefers the referenced fileset, in the workspace it names', async () => {
    serveFilesets({ 'ws/calc-ethos': LOCAL, 'shared/calc-src': LOCAL });
    renderRow('shared/calc-src');

    expect(await screen.findByRole('link', { name: 'shared/calc-src' })).toHaveAttribute(
      'href',
      '/workspaces/shared/filesets/calc-src'
    );
  });

  it('resolves a bare reference in the agent workspace', async () => {
    serveFilesets({ 'ws/calc-src': LOCAL });
    renderRow('calc-src');

    expect(await screen.findByRole('link', { name: 'calc-src' })).toHaveAttribute(
      'href',
      '/workspaces/ws/filesets/calc-src'
    );
  });

  it('shows a dash when there is no reference and no ethos fileset', async () => {
    serveFilesets({});
    renderRow();

    expect(await screen.findByText('—')).toBeInTheDocument();
    expect(screen.queryByRole('link')).not.toBeInTheDocument();
  });

  it('flags a referenced fileset that does not exist', async () => {
    serveFilesets({ 'ws/calc-ethos': LOCAL });
    renderRow('ws/gone');

    expect(await screen.findByText('gone (not found)')).toBeInTheDocument();
    expect(screen.queryByRole('link')).not.toBeInTheDocument();
  });

  it.each([
    ['main', 'Tracking main at aaaaaaa'],
    [undefined, 'Pinned to aaaaaaa'],
  ])('shows the revision of a GitHub fileset tracking %s', async (tracked, text) => {
    serveFilesets({
      'ws/calc-ethos': {
        type: 'github',
        owner: 'acme',
        repo: 'agents',
        revision: PINNED,
        original_revision: tracked,
      },
    });
    renderRow();

    expect(await screen.findByText(text)).toBeInTheDocument();
  });
});
