// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { TabsContent } from '@nvidia/foundations-react-core';
import type { CreatePageTab } from '@studio/components/Layouts/CreatePageLayout/types';
import { DetailPageLayout } from '@studio/components/Layouts/DetailPageLayout';
import type { ReactNode } from 'react';

export interface CreatePageLayoutProps<T extends string> {
  title: string;
  slotDescription?: ReactNode;
  /** Tab 0 is the "New <entity>" view and the default; the route declares the others. */
  tabs: readonly CreatePageTab<T>[];
  selectedTab: T;
  onTabChange: (tab: T) => void;
}

/**
 * The page chrome every create route shares: header, then tabs, then the selected tab's view.
 * It holds no route knowledge; the route maps `selectedTab` to a URL and back.
 */
export const CreatePageLayout = <T extends string>({
  title,
  slotDescription,
  tabs,
  selectedTab,
  onTabChange,
}: CreatePageLayoutProps<T>) => (
  <DetailPageLayout
    title={title}
    slotDescription={slotDescription}
    tabs={tabs.map(({ value, label, disabled }) => ({ value, label, disabled }))}
    selectedTab={selectedTab}
    onTabChange={onTabChange}
    className="pb-0"
    tabsRootClassName="gap-0"
  >
    {tabs.map((tab) => (
      <TabsContent
        key={tab.value}
        value={tab.value}
        className="min-h-0 min-w-0 flex-1 overflow-auto px-0 py-8 [scrollbar-gutter:stable]"
      >
        {tab.content}
      </TabsContent>
    ))}
  </DetailPageLayout>
);

export { NewEntityView } from '@studio/components/Layouts/CreatePageLayout/NewEntityView';
export type {
  CreatePageTab,
  CreateTemplate,
  NewEntityViewProps,
  TerminalSnippet,
} from '@studio/components/Layouts/CreatePageLayout/types';
