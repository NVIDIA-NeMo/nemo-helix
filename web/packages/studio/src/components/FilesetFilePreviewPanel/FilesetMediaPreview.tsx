// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { formatFileSize } from '@nemo/common/src/components/UploadModal/utils';
import { useFilesDownloadFile } from '@nemo/sdk/generated/platform/files';
import { Button, Flex, Stack, Text } from '@nvidia/foundations-react-core';
import { MediaPreviewState } from '@studio/components/FilesetFilePreviewPanel/MediaPreviewState';
import { getFileNameFromPath } from '@studio/util/files';
import { useEffect, useState, type FC } from 'react';

interface FilesetMediaPreviewProps {
  workspace: string;
  filesetName: string;
  filePath: string;
  enabled: boolean;
  size?: number;
  mimeType: string;
}

interface MediaSource {
  blob: Blob;
  url: string;
}

const mediaKind = (mimeType: string) => (mimeType.startsWith('audio/') ? 'audio' : 'video');

const MediaPreview: FC<Omit<FilesetMediaPreviewProps, 'enabled' | 'size'>> = ({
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
  const [source, setSource] = useState<MediaSource>();
  const [failedUrl, setFailedUrl] = useState<string>();
  const kind = mediaKind(mimeType);
  const name = getFileNameFromPath(filePath);

  useEffect(() => {
    if (!blob) {
      return;
    }
    const url = URL.createObjectURL(blob.slice(0, blob.size, mimeType));
    setSource({ blob, url });
    return () => URL.revokeObjectURL(url);
  }, [blob, mimeType]);

  if (error) {
    return <MediaPreviewState error={`Error: ${error.message ?? `Failed to load ${kind}`}`} />;
  }
  if (isLoading || (blob && source?.blob !== blob)) {
    return <MediaPreviewState loadingLabel={`Loading ${kind}...`} />;
  }
  if (!source || !blob) {
    return <MediaPreviewState />;
  }
  if (failedUrl === source.url) {
    return (
      <MediaPreviewState>
        <Stack align="center" gap="density-sm">
          <Text className="text-danger-base">This {kind} could not be played in this browser.</Text>
          <Button asChild>
            <a href={source.url} download={name}>
              Download {kind}
            </a>
          </Button>
        </Stack>
      </MediaPreviewState>
    );
  }

  return (
    <Flex className="h-full items-center justify-center overflow-auto rounded-lg border border-base bg-surface-raised p-4">
      {kind === 'audio' ? (
        <audio
          key={source.url}
          src={source.url}
          aria-label={name}
          controls
          preload="metadata"
          className="w-full max-w-lg"
          onError={() => setFailedUrl(source.url)}
        />
      ) : (
        <video
          key={source.url}
          src={source.url}
          aria-label={name}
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
      )}
    </Flex>
  );
};

const AUTO_PREVIEW_LIMIT = 16 * 1024 * 1024;

function MediaSelection({ size, ...file }: Omit<FilesetMediaPreviewProps, 'enabled'>) {
  const [requested, setRequested] = useState(false);
  const knownSize = typeof size === 'number' && Number.isFinite(size) && size >= 0;
  const canAutoPreview = knownSize && size <= AUTO_PREVIEW_LIMIT;
  if (!requested && !canAutoPreview) {
    return (
      <MediaPreviewState>
        <Stack align="center" gap="density-sm">
          <Text>
            Previewing this {mediaKind(file.mimeType)} downloads the entire file
            {knownSize ? ` (${formatFileSize(size)})` : ''} into your browser.
          </Text>
          <Button onClick={() => setRequested(true)}>
            Load {mediaKind(file.mimeType)} preview
          </Button>
        </Stack>
      </MediaPreviewState>
    );
  }
  return <MediaPreview {...file} />;
}

export const FilesetMediaPreview: FC<FilesetMediaPreviewProps> = ({ enabled, ...file }) => {
  if (!enabled) {
    return null;
  }
  return (
    <MediaSelection
      key={JSON.stringify([file.workspace, file.filesetName, file.filePath])}
      {...file}
    />
  );
};
