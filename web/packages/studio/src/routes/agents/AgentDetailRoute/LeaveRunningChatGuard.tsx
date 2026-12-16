// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { ConfirmationModal } from '@nemo/common/src/components/ConfirmationModal';
import { useRef, type FC } from 'react';
import { useBeforeUnload, useBlocker } from 'react-router';

interface LeaveRunningChatGuardProps {
  isRunning: boolean;
}

export const LeaveRunningChatGuard: FC<LeaveRunningChatGuardProps> = ({ isRunning }) => {
  const blocker = useBlocker(isRunning);
  const isLeavingRef = useRef(false);

  useBeforeUnload((event) => {
    if (isRunning) {
      event.preventDefault();
    }
  });

  if (blocker.state !== 'blocked') {
    return null;
  }

  return (
    <ConfirmationModal
      open
      title="Leave while the agent is running?"
      description="The agent is still running. If you leave, the progress in this chat will be lost."
      submitButtonText="Leave"
      cancelButtonText="Stay"
      suppressResultToasts
      onConfirm={() => {
        isLeavingRef.current = true;
        blocker.proceed();
        return true;
      }}
      onClose={() => {
        if (isLeavingRef.current) {
          isLeavingRef.current = false;
          return;
        }
        blocker.reset();
      }}
    />
  );
};
