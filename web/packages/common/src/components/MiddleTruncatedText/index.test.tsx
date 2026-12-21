// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { truncateMiddleToWidth } from '@nemo/common/src/components/MiddleTruncatedText';

describe('truncateMiddleToWidth', () => {
  beforeEach(() => {
    vi.spyOn(HTMLCanvasElement.prototype, 'getContext').mockReturnValue(null);
  });

  it('returns text that already fits unchanged', () => {
    expect(truncateMiddleToWidth('nemotron', '16px sans-serif', 64)).toBe('nemotron');
  });

  it('keeps both ends of text that does not fit and ellipsizes the middle', () => {
    expect(truncateMiddleToWidth('nvidia-nemotron-ultra', '16px sans-serif', 80)).toBe(
      'nvidi…ltra'
    );
  });
});
