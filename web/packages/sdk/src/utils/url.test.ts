// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { trimSlashes, trimTrailingSlashes } from './url';

const MANY = 100_000;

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

  it('handles a huge run of slashes that is not at the end in linear time', () => {
    const input = `${'/'.repeat(MANY)}x`;
    const start = performance.now();
    expect(trimTrailingSlashes(input)).toBe(input);
    expect(performance.now() - start).toBeLessThan(250);
  });

  it('trims a huge trailing run quickly', () => {
    const start = performance.now();
    expect(trimTrailingSlashes(`a${'/'.repeat(MANY)}`)).toBe('a');
    expect(trimTrailingSlashes('/'.repeat(MANY))).toBe('');
    expect(performance.now() - start).toBeLessThan(250);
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

  it('handles huge runs of slashes in linear time', () => {
    const slashes = '/'.repeat(MANY);
    const start = performance.now();
    expect(trimSlashes(`${slashes}x${slashes}y`)).toBe(`x${slashes}y`);
    expect(trimSlashes(`${slashes}x${slashes}`)).toBe('x');
    expect(trimSlashes(slashes)).toBe('');
    expect(performance.now() - start).toBeLessThan(250);
  });
});
