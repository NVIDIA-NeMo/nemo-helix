// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { useWebSession } from '@studio/providers/auth/useWebSession';
import type { User } from 'oidc-client-ts';
import { useMemo } from 'react';
import { useAuth } from 'react-oidc-context';

export type AuthProfile = {
  /** Principal id the platform records as `created_by` on resources this user creates. */
  id?: string;
  name: string;
  email: string;
  workspace: string;
  state?: {
    path: string;
    search: string;
  };
};

const getWorkspace = (user: User) => {
  const email = user.profile.email ?? `${user.profile.unique_name}`;
  return email
    ? email.split('@')[0]
    : (user.profile.name?.replace(/\s+/g, '-').toLowerCase() ?? '');
};

export const getUserAuthProfile = (user: User): AuthProfile => ({
  name: user.profile.name ?? '',
  id: user.profile.sub,
  email: user.profile.email ?? `${user.profile.unique_name}`,
  workspace: getWorkspace(user),
  state: user.state as AuthProfile['state'],
});

export const useAuthProfile = (): AuthProfile | undefined => {
  const auth = useAuth();
  const user = auth?.user;
  const { isServerSession, session } = useWebSession();

  return useMemo(() => {
    if (isServerSession) {
      if (!session) {
        return undefined;
      }
      const name = session.email || session.id;
      return {
        id: session.id,
        name,
        email: session.email || session.id,
        workspace: name.split('@')[0],
      };
    }
    if (!user) {
      return undefined;
    }
    return getUserAuthProfile(user);
  }, [isServerSession, session, user]);
};
