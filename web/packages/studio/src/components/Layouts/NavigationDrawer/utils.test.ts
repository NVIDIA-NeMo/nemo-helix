// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { prefetchHandlers } from '@studio/components/Layouts/NavigationDrawer/utils';

const noop = () => Promise.resolve();

describe('prefetchHandlers', () => {
  it('adds no handlers to a row with nothing to prefetch', () => {
    expect(prefetchHandlers(undefined)).toEqual({});
  });

  it('prefetches on mouse enter and on focus', () => {
    const prefetch = vi.fn(noop);
    const { onMouseEnter, onFocus } = prefetchHandlers(prefetch);

    onMouseEnter?.();
    onFocus?.();

    expect(prefetch).toHaveBeenCalledTimes(2);
  });
});
