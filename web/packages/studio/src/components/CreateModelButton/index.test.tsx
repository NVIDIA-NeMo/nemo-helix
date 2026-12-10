// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { CreateModelButton } from '@studio/components/CreateModelButton';
import { ROUTES } from '@studio/constants/routes';
import { getWorkspaceBaseModelsRoute } from '@studio/routes/utils';
import { renderRoute, screen } from '@studio/tests/util/render';
import userEvent from '@testing-library/user-event';
import { useLocation } from 'react-router';

const NewModelPage = () => {
  const location = useLocation();
  return <p>create model form {location.search}</p>;
};

describe('CreateModelButton', () => {
  it("opens the Create Model page with the catalog's search and filters", async () => {
    const user = userEvent.setup();
    const catalogSearch = new URLSearchParams({ search: 'llama', capability: 'chat' });
    renderRoute(undefined, {
      history: getWorkspaceBaseModelsRoute('default', { searchParams: catalogSearch }),
      routes: [
        { path: ROUTES.workspace.baseModels, element: <CreateModelButton /> },
        { path: ROUTES.workspace.baseModelsNew, element: <NewModelPage /> },
      ],
    });

    await user.click(await screen.findByRole('button', { name: 'Create Model' }));

    expect(await screen.findByText(`create model form ?${catalogSearch}`)).toBeInTheDocument();
  });
});
