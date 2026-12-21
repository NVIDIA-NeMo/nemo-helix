// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { useFilesDownloadFile } from '@nemo/sdk/generated/platform/files';
import { Flex } from '@nvidia/foundations-react-core';
import { MediaPreviewState } from '@studio/components/FilesetFilePreviewPanel/MediaPreviewState';
import { getFileNameFromPath } from '@studio/util/files';
import { useEffect, useState, type FC } from 'react';

interface FilesetImagePreviewProps {
  workspace: string;
  filesetName: string;
  filePath: string;
  enabled: boolean;
}

interface ImagePreviewProps {
  imageUrl: string;
  filePath: string;
}

const ImagePreview: FC<ImagePreviewProps> = ({ imageUrl, filePath }) => {
  const [imageLoadError, setImageLoadError] = useState(false);

  const revokeImageUrl = () => URL.revokeObjectURL(imageUrl);

  useEffect(() => {
    return () => URL.revokeObjectURL(imageUrl);
  }, [imageUrl]);

  if (imageLoadError) {
    return <MediaPreviewState error="Error: Image could not be displayed." />;
  }

  return (
    <Flex className="h-full items-center justify-center overflow-auto rounded-lg border border-base bg-surface-raised p-4">
      <img
        src={imageUrl}
        alt={getFileNameFromPath(filePath)}
        className="max-h-full max-w-full object-contain"
        onLoad={revokeImageUrl}
        onError={() => {
          revokeImageUrl();
          setImageLoadError(true);
        }}
      />
    </Flex>
  );
};

/** Downloads an image through the authenticated API and displays it in the file viewer. */
export const FilesetImagePreview: FC<FilesetImagePreviewProps> = ({
  workspace,
  filesetName,
  filePath,
  enabled,
}) => {
  const {
    data: imageUrl,
    error,
    isLoading,
  } = useFilesDownloadFile<string>(workspace, filesetName, filePath, {
    query: { enabled, select: URL.createObjectURL },
  });

  if (isLoading) {
    return <MediaPreviewState loadingLabel="Loading..." />;
  }
  if (error) {
    return <MediaPreviewState error={`Error: ${error.message ?? 'Failed to load image'}`} />;
  }
  if (!imageUrl) {
    return <MediaPreviewState />;
  }

  return <ImagePreview key={imageUrl} imageUrl={imageUrl} filePath={filePath} />;
};
