// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { createContext, useContext } from 'react';

interface IdTokenStatus {
  expiresAtMs: number | undefined;
  isActive: boolean;
  isExpired: boolean;
}

export const IdTokenStatusContext = createContext<IdTokenStatus | undefined>(undefined);

export const useIdTokenStatus = (): IdTokenStatus | undefined => useContext(IdTokenStatusContext);
