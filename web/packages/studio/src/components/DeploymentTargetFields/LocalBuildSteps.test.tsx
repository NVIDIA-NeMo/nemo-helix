// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { LocalBuildSteps } from '@studio/components/DeploymentTargetFields/LocalBuildSteps';
import { PLATFORM_BASE_URL } from '@studio/constants/environment';
import { server } from '@studio/mocks/node';
import { render, screen, waitFor } from '@studio/tests/util/render';
import { http, HttpResponse } from 'msw';

describe('LocalBuildSteps', () => {
  it('fills in the platform and release from cluster info and publishes on Kubernetes', async () => {
    render(<LocalBuildSteps workspace="default" agentName="my-agent" mode="k8s" />);

    await waitFor(() =>
      expect(document.body).toHaveTextContent(
        /--platform linux\/amd64 --nemo-version 0\.10\.0 --publish --registry REGISTRY/
      )
    );
    expect(screen.getByText(/replacing REGISTRY with your registry/)).toBeInTheDocument();
    expect(screen.queryByText(/PLATFORM with/)).not.toBeInTheDocument();
  });

  it('asks for the platform and release when cluster info is unavailable', async () => {
    server.use(
      http.get(`${PLATFORM_BASE_URL}/cluster-info`, () => new HttpResponse(null, { status: 404 }))
    );
    render(<LocalBuildSteps workspace="default" agentName="my-agent" mode="docker" />);

    expect(
      await screen.findByText(/PLATFORM with your nodes' platform.*VERSION with the published/)
    ).toBeInTheDocument();
    expect(document.body).toHaveTextContent(/--platform PLATFORM --nemo-version VERSION/);
    expect(document.body).not.toHaveTextContent(/--publish/);
  });
});
