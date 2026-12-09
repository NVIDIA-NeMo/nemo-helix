// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { Link } from '@nemo/common/src/components/PrefetchLink';
import { useGetEvaluation } from '@nemo/sdk/generated/platform/evaluations';
import { fetchExperimentsByIds } from '@studio/api/evaluation/experiments';
import { getEvaluationDetailRoute } from '@studio/routes/utils';
import { useQuery } from '@tanstack/react-query';
import type { FC } from 'react';

interface ResolutionEvaluationProps {
  workspace: string;
  name: string;
  id?: string | null;
}

export const ResolutionEvaluation: FC<ResolutionEvaluationProps> = ({ workspace, name, id }) => {
  const evaluation = useGetEvaluation(workspace, name, {
    query: { enabled: Boolean(id), retry: false, staleTime: 0, refetchOnMount: 'always' },
  });
  const record = evaluation.data;
  // A deleted evaluation can be recreated under the same name. Never link to its successor.
  const ids =
    evaluation.isFetchedAfterMount &&
    !evaluation.isError &&
    record?.id === id &&
    record?.workspace === workspace &&
    record.name === name
      ? record.experiment_ids
      : [];
  const groups = useQuery({
    queryKey: ['experiments-by-id', workspace, ids],
    queryFn: ({ signal }) => fetchExperimentsByIds(workspace, ids, signal),
    enabled: ids.length > 0,
    staleTime: 60_000,
  });
  const group =
    !groups.isFetching &&
    !groups.isError &&
    ids.map((key) => groups.data?.get(key)).find((item) => item?.workspace === workspace);
  return group && id ? (
    <Link to={getEvaluationDetailRoute(workspace, group.name, name, id)}>{name}</Link>
  ) : (
    <span>
      {name}
      {evaluation.isFetching || groups.isFetching ? '' : ' (evidence unavailable)'}
    </span>
  );
};
