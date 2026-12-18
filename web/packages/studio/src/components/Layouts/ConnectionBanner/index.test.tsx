// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { ConnectionBanner } from '@studio/components/Layouts/ConnectionBanner';
import { QueryClient, QueryClientProvider, onlineManager } from '@tanstack/react-query';
import { act, render, screen } from '@testing-library/react';

describe('ConnectionBanner', () => {
  afterEach(() => act(() => onlineManager.setOnline(true)));

  it('shows while offline and disappears once back online', () => {
    render(
      <QueryClientProvider client={new QueryClient()}>
        <ConnectionBanner />
      </QueryClientProvider>
    );
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();

    act(() => onlineManager.setOnline(false));
    expect(screen.getByRole('alert')).toBeInTheDocument();

    act(() => onlineManager.setOnline(true));
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  });
});
