// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { AccessibleTitle } from '@nemo/common/src/components/AccessibleTitle';
import { Link } from '@nemo/common/src/components/PrefetchLink';
import { creatorToIcon } from '@nemo/common/src/constants/modelMetadata';
import { getEntityReference } from '@nemo/common/src/namedEntity';
import {
  useFilesListFilesetFiles,
  useFilesRetrieveFileset,
} from '@nemo/sdk/generated/platform/files';
import { FilesetPurpose } from '@nemo/sdk/generated/platform/schema/FilesetPurpose';
import { Flex, PageHeader, Stack, Tabs, Text } from '@nvidia/foundations-react-core';
import { usePageCommands } from '@studio/components/CommandPalette/pageCommands';
import { FilesetActionMenu } from '@studio/components/FilesetActionMenu';
import { Loading } from '@studio/components/Layouts/Loading';
import { ROUTE_PARAMS } from '@studio/constants/routes';
import { useWorkspaceFromPath } from '@studio/hooks/useWorkspaceFromPath';
import { useBreadcrumbs } from '@studio/providers/breadcrumbs/useBreadcrumbs';
import { QUERY_PARAMETERS } from '@studio/routes/constants';
import { FilesetDetailTab, isFilesetDetailTab } from '@studio/routes/FilesetDetailRoute/constants';
import {
  FILESETS_PARENT,
  FilesetDetailParentContext,
  type FilesetDetailParent,
} from '@studio/routes/FilesetDetailRoute/FilesetDetailParent';
import type { FilesetDetailOutletContext } from '@studio/routes/FilesetDetailRoute/FilesetDetailTabContent';
import { getModelSource, isRootReadme } from '@studio/routes/FilesetDetailRoute/utils';
import { useRequiredPathParams } from '@studio/util/hooks/useRequiredPathParams';
import { type FC, useState } from 'react';
import { Navigate, Outlet, useNavigate, useParams, useSearchParams } from 'react-router';

interface FilesetDetailRouteProps {
  /** The list page this detail page sits under (default: Filesets). */
  parent?: FilesetDetailParent;
}

const FilesetDetailPage: FC<FilesetDetailRouteProps> = ({ parent = FILESETS_PARENT }) => {
  const workspace = useWorkspaceFromPath();
  const navigate = useNavigate();
  const { filesetName } = useRequiredPathParams([ROUTE_PARAMS.filesetName]);
  const filesetId = getEntityReference({ namespace: workspace, name: filesetName });

  const { [ROUTE_PARAMS.filesetTab]: tabFromPath } = useParams();
  const [searchParams] = useSearchParams();

  useBreadcrumbs({
    items: [
      { href: parent.getListRoute(workspace), slotLabel: parent.label },
      { slotLabel: filesetName },
    ],
  });

  const queryEnabled = Boolean(workspace && filesetName);
  const {
    data: filesResponse,
    isPending: isFilesPending,
    isFetching: isFilesFetching,
    isError: isFilesError,
  } = useFilesListFilesetFiles(workspace, filesetName, undefined, {
    query: { enabled: queryEnabled },
  });
  const files = filesResponse?.data;

  const {
    data: fileset,
    isPending: isFilesetPending,
    isError: isFilesetError,
  } = useFilesRetrieveFileset(workspace, filesetName, {
    query: { enabled: queryEnabled },
  });

  const [isEditOpen, setEditOpen] = useState(false);

  const isDataset = fileset?.purpose === FilesetPurpose.dataset;
  const isModel = fileset?.purpose === FilesetPurpose.model;
  const cardLabel = isDataset ? 'Dataset Card' : isModel ? 'Model Card' : 'Card';
  // Mirrors the early returns below: commands only while the page renders its header and tabs.
  const isShown =
    !isFilesPending &&
    !isFilesetError &&
    !!fileset &&
    !(parent.purpose && fileset.purpose !== parent.purpose) &&
    isFilesetDetailTab(tabFromPath);
  const tabs = [
    { value: FilesetDetailTab.Card, label: cardLabel },
    { value: FilesetDetailTab.Files, label: 'Files' },
  ];

  usePageCommands([
    {
      id: `${parent.entity}.edit`,
      title: `Edit ${parent.entity}`,
      keywords: ['update', 'rename', 'description', filesetName],
      enabled: isShown,
      perform: () => setEditOpen(true),
    },
    ...tabs.map((tab) => ({
      id: `tab.${tab.value}`,
      title: `Go to ${tab.label} tab`,
      keywords: [filesetName, 'tab'],
      enabled: isShown && tab.value !== tabFromPath,
      perform: () => navigate(parent.getDetailRoute(workspace, filesetName, { tab: tab.value })),
    })),
  ]);

  if (isFilesPending || isFilesetPending) {
    return <Loading description="Loading fileset..." />;
  }

  if (isFilesetError || !fileset) {
    return (
      <AccessibleTitle title={`Fileset ${filesetName}`}>
        <Stack className="w-full h-full min-h-0 p-density-2xl" gap="density-xl">
          <PageHeader slotHeading={filesetName} />
          <Text className="text-feedback-danger">Failed to load fileset.</Text>
        </Stack>
      </AccessibleTitle>
    );
  }

  // A section scoped to one purpose hands any other fileset back to Filesets.
  if (parent.purpose && fileset.purpose !== parent.purpose) {
    return (
      <Navigate
        to={FILESETS_PARENT.getDetailRoute(workspace, filesetName, {
          tab: isFilesetDetailTab(tabFromPath) ? tabFromPath : undefined,
          folder: searchParams.get(QUERY_PARAMETERS.filesetFolder) ?? undefined,
          file: searchParams.get(QUERY_PARAMETERS.file) ?? undefined,
        })}
        replace
      />
    );
  }

  // Page/tab labelling follows the fileset's purpose so a single route reads
  // as "Model …" / "Dataset …" / "Fileset …" without separate components.
  const typeLabel = isDataset ? 'Dataset' : isModel ? 'Model' : 'Fileset';

  // Datasets land on their (placeholder) card; everything else opens on the
  // README card when present and falls back to Files otherwise.
  const hasReadme = files?.some(isRootReadme) ?? false;
  const defaultTab = isDataset || hasReadme ? FilesetDetailTab.Card : FilesetDetailTab.Files;
  if (!isFilesetDetailTab(tabFromPath)) {
    return (
      <Navigate to={parent.getDetailRoute(workspace, filesetName, { tab: defaultTab })} replace />
    );
  }

  // The source line (HF/NGC origin) is meaningful for model/generic filesets;
  // datasets don't surface it.
  const source = isDataset ? undefined : getModelSource(fileset);
  const descriptionText = <Text kind="body/regular/md">{fileset.description}</Text>;
  const description = isDataset ? (
    descriptionText
  ) : source ? (
    <Stack gap="1">
      <Flex gap="1" align="center">
        {creatorToIcon(source.creatorSlug, { className: 'w-4 h-4 flex-shrink-0' })}
        <span>{source.path}</span>
      </Flex>
      {descriptionText}
    </Stack>
  ) : undefined;

  return (
    <FilesetDetailParentContext.Provider value={parent}>
      <AccessibleTitle title={`${typeLabel} ${filesetName}`}>
        <Stack className="w-full min-h-full p-density-2xl" gap="density-xl">
          <PageHeader
            slotHeading={
              <Stack gap="density-sm">
                <Flex gap="density-sm" align="center" justify="between">
                  <span>{filesetName}</span>
                  <FilesetActionMenu
                    fileset={fileset}
                    entity={parent.entity}
                    editOpen={isEditOpen}
                    onEditOpenChange={setEditOpen}
                    onFilesetDeleted={() => navigate(parent.getListRoute(workspace))}
                  />
                </Flex>
              </Stack>
            }
            slotDescription={description}
          />
          <Tabs
            // Tabs used purely for navigation (renderLink); override KUI's default overflow:hidden.
            className="overflow-visible"
            value={tabFromPath}
            items={[
              {
                value: FilesetDetailTab.Card,
                children: cardLabel,
                href: parent.getDetailRoute(workspace, filesetName, { tab: FilesetDetailTab.Card }),
              },
              {
                value: FilesetDetailTab.Files,
                children: 'Files',
                href: parent.getDetailRoute(workspace, filesetName, {
                  tab: FilesetDetailTab.Files,
                }),
              },
            ]}
            renderLink={(item) => <Link to={item.href!}>{item.children}</Link>}
          />
          <Outlet
            context={
              {
                workspace,
                filesetName,
                filesetId,
                fileset,
                files,
                isFilesError,
                isFilesFetching,
              } satisfies FilesetDetailOutletContext
            }
          />
        </Stack>
      </AccessibleTitle>
    </FilesetDetailParentContext.Provider>
  );
};

/**
 * A fresh page for each fileset. The palette's Edit command keeps its dialog state here, and React
 * would otherwise keep it when the URL moves to another fileset, reopening the dialog for that one.
 * Tabs are a child route under the same fileset, so switching them doesn't remount the page.
 */
export const FilesetDetailRoute: FC<FilesetDetailRouteProps> = (props) => {
  const workspace = useWorkspaceFromPath();
  const { filesetName } = useRequiredPathParams([ROUTE_PARAMS.filesetName]);
  return <FilesetDetailPage key={`${workspace}/${filesetName}`} {...props} />;
};
