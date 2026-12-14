// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { ErrorMessage } from '@nemo/common/src/components/ErrorMessage';
import { LoadingButton } from '@nemo/common/src/components/LoadingButton';
import { IconError } from '@nemo/icons/icons';
import { Button, Flex } from '@nvidia/foundations-react-core';
import { useAuthSignOut } from '@studio/providers/auth';
import { useState, type FC } from 'react';

export interface AuthErrorProps {
  canSignIn: boolean;
  canSignOut: boolean;
  onSignIn: () => void;
}

/**
 * Full-page state shown when the web-session check itself failed. The failure is recoverable, so
 * Refresh is the primary action and sits last (right). The user's sign-in state is unknown here, so
 * at most one secondary action is offered: Sign in when Studio has a sign-in flow, otherwise Sign
 * out when it has a server session to end.
 */
export const AuthError: FC<AuthErrorProps> = ({ canSignIn, canSignOut, onSignIn }) => {
  const signOut = useAuthSignOut();
  const [isSigningOut, setIsSigningOut] = useState(false);

  const handleSignOut = async () => {
    setIsSigningOut(true);
    try {
      await signOut();
    } finally {
      setIsSigningOut(false);
    }
  };

  return (
    <main className="min-h-screen bg-surface-sunken text-primary">
      <ErrorMessage
        height="100vh"
        header="Unable to verify session"
        message={
          canSignIn
            ? "Studio couldn't check your sign-in status. Refresh the page to try again, or sign in again."
            : canSignOut
              ? "Studio couldn't check your sign-in status. Refresh the page to try again, or sign out."
              : "Studio couldn't check your sign-in status. Refresh the page to try again."
        }
        slotMedia={<IconError className="size-16 stroke-2 text-feedback-danger" />}
        slotFooter={
          <Flex gap="density-sm" justify="center" className="flex-wrap">
            {canSignIn ? (
              <Button color="neutral" kind="secondary" disabled={isSigningOut} onClick={onSignIn}>
                Sign in
              </Button>
            ) : (
              canSignOut && (
                <LoadingButton
                  color="neutral"
                  kind="secondary"
                  loading={isSigningOut}
                  onClick={handleSignOut}
                >
                  {isSigningOut ? 'Signing out…' : 'Sign out'}
                </LoadingButton>
              )
            )}
            {/* The primary action always sits last, on the right. */}
            <Button color="brand" disabled={isSigningOut} onClick={() => window.location.reload()}>
              Refresh Page
            </Button>
          </Flex>
        }
      />
    </main>
  );
};
