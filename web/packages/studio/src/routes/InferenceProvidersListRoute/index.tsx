/*
 * SPDX-FileCopyrightText: Copyright (c) 2022-2023 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
 * SPDX-License-Identifier: Apache-2.0
 *
 * NVIDIA CORPORATION, its affiliates and licensors retain all intellectual
 * property and proprietary rights in and to this material, related
 * documentation and any modifications thereto. Any use, reproduction,
 * disclosure or distribution of this material and related documentation
 * without an express license agreement from NVIDIA CORPORATION or
 * its affiliates is strictly prohibited.
 */

import { AccessibleTitle } from '@nemo/common/src/components/AccessibleTitle';
import { Button, PageHeader, Stack } from '@nvidia/foundations-react-core';
import { usePageCommands } from '@studio/components/CommandPalette/pageCommands';
import { CREATE_SHORTCUT } from '@studio/components/CommandPalette/shortcuts';
import { InferenceProvidersDataView } from '@studio/components/dataViews/InferenceProvidersDataView';
import { useWorkspaceFromPath } from '@studio/hooks/useWorkspaceFromPath';
import { useBreadcrumbs } from '@studio/providers/breadcrumbs/useBreadcrumbs';
import { QUERY_PARAMETERS } from '@studio/routes/constants';
import { CreateInferenceProviderSidePanel } from '@studio/routes/InferenceProvidersListRoute/CreateInferenceProviderSidePanel';
import type { InferenceProviderPresetId } from '@studio/routes/InferenceProvidersListRoute/CreateInferenceProviderSidePanel/inferenceProviderPresets';
import {
  getWorkspaceInferenceProvidersRoute,
  getWorkspaceNewInferenceProviderRoute,
} from '@studio/routes/utils';
import { type FC, useState } from 'react';
import { Navigate, useNavigate, useSearchParams } from 'react-router';

interface InferenceProvidersListRouteProps {
  isNew?: boolean;
}

export const InferenceProvidersListRoute: FC<InferenceProvidersListRouteProps> = ({
  isNew = false,
}) => {
  const workspace = useWorkspaceFromPath();
  const navigate = useNavigate();
  const [searchParams] = useSearchParams();

  const presetFromUrl =
    (searchParams.get(QUERY_PARAMETERS.preset) as InferenceProviderPresetId | null) ?? undefined;
  const [isCreatePanelOpen, setIsCreatePanelOpen] = useState(false);
  const closeCreatePanel = () => {
    setIsCreatePanelOpen(false);
    if (isNew) {
      navigate(getWorkspaceInferenceProvidersRoute(workspace), { replace: true });
    }
  };

  useBreadcrumbs({
    items: [
      {
        slotLabel: 'Inference Providers',
      },
    ],
  });

  usePageCommands([
    {
      id: 'create',
      title: 'Add provider',
      keywords: ['new', 'create', 'inference', 'endpoint'],
      shortcut: CREATE_SHORTCUT,
      perform: () => setIsCreatePanelOpen(true),
    },
  ]);

  if (!isNew && searchParams.get(QUERY_PARAMETERS.create) === 'true') {
    return (
      <Navigate
        to={getWorkspaceNewInferenceProviderRoute(workspace, { preset: presetFromUrl })}
        replace
      />
    );
  }

  const addProviderButton = (
    <Button color="brand" onClick={() => setIsCreatePanelOpen(true)}>
      Add Provider
    </Button>
  );

  return (
    <AccessibleTitle title="Inference Providers">
      <Stack className="h-full" gap="density-2xl" padding="density-2xl">
        <PageHeader
          className="p-0"
          slotHeading="Inference Providers"
          slotDescription="Manage inference endpoints like NVIDIA Build, OpenAI, and NIMs."
          slotActions={addProviderButton}
        />
        <InferenceProvidersDataView
          workspace={workspace}
          onCreate={() => setIsCreatePanelOpen(true)}
          attributes={{
            Stack: {
              className: 'flex-1 min-h-0',
            },
          }}
        />
      </Stack>
      <CreateInferenceProviderSidePanel
        workspace={workspace}
        open={isNew || isCreatePanelOpen}
        onClose={closeCreatePanel}
        defaultPreset={presetFromUrl}
      />
    </AccessibleTitle>
  );
};
