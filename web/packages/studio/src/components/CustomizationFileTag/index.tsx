// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { FileTag, type FileTagProps } from '@nemo/common/src/components/FileTag';
import {
  CUSTOMIZATION_FILESET_FILE_ICONS,
  CUSTOMIZATION_FILESET_FILE_LABELS,
  type CustomizationFileType,
} from '@studio/constants/customization';
import type { FC, MouseEventHandler } from 'react';

export interface CustomizationFileTagFile {
  path: string;
}
export interface CustomizationFileTagProps extends Omit<FileTagProps, 'noFileText' | 'slotStart'> {
  fileType: CustomizationFileType;
  files: CustomizationFileTagFile[];
  onNoFileClick?: () => void;
  total: number;
  onRemove?: MouseEventHandler<HTMLButtonElement>;
  disabled?: boolean;
}

export const CustomizationFileTag: FC<CustomizationFileTagProps> = ({
  fileType,
  files,
  total,
  onNoFileClick,
  onRemove,
  disabled,
  ...fileTagProps
}) => {
  if (!files || files.length === 0) {
    return (
      <FileTag
        fileName=""
        noFileText={`No ${CUSTOMIZATION_FILESET_FILE_LABELS[fileType].toLowerCase()} detected`}
        slotStart={CUSTOMIZATION_FILESET_FILE_ICONS[fileType]}
        onNoFileClick={onNoFileClick}
        disabled={disabled}
        {...fileTagProps}
      />
    );
  }

  const hiddenCount = total - files.length;
  if (files.length === 1 && hiddenCount <= 0) {
    return (
      <FileTag
        {...fileTagProps}
        fileName={files[0].path}
        slotStart={CUSTOMIZATION_FILESET_FILE_ICONS[fileType]}
        onRemove={onRemove}
        disabled={disabled}
      />
    );
  }

  return (
    <div className="flex flex-wrap items-center gap-density-md">
      <ul
        role="list"
        aria-label={CUSTOMIZATION_FILESET_FILE_LABELS[fileType]}
        className="flex flex-wrap gap-density-md"
      >
        {files.map((file) => (
          <li key={file.path}>
            <FileTag
              {...fileTagProps}
              fileName={file.path}
              slotStart={CUSTOMIZATION_FILESET_FILE_ICONS[fileType]}
              onRemove={onRemove}
              disabled={disabled}
            />
          </li>
        ))}
      </ul>
      {hiddenCount > 0 && <div>+{hiddenCount} more</div>}
    </div>
  );
};
