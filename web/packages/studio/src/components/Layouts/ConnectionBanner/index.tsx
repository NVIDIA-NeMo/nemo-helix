// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { Banner, Text } from '@nvidia/foundations-react-core';
import { useConnectionStatus } from '@studio/hooks/useConnectionStatus';
import type { FC } from 'react';

export const ConnectionBanner: FC = () => {
  const status = useConnectionStatus();
  if (status === 'online') {
    return null;
  }
  return (
    <Banner kind="inline" status="error" className="sticky top-0 z-10" role="alert">
      <Text kind="label/semibold/sm">
        {status === 'offline' ? "You're offline" : "Can't reach the server"}
      </Text>
      <Text kind="body/regular/sm">
        {status === 'offline'
          ? 'Check your internet connection. Studio will reconnect automatically.'
          : 'Studio will keep retrying automatically.'}
      </Text>
    </Banner>
  );
};
