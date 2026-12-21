// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { ArrowRight } from '@nemo/icons/icons';
import { Text } from '@nvidia/foundations-react-core';
import { EntityLabelBadge } from '@studio/components/AnonymizerRecordView/EntityLabelBadge';
import {
  RecordTable,
  type RecordTableColumns,
} from '@studio/components/AnonymizerRecordView/RecordTable';
import type { EntityReplacement } from '@studio/components/AnonymizerRecordView/types';
import { memo, useCallback, type FC } from 'react';

const ARROW_COLUMN_SIZE = 48;

interface ReplacementMapTableProps {
  readonly replacements: readonly EntityReplacement[];
}

export const ReplacementMapTable: FC<ReplacementMapTableProps> = memo(({ replacements }) => {
  const makeColumns = useCallback<RecordTableColumns<EntityReplacement>>(
    (col) => [
      col.accessor('label', {
        header: 'Label',
        cell: ({ getValue }) => <EntityLabelBadge label={getValue()} />,
      }),
      col.accessor('original', {
        header: 'Original',
        cell: ({ getValue }) => <Text kind="body/regular/sm">{getValue()}</Text>,
      }),
      col.display({
        id: 'arrow',
        header: '',
        size: ARROW_COLUMN_SIZE,
        cell: () => <ArrowRight aria-hidden size="14" />,
      }),
      col.accessor('synthetic', {
        header: 'Replacement',
        cell: ({ getValue }) => <Text kind="body/regular/sm">{getValue()}</Text>,
      }),
    ],
    []
  );

  return <RecordTable makeColumns={makeColumns} rows={replacements} />;
});
