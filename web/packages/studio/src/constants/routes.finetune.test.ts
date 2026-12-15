// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { ROUTES } from '@studio/constants/routes';
import { matchRoutes } from 'react-router';

/**
 * The tabs sit beside the redirect for old `/fine-tune/:customizationJobName` links, so they
 * are only reachable while their static segments out-rank the parameter. React Router does
 * rank them higher, but nothing in the route table says so — this is what would catch a
 * reordering, or a rename that turned a tab into a job of that name.
 */
describe('fine-tuning routes', () => {
  const table = [
    {
      path: ROUTES.workspace.customization,
      id: 'section',
      children: [
        { index: true, id: 'index' },
        { path: ROUTES.workspace.newCustomizationJob, id: 'new' },
        { path: ROUTES.workspace.customizationJobList, id: 'models' },
      ],
    },
    { path: ROUTES.workspace.newCustomizationJobScratch, id: 'scratch' },
    { path: ROUTES.workspace.customizationJobDetails, id: 'details' },
    { path: ROUTES.workspace.customizationJobDetailsLegacy, id: 'legacy-details' },
  ];

  const matchedId = (pathname: string) => matchRoutes(table, pathname)?.at(-1)?.route.id;

  it('sends /fine-tune/new to the Create tab, not to an old-style job link', () => {
    expect(matchedId('/workspaces/default/fine-tune/new')).toBe('new');
  });

  it('sends /fine-tune/models to the Models tab, not to an old-style job link', () => {
    expect(matchedId('/workspaces/default/fine-tune/models')).toBe('models');
  });

  it('sends /fine-tune/new/scratch to the form, not to the start page', () => {
    expect(matchedId('/workspaces/default/fine-tune/new/scratch')).toBe('scratch');
  });

  it('sends a job under /jobs to its details, even one named like a tab', () => {
    expect(matchedId('/workspaces/default/fine-tune/jobs/my-job')).toBe('details');
    expect(matchedId('/workspaces/default/fine-tune/jobs/models')).toBe('details');
    expect(matchedId('/workspaces/default/fine-tune/jobs/new')).toBe('details');
  });

  it('sends an old-style job link to the redirect', () => {
    expect(matchedId('/workspaces/default/fine-tune/my-job')).toBe('legacy-details');
  });

  it('sends the bare path to the section index, which picks a tab', () => {
    expect(matchedId('/workspaces/default/fine-tune')).toBe('index');
  });
});

describe('data designer routes', () => {
  const table = [
    {
      path: ROUTES.workspace.dataDesigner,
      id: 'section',
      children: [
        { index: true, id: 'index' },
        { path: ROUTES.workspace.dataDesignerJobNew, id: 'new' },
        { path: ROUTES.workspace.dataDesignerJobList, id: 'jobs' },
      ],
    },
    { path: ROUTES.workspace.dataDesignerJobBuild, id: 'build' },
    { path: ROUTES.workspace.dataDesignerJobDetails, id: 'details' },
    { path: ROUTES.workspace.dataDesignerJobDetailsLegacy, id: 'legacy-details' },
  ];

  const matchedId = (pathname: string) => matchRoutes(table, pathname)?.at(-1)?.route.id;

  it('sends the tab paths to their tabs, not to old-style job links', () => {
    expect(matchedId('/workspaces/default/data-designer/new')).toBe('new');
    expect(matchedId('/workspaces/default/data-designer/jobs')).toBe('jobs');
  });

  it('sends a job under /jobs to its details, even one named "jobs" or "new"', () => {
    expect(matchedId('/workspaces/default/data-designer/jobs/my-job')).toBe('details');
    expect(matchedId('/workspaces/default/data-designer/jobs/jobs')).toBe('details');
    expect(matchedId('/workspaces/default/data-designer/jobs/new')).toBe('details');
  });

  it('sends an old-style job link to the redirect', () => {
    expect(matchedId('/workspaces/default/data-designer/my-job')).toBe('legacy-details');
  });

  it('sends the bare path to the section index, which picks a tab', () => {
    expect(matchedId('/workspaces/default/data-designer')).toBe('index');
  });
});
