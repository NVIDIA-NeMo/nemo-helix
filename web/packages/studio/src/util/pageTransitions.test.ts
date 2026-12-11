// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  enablePageTransitions,
  NAV_DIRECTION_ATTRIBUTE,
  shouldAnimateNavigation,
} from '@studio/util/pageTransitions';
import { createMemoryRouter, type DataRouter } from 'react-router';

const CURRENT = '/workspaces/w/models';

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
  const setup = () => {
    const router = createMemoryRouter([{ path: '*', element: null }], {
      initialEntries: [CURRENT],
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

  describe('navigation direction', () => {
    const direction = () => document.documentElement.getAttribute(NAV_DIRECTION_ATTRIBUTE);
    const popTo = (idx: number) => {
      window.history.replaceState({ idx }, '');
      window.dispatchEvent(new PopStateEvent('popstate', { state: { idx } }));
    };

    beforeEach(() => {
      window.history.replaceState({ idx: 3 }, '');
    });

    afterEach(() => {
      document.documentElement.removeAttribute(NAV_DIRECTION_ATTRIBUTE);
    });

    it('marks a page change as forward', async () => {
      const { router } = setup();
      document.documentElement.setAttribute(NAV_DIRECTION_ATTRIBUTE, 'back');

      await router.navigate('/workspaces/w/jobs');

      expect(direction()).toBe('forward');
    });

    it('marks a move to an earlier history entry as back', () => {
      setup();

      popTo(2);

      expect(direction()).toBe('back');
    });

    it('marks a move to a later history entry as forward', () => {
      setup();

      popTo(4);

      expect(direction()).toBe('forward');
    });

    it('stops tracking when the router is disposed', () => {
      const { router } = setup();
      router.dispose();

      popTo(2);

      expect(direction()).toBeNull();
    });
  });
});
