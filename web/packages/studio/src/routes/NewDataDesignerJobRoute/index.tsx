// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { AccessibleTitle } from '@nemo/common/src/components/AccessibleTitle';
import { CreateFilesetStart } from '@studio/components/CreateFilesetStart';
import type { StartSelection } from '@studio/components/CreateFilesetStart/types';
import { useWorkspaceFromPath } from '@studio/hooks/useWorkspaceFromPath';
import type { DataDesignerGeneratedState } from '@studio/routes/DataDesignerJobBuildRoute/aiSeed';
import { getDataDesignerJobBuildRoute } from '@studio/routes/utils';
import type { FC } from 'react';
import { useNavigate } from 'react-router';

export const NewDataDesignerJobRoute: FC = () => {
  const workspace = useWorkspaceFromPath();
  const navigate = useNavigate();

  const handleContinue = (selection: StartSelection) => {
    switch (selection.optionId) {
      case 'scratch':
        navigate(getDataDesignerJobBuildRoute(workspace));
        break;
      case 'template':
        navigate(`${getDataDesignerJobBuildRoute(workspace)}?template=${selection.templateId}`);
        break;
      case 'ai':
      case 'persona': {
        const state: DataDesignerGeneratedState = { generatedJobRequest: selection.jobRequest };
        navigate(getDataDesignerJobBuildRoute(workspace), { state });
        break;
      }
    }
  };

  return (
    <AccessibleTitle title="Create a fileset">
      <CreateFilesetStart workspace={workspace} onContinue={handleContinue} />
    </AccessibleTitle>
  );
};
