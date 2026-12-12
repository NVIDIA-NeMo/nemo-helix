// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { ROUTES } from '@studio/constants/routes';
import {
  anonymizerEvaluateJob,
  anonymizerEvaluateJobHandlers,
  anonymizerJobResult,
} from '@studio/mocks/handlers/anonymizer';
import { server } from '@studio/mocks/node';
import { useBreadcrumbs } from '@studio/providers/breadcrumbs/useBreadcrumbs';
import { AnonymizerEvaluateJobDetailRoute } from '@studio/routes/AnonymizerEvaluateJobDetailRoute';
import { useResultPreview } from '@studio/routes/AnonymizerJobDetailRoute/useResultPreview';
import {
  getAnonymizerEvaluateJobRoute,
  getAnonymizerJobRoute,
  getWorkspaceAnonymizerRoute,
} from '@studio/routes/utils';
import { renderRoute, screen, within } from '@studio/tests/util/render';

vi.mock('@studio/routes/AnonymizerJobDetailRoute/useResultPreview', () => ({
  useResultPreview: vi.fn(() => ({
    rows: [{ text: 'Hello John', text_replaced: 'Hello [NAME]' }],
    textColumn: 'text',
    isLoading: false,
    error: null,
  })),
}));

vi.mock('@studio/api/datasets/useDatasetFileContent', () => ({
  useDatasetFileContent: () => ({ data: undefined, error: null, isLoading: false }),
}));

const EvaluateRoute = AnonymizerEvaluateJobDetailRoute!;

const BreadcrumbLinks = () => {
  const { breadcrumbs } = useBreadcrumbs();
  return (
    <nav aria-label="breadcrumbs">
      {breadcrumbs.map((item) =>
        item.href ? (
          <a key={item.href} href={item.href}>
            {item.slotLabel}
          </a>
        ) : null
      )}
    </nav>
  );
};

describe('AnonymizerEvaluateJobDetailRoute', () => {
  it('shows the evaluation summary, results and logs from the evaluate job', async () => {
    const result = anonymizerJobResult('my-eval');
    server.use(
      ...anonymizerEvaluateJobHandlers(
        () => [anonymizerEvaluateJob('my-eval', 'my-job')],
        () => [result]
      )
    );

    renderRoute(undefined, {
      history: getAnonymizerEvaluateJobRoute('default', 'my-eval'),
      routes: [
        {
          path: ROUTES.workspace.anonymizerEvaluateJob,
          element: (
            <>
              <BreadcrumbLinks />
              <EvaluateRoute />
            </>
          ),
        },
      ],
    });

    expect(await screen.findByText('Evaluation Details')).toBeInTheDocument();

    const breadcrumbs = within(screen.getByRole('navigation', { name: 'breadcrumbs' }));
    expect(breadcrumbs.getByRole('link', { name: 'Anonymizer' })).toHaveAttribute(
      'href',
      getWorkspaceAnonymizerRoute('default')
    );
    expect(breadcrumbs.getByRole('link', { name: 'my-job' })).toHaveAttribute(
      'href',
      getAnonymizerJobRoute('default', 'my-job')
    );

    expect(await screen.findByText(result.name)).toBeInTheDocument();
    expect(await screen.findByText('Hello John')).toBeInTheDocument();
    expect(vi.mocked(useResultPreview)).toHaveBeenCalledWith('default', result.artifact_url);
    expect(screen.getByText('Logs')).toBeInTheDocument();
  });
});
