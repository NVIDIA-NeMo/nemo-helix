# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""What of a CA file goes into a sandbox."""

from __future__ import annotations

import ssl
from pathlib import Path

import certifi
import pytest
from nhx_sandbox.trusted_ca import TRUSTED_CA_ENV_NAMES, TrustedCaPaths, certificates_only


def test_a_real_bundle_keeps_every_certificate(tmp_path: Path) -> None:
    """Checked with OpenSSL itself, on a bundle whose comments and spacing a real CA file has."""
    original = Path(certifi.where()).read_bytes()
    kept = tmp_path / "kept.pem"
    kept.write_bytes(certificates_only(original))

    def count(cafile: Path) -> int:
        context = ssl.create_default_context(cafile=str(cafile))
        return context.cert_store_stats()["x509_ca"]

    assert count(kept) == count(Path(certifi.where())) > 100


def test_a_private_key_beside_the_certificates_is_dropped() -> None:
    certificate = b"-----BEGIN CERTIFICATE-----\r\nMIIBcrlf\r\n-----END CERTIFICATE-----"
    key = b"-----BEGIN RSA PRIVATE KEY-----\nMIIEsecret\n-----END RSA PRIVATE KEY-----\n"

    assert certificates_only(key + certificate + b"\r\n") == certificate + b"\n"


@pytest.mark.parametrize("pem", [b"", b"-----BEGIN PRIVATE KEY-----\nMIIE\n-----END PRIVATE KEY-----\n"])
def test_a_file_without_a_certificate_is_refused(pem: bytes) -> None:
    with pytest.raises(ValueError, match="no PEM certificate"):
        certificates_only(pem)


def test_the_reserved_names_are_the_ones_the_trusted_environment_sets() -> None:
    assert set(TrustedCaPaths("/tls").trusted_env()) == TRUSTED_CA_ENV_NAMES
