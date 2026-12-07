// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { StartSelection } from '@studio/components/CreateFilesetStart/types';
import type { DataDesignerGeneratedState } from '@studio/routes/DataDesignerJobBuildRoute/aiSeed';
import { getDataDesignerJobBuildRoute } from '@studio/routes/utils';
import { useNavigate } from 'react-router';

/** Hands a chosen way in to the build canvas: blank, seeded from a template, or from an AI draft. */
export const useStartHandoff = (workspace: string) => {
  const navigate = useNavigate();

  return (selection: StartSelection) => {
    switch (selection.optionId) {
      case 'scratch':
        navigate(getDataDesignerJobBuildRoute(workspace));
        break;
      case 'template':
        navigate(`${getDataDesignerJobBuildRoute(workspace)}?template=${selection.templateId}`);
        break;
      case 'ai': {
        const state: DataDesignerGeneratedState = { generatedJobRequest: selection.jobRequest };
        navigate(getDataDesignerJobBuildRoute(workspace), { state });
        break;
      }
    }
  };
};
