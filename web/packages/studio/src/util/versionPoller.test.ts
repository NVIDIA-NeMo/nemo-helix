// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  createVersionPoller,
  fetchStudioVersion,
  type StudioVersion,
  VERSION_FOCUS_CHECK_MIN_MS,
  VERSION_POLL_INTERVAL_MS,
  VERSION_POLL_MAX_BACKOFF_MS,
} from '@studio/util/versionPoller';

const SAME: StudioVersion = { build: 'build-a', revision: 'abc' };
const NEW: StudioVersion = { build: 'build-b', revision: 'def' };

describe('createVersionPoller', () => {
  let hidden = false;

  beforeEach(() => {
    vi.useFakeTimers();
    hidden = false;
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  const startPoller = (fetchVersion: () => Promise<StudioVersion>) => {
    const onNewVersion = vi.fn();
    const poller = createVersionPoller({
      currentBuild: 'build-a',
      fetchVersion,
      onNewVersion,
      isHidden: () => hidden,
      random: () => 0.5, // no jitter
    });
    poller.start();
    return { poller, onNewVersion };
  };

  it('keeps quiet while the server serves the same build', async () => {
    const fetchVersion = vi.fn().mockResolvedValue(SAME);
    const { poller, onNewVersion } = startPoller(fetchVersion);

    await vi.advanceTimersByTimeAsync(VERSION_POLL_INTERVAL_MS * 3);

    expect(fetchVersion).toHaveBeenCalledTimes(3);
    expect(onNewVersion).not.toHaveBeenCalled();
    poller.stop();
  });

  it('reports a new build once and stops polling', async () => {
    const fetchVersion = vi.fn().mockResolvedValue(NEW);
    const { onNewVersion } = startPoller(fetchVersion);

    await vi.advanceTimersByTimeAsync(VERSION_POLL_INTERVAL_MS);
    expect(onNewVersion).toHaveBeenCalledExactlyOnceWith(NEW);

    await vi.advanceTimersByTimeAsync(VERSION_POLL_INTERVAL_MS * 3);
    window.dispatchEvent(new Event('focus'));
    await vi.advanceTimersByTimeAsync(0);
    expect(fetchVersion).toHaveBeenCalledTimes(1);
  });

  it('backs off while checks fail and resets after a success', async () => {
    const fetchVersion = vi.fn().mockRejectedValue(new Error('down'));
    const { poller } = startPoller(fetchVersion);

    await vi.advanceTimersByTimeAsync(VERSION_POLL_INTERVAL_MS);
    expect(fetchVersion).toHaveBeenCalledTimes(1);

    // 2x after one failure
    await vi.advanceTimersByTimeAsync(VERSION_POLL_INTERVAL_MS * 2 - 1);
    expect(fetchVersion).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(1);
    expect(fetchVersion).toHaveBeenCalledTimes(2);

    // 4x is past the cap after two failures
    fetchVersion.mockResolvedValue(SAME);
    await vi.advanceTimersByTimeAsync(VERSION_POLL_MAX_BACKOFF_MS - 1);
    expect(fetchVersion).toHaveBeenCalledTimes(2);
    await vi.advanceTimersByTimeAsync(1);
    expect(fetchVersion).toHaveBeenCalledTimes(3);

    // success resets to the base interval
    await vi.advanceTimersByTimeAsync(VERSION_POLL_INTERVAL_MS);
    expect(fetchVersion).toHaveBeenCalledTimes(4);
    poller.stop();
  });

  it('checks when the tab regains focus, at most once per throttle window', async () => {
    const fetchVersion = vi.fn().mockResolvedValue(SAME);
    const { poller } = startPoller(fetchVersion);

    await vi.advanceTimersByTimeAsync(VERSION_FOCUS_CHECK_MIN_MS);
    window.dispatchEvent(new Event('focus'));
    await vi.advanceTimersByTimeAsync(0);
    expect(fetchVersion).toHaveBeenCalledTimes(1);

    window.dispatchEvent(new Event('focus'));
    await vi.advanceTimersByTimeAsync(0);
    expect(fetchVersion).toHaveBeenCalledTimes(1);
    poller.stop();
  });

  it('does not poll while hidden and checks when the tab becomes visible', async () => {
    hidden = true;
    const fetchVersion = vi.fn().mockResolvedValue(NEW);
    const { onNewVersion } = startPoller(fetchVersion);

    await vi.advanceTimersByTimeAsync(VERSION_POLL_INTERVAL_MS * 3);
    expect(fetchVersion).not.toHaveBeenCalled();

    hidden = false;
    document.dispatchEvent(new Event('visibilitychange'));
    await vi.advanceTimersByTimeAsync(0);
    expect(onNewVersion).toHaveBeenCalledExactlyOnceWith(NEW);
  });

  it('does nothing after stop', async () => {
    const fetchVersion = vi.fn().mockResolvedValue(NEW);
    const { poller, onNewVersion } = startPoller(fetchVersion);

    poller.stop();
    await vi.advanceTimersByTimeAsync(VERSION_POLL_INTERVAL_MS * 3);
    window.dispatchEvent(new Event('focus'));
    await vi.advanceTimersByTimeAsync(0);

    expect(fetchVersion).not.toHaveBeenCalled();
    expect(onNewVersion).not.toHaveBeenCalled();
  });
});

describe('fetchStudioVersion', () => {
  const URL = 'http://localhost/studio/version.json';

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('returns the served build', async () => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      new Response(JSON.stringify(NEW), { status: 200 })
    );
    await expect(fetchStudioVersion(URL)).resolves.toEqual(NEW);
  });

  it('rejects a non-OK response', async () => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response(null, { status: 404 }));
    await expect(fetchStudioVersion(URL)).rejects.toThrow('HTTP 404');
  });

  it('rejects a body without a build', async () => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      new Response(JSON.stringify({ revision: 'abc' }), { status: 200 })
    );
    await expect(fetchStudioVersion(URL)).rejects.toThrow('unexpected body');
  });
});
