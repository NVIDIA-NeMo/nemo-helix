/*
 * SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
 * SPDX-License-Identifier: Apache-2.0
 */

import { AccessibleTitle } from '@nemo/common/src/components/AccessibleTitle';
import { Link } from '@nemo/common/src/components/PrefetchLink';
import { useGuardrailsGetGuardrailConfig } from '@nemo/sdk/generated/platform/guardrails';
import { Flex, PageHeader, Stack, Tabs, Text } from '@nvidia/foundations-react-core';
import { usePageCommands } from '@studio/components/CommandPalette/pageCommands';
import { Loading } from '@studio/components/Layouts/Loading';
import { SuspenseOutlet } from '@studio/components/Layouts/SuspenseOutlet';
import { ROUTE_PARAMS, ROUTES } from '@studio/constants/routes';
import { useWorkspaceFromPath } from '@studio/hooks/useWorkspaceFromPath';
import { useBreadcrumbs } from '@studio/providers/breadcrumbs/useBreadcrumbs';
import { GuardrailDetailActions } from '@studio/routes/guardrails/GuardrailDetailRoute/GuardrailDetailActions';
import { GuardrailFormProvider } from '@studio/routes/guardrails/GuardrailForm/GuardrailFormProvider';
import { GuardrailHeaderActions } from '@studio/routes/guardrails/GuardrailForm/GuardrailHeaderActions';
import {
  getGuardrailChecksRoute,
  getGuardrailConfigRoute,
  getGuardrailsRoute,
  getGuardrailVirtualModelsRoute,
} from '@studio/routes/utils';
import { useRequiredPathParams } from '@studio/util/hooks/useRequiredPathParams';
import type { FC } from 'react';
import { matchPath, useLocation, useNavigate } from 'react-router';

export const GuardrailDetailRoute: FC = () => {
  const workspace = useWorkspaceFromPath();
  const { guardrailConfigName } = useRequiredPathParams([ROUTE_PARAMS.guardrailConfigName]);

  const location = useLocation();
  const navigate = useNavigate();
  const match = matchPath(
    { path: `${ROUTES.workspace.guardrailDetail}/:selectedTab`, end: false },
    location.pathname
  );
  const {
    params: { selectedTab },
  } = match ?? { params: { selectedTab: 'config' } };

  useBreadcrumbs({
    items: [
      { href: getGuardrailsRoute(workspace), slotLabel: 'Guardrails' },
      { slotLabel: guardrailConfigName },
    ],
  });

  const queryEnabled = Boolean(workspace && guardrailConfigName);
  const {
    data: config,
    isPending,
    isError,
  } = useGuardrailsGetGuardrailConfig(workspace, guardrailConfigName, {
    query: { enabled: queryEnabled },
  });

  const tabs = [
    {
      value: 'config',
      children: 'Configuration',
      href: getGuardrailConfigRoute(workspace, guardrailConfigName),
    },
    {
      value: 'checks',
      children: 'Test and Validate',
      href: getGuardrailChecksRoute(workspace, guardrailConfigName),
    },
    {
      value: 'virtual-models',
      children: 'Virtual Models',
      href: getGuardrailVirtualModelsRoute(workspace, guardrailConfigName),
    },
  ];

  // The tabs only render once the config has loaded.
  usePageCommands(
    tabs.map((tab) => ({
      id: `tab.${tab.value}`,
      title: `Go to ${tab.children} tab`,
      keywords: [guardrailConfigName, 'tab'],
      enabled: !!config && tab.value !== selectedTab,
      perform: () => navigate(tab.href),
    }))
  );

  if (isPending) {
    return <Loading description="Loading guardrail config..." />;
  }

  if (isError || !config) {
    return (
      <AccessibleTitle title={`Guardrail config ${guardrailConfigName}`}>
        <Stack className="w-full h-full min-h-0 p-density-2xl" gap="density-xl">
          <PageHeader slotHeading={guardrailConfigName} />
          <Text className="text-feedback-danger">Failed to load guardrail config.</Text>
        </Stack>
      </AccessibleTitle>
    );
  }

  return (
    <AccessibleTitle title={`Guardrail config ${guardrailConfigName}`}>
      <GuardrailFormProvider config={config}>
        <Stack className="w-full min-h-full p-density-2xl" gap="density-xl">
          <PageHeader
            slotHeading={
              <Flex gap="density-sm" align="center" justify="between">
                <span className="min-w-0 truncate" title={config.name}>
                  {config.name}
                </span>
                <Flex gap="density-sm" align="center">
                  <GuardrailHeaderActions />
                  <GuardrailDetailActions config={config} />
                </Flex>
              </Flex>
            }
          />

          <Tabs
            // Tabs used purely for navigation (renderLink); override KUI's default overflow:hidden.
            className="overflow-visible"
            value={selectedTab}
            items={tabs}
            renderLink={(item) => <Link to={item.href!}>{item.children}</Link>}
          />

          <SuspenseOutlet />
        </Stack>
      </GuardrailFormProvider>
    </AccessibleTitle>
  );
};
