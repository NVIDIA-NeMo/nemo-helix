// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { FC } from 'react';
import { generatePath, Navigate, useParams } from 'react-router';

interface LegacyAgentJobRedirectProps {
  to: string;
}

export const LegacyAgentJobRedirect: FC<LegacyAgentJobRedirectProps> = ({ to }) => (
  <Navigate to={generatePath(to, useParams())} replace />
);
