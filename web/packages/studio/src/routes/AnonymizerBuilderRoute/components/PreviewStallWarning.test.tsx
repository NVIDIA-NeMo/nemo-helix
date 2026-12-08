// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { PreviewStallWarning } from '@studio/routes/AnonymizerBuilderRoute/components/PreviewStallWarning';
import { PREVIEW_STALL_WARNING_SECONDS } from '@studio/routes/AnonymizerBuilderRoute/constants';
import { act, render, screen } from '@testing-library/react';

describe('PreviewStallWarning', () => {
  beforeEach(() => {
    vi.useFakeTimers();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it('warns only once the preview has been quiet past the threshold', () => {
    render(<PreviewStallWarning lastActivityAt={new Date()} />);

    act(() => {
      vi.advanceTimersByTime((PREVIEW_STALL_WARNING_SECONDS - 1) * 1000);
    });
    expect(screen.queryByText(/No progress for/)).not.toBeInTheDocument();

    act(() => {
      vi.advanceTimersByTime(2000);
    });
    expect(screen.getByText(/No progress for 2m/)).toBeInTheDocument();
  });

  it('renders nothing when the preview is not running', () => {
    const { container } = render(<PreviewStallWarning lastActivityAt={undefined} />);

    expect(container).toBeEmptyDOMElement();
  });
});
