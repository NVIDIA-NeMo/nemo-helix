// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { Block, PageHeader, Stack, Tabs } from '@nvidia/foundations-react-core';
import { usePageCommands } from '@studio/components/CommandPalette/pageCommands';
import type { SectionTabsLayoutProps } from '@studio/components/Layouts/SectionTabsLayout/types';
import { SuspenseOutlet } from '@studio/components/Layouts/SuspenseOutlet';
import { useBreadcrumbs } from '@studio/providers/breadcrumbs/useBreadcrumbs';
import type { FC } from 'react';
import { Link, useLocation, useNavigate } from 'react-router';

/** A section split into routed tabs, under one heading; a tab may swap in its own description. */
export const SectionTabsLayout: FC<SectionTabsLayoutProps> = ({ heading, description, tabs }) => {
  const { pathname } = useLocation();
  const navigate = useNavigate();

  useBreadcrumbs({ items: [{ slotLabel: heading }] });

  const selectedTab = tabs.find(
    (tab) => pathname === tab.href || pathname.startsWith(`${tab.href}/`)
  );

  usePageCommands(
    tabs.map((tab) => ({
      id: `tab.${tab.value}`,
      title: `Go to ${tab.label} tab`,
      keywords: [heading, 'tab'],
      enabled: tab.value !== selectedTab?.value,
      perform: () => navigate(tab.href),
    }))
  );

  return (
    <Stack className="h-full">
      <Stack gap="density-2xl" className="shrink-0 px-6 pt-6">
        <PageHeader
          slotHeading={heading}
          slotDescription={selectedTab?.description ?? description}
        />
        <Tabs
          // Tabs used purely for navigation (renderLink); override KUI's default overflow:hidden.
          className="overflow-visible"
          value={selectedTab?.value}
          items={tabs.map((tab) => ({ value: tab.value, children: tab.label, href: tab.href }))}
          renderLink={(item) => <Link to={item.href!}>{item.children}</Link>}
        />
      </Stack>
      {/* Each tab owns its scrolling, so the header and tabs stay put. */}
      <Block className="min-h-0 flex-1">
        <SuspenseOutlet />
      </Block>
    </Stack>
  );
};
