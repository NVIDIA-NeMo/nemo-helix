// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  hasActiveModelFilters,
  modelMetadataFilter,
  modelSizeFilter,
  toModelCapabilities,
  toModelModalities,
  toModelSizeBuckets,
  withSelectedOptions,
} from '@nemo/common/src/api/models/modelFilters';

const BILLION = 1_000_000_000;

describe('modelSizeFilter', () => {
  it('bounds a bucket on both sides', () => {
    expect(modelSizeFilter(['medium'])).toEqual({ $gte: 3 * BILLION, $lt: 10 * BILLION });
  });

  it('leaves the largest bucket open-ended', () => {
    expect(modelSizeFilter(['xlarge'])).toEqual({ $gte: 50 * BILLION });
  });

  it('sends several buckets as a JSON-encoded $or in bucket order', () => {
    const filter = modelSizeFilter(['xlarge', 'small']);

    expect(filter).toEqual({
      $or: JSON.stringify([{ $gte: 0, $lt: 3 * BILLION }, { $gte: 50 * BILLION }]),
    });
  });

  it('sends nothing with no buckets', () => {
    expect(modelSizeFilter([])).toBeUndefined();
  });
});

describe('known value guards', () => {
  it('keeps known values and drops the rest', () => {
    expect(toModelSizeBuckets(['large', 'huge', 'small'])).toEqual(['large', 'small']);
    expect(toModelCapabilities(['reasoning', 'flying'])).toEqual(['reasoning']);
    expect(toModelModalities(['image', ''])).toEqual(['image']);
  });
});

describe('withSelectedOptions', () => {
  const options = [{ value: 'llama', label: 'llama' }];

  it('keeps the options when every selection is already listed', () => {
    expect(withSelectedOptions(options, ['llama'])).toBe(options);
  });

  it('prepends selections the loaded options do not include', () => {
    expect(withSelectedOptions(options, ['llama', 'gemma'])).toEqual([
      { value: 'gemma', label: 'gemma' },
      ...options,
    ]);
  });

  it('leaves the options alone with no selection', () => {
    expect(withSelectedOptions(options)).toBe(options);
  });
});

describe('hasActiveModelFilters', () => {
  it('needs at least one filter with a value', () => {
    expect(hasActiveModelFilters({ providers: [], sizes: ['small'] })).toBe(true);
    expect(hasActiveModelFilters({ capabilities: [] })).toBe(false);
  });
});

describe('modelMetadataFilter', () => {
  it('matches any selected capability, modality, or size', () => {
    expect(
      modelMetadataFilter({
        capabilities: ['tool_calling', 'reasoning'],
        inputModalities: ['image'],
        sizes: ['small'],
      })
    ).toEqual({
      capabilities: { $in: ['tool_calling', 'reasoning'] },
      input_modalities: { $in: ['image'] },
      parameter_count: { $gte: 0, $lt: 3 * BILLION },
    });
  });

  it('sends nothing with no selections', () => {
    expect(modelMetadataFilter({ capabilities: [], inputModalities: [], sizes: [] })).toEqual({});
  });
});
