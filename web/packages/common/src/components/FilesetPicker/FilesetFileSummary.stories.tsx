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
  { id: 'training', label: 'Training data', required: true, showSampleCount: true },
  {
    id: 'validation',
    label: 'Validation data',
    required: false,
    showSampleCount: true,
    emptyMessage: 'None found. Customizer holds out 10% of the training rows.',
  },
];

const assignFineTuningFiles: AssignFilesetFiles = (files) => ({
  training: files.filter((file) => file.path.startsWith('train')),
  validation: files.filter((file) => file.path.startsWith('validation')),
});

interface HarnessProps {
  initialFilesetRef: string | null;
}

function Harness({ initialFilesetRef }: HarnessProps): ReactElement {
  const [filesetRef, setFilesetRef] = useState(initialFilesetRef);
  const filesetName = filesetRef?.split('/')[1];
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
        />
        {filesetName ? (
          <FilesetFileSummary
            workspace="default"
            filesetName={filesetName}
            sections={FINE_TUNING_SECTIONS}
            assignFiles={assignFineTuningFiles}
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
        listFilesetFilesHandler(STORY_FILES),
        retrieveFilesetHandler(STORY_FILESETS),
        ...downloadFileHandlers(STORY_FILE_CONTENT),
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
