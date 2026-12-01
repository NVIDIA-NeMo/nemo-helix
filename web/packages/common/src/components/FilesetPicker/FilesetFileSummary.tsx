// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { FilesetFileSummaryRow } from '@nemo/common/src/components/FilesetPicker/FilesetFileSummaryRow';
import type { FilesetFileSummarySection } from '@nemo/common/src/components/FilesetPicker/types';
import { Text } from '@nvidia/foundations-react-core';
import type { FC } from 'react';

export interface FilesetFileSummaryProps {
  filesetName: string;
  /** One section per file the consumer expects, in the order to show them. */
  sections: readonly FilesetFileSummarySection[];
  /** Shows an eye button on each file. Pair with `FilesetFilePreview`. */
  onPreviewFile?: (path: string) => void;
}

function sectionHeading(section: FilesetFileSummarySection): string {
  if (section.required) {
    return section.label;
  }
  return `${section.label} (optional)`;
}

export const FilesetFileSummary: FC<FilesetFileSummaryProps> = ({
  filesetName,
  sections,
  onPreviewFile,
}) => (
  <div className="overflow-hidden rounded-md border border-base bg-surface-sunken">
    {sections.map((section) => {
      const files = [...section.files].sort((a, b) => a.path.localeCompare(b.path, 'en'));
      return (
        <section key={section.label} className="border-b border-base last:border-b-0">
          <Text kind="label/regular/md" className="flex min-h-10 items-center px-3 text-secondary">
            {sectionHeading(section)}
          </Text>
          {files.length === 0 && section.required ? (
            <Text
              kind="label/regular/md"
              fontStyle="italic"
              className="flex min-h-10 items-center px-3 text-secondary"
            >
              No {section.label.toLowerCase()} found
            </Text>
          ) : null}
          {files.length > 0 ? (
            <ul aria-label={`${section.label} files in ${filesetName}`}>
              {files.map((file) => (
                <FilesetFileSummaryRow
                  key={file.path}
                  file={file}
                  showSampleCount={section.showSampleCount ?? false}
                  onPreview={onPreviewFile}
                />
              ))}
            </ul>
          ) : null}
        </section>
      );
    })}
  </div>
);
