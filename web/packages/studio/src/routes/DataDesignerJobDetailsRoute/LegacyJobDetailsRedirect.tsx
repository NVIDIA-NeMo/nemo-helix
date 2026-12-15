// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { ROUTE_PARAMS } from '@studio/constants/routes';
import { useWorkspaceFromPath } from '@studio/hooks/useWorkspaceFromPath';
import { getDataDesignerJobDetailsRoute } from '@studio/routes/utils';
import { useRequiredPathParams } from '@studio/util/hooks/useRequiredPathParams';
import type { FC } from 'react';
import { Navigate, useLocation } from 'react-router';

/** Keeps links from before job details moved under the Jobs tab working. */
export const LegacyJobDetailsRedirect: FC = () => {
  const workspace = useWorkspaceFromPath();
  const { dataDesignerJobName } = useRequiredPathParams([ROUTE_PARAMS.dataDesignerJobName]);
  const { search, hash } = useLocation();

  return (
    <Navigate
      replace
      to={`${getDataDesignerJobDetailsRoute(workspace, dataDesignerJobName)}${search}${hash}`}
    />
  );
};
