// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  NETWORK_FAILURE_THRESHOLD,
  reportNetworkFailure,
  reportServerResponse,
} from '@nemo/sdk/src/utils/connectivity';
import { ConnectionBanner } from '@studio/components/Layouts/ConnectionBanner';
import { TestProviders } from '@studio/tests/util/TestProviders';
import { act, render, screen } from '@testing-library/react';

const renderBanner = () =>
  render(
    <TestProviders>
      <ConnectionBanner />
    </TestProviders>
  );

const failRequests = (count: number) => {
  act(() => {
    for (let attempt = 0; attempt < count; attempt += 1) reportNetworkFailure();
  });
};

describe('ConnectionBanner', () => {
  it('stays hidden while the server is reachable', () => {
    renderBanner();

    expect(screen.queryByTestId('connection-banner')).not.toBeInTheDocument();
  });

  it('stays hidden after a single failed request', () => {
    renderBanner();

    failRequests(1);

    expect(screen.queryByTestId('connection-banner')).not.toBeInTheDocument();
  });

  it('appears when requests keep failing and goes away once one succeeds', () => {
    renderBanner();

    failRequests(NETWORK_FAILURE_THRESHOLD);

    expect(screen.getByTestId('connection-banner')).toHaveTextContent(
      "Studio can't reach the server"
    );

    act(() => reportServerResponse());

    expect(screen.queryByTestId('connection-banner')).not.toBeInTheDocument();
  });

  it('appears while the browser is offline', () => {
    renderBanner();

    act(() => {
      window.dispatchEvent(new Event('offline'));
    });

    expect(screen.getByTestId('connection-banner')).toHaveTextContent("You're offline");

    act(() => {
      window.dispatchEvent(new Event('online'));
    });

    expect(screen.queryByTestId('connection-banner')).not.toBeInTheDocument();
  });
});
