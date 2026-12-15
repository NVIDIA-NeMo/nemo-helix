// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { ROUTES } from '@studio/constants/routes';
import { LegacyJobDetailsRedirect } from '@studio/routes/DataDesignerJobDetailsRoute/LegacyJobDetailsRedirect';
import { renderRoute } from '@studio/tests/util/render';
import { screen } from '@testing-library/react';
import { useLocation } from 'react-router';

const JobPage = () => {
  const { pathname, search } = useLocation();
  return <div>{`job page at ${pathname}${search}`}</div>;
};

describe('LegacyJobDetailsRedirect', () => {
  it('sends an old job link to the job under the Jobs tab, keeping its query', async () => {
    renderRoute(undefined, {
      history: '/workspaces/default/data-designer/my-job?tab=logs',
      routes: [
        {
          path: ROUTES.workspace.dataDesignerJobDetailsLegacy,
          element: <LegacyJobDetailsRedirect />,
        },
        { path: ROUTES.workspace.dataDesignerJobDetails, element: <JobPage /> },
      ],
    });

    expect(
      await screen.findByText('job page at /workspaces/default/data-designer/jobs/my-job?tab=logs')
    ).toBeInTheDocument();
  });
});
