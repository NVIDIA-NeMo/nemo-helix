// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { Link } from '@nemo/common/src/components/PrefetchLink';
import { RelativeTime } from '@nemo/common/src/components/RelativeTime';
import { StatusBadge } from '@nemo/common/src/components/StatusBadge';
import { getPartsFromReference } from '@nemo/common/src/namedEntity';
import { isBaseModel } from '@nemo/common/src/utils/models';
import { useModelsGetModel } from '@nemo/sdk/generated/platform/models';
import type { Adapter, ModelEntity } from '@nemo/sdk/generated/platform/schema';
import { Anchor, Flex, Text } from '@nvidia/foundations-react-core';
import { DeploymentStatusBadge } from '@studio/components/dataViews/CustomModelsDataView/DeploymentStatusBadge';
import type { ModelLineage } from '@studio/hooks/useModelLineage';
import { ModelDetailTab } from '@studio/routes/ModelDetailRoute/constants';
import {
  getAdapterProvenanceFields,
  getModelProvenanceFields,
} from '@studio/routes/ModelDetailRoute/DetailsTab/fields';
import { getDeploymentLink } from '@studio/routes/ModelDetailRoute/DetailsTab/getDeploymentLink';
import { DetailKVSection } from '@studio/routes/ModelDetailRoute/DetailsTab/layout/DetailKVSection';
import {
  type DetailRow,
  fieldsToRows,
} from '@studio/routes/ModelDetailRoute/DetailsTab/layout/rows';
import { useModelTabRoute } from '@studio/routes/ModelDetailRoute/useModelTabRoute';
import {
  getBaseModelDetailRoute,
  getFilesetRoute,
  getModelDetailRoute,
} from '@studio/routes/utils';
import type { CustomizationJob } from '@studio/util/customizationBackend';
import type { FC, ReactNode } from 'react';

export interface LineageSectionProps {
  model: ModelEntity;
  adapter: Adapter | null;
  lineage: ModelLineage;
  /** The training job, once fetched, for its status and start time. */
  jobRecord?: CustomizationJob;
}

const renderLink = (to: string | undefined, label: string): ReactNode =>
  to ? (
    <Anchor kind="standalone" asChild>
      <Link to={to} className="break-all">
        {label}
      </Link>
    </Anchor>
  ) : (
    <span className="break-all">{label}</span>
  );

/**
 * The model an adapter applies to, or the checkpoint a fine-tuned model started from.
 * `baseModelRoute` is set only once the checkpoint resolves to a model entity: it can
 * also be a Hugging Face id like `meta-llama/Llama-3.1-8B`, which has no page.
 */
const getBaseRows = (
  model: ModelEntity,
  adapter: Adapter | null,
  baseModelRoute: string | undefined
): DetailRow[] => {
  if (adapter) {
    return [
      {
        label: 'Base Model',
        value: renderLink(getModelDetailRoute(model.workspace, model.name), model.name),
      },
    ];
  }
  if (!model.base_model) {
    return [];
  }
  return [{ label: 'Fine-tuned From', value: renderLink(baseModelRoute, model.base_model) }];
};

/** Where the model or adapter came from, the job that trained it, and what serves it. */
export const LineageSection: FC<LineageSectionProps> = ({ model, adapter, lineage, jobRecord }) => {
  const getTabRoute = useModelTabRoute();
  const baseParts = !adapter && model.base_model ? getPartsFromReference(model.base_model) : null;
  const baseWorkspace = baseParts?.workspace || model.workspace;
  const baseName = baseParts?.name ?? '';
  const { data: baseModel } = useModelsGetModel(baseWorkspace, baseName, undefined, {
    query: { enabled: Boolean(baseName), retry: false },
  });
  const baseModelRoute = baseModel
    ? getBaseModelDetailRoute(baseModel.workspace, baseModel.name)
    : undefined;
  const { job, fileset } = lineage;
  const deploymentLink = getDeploymentLink(lineage.deployment, Boolean(adapter));
  // A base model wasn't trained here, so it has no job to show.
  const hasJob = Boolean(adapter) || !isBaseModel(model);

  const rows: DetailRow[] = [
    ...getBaseRows(model, adapter, baseModelRoute),
    ...(hasJob
      ? [
          {
            label: 'Training Job',
            value: job.isLoading ? (
              'Loading…'
            ) : (
              <Flex align="center" gap="density-sm" wrap="wrap">
                {renderLink(
                  job.jobName ? getTabRoute(ModelDetailTab.Training) : undefined,
                  job.jobName ?? 'Not found'
                )}
                {jobRecord?.status && <StatusBadge status={jobRecord.status} />}
                {jobRecord?.created_at && (
                  <Text kind="body/regular/sm" className="text-secondary">
                    <RelativeTime datetime={jobRecord.created_at} />
                  </Text>
                )}
              </Flex>
            ),
          },
        ]
      : []),
    ...(fileset
      ? [
          {
            label: 'Files',
            value: renderLink(
              getFilesetRoute(fileset.workspace, `${fileset.workspace}/${fileset.name}`),
              fileset.name
            ),
          },
        ]
      : []),
    {
      label: 'Deployment',
      value: (
        <Flex align="center" gap="density-sm" wrap="wrap">
          {renderLink(
            deploymentLink.to ?? getTabRoute(ModelDetailTab.Deployment),
            deploymentLink.label
          )}
          <DeploymentStatusBadge state={lineage.deployment} isAdapter={Boolean(adapter)} />
        </Flex>
      ),
    },
    ...fieldsToRows(
      adapter ? getAdapterProvenanceFields(adapter) : getModelProvenanceFields(model)
    ),
  ];

  return <DetailKVSection title="Lineage" rows={rows} />;
};
