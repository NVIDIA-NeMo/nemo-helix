// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { FilesetPicker } from '@nemo/common/src/components/FilesetPicker';
import { FilesetFilePreview } from '@nemo/common/src/components/FilesetPicker/FilesetFilePreview';
import { FilesetFileSummary } from '@nemo/common/src/components/FilesetPicker/FilesetFileSummary';
import {
  downloadFileHandlers,
  listFilesetsHandler,
  retrieveFilesetHandler,
  STORY_FILE_CONTENT,
  STORY_FILES,
  STORY_FILESETS,
} from '@nemo/common/src/components/FilesetPicker/storyData';
import type { FilesetFileSummarySection } from '@nemo/common/src/components/FilesetPicker/types';
import { ToastProvider } from '@nemo/common/src/providers/toast/ToastProvider';
import { Panel, Stack } from '@nvidia/foundations-react-core';
import type { Meta, StoryObj } from '@storybook/react';
import { type ReactElement, useState } from 'react';

const SAMPLE_COUNTS: Record<string, number> = { 'train.jsonl': 1_240 };

const filesMatching = (filesetName: string, prefix: string) =>
  (STORY_FILES[filesetName] ?? [])
    .filter((file) => file.path.startsWith(prefix))
    .map((file) => ({ path: file.path, sampleCount: SAMPLE_COUNTS[file.path] }));

const fineTuningSections = (filesetName: string): FilesetFileSummarySection[] => [
  {
    label: 'Training data',
    required: true,
    showSampleCount: true,
    files: filesMatching(filesetName, 'train'),
  },
  {
    label: 'Validation data',
    required: false,
    showSampleCount: true,
    files: filesMatching(filesetName, 'validation'),
  },
];

interface HarnessProps {
  initialFilesetRef: string | null;
}

function Harness({ initialFilesetRef }: HarnessProps): ReactElement {
  const [filesetRef, setFilesetRef] = useState(initialFilesetRef);
  const [previewPath, setPreviewPath] = useState<string | null>(null);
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
            filesetName={filesetName}
            sections={fineTuningSections(filesetName)}
            onPreviewFile={setPreviewPath}
          />
        ) : null}
      </Stack>
      {filesetName ? (
        <FilesetFilePreview
          workspace="default"
          filesetName={filesetName}
          filePath={previewPath}
          onClose={() => setPreviewPath(null)}
        />
      ) : null}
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
        retrieveFilesetHandler(STORY_FILESETS),
        ...downloadFileHandlers(STORY_FILE_CONTENT),
      ],
    },
  },
} satisfies Meta<typeof Harness>;

export default meta;
type Story = StoryObj<typeof meta>;

/** Pick a dataset to see its fine-tuning files. Validation counts are unknown, so they show "—". */
export const FileSummary: Story = {
  args: { initialFilesetRef: 'default/sft-chat-v2' },
};

export const FileSummaryWithMissingFiles: Story = {
  args: { initialFilesetRef: 'default/support-transcripts-raw' },
};
