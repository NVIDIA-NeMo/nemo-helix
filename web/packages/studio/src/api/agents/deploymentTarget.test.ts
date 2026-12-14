// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  type DeploymentOptions,
  type DeploymentTargetFormData,
  isMissingImage,
  listImageSources,
  planDeployment,
  resolveImageSource,
  resolveMode,
} from '@studio/api/agents/deploymentTarget';

const options = (overrides: Partial<DeploymentOptions> = {}): DeploymentOptions => ({
  modes: ['subprocess', 'docker', 'k8s'],
  withoutImage: ['subprocess'],
  imageSources: ['build', 'latest', 'custom'],
  latestImage: 'my-agent:1.0',
  latestPublished: 'nvcr.io/org/my-agent:1.0',
  ...overrides,
});

const choice = (overrides: Partial<DeploymentTargetFormData> = {}): DeploymentTargetFormData => ({
  deploymentMode: 'docker',
  image: '',
  registry: '',
  ...overrides,
});

describe('listImageSources', () => {
  it('offers build and latest only when available', () => {
    expect(listImageSources(true, 'img')).toEqual(['build', 'latest', 'custom']);
    expect(listImageSources(false, undefined)).toEqual(['custom']);
  });
});

describe('resolveMode', () => {
  it('falls back to the first offered mode', () => {
    expect(resolveMode(['subprocess'], 'k8s')).toBe('subprocess');
    expect(resolveMode(['subprocess', 'k8s'], 'k8s')).toBe('k8s');
    expect(resolveMode([], 'k8s')).toBe('k8s');
  });
});

describe('resolveImageSource', () => {
  it('keeps a chosen source that is offered', () => {
    expect(resolveImageSource(options(), 'docker', 'latest')).toBe('latest');
  });

  it('ignores a chosen source that is not offered', () => {
    expect(resolveImageSource(options({ imageSources: ['custom'] }), 'docker', 'build')).toBe(
      'custom'
    );
  });

  it('defaults to custom for a mode with a default image', () => {
    expect(resolveImageSource(options({ withoutImage: ['docker'] }), 'docker')).toBe('custom');
  });

  it('defaults to the first offered source', () => {
    expect(resolveImageSource(options(), 'docker')).toBe('build');
  });
});

describe('planDeployment', () => {
  it('needs no image for a subprocess', () => {
    expect(planDeployment(options(), choice({ deploymentMode: 'subprocess' }))).toEqual({
      mode: 'subprocess',
      buildImage: false,
    });
  });

  it('pushes a build to the registry only on Kubernetes', () => {
    expect(
      planDeployment(options(), choice({ deploymentMode: 'k8s', registry: ' nvcr.io/org ' }))
    ).toEqual({ mode: 'k8s', buildImage: true, registry: 'nvcr.io/org' });
    expect(planDeployment(options(), choice({ registry: 'nvcr.io/org' }))).toEqual({
      mode: 'docker',
      buildImage: true,
    });
  });

  it('uses the pushed image on Kubernetes and the local tag elsewhere', () => {
    expect(
      planDeployment(options(), choice({ deploymentMode: 'k8s', imageSource: 'latest' }))
    ).toEqual({ mode: 'k8s', buildImage: false, image: 'nvcr.io/org/my-agent:1.0' });
    expect(planDeployment(options(), choice({ imageSource: 'latest' }))).toEqual({
      mode: 'docker',
      buildImage: false,
      image: 'my-agent:1.0',
    });
  });

  it('falls back to the local tag when a Kubernetes build was not pushed', () => {
    expect(
      planDeployment(
        options({ latestPublished: '' }),
        choice({ deploymentMode: 'k8s', imageSource: 'latest' })
      )
    ).toEqual({ mode: 'k8s', buildImage: false, image: 'my-agent:1.0' });
  });

  it('trims a custom image and omits an empty one', () => {
    expect(planDeployment(options(), choice({ imageSource: 'custom', image: ' x:1 ' }))).toEqual({
      mode: 'docker',
      buildImage: false,
      image: 'x:1',
    });
    expect(planDeployment(options(), choice({ imageSource: 'custom' }))).toEqual({
      mode: 'docker',
      buildImage: false,
    });
  });
});

describe('isMissingImage', () => {
  it('flags an empty custom image only where the runtime has no default', () => {
    const custom = { imageSource: 'custom' as const };
    expect(isMissingImage(options(), choice({ ...custom, deploymentMode: 'k8s' }))).toBe(true);
    expect(
      isMissingImage(
        options({ withoutImage: ['subprocess', 'k8s'] }),
        choice({ ...custom, deploymentMode: 'k8s' })
      )
    ).toBe(false);
    expect(isMissingImage(options(), choice({ ...custom, image: 'img:1' }))).toBe(false);
    expect(isMissingImage(options(), choice({ imageSource: 'build' }))).toBe(false);
    expect(isMissingImage(options(), choice({ deploymentMode: 'subprocess' }))).toBe(false);
  });
});
