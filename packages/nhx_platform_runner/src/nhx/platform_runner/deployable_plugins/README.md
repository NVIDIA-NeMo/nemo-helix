<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Installation registry: deployment order and rollback

The public view is redacted. The `deployable_plugin_installation` entity in `system` is **not**: it retains the approved manifest, including literal environment values. Its privacy is enforced by the serving Entities process, not by an ACL or encryption envelope stored on the row. Use secret references instead of literal credentials. Treat database backups as private.

1. Upgrade **all** Entities replicas before enabling registry writes. Do not run old and new Entities versions against a store containing these rows. A successful check against a load balancer does not verify every replica.
2. Check each serving replica with an authenticated principal that has ordinary Entities access in `system`, but is not the direct `service:plugins` workload. `GET /apis/entities/v2/workspaces/system/entities/deployable_plugin_installation` must return **403**, even for an empty collection. If any replica returns 200, do not enable writes.
3. For rollback, disable the management write path first. Keep a guard-capable Entities version while rows exist. Before putting an older Entities binary in service, remove the registrations using the supported management path (and verify removal), or fully isolate/migrate the store so the older process cannot serve those records. Apply the same rule when restoring a backup. Merely pausing new registrations is not sufficient.
