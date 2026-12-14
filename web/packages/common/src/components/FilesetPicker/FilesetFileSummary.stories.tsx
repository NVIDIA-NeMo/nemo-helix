// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { FilesetPicker } from '@nemo/common/src/components/FilesetPicker';
import { FilesetFileSummary } from '@nemo/common/src/components/FilesetPicker/FilesetFileSummary';
import {
  downloadFileHandlers,
  listFilesetFilesHandler,
  listFilesetsHandler,
  retrieveFilesetHandler,
  STORY_FILE_CONTENT,
  STORY_FILES,
  STORY_FILESETS,
  uploadFileHandler,
} from '@nemo/common/src/components/FilesetPicker/storyData';
import type {
  AssignFilesetFiles,
  FilesetFileSection,
} from '@nemo/common/src/components/FilesetPicker/types';
import { ToastProvider } from '@nemo/common/src/providers/toast/ToastProvider';
import { Panel, Stack } from '@nvidia/foundations-react-core';
import type { Meta, StoryObj } from '@storybook/react';
import { type ReactElement, useState } from 'react';

const FINE_TUNING_SECTIONS: FilesetFileSection[] = [
  {
    id: 'training',
    label: 'Training data',
    required: true,
    showSampleCount: true,
    upload: {
      destinationPath: (fileName) => `train/${fileName}`,
      acceptedFileExtensions: ['.jsonl'],
      filesLabel: 'training',
    },
  },
  {
    id: 'validation',
    label: 'Validation data',
    required: false,
    showSampleCount: true,
    emptyMessage: 'None found. Customizer holds out 10% of the training rows.',
    upload: {
      destinationPath: (fileName) => `validation/${fileName}`,
      acceptedFileExtensions: ['.jsonl'],
      filesLabel: 'validation',
    },
  },
];

const storyFiles = structuredClone(STORY_FILES);
const storyFileContent = { ...STORY_FILE_CONTENT };

const assignFineTuningFiles: AssignFilesetFiles = (files) => ({
  training: files.filter((file) => file.path.startsWith('train')),
  validation: files.filter((file) => file.path.startsWith('validation')),
});

interface HarnessProps {
  initialFilesetRef: string | null;
}

function Harness({ initialFilesetRef }: HarnessProps): ReactElement {
  const [filesetRef, setFilesetRef] = useState(initialFilesetRef);
  const [uploading, setUploading] = useState(false);
  const filesetName = filesetRef?.split('/')[1];
  const fileset = STORY_FILESETS.find((candidate) => candidate.name === filesetName);
  return (
    <Panel elevation="high" className="max-w-[720px]">
      <Stack gap="density-lg">
        <FilesetPicker
          workspace="default"
          label="Training dataset"
          purpose="dataset"
          noun={{ one: 'dataset', many: 'datasets' }}
          value={filesetRef}
          onChange={(value) => setFilesetRef(value)}
          disabled={uploading}
        />
        {filesetName ? (
          <FilesetFileSummary
            workspace="default"
            filesetName={filesetName}
            sections={FINE_TUNING_SECTIONS}
            assignFiles={assignFineTuningFiles}
            allowUpload={fileset?.storage.type === 'local'}
            onUploadingChange={setUploading}
          />
        ) : null}
      </Stack>
    </Panel>
  );
}

const meta = {
  title: 'Studio Common/FilesetPicker',
  component: Harness,
  decorators: [
    (Story) => (
      <ToastProvider>
        <Story />
      </ToastProvider>
    ),
  ],
  args: { initialFilesetRef: null },
  parameters: {
    msw: {
      handlers: [
        listFilesetsHandler(STORY_FILESETS),
        listFilesetFilesHandler(storyFiles),
        retrieveFilesetHandler(STORY_FILESETS),
        uploadFileHandler(storyFiles, storyFileContent),
        ...downloadFileHandlers(storyFileContent),
      ],
    },
  },
} satisfies Meta<typeof Harness>;

export default meta;
type Story = StoryObj<typeof meta>;

export const FileSummary: Story = {
  args: { initialFilesetRef: 'default/sft-chat-v2' },
};

export const FileSummaryWithoutValidation: Story = {
  args: { initialFilesetRef: 'default/sft-chat-v3' },
};

export const FileSummaryWithMissingFiles: Story = {
  args: { initialFilesetRef: 'default/support-transcripts-raw' },
};
