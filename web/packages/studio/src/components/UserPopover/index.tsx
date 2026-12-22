// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { ReportTraceModal } from '@studio/components/ReportTraceModal';
import { UserMenu } from '@studio/components/UserMenu';
import { useHelixVersionLabel } from '@studio/components/UserPopover/useHelixVersionLabel';
import { TELEMETRY_ENABLED } from '@studio/constants/environment';
import { useAuthProfile } from '@studio/providers/auth/useAuthProfile';
import { useAuthSignOut } from '@studio/providers/auth/useWebSession';
import { useState } from 'react';

export const UserPopover = () => {
  const [openModal, setOpenModal] = useState<'trace' | undefined>(undefined);
  const profile = useAuthProfile();
  const signOut = useAuthSignOut();
  const versionLabel = useHelixVersionLabel();

  if (!profile && !TELEMETRY_ENABLED && !versionLabel) {
    return null;
  }

  return (
    <span data-tour="nav-user">
      <UserMenu
        profile={profile}
        onSignOut={signOut}
        onReportTrace={TELEMETRY_ENABLED ? () => setOpenModal('trace') : undefined}
        versionLabel={versionLabel}
      />
      {openModal === 'trace' && (
        <ReportTraceModal open={openModal === 'trace'} onClose={() => setOpenModal(undefined)} />
      )}
    </span>
  );
};
