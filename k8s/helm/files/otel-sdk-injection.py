# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Prepare chart-owned SDK injection and attach it to the Helm release."""

import json
import os
import ssl
import sys
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

KUBERNETES_CREDENTIALS = Path("/var/run/secrets/kubernetes.io/serviceaccount")


def api_request(path, *, method="GET", body=None):
    host = os.environ["KUBERNETES_SERVICE_HOST"]
    if ":" in host:
        host = f"[{host}]"
    port = os.environ.get("KUBERNETES_SERVICE_PORT", "443")
    token = (KUBERNETES_CREDENTIALS / "token").read_text().strip()
    content_type = "application/merge-patch+json" if method == "PATCH" else "application/json"
    request = Request(
        f"https://{host}:{port}{path}",
        data=json.dumps(body).encode() if body is not None else None,
        method=method,
        headers={"Authorization": f"Bearer {token}", "Content-Type": content_type},
    )
    context = ssl.create_default_context(cafile=KUBERNETES_CREDENTIALS / "ca.crt")
    try:
        with urlopen(request, context=context, timeout=10) as response:
            return json.load(response)
    except HTTPError as error:
        if error.code == 404 and method in {"GET", "DELETE"}:
            return None
        raise RuntimeError(f"Kubernetes {method} {path} failed: {error.read().decode(errors='replace')}") from error


def main(phase):
    namespace = os.environ["POD_NAMESPACE"]
    name = os.environ["INSTRUMENTATION_NAME"]
    collection = f"/apis/opentelemetry.io/v1alpha1/namespaces/{namespace}/instrumentations"
    path = f"{collection}/{name}"
    annotations = {"meta.helm.sh/release-name": os.environ["RELEASE_NAME"], "meta.helm.sh/release-namespace": namespace}
    current = api_request(path)
    if current is not None:
        metadata = current["metadata"]
        if annotations.items() - metadata.get("annotations", {}).items():
            raise RuntimeError(f"Instrumentation {namespace}/{name} belongs to another installation")
        if metadata.get("deletionTimestamp") is not None:
            raise RuntimeError(f"Instrumentation {namespace}/{name} is still being deleted")

    anchor = api_request(f"/api/v1/namespaces/{namespace}/configmaps/{name}")
    if anchor is not None:
        owner = {"apiVersion": "v1", "kind": "ConfigMap", "name": name, "uid": anchor["metadata"]["uid"]}
    elif phase == "prepare":
        # The first install has no release resources yet. The completed hook Job
        # owns the Instrumentation until the post-hook can attach it to the release.
        owner = {
            "apiVersion": "batch/v1",
            "kind": "Job",
            "name": os.environ["JOB_NAME"],
            "uid": os.environ["JOB_UID"],
        }
    else:
        raise RuntimeError(f"Release owner ConfigMap {namespace}/{name} is missing")

    if current is None:
        if phase != "prepare":
            raise RuntimeError(f"Instrumentation {namespace}/{name} disappeared before the API rollout")
        api_request(
            collection,
            method="POST",
            body={
                "apiVersion": "opentelemetry.io/v1alpha1",
                "kind": "Instrumentation",
                "metadata": {
                    "name": name,
                    "namespace": namespace,
                    "labels": {
                        "app.kubernetes.io/managed-by": "Helm",
                        "app.kubernetes.io/instance": os.environ["RELEASE_NAME"],
                    },
                    "annotations": annotations,
                    "ownerReferences": [owner],
                },
                "spec": {"resource": {"addK8sUIDAttributes": True}},
            },
        )
    elif current["metadata"].get("ownerReferences") != [owner] or not current.get("spec", {}).get("resource", {}).get(
        "addK8sUIDAttributes"
    ):
        api_request(
            path,
            method="PATCH",
            body={"metadata": {"ownerReferences": [owner]}, "spec": {"resource": {"addK8sUIDAttributes": True}}},
        )
    if phase == "attach":
        job = os.environ["JOB_NAME"]
        api_request(
            f"/apis/batch/v1/namespaces/{namespace}/jobs/{job}",
            method="DELETE",
            body={"propagationPolicy": "Background"},
        )


if __name__ == "__main__":
    main(sys.argv[1])
