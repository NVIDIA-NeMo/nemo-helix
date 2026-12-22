// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { Spinner } from '@nvidia/foundations-react-core';
import type { FC } from 'react';

/**
 * Full-page wait while Studio checks the sign-in status. A whole-view spinner is the documented
 * exception for auth screens; it names the work it is doing.
 */
export const AuthPending: FC = () => (
  <main
    aria-busy="true"
    className="flex min-h-screen items-center justify-center bg-surface-sunken text-primary"
  >
    <Spinner size="medium" kind="default" slotDescription="Checking sign-in status..." />
  </main>
);
