// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { ErrorMessage } from '@nemo/common/src/components/ErrorMessage';
import { LockClosed } from '@nemo/icons/icons';
import { Button } from '@nvidia/foundations-react-core';
import { useAuthProfile } from '@studio/providers/auth/useAuthProfile';
import { getWorkspaceDetailsDefaultRoute } from '@studio/routes/utils';
import { useNavigate } from 'react-router';

/**
 * Shown when the workspace access check returns 403. The error is terminal for this workspace, so
 * the only action leaves it for the user's own workspace; retrying or going back would land on the
 * same screen.
 */
export const UnauthorizedWorkspace = () => {
  const navigate = useNavigate();
  const profile = useAuthProfile();

  return (
    <ErrorMessage
      header="You don't have access to this workspace"
      message="You don't have permission to view this workspace. Contact the workspace owner to request access."
      slotMedia={<LockClosed className="size-16 stroke-2" />}
      slotFooter={
        <Button
          color="brand"
          onClick={() =>
            navigate(profile?.workspace ? getWorkspaceDetailsDefaultRoute(profile.workspace) : '/')
          }
        >
          Go to Dashboard
        </Button>
      }
    />
  );
};
