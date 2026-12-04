// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  type ConnectivityStatus,
  getConnectivityStatus,
  subscribeConnectivity,
} from '@nemo/sdk/src/utils/connectivity';
import { useSyncExternalStore } from 'react';

/** Whether Studio can reach the server. Re-renders only when that changes. */
export const useConnectivityStatus = (): ConnectivityStatus =>
  useSyncExternalStore(subscribeConnectivity, getConnectivityStatus, getConnectivityStatus);
