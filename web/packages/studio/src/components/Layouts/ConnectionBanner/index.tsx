// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { Banner } from '@nvidia/foundations-react-core';
import { useConnectionStatus } from '@studio/hooks/useConnectionStatus';
import type { FC } from 'react';

export const ConnectionBanner: FC = () => {
  const status = useConnectionStatus();
  if (status === 'online') {
    return null;
  }
  // Grid child of PageLayout: the `banner` area spans the full width above the AppBar.
  return (
    <Banner kind="global" status="error" role="alert" className="[grid-area:banner]">
      {status === 'offline'
        ? "You're offline. Check your internet connection. Studio will reconnect automatically."
        : "Can't reach the server. Studio will keep retrying automatically."}
    </Banner>
  );
};
