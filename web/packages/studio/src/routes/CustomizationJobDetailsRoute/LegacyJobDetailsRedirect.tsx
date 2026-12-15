// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { ROUTE_PARAMS } from '@studio/constants/routes';
import { useWorkspaceFromPath } from '@studio/hooks/useWorkspaceFromPath';
import { getWorkspaceCustomizationJobDetailsRoute } from '@studio/routes/utils';
import { useRequiredPathParams } from '@studio/util/hooks/useRequiredPathParams';
import type { FC } from 'react';
import { Navigate, useLocation } from 'react-router';

/** Keeps links from before job details moved under `/fine-tune/jobs` working. */
export const LegacyJobDetailsRedirect: FC = () => {
  const workspace = useWorkspaceFromPath();
  const { customizationJobName } = useRequiredPathParams([ROUTE_PARAMS.customizationJobName]);
  const { search, hash } = useLocation();

  return (
    <Navigate
      replace
      to={`${getWorkspaceCustomizationJobDetailsRoute(workspace, customizationJobName)}${search}${hash}`}
    />
  );
};
