// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { useIdleRoutePrefetch } from '@studio/routes/useIdleRoutePrefetch';
import { renderHook } from '@testing-library/react';

const { startIdlePrefetch, stop } = vi.hoisted(() => {
  const stop = vi.fn();
  return { stop, startIdlePrefetch: vi.fn(() => stop) };
});

vi.mock('@studio/routes/idlePrefetch', () => ({ startIdlePrefetch }));

const prefetch = () => Promise.resolve();

describe('useIdleRoutePrefetch', () => {
  beforeEach(() => {
    startIdlePrefetch.mockClear();
    stop.mockClear();
  });

  it('stays off in unit tests unless enabled explicitly', () => {
    renderHook(() => useIdleRoutePrefetch([prefetch]));

    expect(startIdlePrefetch).not.toHaveBeenCalled();
  });

  it('starts the queue with the given pages and stops it on unmount', () => {
    const prefetches = [prefetch];
    const { unmount } = renderHook(() => useIdleRoutePrefetch(prefetches, true));

    expect(startIdlePrefetch).toHaveBeenCalledWith(prefetches);
    unmount();
    expect(stop).toHaveBeenCalledTimes(1);
  });

  it('restarts the queue only when the list changes', () => {
    const first = [prefetch];
    const { rerender } = renderHook(({ list }) => useIdleRoutePrefetch(list, true), {
      initialProps: { list: first },
    });

    rerender({ list: first });
    expect(startIdlePrefetch).toHaveBeenCalledTimes(1);

    const second = [prefetch, prefetch];
    rerender({ list: second });
    expect(stop).toHaveBeenCalledTimes(1);
    expect(startIdlePrefetch).toHaveBeenLastCalledWith(second);
  });
});
