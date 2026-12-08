// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { useFilesDownloadFile } from '@nemo/sdk/generated/platform/files';
import { Flex, Spinner, Text } from '@nvidia/foundations-react-core';
import { useEffect, useState, type FC } from 'react';

interface FilesetVideoPreviewProps {
  workspace: string;
  filesetName: string;
  filePath: string;
  enabled: boolean;
}

interface VideoSource {
  blob: Blob;
  url: string;
}

const VideoPreview: FC<Omit<FilesetVideoPreviewProps, 'enabled'>> = ({
  workspace,
  filesetName,
  filePath,
}) => {
  const {
    data: blob,
    error,
    isLoading,
  } = useFilesDownloadFile(workspace, filesetName, filePath, {
    query: { gcTime: 0, staleTime: Infinity },
  });
  const [source, setSource] = useState<VideoSource>();
  const [failedUrl, setFailedUrl] = useState<string>();
  const mimeType = filePath.toLowerCase().endsWith('.webm') ? 'video/webm' : 'video/mp4';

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
    return (
      <Flex align="center" justify="center" className="h-full">
        <Text className="text-danger-base">Error: {error.message ?? 'Failed to load video'}</Text>
      </Flex>
    );
  }

  if (isLoading || (blob && source?.blob !== blob)) {
    return (
      <Flex align="center" justify="center" className="h-full">
        <Spinner size="medium" aria-label="Loading video..." />
      </Flex>
    );
  }

  if (!source || !blob) {
    return (
      <Flex align="center" justify="center" className="h-full">
        <Text>No content available</Text>
      </Flex>
    );
  }

  if (failedUrl === source.url) {
    return (
      <Flex align="center" justify="center" className="h-full">
        <Text className="text-danger-base">
          This video could not be played. Download it to open it in another player.
        </Text>
      </Flex>
    );
  }

  return (
    <Flex className="h-full items-center justify-center overflow-auto rounded-lg border border-base bg-surface-raised p-4">
      <video
        key={source.url}
        src={source.url}
        aria-label={filePath.split('/').at(-1) ?? filePath}
        controls
        playsInline
        preload="metadata"
        className="max-h-full max-w-full object-contain"
        onError={() => setFailedUrl(source.url)}
      />
    </Flex>
  );
};

/** Downloads video through the authenticated API; bytes are retained only while selected. */
export const FilesetVideoPreview: FC<FilesetVideoPreviewProps> = ({ enabled, ...file }) =>
  enabled ? (
    <VideoPreview
      key={JSON.stringify([file.workspace, file.filesetName, file.filePath])}
      {...file}
    />
  ) : null;
