// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { trimTrailingSlashes } from './url';

describe('trimTrailingSlashes', () => {
  it.each([
    ['https://example.com/', 'https://example.com'],
    ['https://example.com/api///', 'https://example.com/api'],
    ['https://example.com', 'https://example.com'],
    ['/', ''],
    ['', ''],
  ])('turns %j into %j', (input, expected) => {
    expect(trimTrailingSlashes(input)).toBe(expected);
  });

  it('handles a long run of slashes quickly', () => {
    expect(trimTrailingSlashes(`a${'/'.repeat(100_000)}b`)).toBe(`a${'/'.repeat(100_000)}b`);
  });
});
