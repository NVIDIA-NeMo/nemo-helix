// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { Button, StatusMessage } from '@nvidia/foundations-react-core';
import type { FC } from 'react';

export interface SignedOutProps {
  onSignIn: () => void;
}

/**
 * Full-page state shown after an explicit sign-out or an expired ID token. One primary action,
 * no retry: the only way forward is to sign in again.
 */
export const SignedOut: FC<SignedOutProps> = ({ onSignIn }) => (
  <main className="flex min-h-screen items-center justify-center bg-surface-sunken px-6 text-primary">
    <StatusMessage
      className="w-full max-w-[420px]"
      slotHeading={<h1>You have been signed out</h1>}
      slotSubheading="Your Studio session has ended. Please sign in to access NeMo Studio"
      slotFooter={
        <Button color="brand" onClick={onSignIn}>
          Sign in
        </Button>
      }
    />
  </main>
);
