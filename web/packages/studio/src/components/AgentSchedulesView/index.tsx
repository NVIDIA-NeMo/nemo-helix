// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  encodeColumnFiltersParam,
  FILTERS_SEARCH_PARAM,
} from '@nemo/common/src/hooks/useStudioDataViewState/columnFiltersParam';
import { SegmentedControl, Stack } from '@nvidia/foundations-react-core';
import {
  AgentScheduleRunsDataView,
  SCHEDULE_FILTER_ID,
} from '@studio/components/dataViews/AgentScheduleRunsDataView';
import { AgentSchedulesDataView } from '@studio/components/dataViews/AgentSchedulesDataView';
import { TAB_SEARCH_PARAM, VIEW_SEARCH_PARAM } from '@studio/routes/agents/AgentDetailRoute/tabs';
import type { FC } from 'react';
import { useSearchParams } from 'react-router';

interface AgentSchedulesViewProps {
  workspace: string;
  agentName?: string;
}

const RUNS_VIEW = 'runs';
const SCHEDULES_VIEW = 'schedules';

export const AgentSchedulesView: FC<AgentSchedulesViewProps> = ({ workspace, agentName }) => {
  const [searchParams, setSearchParams] = useSearchParams();
  const view = searchParams.get(VIEW_SEARCH_PARAM) === RUNS_VIEW ? RUNS_VIEW : SCHEDULES_VIEW;
  const tab = searchParams.get(TAB_SEARCH_PARAM);

  // Both tables keep their page, sort and filters in the same parameters, so none carry over.
  const viewParams = (params: Record<string, string>) =>
    new URLSearchParams({ ...(tab ? { [TAB_SEARCH_PARAM]: tab } : {}), ...params });

  const getRunsSearch = (schedule: string) =>
    `?${viewParams({
      [VIEW_SEARCH_PARAM]: RUNS_VIEW,
      [FILTERS_SEARCH_PARAM]: encodeColumnFiltersParam([
        { id: SCHEDULE_FILTER_ID, value: schedule },
      ]),
    })}`;

  const viewSwitch = (
    <SegmentedControl
      className="w-fit"
      aria-label="Schedules view"
      value={view}
      onValueChange={(value) =>
        setSearchParams(viewParams(value === RUNS_VIEW ? { [VIEW_SEARCH_PARAM]: value } : {}))
      }
      items={[
        { value: SCHEDULES_VIEW, children: 'Schedules' },
        { value: RUNS_VIEW, children: 'Runs' },
      ]}
    />
  );

  return (
    <Stack className="min-h-0 flex-1 w-full">
      {view === RUNS_VIEW ? (
        <AgentScheduleRunsDataView
          workspace={workspace}
          agentName={agentName}
          toolbarSlotStart={viewSwitch}
        />
      ) : (
        <AgentSchedulesDataView
          workspace={workspace}
          agentName={agentName}
          getRunsSearch={getRunsSearch}
          toolbarSlotStart={viewSwitch}
        />
      )}
    </Stack>
  );
};
