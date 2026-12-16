// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { trimSlashes, trimTrailingSlashes } from './url';

describe('trimTrailingSlashes', () => {
  it.each([
    ['', ''],
    ['abc', 'abc'],
    ['abc/', 'abc'],
    ['abc///', 'abc'],
    ['///', ''],
    ['/', ''],
    ['/a/b/', '/a/b'],
    ['a//b//', 'a//b'],
    ['/a', '/a'],
    ['https://host/base//', 'https://host/base'],
  ])('trims %j to %j', (input, expected) => {
    expect(trimTrailingSlashes(input)).toBe(expected);
  });
});

describe('trimSlashes', () => {
  it.each([
    ['', ''],
    ['abc', 'abc'],
    ['/abc', 'abc'],
    ['abc/', 'abc'],
    ['///abc///', 'abc'],
    ['///', ''],
    ['/', ''],
    ['/a/b/', 'a/b'],
    ['//a//b//', 'a//b'],
  ])('trims %j to %j', (input, expected) => {
    expect(trimSlashes(input)).toBe(expected);
  });
});
