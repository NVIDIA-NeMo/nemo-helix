// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { Button, Flex } from '@nvidia/foundations-react-core';
import { GetInsightsModal } from '@studio/routes/agents/AgentDetailRoute/analysis/GetInsightsModal';
import { InsightsSettingsModal } from '@studio/routes/agents/AgentDetailRoute/analysis/InsightsSettingsModal';
import { useAnalysisConfig } from '@studio/routes/agents/AgentDetailRoute/analysis/useAnalysisConfig';
import {
  InsightsView,
  TAB_SEARCH_PARAM,
  VIEW_SEARCH_PARAM,
} from '@studio/routes/agents/AgentDetailRoute/tabs';
import { type FC, useState } from 'react';
import { useSearchParams } from 'react-router';

interface InsightsHeaderActionsProps {
  workspace: string;
  agent: string;
}

type InsightsDialog = 'get-insights' | 'settings';

export const InsightsHeaderActions: FC<InsightsHeaderActionsProps> = ({ workspace, agent }) => {
  const [dialog, setDialog] = useState<InsightsDialog | null>(null);
  const [, setSearchParams] = useSearchParams();
  const { config, isLoading, loadFailed, canRun } = useAnalysisConfig(workspace, agent);
  const closeDialog = () => setDialog(null);
  const showJobs = () => {
    setDialog(null);
    setSearchParams(
      { [TAB_SEARCH_PARAM]: 'insights', [VIEW_SEARCH_PARAM]: InsightsView.Jobs },
      { replace: true }
    );
  };

  return (
    <Flex gap="2" wrap="wrap" justify="end">
      <Button
        kind="secondary"
        aria-haspopup="dialog"
        onClick={() => setDialog('settings')}
        disabled={isLoading || loadFailed}
      >
        Insights settings
      </Button>
      <Button
        color="brand"
        aria-haspopup="dialog"
        onClick={() => setDialog('get-insights')}
        disabled={!canRun}
      >
        Get Insights
      </Button>
      {dialog === 'get-insights' ? (
        <GetInsightsModal
          workspace={workspace}
          agent={agent}
          config={config}
          onClose={closeDialog}
          onStarted={showJobs}
        />
      ) : null}
      {dialog === 'settings' ? (
        <InsightsSettingsModal
          workspace={workspace}
          agent={agent}
          config={config}
          onClose={closeDialog}
        />
      ) : null}
    </Flex>
  );
};
