// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  enablePageTransitions,
  getPageTransition,
  PAGE_TRANSITION_ATTRIBUTE,
  shouldAnimateNavigation,
} from '@studio/util/pageTransitions';
import { createMemoryRouter, type DataRouter } from 'react-router';

const CURRENT = '/workspaces/w/models';

describe('getPageTransition', () => {
  describe('inside a workspace', () => {
    it('cross-fades between top-level views', () => {
      expect(getPageTransition('/workspaces/w/models', '/workspaces/w/jobs')).toBe('fade');
    });

    it('cross-fades between top-level views even when leaving a nested page', () => {
      expect(getPageTransition('/workspaces/w/agents/a1', '/workspaces/w/jobs')).toBe('fade');
      expect(getPageTransition('/workspaces/w/agents/a1', '/workspaces/w/agents')).toBe('back');
    });

    it('cross-fades to and from the workspace root and between workspaces', () => {
      expect(getPageTransition('/workspaces/w', '/workspaces/w/agents')).toBe('fade');
      expect(getPageTransition('/workspaces/w/agents', '/workspaces/w')).toBe('fade');
      expect(getPageTransition('/workspaces/a/agents', '/workspaces/b/agents')).toBe('fade');
    });

    it('slides forward when moving deeper within a top-level view', () => {
      expect(getPageTransition('/workspaces/w/agents', '/workspaces/w/agents/a1')).toBe('forward');
      expect(getPageTransition('/workspaces/w/agents/a1', '/workspaces/w/agents/a1/runs/r1')).toBe(
        'forward'
      );
      expect(getPageTransition('/workspaces/w/agents/', '/workspaces/w/agents/a1')).toBe('forward');
    });

    it('slides back when moving up within a top-level view', () => {
      expect(getPageTransition('/workspaces/w/agents/a1', '/workspaces/w/agents')).toBe('back');
      expect(getPageTransition('/workspaces/w/agents/a1/runs/r1', '/workspaces/w/agents/a1')).toBe(
        'back'
      );
    });

    it('cross-fades between siblings at the same depth', () => {
      expect(getPageTransition('/workspaces/w/agents/a1', '/workspaces/w/agents/a2')).toBe('fade');
    });

    it('does not treat a shared string prefix as nesting', () => {
      expect(getPageTransition('/workspaces/w/job', '/workspaces/w/jobs/j1')).toBe('fade');
    });
  });

  describe('outside a workspace', () => {
    it('slides by depth and otherwise cross-fades', () => {
      expect(getPageTransition('/foo', '/foo/bar')).toBe('forward');
      expect(getPageTransition('/foo/bar', '/foo')).toBe('back');
      expect(getPageTransition('/foo/bar', '/baz')).toBe('fade');
    });
  });
});

describe('shouldAnimateNavigation', () => {
  it('animates a move to a different absolute path', () => {
    expect(shouldAnimateNavigation('/workspaces/w/jobs', undefined, CURRENT)).toBe(true);
    expect(shouldAnimateNavigation({ pathname: '/workspaces/w/jobs' }, undefined, CURRENT)).toBe(
      true
    );
  });

  it('animates a list-to-detail move that carries a query string', () => {
    expect(shouldAnimateNavigation('/workspaces/w/models/m1?tab=files', undefined, CURRENT)).toBe(
      true
    );
  });

  it('animates relative targets', () => {
    expect(shouldAnimateNavigation('details', undefined, CURRENT)).toBe(true);
    expect(shouldAnimateNavigation('..', undefined, CURRENT)).toBe(true);
  });

  it('skips navigations that stay on the same pathname', () => {
    expect(shouldAnimateNavigation(CURRENT, undefined, CURRENT)).toBe(false);
    expect(shouldAnimateNavigation(`${CURRENT}/`, undefined, CURRENT)).toBe(false);
    expect(shouldAnimateNavigation(`${CURRENT}?page=2`, undefined, CURRENT)).toBe(false);
    expect(shouldAnimateNavigation('.', undefined, CURRENT)).toBe(false);
  });

  it('skips search-only and hash-only updates', () => {
    expect(shouldAnimateNavigation('?page=2', undefined, CURRENT)).toBe(false);
    expect(shouldAnimateNavigation('#section', undefined, CURRENT)).toBe(false);
    expect(shouldAnimateNavigation({ search: '?page=2' }, undefined, CURRENT)).toBe(false);
  });

  it('skips a null target, replace redirects and submissions', () => {
    expect(shouldAnimateNavigation(null, undefined, CURRENT)).toBe(false);
    expect(shouldAnimateNavigation('/workspaces/w/jobs', { replace: true }, CURRENT)).toBe(false);
    expect(
      shouldAnimateNavigation(
        '/workspaces/w/jobs',
        { formMethod: 'post', formData: new FormData() },
        CURRENT
      )
    ).toBe(false);
  });
});

describe('enablePageTransitions', () => {
  const routers: DataRouter[] = [];

  const stubReducedMotion = (matches: boolean) => {
    vi.stubGlobal('matchMedia', vi.fn().mockReturnValue({ matches }));
  };

  // Spy on the original navigate before enhancing, so the spy records what the
  // wrapper forwards to React Router.
  const setup = ({ initialEntry = CURRENT }: { initialEntry?: string } = {}) => {
    const router = createMemoryRouter([{ path: '*', element: null }], {
      initialEntries: [initialEntry],
    });
    routers.push(router);
    const navigate = vi.spyOn(router, 'navigate').mockResolvedValue(undefined);
    enablePageTransitions(router);
    return { router, navigate };
  };

  beforeEach(() => {
    Object.defineProperty(document, 'startViewTransition', {
      configurable: true,
      writable: true,
      value: vi.fn(),
    });
    stubReducedMotion(false);
  });

  afterEach(() => {
    routers.splice(0).forEach((router) => router.dispose());
    Reflect.deleteProperty(document, 'startViewTransition');
    vi.unstubAllGlobals();
  });

  it('opts page changes into a view transition', async () => {
    const { router, navigate } = setup();

    await router.navigate('/workspaces/w/jobs');

    expect(navigate).toHaveBeenCalledWith('/workspaces/w/jobs', { viewTransition: true });
  });

  it('keeps the caller options', async () => {
    const { router, navigate } = setup();
    const state = { from: 'list' };

    await router.navigate('/workspaces/w/jobs', { state, preventScrollReset: true });

    expect(navigate).toHaveBeenCalledWith('/workspaces/w/jobs', {
      state,
      preventScrollReset: true,
      viewTransition: true,
    });
  });

  it('leaves same-page updates alone', async () => {
    const { router, navigate } = setup();

    await router.navigate('?page=2');

    expect(navigate).toHaveBeenCalledWith('?page=2', undefined);
  });

  it('respects an explicit viewTransition from the caller', async () => {
    const { router, navigate } = setup();

    await router.navigate('/workspaces/w/jobs', { viewTransition: false });

    expect(navigate).toHaveBeenCalledWith('/workspaces/w/jobs', { viewTransition: false });
  });

  it('passes history deltas through untouched', async () => {
    const { router, navigate } = setup();

    await router.navigate(-1);

    expect(navigate).toHaveBeenCalledWith(-1);
  });

  it('does nothing when the browser lacks the View Transitions API', async () => {
    const { router, navigate } = setup();
    Reflect.deleteProperty(document, 'startViewTransition');

    await router.navigate('/workspaces/w/jobs');

    expect(navigate).toHaveBeenCalledWith('/workspaces/w/jobs', undefined);
  });

  it('does nothing when the user prefers reduced motion', async () => {
    const { router, navigate } = setup();
    stubReducedMotion(true);

    await router.navigate('/workspaces/w/jobs');

    expect(navigate).toHaveBeenCalledWith('/workspaces/w/jobs', undefined);
  });

  describe('page transition kind', () => {
    const transition = () => document.documentElement.getAttribute(PAGE_TRANSITION_ATTRIBUTE);
    const popTo = (pathname: string) => {
      window.history.replaceState({}, '', pathname);
      window.dispatchEvent(new PopStateEvent('popstate', { state: {} }));
    };

    afterEach(() => {
      document.documentElement.removeAttribute(PAGE_TRANSITION_ATTRIBUTE);
      window.history.replaceState({}, '', '/');
    });

    it('cross-fades between top-level views', async () => {
      const { router } = setup();

      await router.navigate('/workspaces/w/jobs');

      expect(transition()).toBe('fade');
    });

    it('slides forward when navigating deeper within a top-level view', async () => {
      const { router } = setup();

      await router.navigate(`${CURRENT}/m1`);

      expect(transition()).toBe('forward');
    });

    it('slides back when navigating up within a top-level view', async () => {
      const { router } = setup({ initialEntry: `${CURRENT}/m1` });

      await router.navigate(CURRENT);

      expect(transition()).toBe('back');
    });

    it('resolves relative targets against the current path', async () => {
      const { router } = setup({ initialEntry: `${CURRENT}/m1` });

      await router.navigate('..');
      expect(transition()).toBe('back');

      await router.navigate('details');
      expect(transition()).toBe('forward');
    });

    it('slides back on a Back press to a parent route', () => {
      setup({ initialEntry: `${CURRENT}/m1` });

      popTo(CURRENT);

      expect(transition()).toBe('back');
    });

    it('slides forward on a Forward press to a nested route', () => {
      setup();

      popTo(`${CURRENT}/m1`);

      expect(transition()).toBe('forward');
    });

    it('cross-fades a Back press to another top-level view', () => {
      setup();

      popTo('/workspaces/w/jobs');

      expect(transition()).toBe('fade');
    });

    it('stops tracking when the router is disposed', () => {
      const { router } = setup();
      router.dispose();

      popTo('/workspaces/w/jobs');

      expect(transition()).toBeNull();
    });
  });
});
