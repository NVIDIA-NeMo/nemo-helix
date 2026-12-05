// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { ToastProvider } from '@nemo/common/src/providers/toast/ToastProvider';
import { browserPage } from '@nemo/common/src/utils/browserPage';
import { NewVersionNotifier } from '@studio/components/NewVersionNotifier';
import { NEW_VERSION_MESSAGE } from '@studio/components/NewVersionNotifier/NewVersionToast';
import { fetchStudioVersion, VERSION_POLL_INTERVAL_MS } from '@studio/util/versionPoller';
import { act, fireEvent, render, screen } from '@testing-library/react';

vi.mock('@studio/util/versionPoller', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@studio/util/versionPoller')>();
  return { ...actual, fetchStudioVersion: vi.fn() };
});

const renderNotifier = (currentBuild: string | undefined) =>
  render(
    <ToastProvider>
      <NewVersionNotifier currentBuild={currentBuild} />
    </ToastProvider>
  );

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
    renderNotifier('build-a');

    await advancePastOnePoll();
    await advancePastOnePoll();

    expect(fetchStudioVersion).toHaveBeenCalled();
    expect(screen.queryByText(NEW_VERSION_MESSAGE, { exact: false })).not.toBeInTheDocument();
  });

  it('offers a reload once the server serves a new build', async () => {
    vi.mocked(fetchStudioVersion).mockResolvedValue({ build: 'build-b', revision: 'def' });
    const reload = vi.spyOn(browserPage, 'reload').mockImplementation(() => {});
    renderNotifier('build-a');

    await advancePastOnePoll();
    expect(screen.getByText(NEW_VERSION_MESSAGE, { exact: false })).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: 'Reload' }));
    expect(reload).toHaveBeenCalledTimes(1);

    // One toast per tab: polling stopped once the new build was seen.
    await advancePastOnePoll();
    expect(fetchStudioVersion).toHaveBeenCalledTimes(1);
    expect(screen.getAllByText(NEW_VERSION_MESSAGE, { exact: false })).toHaveLength(1);
  });

  it('does not check without a build id (dev server, tests)', async () => {
    renderNotifier(undefined);
    await advancePastOnePoll();
    expect(fetchStudioVersion).not.toHaveBeenCalled();
  });
});
