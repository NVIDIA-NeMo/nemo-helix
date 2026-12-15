// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { formatFileSize } from '@nemo/common/src/components/UploadModal/utils';
import { useFilesDownloadFile } from '@nemo/sdk/generated/platform/files';
import { Button, Flex, Stack, Text } from '@nvidia/foundations-react-core';
import { MediaPreviewState } from '@studio/components/FilesetFilePreviewPanel/MediaPreviewState';
import { getFileNameFromPath } from '@studio/util/files';
import { useEffect, useState, type FC } from 'react';

interface FilesetVideoPreviewProps {
  workspace: string;
  filesetName: string;
  filePath: string;
  enabled: boolean;
  size?: number;
  mimeType: string;
}

interface VideoSource {
  blob: Blob;
  url: string;
}

const VideoPreview: FC<Omit<FilesetVideoPreviewProps, 'enabled' | 'size'>> = ({
  workspace,
  filesetName,
  filePath,
  mimeType,
}) => {
  const {
    data: blob,
    error,
    isLoading,
  } = useFilesDownloadFile(workspace, filesetName, filePath, {
    query: { gcTime: 0, staleTime: Infinity, retry: false },
  });
  const [source, setSource] = useState<VideoSource>();
  const [failedUrl, setFailedUrl] = useState<string>();

  useEffect(() => {
    if (!blob) {
      return;
    }
    // Files downloads use application/octet-stream. Supply the container type to the browser.
    const url = URL.createObjectURL(blob.slice(0, blob.size, mimeType));
    setSource({ blob, url });
    // Video still needs this URL after loading metadata, including when seeking.
    return () => URL.revokeObjectURL(url);
  }, [blob, mimeType]);

  if (error) {
    return <MediaPreviewState error={`Error: ${error.message ?? 'Failed to load video'}`} />;
  }
  if (isLoading || (blob && source?.blob !== blob)) {
    return <MediaPreviewState loadingLabel="Loading video..." />;
  }
  if (!source || !blob) {
    return <MediaPreviewState />;
  }
  if (failedUrl === source.url) {
    return (
      <MediaPreviewState>
        <Stack align="center" gap="density-sm">
          <Text className="text-danger-base">This video could not be played in this browser.</Text>
          <Button asChild>
            <a href={source.url} download={getFileNameFromPath(filePath)}>
              Download video
            </a>
          </Button>
        </Stack>
      </MediaPreviewState>
    );
  }

  return (
    <Flex className="h-full items-center justify-center overflow-auto rounded-lg border border-base bg-surface-raised p-4">
      <video
        key={source.url}
        src={source.url}
        aria-label={getFileNameFromPath(filePath)}
        controls
        playsInline
        preload="metadata"
        className="max-h-full max-w-full object-contain"
        onLoadedMetadata={({ currentTarget }) => {
          if (currentTarget.videoWidth === 0) {
            setFailedUrl(source.url);
          }
        }}
        onError={() => setFailedUrl(source.url)}
      />
    </Flex>
  );
};

const AUTO_PREVIEW_LIMIT = 16 * 1024 * 1024;

function VideoSelection({ size, ...file }: Omit<FilesetVideoPreviewProps, 'enabled'>) {
  const [requested, setRequested] = useState(false);
  const knownSize = typeof size === 'number' && Number.isFinite(size) && size >= 0;
  const canAutoPreview = knownSize && size <= AUTO_PREVIEW_LIMIT;
  if (!requested && !canAutoPreview) {
    return (
      <MediaPreviewState>
        <Stack align="center" gap="density-sm">
          <Text>
            Previewing this video downloads the entire file
            {knownSize ? ` (${formatFileSize(size)})` : ''} into your browser.
          </Text>
          <Button onClick={() => setRequested(true)}>Load video preview</Button>
        </Stack>
      </MediaPreviewState>
    );
  }
  return <VideoPreview {...file} />;
}

/** Downloads video through the authenticated API; bytes are retained only while selected. */
export const FilesetVideoPreview: FC<FilesetVideoPreviewProps> = ({ enabled, ...file }) => {
  if (!enabled) {
    return null;
  }
  return (
    <VideoSelection
      key={JSON.stringify([file.workspace, file.filesetName, file.filePath])}
      {...file}
    />
  );
};
