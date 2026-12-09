// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  formatEvaluatorScore,
  getTextWithCount,
  pluralize,
  toSentence,
} from '@nemo/common/src/utils/formatters';

describe('#pluralize', () => {
  it('keeps the singular for exactly one', () => {
    expect(pluralize('Experiment', 1)).toBe('Experiment');
  });

  it('pluralizes for zero and for several', () => {
    expect(pluralize('Experiment', 0)).toBe('Experiments');
    expect(pluralize('Experiment', 2)).toBe('Experiments');
  });

  it('uses a custom plural for irregular words', () => {
    expect(pluralize('entry', 2, 'entries')).toBe('entries');
  });
});

describe('#getTextWithCount', () => {
  it('should return the correct text with count using default suffix', () => {
    expect(getTextWithCount('test', 0)).toBe('0 tests');
    expect(getTextWithCount('test', 1)).toBe('1 test');
    expect(getTextWithCount('test', 2)).toBe('2 tests');
  });

  it('should return the correct text with count using plural', () => {
    expect(getTextWithCount('entry', 0, 'entries')).toBe('0 entries');
    expect(getTextWithCount('entry', 1, 'entries')).toBe('1 entry');
    expect(getTextWithCount('entry', 2, 'entries')).toBe('2 entries');
  });
});

describe('#toSentence', () => {
  it('adds a period to text that does not end a sentence', () => {
    expect(toSentence('Provider is ERROR: bad key')).toBe('Provider is ERROR: bad key.');
  });

  it('leaves text that already ends a sentence alone', () => {
    expect(toSentence('Model does not exist.')).toBe('Model does not exist.');
    expect(toSentence('Still starting?')).toBe('Still starting?');
    expect(toSentence('Done!')).toBe('Done!');
  });
});

describe('#formatEvaluatorScore', () => {
  it('renders integers as integers, never as percentages (ASE-667)', () => {
    expect(formatEvaluatorScore(1)).toBe('1');
    expect(formatEvaluatorScore(0)).toBe('0');
    expect(formatEvaluatorScore(1337)).toBe('1337');
  });

  it('trims trailing zeros on fractional values', () => {
    expect(formatEvaluatorScore(0.5)).toBe('0.5');
    expect(formatEvaluatorScore(0.603125)).toBe('0.603');
    expect(formatEvaluatorScore(0.899)).toBe('0.899');
  });

  it('returns a dash for nullish or non-finite values', () => {
    expect(formatEvaluatorScore(null)).toBe('-');
    expect(formatEvaluatorScore(undefined)).toBe('-');
    expect(formatEvaluatorScore(NaN)).toBe('-');
    expect(formatEvaluatorScore(Infinity)).toBe('-');
  });
});
