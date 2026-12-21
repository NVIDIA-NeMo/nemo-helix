// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { usePageCommands } from '@studio/components/CommandPalette/pageCommands';
import { CREATE_SHORTCUT } from '@studio/components/CommandPalette/shortcuts';
import { EvaluationResultsDataView } from '@studio/components/dataViews/EvaluationResultsDataView';
import { MODEL_EVALUATION_FORM_ENABLED } from '@studio/constants/environment';
import { useWorkspaceFromPath } from '@studio/hooks/useWorkspaceFromPath';
import { getEvaluationNewRoute } from '@studio/routes/utils';
import type { FC } from 'react';
import { useNavigate } from 'react-router';

export const EvaluationResultsRoute: FC = () => {
  const workspace = useWorkspaceFromPath();
  const navigate = useNavigate();

  // The "Run Evaluation" button lives in EvaluationResultsLayout, which wraps only this page.
  usePageCommands([
    {
      id: 'create',
      title: 'Run evaluation',
      keywords: ['new', 'create', 'evaluate', 'benchmark'],
      shortcut: CREATE_SHORTCUT,
      enabled: MODEL_EVALUATION_FORM_ENABLED,
      perform: () => navigate(getEvaluationNewRoute(workspace)),
    },
  ]);

  return <EvaluationResultsDataView />;
};
