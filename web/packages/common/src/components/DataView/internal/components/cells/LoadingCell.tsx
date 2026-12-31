// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import React from 'react';

import { Skeleton } from '@nvidia/foundations-react-core';

/**
 * @remarks A plugin cell to render a loading state. Used for the loading state of a table.
 */
export function LoadingCell() {
  const [width] = React.useState(() => Math.floor(Math.random() * 40 + 60));
  return <Skeleton suppressHydrationWarning style={{ width: `${width}%` }} />;
}
