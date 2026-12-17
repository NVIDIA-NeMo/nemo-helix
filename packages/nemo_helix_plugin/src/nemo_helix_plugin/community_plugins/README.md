<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Community plugin manifest contract

`parse_manifest` accepts YAML or JSON bytes. Version 1 declares external HTTP endpoints. Version 2 can also declare an API, a singleton controller, or explicitly named tasks. Parsing does not fetch an artifact, import a plugin, or grant a permission.

```python
from nemo_helix_plugin.community_plugins.manifest import parse_manifest, review_manifest

manifest = parse_manifest(b"""
schema_version: 1
plugin:
  name: example
  title: Example
  endpoints:
    - method: GET
      path: /status
      access: read
      upstream_url: https://example.org/status
""")
preview, consent_sha256 = review_manifest(manifest)
```

Display the **preview**, not the authored manifest. The v2 preview shows environment names and secret references but omits literal environment values. For consent, v2 hashes the full validated document, including defaults and those hidden values; v1 retains the digest of the normalized external plugin object. The digest is over canonical JSON, not the original bytes. It is not a signature or proof of publisher identity.

Optional `bundle` and `navigation` declarations are part of review and consent. This package does not serve, load, or deploy UI assets. Similarly, a build fileset is a reference: reviewing it does not resolve an image digest or attest to its contents.
