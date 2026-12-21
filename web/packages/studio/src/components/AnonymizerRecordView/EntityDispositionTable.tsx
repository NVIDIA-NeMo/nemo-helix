// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { Text } from '@nvidia/foundations-react-core';
import { EntityLabelBadge } from '@studio/components/AnonymizerRecordView/EntityLabelBadge';
import {
  RecordTable,
  type RecordTableColumns,
} from '@studio/components/AnonymizerRecordView/RecordTable';
import type { EntityDisposition } from '@studio/components/AnonymizerRecordView/types';
import { capitalize, formatKeyLabel } from '@studio/util/strings';
import { memo, useCallback, type FC } from 'react';

interface EntityDispositionTableProps {
  readonly dispositions: readonly EntityDisposition[];
}

export const EntityDispositionTable: FC<EntityDispositionTableProps> = memo(({ dispositions }) => {
  const makeColumns = useCallback<RecordTableColumns<EntityDisposition>>(
    (col) => [
      col.accessor('value', {
        header: 'Entity',
        cell: ({ getValue }) => <Text kind="body/regular/sm">{getValue()}</Text>,
      }),
      col.accessor('label', {
        header: 'Label',
        cell: ({ getValue }) => <EntityLabelBadge label={getValue()} />,
      }),
      col.accessor('sensitivity', {
        header: 'Sensitivity',
        cell: ({ getValue }) => <Text kind="body/regular/sm">{capitalize(getValue())}</Text>,
      }),
      col.accessor('protection', {
        header: 'Protection',
        cell: ({ getValue }) => <Text kind="body/regular/sm">{formatKeyLabel(getValue())}</Text>,
      }),
      col.accessor('reason', {
        header: 'Reason',
        cell: ({ getValue }) => (
          <Text kind="body/regular/sm" className="whitespace-normal break-words">
            {getValue()}
          </Text>
        ),
      }),
    ],
    []
  );

  return <RecordTable makeColumns={makeColumns} rows={dispositions} />;
});

EntityDispositionTable.displayName = 'EntityDispositionTable';
