// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  getFilesetFilesQueryKey,
  type ListFilesetFiles,
  type UploadFilesetFile,
} from '@nemo/common/src/api/filesets/filesetPages';
import { FilesetFilePreviewPanel } from '@nemo/common/src/components/FilesetPicker/FilesetFilePreviewPanel';
import { FilesetFileSummaryRow } from '@nemo/common/src/components/FilesetPicker/FilesetFileSummaryRow';
import { FilesetSectionUploader } from '@nemo/common/src/components/FilesetPicker/FilesetSectionUploader';
import type {
  AssignFilesetFiles,
  FilesetFileSection,
  LoadFilePreview,
} from '@nemo/common/src/components/FilesetPicker/types';
import { Add } from '@nemo/icons/icons';
import { Button, Text } from '@nvidia/foundations-react-core';
import { useQuery } from '@tanstack/react-query';
import { type FC, type ReactNode, useState } from 'react';

export interface FilesetFileSummaryViewProps {
  workspace: string;
  filesetName: string;
  sections: readonly FilesetFileSection[];
  assignFiles: AssignFilesetFiles;
  listFilesetFiles: ListFilesetFiles;
  loadContent: LoadFilePreview;
  /** Offers uploads in sections with `upload`. Pass it only for local filesets. */
  uploadFile?: UploadFilesetFile;
  onUploadingChange?: (uploading: boolean) => void;
}

interface PreviewSelection {
  workspace: string;
  filesetName: string;
  path: string;
}

interface UploadSelection {
  workspace: string;
  filesetName: string;
  sectionId: string;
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
  uploadFile,
  onUploadingChange,
}) => {
  const [preview, setPreview] = useState<PreviewSelection | null>(null);
  const [openUpload, setOpenUpload] = useState<UploadSelection | null>(null);
  const [uploading, setUploading] = useState(false);
  const [announcement, setAnnouncement] = useState('');
  const [uploadedPaths, setUploadedPaths] = useState<ReadonlySet<string>>(new Set());
  let previewPath: string | null = null;
  if (preview?.workspace === workspace && preview.filesetName === filesetName) {
    previewPath = preview.path;
  }
  let openUploadSectionId: string | null = null;
  if (openUpload?.workspace === workspace && openUpload.filesetName === filesetName) {
    openUploadSectionId = openUpload.sectionId;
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

  if (listing.data === undefined) {
    return (
      <div className="rounded-md border border-base bg-surface-sunken">
        <Text kind="label/regular/md" className={rowClassName} role="alert">
          Couldn't list the files in {filesetName}.
        </Text>
      </div>
    );
  }

  const filesBySection = assignFiles(listing.data.data);
  const filesetKey = `${workspace}/${filesetName}/`;
  const existingPaths = new Set(listing.data.data.map((file) => file.path));
  for (const uploadedPath of uploadedPaths) {
    if (uploadedPath.startsWith(filesetKey)) {
      existingPaths.add(uploadedPath.slice(filesetKey.length));
    }
  }

  return (
    <>
      <span className="sr-only" aria-live="polite">
        {announcement}
      </span>
      {listing.isRefetchError ? (
        <div className="flex items-center gap-2 pb-2">
          <Text kind="label/regular/md" className="text-secondary" role="alert">
            Couldn't refresh the files in {filesetName}.
          </Text>
          <Button kind="tertiary" size="tiny" onClick={() => void listing.refetch()}>
            Retry
          </Button>
        </div>
      ) : null}
      <div className="overflow-hidden rounded-md border border-base bg-surface-sunken">
        {sections.map((section) => {
          const files = filesBySection[section.id] ?? [];
          const empty = files.length === 0 ? emptyMessage(section) : null;
          const sectionUpload = section.upload;
          const filesLabel = sectionUpload?.filesLabel ?? section.label.toLowerCase();
          const canUpload =
            uploadFile !== undefined &&
            sectionUpload !== undefined &&
            (sectionUpload.multiple !== false || files.length === 0);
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
              {canUpload ? (
                <Button
                  kind="tertiary"
                  className="min-h-10 w-full justify-start px-3 py-2"
                  disabled={uploading}
                  onClick={() => setOpenUpload({ workspace, filesetName, sectionId: section.id })}
                >
                  <Add size="16" className="text-secondary" aria-hidden="true" />
                  <Text kind="label/regular/md">Upload {filesLabel} files</Text>
                </Button>
              ) : null}
              {canUpload && openUploadSectionId === section.id ? (
                <FilesetSectionUploader
                  key={`${workspace}/${filesetName}`}
                  workspace={workspace}
                  filesetName={filesetName}
                  filesLabel={filesLabel}
                  upload={sectionUpload}
                  existingPaths={existingPaths}
                  uploadFile={uploadFile}
                  onUploadingChange={(next) => {
                    setUploading(next);
                    onUploadingChange?.(next);
                  }}
                  onAnnounce={setAnnouncement}
                  onUploaded={(path) =>
                    setUploadedPaths((paths) => new Set(paths).add(`${filesetKey}${path}`))
                  }
                  onClose={() => setOpenUpload(null)}
                />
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
