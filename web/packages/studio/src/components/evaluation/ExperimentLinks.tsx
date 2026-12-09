// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { Link } from '@nemo/common/src/components/PrefetchLink';
import type { ExperimentReference } from '@nemo/sdk/generated/platform/schema';
import { Flex, Stack, Text, Tooltip } from '@nvidia/foundations-react-core';
import { getExperimentDetailRoute } from '@studio/routes/utils';

interface ExperimentLinksProps {
  workspace: string;
  experiments?: readonly ExperimentReference[];
  /** Show only this many links and fold the rest into a "+N more" chip that names them, for a cell
   *  of fixed height. Omitted lists every link, wrapping as needed. */
  maxVisible?: number;
}

/**
 * Links to the Experiments an Evaluation belongs to. Renders nothing when there are none, so
 * callers decide whether an empty state (a dash, or no row at all) is called for.
 */
export const ExperimentLinks = ({ workspace, experiments, maxVisible }: ExperimentLinksProps) => {
  if (!experiments?.length) {
    return null;
  }
  const visible = maxVisible === undefined ? experiments : experiments.slice(0, maxVisible);
  const folded = experiments.slice(visible.length);

  return (
    <Flex gap="density-xs" className="flex-wrap">
      {visible.map((experiment) => (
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
      {folded.length > 0 && (
        <Tooltip
          side="bottom"
          slotContent={
            <Stack gap="density-xs">
              {folded.map((experiment) => (
                <Text key={experiment.id} kind="body/regular/sm">
                  {experiment.name}
                </Text>
              ))}
            </Stack>
          }
        >
          <Text
            kind="body/semibold/sm"
            className="cursor-default whitespace-nowrap rounded bg-surface-raised px-1.5 py-0.5"
            data-testid="more-experiments"
          >
            +{folded.length} more
          </Text>
        </Tooltip>
      )}
    </Flex>
  );
};
