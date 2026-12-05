// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  getFilesetFilesQueryKey,
  type ListFilesetFiles,
} from '@nemo/common/src/api/filesets/filesetPages';
import { FilesetFilePreviewPanel } from '@nemo/common/src/components/FilesetPicker/FilesetFilePreviewPanel';
import { FilesetFileSummaryRow } from '@nemo/common/src/components/FilesetPicker/FilesetFileSummaryRow';
import type {
  AssignFilesetFiles,
  FilesetFileSection,
  LoadFilePreview,
} from '@nemo/common/src/components/FilesetPicker/types';
import { Text } from '@nvidia/foundations-react-core';
import { useQuery } from '@tanstack/react-query';
import { type FC, type ReactNode, useState } from 'react';

export interface FilesetFileSummaryViewProps {
  workspace: string;
  filesetName: string;
  sections: readonly FilesetFileSection[];
  assignFiles: AssignFilesetFiles;
  listFilesetFiles: ListFilesetFiles;
  loadContent: LoadFilePreview;
}

interface PreviewSelection {
  workspace: string;
  filesetName: string;
  path: string;
}

const rowClassName = 'flex min-h-10 items-center px-3 text-secondary';

function sectionHeading(section: FilesetFileSection): string {
  if (section.required) {
    return section.label;
  }
  return `${section.label} (optional)`;
}

function emptyMessage(section: FilesetFileSection): ReactNode {
  if (section.emptyMessage !== undefined) {
    return section.emptyMessage;
  }
  if (section.required) {
    return `No ${section.label.toLowerCase()} found`;
  }
  return null;
}

export const FilesetFileSummaryView: FC<FilesetFileSummaryViewProps> = ({
  workspace,
  filesetName,
  sections,
  assignFiles,
  listFilesetFiles,
  loadContent,
}) => {
  const [preview, setPreview] = useState<PreviewSelection | null>(null);
  let previewPath: string | null = null;
  if (preview?.workspace === workspace && preview.filesetName === filesetName) {
    previewPath = preview.path;
  }
  const listing = useQuery({
    queryKey: getFilesetFilesQueryKey(workspace, filesetName),
    queryFn: ({ signal }) => listFilesetFiles(workspace, filesetName, undefined, signal),
  });

  if (listing.isPending) {
    return (
      <div className="rounded-md border border-base bg-surface-sunken">
        <Text kind="label/regular/md" className={rowClassName} role="status">
          Loading files…
        </Text>
      </div>
    );
  }

  if (listing.isError) {
    return (
      <div className="rounded-md border border-base bg-surface-sunken">
        <Text kind="label/regular/md" className={rowClassName} role="alert">
          Couldn't list the files in {filesetName}.
        </Text>
      </div>
    );
  }

  const filesBySection = assignFiles(listing.data.data);

  return (
    <>
      <div className="overflow-hidden rounded-md border border-base bg-surface-sunken">
        {sections.map((section) => {
          const files = filesBySection[section.id] ?? [];
          const empty = files.length === 0 ? emptyMessage(section) : null;
          return (
            <section key={section.id} className="border-b border-base last:border-b-0">
              <Text kind="label/regular/md" className={rowClassName}>
                {sectionHeading(section)}
              </Text>
              {empty ? (
                <Text kind="label/regular/md" fontStyle="italic" className={rowClassName}>
                  {empty}
                </Text>
              ) : null}
              {files.length > 0 ? (
                <ul aria-label={`${section.label} files in ${filesetName}`}>
                  {files.map((file) => (
                    <FilesetFileSummaryRow
                      key={file.path}
                      workspace={workspace}
                      filesetName={filesetName}
                      file={file}
                      showSampleCount={section.showSampleCount ?? false}
                      loadContent={loadContent}
                      onPreview={(path) => setPreview({ workspace, filesetName, path })}
                    />
                  ))}
                </ul>
              ) : null}
            </section>
          );
        })}
      </div>
      <FilesetFilePreviewPanel
        workspace={workspace}
        filesetName={filesetName}
        filePath={previewPath}
        onClose={() => setPreview(null)}
        loadContent={loadContent}
      />
    </>
  );
};
