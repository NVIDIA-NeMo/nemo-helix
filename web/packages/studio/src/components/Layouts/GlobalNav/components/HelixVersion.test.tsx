// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { HelixVersion } from '@studio/components/Layouts/GlobalNav/components/HelixVersion';
import { PLATFORM_BASE_URL } from '@studio/constants/environment';
import { server } from '@studio/mocks/node';
import { render, screen, waitFor } from '@studio/tests/util/render';
import { http, HttpResponse } from 'msw';

const serveClusterInfo = (body: Record<string, string>) => {
  const served = vi.fn();
  server.use(
    http.get(`${PLATFORM_BASE_URL}/cluster-info`, () => {
      served();
      return HttpResponse.json(body);
    })
  );
  return served;
};

describe('HelixVersion', () => {
  it('shows the release version', async () => {
    serveClusterInfo({
      platform_version: '0.11.1',
      revision: 'd24f2a7718ecd7d9cf388edb749e562f4ce514bc',
    });
    render(<HelixVersion />);
    expect(await screen.findByText('NeMo Helix 0.11.1')).toBeInTheDocument();
  });

  it('shows the short commit for a build that is not a release', async () => {
    serveClusterInfo({
      platform_version: '0.11.1.post313.dev0+4fca016ac1',
      revision: '4fca016ac1',
    });
    render(<HelixVersion />);
    expect(await screen.findByText('NeMo Helix @ 4fca016')).toBeInTheDocument();
  });

  it('shows nothing when the platform reports neither', async () => {
    const served = serveClusterInfo({ platform_version: 'dev', revision: 'dev' });
    render(<HelixVersion />);
    await waitFor(() => expect(served).toHaveBeenCalled());
    expect(screen.queryByText(/NeMo Helix/)).not.toBeInTheDocument();
  });
});
