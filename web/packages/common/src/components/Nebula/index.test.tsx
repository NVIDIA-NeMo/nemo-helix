// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { Nebula } from '@nemo/common/src/components/Nebula';
import { render, waitFor } from '@testing-library/react';

describe('Nebula', () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('stops its frame loop when unmounted', async () => {
    const requestFrame = vi.spyOn(window, 'requestAnimationFrame');
    const cancelFrame = vi.spyOn(window, 'cancelAnimationFrame');
    const { unmount } = render(<Nebula variant="sphere" />);

    await waitFor(() => expect(requestFrame.mock.calls.length).toBeGreaterThan(1));
    unmount();

    expect(cancelFrame).toHaveBeenCalledWith(requestFrame.mock.results.at(-1)?.value);
    const framesAtUnmount = requestFrame.mock.calls.length;
    await new Promise((resolve) => setTimeout(resolve, 100));
    expect(requestFrame).toHaveBeenCalledTimes(framesAtUnmount);
  });
});
