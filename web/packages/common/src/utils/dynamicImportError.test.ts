// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { isDynamicImportError } from '@nemo/common/src/utils/dynamicImportError';

describe('isDynamicImportError', () => {
  it.each([
    'Failed to fetch dynamically imported module: http://localhost/studio/assets/Page-abc.js',
    'error loading dynamically imported module: http://localhost/studio/assets/Page-abc.js',
    'Importing a module script failed.',
    'Unable to preload CSS for /studio/assets/Page-abc.css',
  ])('recognizes "%s"', (message) => {
    expect(isDynamicImportError(new TypeError(message))).toBe(true);
  });

  it.each([new Error('Request failed with status 500'), 'Importing a module script failed.', null])(
    'ignores %s',
    (error) => {
      expect(isDynamicImportError(error)).toBe(false);
    }
  );
});
