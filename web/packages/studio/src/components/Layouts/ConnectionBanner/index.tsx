// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { ConnectivityStatus } from '@nemo/sdk/src/utils/connectivity';
import { Banner } from '@nvidia/foundations-react-core';
import { useConnectivityStatus } from '@studio/hooks/useConnectivityStatus';
import type { FC } from 'react';

interface BannerCopy {
  readonly heading: string;
  readonly subheading: string;
}

const COPY: Readonly<Record<Exclude<ConnectivityStatus, 'online'>, BannerCopy>> = {
  offline: {
    heading: "You're offline",
    subheading:
      "Studio can't reach the server without a network connection. This page's data refreshes automatically when you're back online.",
  },
  unreachable: {
    heading: "Studio can't reach the server",
    subheading:
      "NeMo Helix isn't responding. Studio keeps trying and refreshes this page's data automatically once it reconnects.",
  },
};

/**
 * Tells the user plainly when Studio can't reach the server, so a page waiting on paused
 * requests doesn't look like it's still loading. It can't be dismissed and clears itself once
 * the connection is back.
 */
export const ConnectionBanner: FC = () => {
  const status = useConnectivityStatus();
  if (status === 'online') return null;

  const { heading, subheading } = COPY[status];
  return (
    <div role="alert" data-testid="connection-banner" className="sticky top-0 z-10">
      <Banner kind="header" status="error" slotSubheading={subheading}>
        {heading}
      </Banner>
    </div>
  );
};
