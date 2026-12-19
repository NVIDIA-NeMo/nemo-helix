// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { usePackageAgent } from '@studio/api/agents/usePackageAgent';
import { PLATFORM_BASE_URL } from '@studio/constants/environment';
import { server } from '@studio/mocks/node';
import { TestProviders } from '@studio/tests/util/TestProviders';
import { act, renderHook, waitFor } from '@testing-library/react';
import { http, HttpResponse } from 'msw';

const jobsUrl = `${PLATFORM_BASE_URL}/apis/agents/v2/workspaces/:workspace/jobs/package`;

describe('usePackageAgent submit errors', () => {
  it('ignores a rejection from a superseded submission', async () => {
    const releases: (() => void)[] = [];
    const gates = [0, 1].map(() => new Promise<void>((resolve) => releases.push(resolve)));
    const details = ['stale rejection', 'current rejection'];
    let calls = 0;
    server.use(
      http.get(jobsUrl, () => HttpResponse.json({ data: [], total: 0 })),
      http.post(jobsUrl, async () => {
        const index = calls++;
        await gates[index];
        return HttpResponse.json({ detail: details[index] }, { status: 422 });
      })
    );
    const { result } = renderHook(
      () => usePackageAgent({ workspace: 'default', agentName: 'my-agent' }),
      { wrapper: TestProviders }
    );

    act(() => result.current.packageAgent({}));
    await waitFor(() => expect(calls).toBe(1));
    act(() => result.current.packageAgent({}));
    await waitFor(() => expect(calls).toBe(2));

    releases[0]();
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(result.current.submitError).toBeNull();

    releases[1]();
    await waitFor(() => expect(result.current.submitError).not.toBeNull());
  });
});
