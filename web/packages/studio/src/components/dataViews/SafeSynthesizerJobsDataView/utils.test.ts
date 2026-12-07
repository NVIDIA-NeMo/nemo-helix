// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { GenerateJob } from '@nemo/sdk/generated/safe-synthesizer/schema';
import {
  isCancellableJob,
  isDeletableJob,
} from '@studio/components/dataViews/SafeSynthesizerJobsDataView/utils';

describe('GenerateJobsDataView utils', () => {
  describe('isCancellableJob', () => {
    it('should return true for "created" status', () => {
      const status: GenerateJob['status'] = 'created';
      expect(isCancellableJob(status)).toBe(true);
    });

    it('should return true for "pending" status', () => {
      const status: GenerateJob['status'] = 'pending';
      expect(isCancellableJob(status)).toBe(true);
    });

    it('should return true for "active" status', () => {
      const status: GenerateJob['status'] = 'active';
      expect(isCancellableJob(status)).toBe(true);
    });

    it.each<GenerateJob['status']>(['queued', 'pausing', 'paused', 'resuming'])(
      'should return true for "%s" status',
      (status) => {
        expect(isCancellableJob(status)).toBe(true);
      }
    );

    it('should return false for "completed" status', () => {
      const status: GenerateJob['status'] = 'completed';
      expect(isCancellableJob(status)).toBe(false);
    });

    it('should return false for "error" status', () => {
      const status: GenerateJob['status'] = 'error';
      expect(isCancellableJob(status)).toBe(false);
    });

    it('should return false for "cancelled" status', () => {
      const status: GenerateJob['status'] = 'cancelled';
      expect(isCancellableJob(status)).toBe(false);
    });

    it('should return false for "cancelling" status', () => {
      const status: GenerateJob['status'] = 'cancelling';
      expect(isCancellableJob(status)).toBe(false);
    });
  });

  describe('isDeletableJob', () => {
    it.each<GenerateJob['status']>(['completed', 'error', 'cancelled', 'creation_pending'])(
      'should return true for "%s" status',
      (status) => {
        expect(isDeletableJob(status)).toBe(true);
      }
    );

    it.each<GenerateJob['status']>(['created', 'pending', 'active', 'cancelling', undefined])(
      'should return false for "%s" status',
      (status) => {
        expect(isDeletableJob(status)).toBe(false);
      }
    );
  });
});
