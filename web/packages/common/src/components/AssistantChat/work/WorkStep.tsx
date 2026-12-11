// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { Collapsible, Flex, Text } from '@nvidia/foundations-react-core';
import cn from 'classnames';
import type { ReactNode, Ref } from 'react';

export const WORK_ICON_SIZE = '12';

interface WorkStepProps {
  readonly children?: ReactNode;
  readonly contentClassName?: string;
  readonly 'data-testid'?: string;
  readonly defaultOpen?: boolean;
  /** A step with nothing to reveal shows as a plain row, without a chevron. */
  readonly disabled?: boolean;
  readonly icon?: ReactNode;
  readonly open?: boolean;
  readonly onOpenChange?: (open: boolean) => void;
  readonly title: ReactNode;
  readonly titleTestId?: string;
  readonly triggerRef?: Ref<HTMLElement>;
}

export const WorkStep = ({
  children,
  contentClassName,
  'data-testid': testId,
  defaultOpen = false,
  disabled,
  icon,
  onOpenChange,
  open,
  title,
  titleTestId,
  triggerRef,
}: WorkStepProps) => (
  <Collapsible
    className="w-full min-w-0"
    data-testid={testId}
    defaultOpen={defaultOpen}
    disabled={disabled}
    open={open}
    onOpenChange={onOpenChange}
    showChevron={!disabled}
    slotTrigger={
      <>
        {icon ? (
          <Flex asChild align="center" className="shrink-0">
            <span>{icon}</span>
          </Flex>
        ) : null}
        <Text asChild kind="body/regular/md" className="min-w-0 truncate">
          <span data-testid={titleTestId}>{title}</span>
        </Text>
      </>
    }
    attributes={{
      CollapsibleTrigger: {
        ref: triggerRef,
        className: cn(
          'group/step flex w-full items-center gap-density-sm py-density-sm text-secondary',
          disabled
            ? 'opacity-100!'
            : 'cursor-pointer hover:text-primary data-[state=open]:text-primary'
        ),
      },
      CollapsibleContent: { className: cn('pb-density-sm', contentClassName) },
    }}
  >
    {children}
  </Collapsible>
);
