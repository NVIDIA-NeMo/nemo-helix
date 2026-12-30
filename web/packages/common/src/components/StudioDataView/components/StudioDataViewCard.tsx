// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import '@nemo/common/src/components/StudioDataView/module-augmentation';
import type * as DataView from '@nemo/common/src/components/DataView';
import {
  CardContent,
  CardRoot,
  type CardRootProps,
  Flex,
  KeyValueGroup,
  Text,
} from '@nvidia/foundations-react-core';
import { flexRender } from '@tanstack/react-table';
import type { JSX, ReactNode } from 'react';

const ROW_SELECTION_COLUMN_ID = 'row-selection';
const ROW_ACTIONS_COLUMN_ID = 'row-actions';
const ROW_EXPANSION_COLUMN_ID = 'row-expansion';

type Cell<DataType> = DataView.TanstackTable.Cell<DataType, unknown>;

function renderCell<DataType>(cell: Cell<DataType>): ReactNode {
  return flexRender(cell.column.columnDef.cell, cell.getContext());
}

function renderHeader<DataType>(cell: Cell<DataType>): ReactNode {
  const { header } = cell.column.columnDef;
  if (typeof header === 'string') {
    return header;
  }
  const headerContext = cell
    .getContext()
    .table.getFlatHeaders()
    .find(({ id }) => id === cell.column.id)
    ?.getContext();
  if (!header || !headerContext) {
    return cell.column.id;
  }
  return flexRender(header, headerContext);
}

export interface StudioDataViewCardProps<DataType> extends Omit<CardRootProps, 'children'> {
  row: DataView.TanstackTable.Row<DataType>;
}

export function StudioDataViewCard<DataType>({
  row,
  className,
  ...props
}: StudioDataViewCardProps<DataType>): JSX.Element | null {
  if (row.depth > 0) {
    return null;
  }
  const cells = row.getVisibleCells();
  const selectionCell = cells.find(({ column }) => column.id === ROW_SELECTION_COLUMN_ID);
  const actionsCell = cells.find(({ column }) => column.id === ROW_ACTIONS_COLUMN_ID);
  const dataCells = cells.filter(
    ({ column }) =>
      ![ROW_SELECTION_COLUMN_ID, ROW_ACTIONS_COLUMN_ID, ROW_EXPANSION_COLUMN_ID].includes(column.id)
  );
  const titleCell =
    row.getAllCells().find(({ column }) => column.columnDef.meta?.cardTitle) ?? dataCells[0];
  const fieldCells = dataCells.filter(({ column }) => column.id !== titleCell?.column.id);

  return (
    <CardRoot
      density="compact"
      selected={row.getIsSelected()}
      data-testid="studio-data-view-card"
      {...props}
      className={`min-w-0 ${className ?? ''}`}
    >
      <CardContent className="content-start gap-density-md">
        <Flex align="center" gap="density-sm" className="min-w-0">
          {selectionCell && <div className="shrink-0">{renderCell(selectionCell)}</div>}
          {titleCell && (
            <Text kind="label/bold/lg" className="flex-1 min-w-0 break-words">
              {renderCell(titleCell)}
            </Text>
          )}
          {actionsCell && <div className="shrink-0 ml-auto">{renderCell(actionsCell)}</div>}
        </Flex>
        {fieldCells.length > 0 && (
          <KeyValueGroup
            items={fieldCells.map((cell) => ({
              id: cell.column.id,
              slotLabel: <>{renderHeader(cell)}</>,
              slotValue: <div className="min-w-0 break-words">{renderCell(cell)}</div>,
            }))}
          />
        )}
      </CardContent>
    </CardRoot>
  );
}
