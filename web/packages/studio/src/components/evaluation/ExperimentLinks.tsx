// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { ExperimentReference } from '@nemo/sdk/generated/platform/schema';
import { Flex } from '@nvidia/foundations-react-core';
import { getExperimentDetailRoute } from '@studio/routes/utils';
import { Link } from 'react-router';

interface ExperimentLinksProps {
  workspace: string;
  experiments?: readonly ExperimentReference[];
}

/**
 * Links to the Experiments an Evaluation belongs to. Renders nothing when there are none, so
 * callers decide whether an empty state (a dash, or no row at all) is called for.
 */
export const ExperimentLinks = ({ workspace, experiments }: ExperimentLinksProps) => {
  if (!experiments?.length) return null;

  return (
    <Flex gap="density-xs" className="flex-wrap">
      {experiments.map((experiment) => (
        <Link
          key={experiment.id}
          to={getExperimentDetailRoute(workspace, experiment.name)}
          className="text-primary underline"
          // Inside a clickable table row, don't let the click also open the row.
          onClick={(event) => event.stopPropagation()}
        >
          {experiment.name}
        </Link>
      ))}
    </Flex>
  );
};
