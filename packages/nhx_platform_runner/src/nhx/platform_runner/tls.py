# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""TLS settings for the platform API listener."""

from __future__ import annotations

import os
import ssl
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class ListenerTLS:
    """PEM certificate and unencrypted PEM private key files served by the API listener.

    The certificate file may carry the chain after the server certificate.
    """

    cert_file: str
    key_file: str


def listener_tls(cert_file: str | Path | None, key_file: str | Path | None) -> ListenerTLS | None:
    """Return the listener TLS settings, or None when neither file is set."""
    if cert_file is None and key_file is None:
        return None
    if not cert_file or not key_file:
        raise ValueError("Set both --tls-cert-file and --tls-key-file, or neither.")
    # abspath, not resolve(): a Kubernetes Secret volume updates by swapping a symlink, so keep the link.
    return ListenerTLS(
        cert_file=os.path.abspath(Path(cert_file).expanduser()),
        key_file=os.path.abspath(Path(key_file).expanduser()),
    )


def check_listener_tls(tls: ListenerTLS) -> None:
    """Raise ValueError unless the files load the way uvicorn loads them: a matching certificate and key."""
    try:
        # An empty password makes an encrypted key fail here instead of OpenSSL prompting on the terminal.
        ssl.create_default_context(ssl.Purpose.CLIENT_AUTH).load_cert_chain(
            tls.cert_file, tls.key_file, password=lambda: b""
        )
    except FileNotFoundError:
        raise ValueError(f"TLS certificate or key file not found: {tls.cert_file}, {tls.key_file}.") from None
    except (ssl.SSLError, OSError):
        raise ValueError(
            f"Cannot load the TLS certificate {tls.cert_file} with key {tls.key_file}: "
            "they must be a matching PEM certificate and unencrypted PEM private key, readable by this process."
        ) from None
