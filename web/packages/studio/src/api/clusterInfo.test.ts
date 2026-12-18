// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { getClusterInfoUrl, parseClusterInfo } from '@studio/api/clusterInfo';

describe('parseClusterInfo', () => {
  it('reads /cluster-info on the platform base URL', () => {
    expect(getClusterInfoUrl()).toBe('http://localhost:8080/cluster-info');
  });

  it.each([
    ['0.10.0', '0.10.0'],
    ['v0.10.0', '0.10.0'],
    ['0.11.0rc1', '0.11.0rc1'],
    ['0.10.0.post2', '0.10.0.post2'],
    ['dev', undefined],
    ['0.11.0.dev0', undefined],
    ['0.11.0.post3.dev0+5d62bc7400', undefined],
    ['', undefined],
  ])('treats platform_version %j as release %j', (platformVersion, releaseVersion) => {
    expect(parseClusterInfo({ platform_version: platformVersion }).releaseVersion).toBe(
      releaseVersion
    );
  });

  it.each([
    ['4fca016ac1', '4fca016ac1'],
    ['d24f2a7718ecd7d9cf388edb749e562f4ce514bc', 'd24f2a7718ecd7d9cf388edb749e562f4ce514bc'],
    ['dev', undefined],
    ['abc', undefined],
    ['', undefined],
  ])('treats revision %j as commit %j', (revision, commit) => {
    expect(parseClusterInfo({ revision }).revision).toBe(commit);
  });

  it('passes the architecture through and tolerates servers that omit it', () => {
    expect(parseClusterInfo({ architecture: 'linux/arm64' }).architecture).toBe('linux/arm64');
    expect(parseClusterInfo({ platform_version: '0.10.0' }).architecture).toBeUndefined();
    expect(parseClusterInfo('<html>')).toEqual({});
  });

  it.each([
    ['linux/amd64', 'linux/amd64'],
    ['linux/arm64/v8', 'linux/arm64/v8'],
    ['linux/amd64; rm -rf ~', undefined],
    ['$(id)', undefined],
    ['linux/amd64\nid', undefined],
    ['linux', undefined],
  ])('treats architecture %j as platform %j', (architecture, platform) => {
    expect(parseClusterInfo({ architecture }).architecture).toBe(platform);
  });
});
