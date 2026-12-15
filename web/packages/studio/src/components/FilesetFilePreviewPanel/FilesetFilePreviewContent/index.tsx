// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { FileContentPreview } from '@nemo/common/src/components/FileContentPreview';
import {
  isImageExtension,
  getAudioMimeType,
  getVideoMimeType,
} from '@nemo/common/src/utils/binaryFile';
import { fetchFilesetFileMetadata, getFilesetFilePath } from '@nemo/common/src/utils/fileContent';
import { useFilesListFilesetFiles } from '@nemo/sdk/generated/platform/files';
import { trimTrailingSlashes } from '@nemo/sdk/src/utils/url';
import { Flex, Stack, Text } from '@nvidia/foundations-react-core';
import { useDatasetFileContent } from '@studio/api/datasets/useDatasetFileContent';
import { FilesetFilePreviewHeader } from '@studio/components/FilesetFilePreviewPanel/components/FilesetFilePreviewHeader';
import { FilesetAudioPreview } from '@studio/components/FilesetFilePreviewPanel/FilesetAudioPreview';
import { FilesetImagePreview } from '@studio/components/FilesetFilePreviewPanel/FilesetImagePreview';
import { FilesetVideoPreview } from '@studio/components/FilesetFilePreviewPanel/FilesetVideoPreview';
import { MediaPreviewState } from '@studio/components/FilesetFilePreviewPanel/MediaPreviewState';
import { useIsBinaryFile } from '@studio/components/filesets/hooks/useIsBinaryFile';
import type { FileSystemFile } from '@studio/components/FilesTable/utils';
import { PLATFORM_BASE_URL } from '@studio/constants/environment';
import { useQuery } from '@tanstack/react-query';
import type { FC } from 'react';

export interface FilesetFilePreviewContentProps {
  // Fileset context
  workspace: string;
  filesetName: string;
  filePath: string;

  // Navigation callbacks
  onFilesetClick?: () => void;
  onFolderClick?: (folderPath: string) => void;

  // File actions
  onDeleteSuccess?: () => void;
  onRenameSuccess?: (newPath: string) => void;

  // Optional: pre-fetched data (parent already has the file + content)
  file?: FileSystemFile;
  fileContent?: string;
  isLoading?: boolean;
  error?: Error;

  /**
   * When true, the inline header (breadcrumbs + file actions) is suppressed.
   * The host is responsible for rendering equivalent affordances elsewhere
   * (e.g. a SidePanel slotHeading). Defaults to false.
   */
  hideHeader?: boolean;

  hideFileActions?: boolean;

  /** Whether the host considers this content active for fetching purposes. Defaults to true. */
  enabled?: boolean;
}

/**
 * Content-only variant of the fileset file preview:
 * breadcrumbs + file actions header + read-only file viewer.
 *
 * No panel chrome. Used inline from the dataset / model detail Files tabs,
 * and composed by `FilesetFilePreviewPanel` (the side-panel wrapper).
 */
export const FilesetFilePreviewContent: FC<FilesetFilePreviewContentProps> = ({
  workspace,
  filesetName,
  filePath,
  onFilesetClick,
  onFolderClick,
  onDeleteSuccess,
  onRenameSuccess,
  file: externalFile,
  fileContent: externalContent,
  isLoading: externalLoading,
  error: externalError,
  hideHeader = false,
  hideFileActions = false,
  enabled = true,
}) => {
  const { isBinary: binary, isLoading: isBinaryLoading } = useIsBinaryFile(filePath);
  const isImage = isImageExtension(filePath);
  const videoMimeType = getVideoMimeType(filePath);
  const fileUrl = getFilesetFilePath(workspace, filesetName, filePath);
  const { data: metadata, isLoading: isMetadataLoading } = useQuery({
    queryKey: ['fileset-preview-metadata', fileUrl],
    queryFn: ({ signal }) => fetchFilesetFileMetadata(fileUrl, signal).catch(() => null),
    enabled:
      enabled &&
      (getAudioMimeType(filePath) !== undefined ||
        (externalContent === undefined && !externalLoading && !externalError)),
  });
  const audioMimeType = getAudioMimeType(filePath, metadata?.mimeType);

  const {
    data: internalContent,
    isLoading: internalLoading,
    error: internalError,
  } = useDatasetFileContent({
    workspace,
    name: filesetName,
    path: filePath,
    fileSize: metadata?.size,
    enabled:
      externalContent === undefined &&
      enabled &&
      !binary &&
      !isImage &&
      !videoMimeType &&
      audioMimeType === undefined &&
      !isMetadataLoading &&
      !isBinaryLoading,
  });

  const { data: allFilesResponse } = useFilesListFilesetFiles(workspace, filesetName, undefined, {
    query: { enabled: !externalFile && enabled },
  });
  const allFiles = allFilesResponse?.data;

  const fileContent = externalContent ?? internalContent;
  const isLoading = externalLoading ?? internalLoading;
  const error = externalError ?? internalError;
  const file =
    externalFile ?? (allFiles?.find((f) => f.path === filePath) as FileSystemFile | undefined);

  const renderBody = () => {
    const selection = { workspace, filesetName, filePath, enabled };
    if (isMetadataLoading) {
      return <MediaPreviewState loadingLabel="Loading..." />;
    }
    if (audioMimeType !== undefined) {
      return enabled ? (
        <FilesetAudioPreview
          key={JSON.stringify([fileUrl, audioMimeType])}
          workspace={workspace}
          filesetName={filesetName}
          filePath={filePath}
          mimeType={audioMimeType}
          fileUrl={`${trimTrailingSlashes(PLATFORM_BASE_URL)}${fileUrl}`}
          size={metadata?.size ?? (file?.path === filePath ? file.size : undefined)}
        />
      ) : null;
    }
    if (isImage) {
      return <FilesetImagePreview {...selection} />;
    }
    if (videoMimeType) {
      return (
        <FilesetVideoPreview
          {...selection}
          mimeType={videoMimeType}
          size={file?.path === filePath ? file.size : undefined}
        />
      );
    }
    if (binary) {
      return (
        <Flex align="center" justify="center" className="h-full">
          <Text kind="body/regular/md" className="text-fg-subdued">
            Text preview not available for binary files.
          </Text>
        </Flex>
      );
    }
    return (
      <FileContentPreview
        file={{ path: filePath }}
        content={fileContent}
        isLoading={isBinaryLoading || isLoading}
        error={error ?? null}
      />
    );
  };
  const body = renderBody();

  if (hideHeader) {
    return body;
  }

  return (
    <Stack gap="density-sm" className="h-full min-h-0">
      <FilesetFilePreviewHeader
        workspace={workspace}
        filesetName={filesetName}
        filePath={filePath}
        file={hideFileActions ? undefined : file}
        onFilesetClick={onFilesetClick}
        onFolderClick={onFolderClick}
        onDeleteSuccess={onDeleteSuccess}
        onRenameSuccess={onRenameSuccess}
      />
      <div className="flex-1 min-h-0">{body}</div>
    </Stack>
  );
};
