// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { browserPage } from '@nemo/common/src/utils/browserPage';
import { NewVersionNotifier } from '@studio/components/NewVersionNotifier';
import { fetchStudioVersion, VERSION_POLL_INTERVAL_MS } from '@studio/util/versionPoller';
import { act, fireEvent, render, screen } from '@testing-library/react';

vi.mock('@studio/util/versionPoller', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@studio/util/versionPoller')>();
  return { ...actual, fetchStudioVersion: vi.fn() };
});

const advancePastOnePoll = () =>
  act(async () => {
    await vi.advanceTimersByTimeAsync(VERSION_POLL_INTERVAL_MS * 1.1 + 1);
  });

describe('NewVersionNotifier', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.mocked(fetchStudioVersion).mockReset();
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it('shows nothing while the server serves the same build', async () => {
    vi.mocked(fetchStudioVersion).mockResolvedValue({ build: 'build-a', revision: 'abc' });
    render(<NewVersionNotifier currentBuild="build-a" />);

    await advancePastOnePoll();
    await advancePastOnePoll();

    expect(fetchStudioVersion).toHaveBeenCalled();
    expect(screen.queryByText('A new version of Studio is available.')).not.toBeInTheDocument();
  });

  it('offers a reload once the server serves a new build', async () => {
    vi.mocked(fetchStudioVersion).mockResolvedValue({ build: 'build-b', revision: 'def' });
    const reload = vi.spyOn(browserPage, 'reload').mockImplementation(() => {});
    render(<NewVersionNotifier currentBuild="build-a" />);

    await advancePastOnePoll();
    expect(screen.getByText('A new version of Studio is available.')).toBeInTheDocument();
    expect(
      screen.getByText('Reload to get the latest build. Unsaved changes on this page will be lost.')
    ).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: 'Reload' }));
    expect(reload).toHaveBeenCalledTimes(1);

    // Once per tab: polling stopped once the new build was seen.
    await advancePastOnePoll();
    expect(fetchStudioVersion).toHaveBeenCalledTimes(1);
    expect(screen.getAllByText('A new version of Studio is available.')).toHaveLength(1);
  });

  it('goes away when dismissed', async () => {
    vi.mocked(fetchStudioVersion).mockResolvedValue({ build: 'build-b', revision: 'def' });
    render(<NewVersionNotifier currentBuild="build-a" />);

    await advancePastOnePoll();
    fireEvent.click(screen.getByRole('button', { name: 'Dismiss notification' }));

    expect(screen.queryByText('A new version of Studio is available.')).not.toBeInTheDocument();
  });

  it('does not check without a build id (dev server, tests)', async () => {
    render(<NewVersionNotifier currentBuild={undefined} />);
    await advancePastOnePoll();
    expect(fetchStudioVersion).not.toHaveBeenCalled();
  });
});
