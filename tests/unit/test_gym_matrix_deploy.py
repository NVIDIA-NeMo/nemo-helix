# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Check deployment isolation without a cluster or registry."""

import json

import pytest

from e2e.k8s.scripts import gym_matrix as pair


def test_only_linux_amd64_digest(monkeypatch):
    manifests = [{"platform": {"os": "linux", "architecture": arch}, "digest": arch} for arch in ("arm64", "amd64")]
    monkeypatch.setattr(pair, "output", lambda *_: json.dumps({"manifests": manifests, "digest": "index"}))
    assert pair.digests("example/image:tag") == ("amd64", "index")


def test_paired_images_and_mock_settings(monkeypatch):
    monkeypatch.setattr(
        pair, "digests", lambda image: ("sha256:api" if "/nhx-api:" in image else "sha256:gym", "index")
    )
    values = pair.settings("registry", "commit", "shared", "block")
    assert (
        values["api"]["image"]
        == values["core"]["image"]
        == {"repository": "registry/nhx-api", "tag": "commit@sha256:api"}
    )
    config = values["platformConfig"]
    assert config["evals"] == {"sandboxed_gym_default": False, "gym_tasks_image": "registry/nhx-gym-tasks@sha256:gym"}
    assert config["inference_gateway"] == {"mock_provider_prefix": "igw-mock-"}
    assert values["core"]["storage"]["storageClass"] == "shared"
    assert not values["ingress"]["enabled"] and not values["httpRoute"]["enabled"]
    assert not values["existingSecret"] and values["ngcAPIKey"] == "mock-only"


@pytest.mark.parametrize("labels", [{}, {pair.OWNER: "baseline"}])
def test_refuses_unowned_or_opposite_namespace(labels, monkeypatch):
    monkeypatch.setattr(pair, "output", lambda *_: json.dumps({"metadata": {"labels": labels}}))
    with pytest.raises(SystemExit, match="dedicated"):
        pair.namespace("test", "example", "candidate", True)


def test_missing_namespace_cannot_be_created_during_run(monkeypatch):
    monkeypatch.setattr(pair, "output", lambda *_: "")
    with pytest.raises(SystemExit, match="dedicated"):
        pair.namespace("test", "example", "baseline", False)


def test_refuses_live_config_without_mock_provider(monkeypatch):
    def fake_output(*cmd):
        if cmd[0] == "helm":
            return json.dumps({"platformConfig": {}})
        return json.dumps({"spec": {"template": {"spec": {"containers": [{"image": "image:tag"}]}}}})

    monkeypatch.setattr(pair, "output", fake_output)
    values = {
        "api": {"image": {"repository": "image", "tag": "tag"}},
        "platformConfig": {"inference_gateway": {"mock_provider_prefix": "igw-mock-"}},
    }
    with pytest.raises(SystemExit, match="Unexpected platform settings"):
        pair.verify("context", "namespace", values)


@pytest.mark.parametrize("side", ["baseline", "candidate"])
def test_refuses_stale_results_before_reading_registry(tmp_path, side, capsys):
    (tmp_path / side).mkdir()
    with pytest.raises(SystemExit) as exc:
        pair.main(
            [
                "run",
                "--results",
                str(tmp_path),
                "--context",
                "test",
                "--prefix",
                "user",
                "--baseline",
                "main",
                "--candidate",
                "upgrade",
                "--storage-class",
                "shared",
            ]
        )
    assert exc.value.code == 2
    assert "fresh results directory" in capsys.readouterr().err
