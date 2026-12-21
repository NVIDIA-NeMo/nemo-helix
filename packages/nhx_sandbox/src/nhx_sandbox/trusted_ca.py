# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Make a sandbox's commands trust one more CA, alongside the roots its image trusts already.

A sandbox that calls the platform over HTTPS has to trust the CA the platform's certificate chains to. When that is a
private CA, the sandbox's image doesn't know it, and every TLS library in it refuses the connection. Harbor trials and
the Gym host both need this, on different sandbox services, so the script and the paths it writes live here.

The CA is uploaded as a file, then :data:`TRUST_CA_SCRIPT` builds one bundle per variable that TLS libraries read:
the bundle that variable named already, or the image's own, with the CA appended. Later commands get
:meth:`TrustedCaPaths.trusted_env`, so Python, curl, Node and Rust programs such as Codex all find it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

#: The variables TLS libraries read for their roots, which :meth:`TrustedCaPaths.trusted_env` sets.
TRUSTED_CA_ENV_NAMES = frozenset({"SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE", "NODE_EXTRA_CA_CERTS"})

_CERTIFICATE = re.compile(rb"-----BEGIN CERTIFICATE-----.+?-----END CERTIFICATE-----", re.DOTALL)


def certificates_only(pem: bytes) -> bytes:
    """The certificates in ``pem``, without anything else the file holds.

    A PEM file can carry a private key next to its certificates. The CA is copied into a sandbox that runs code the
    platform doesn't control, and the bundles built from it are readable by every user there, so only the
    certificates go.

    Raises:
        ValueError: ``pem`` holds no certificate.
    """
    certificates = _CERTIFICATE.findall(pem)
    if not certificates:
        raise ValueError("it holds no PEM certificate")
    return b"\n".join(certificates) + b"\n"


# Each variable keeps what it named already, a file or a directory of certificates, and adds the CA. Requests falls
# back to CURL_CA_BUNDLE, as it does without REQUESTS_CA_BUNDLE. With no SSL_CERT_FILE the base is the first system
# bundle: Debian/Ubuntu/Alpine, RHEL/Fedora, SUSE, the OpenSSL default some minimal images keep, and last Python's
# certifi, the bundle Python uses when SSL_CERT_FILE is unset.
TRUST_CA_SCRIPT = """\
set -e
first() { for candidate in "$@"; do if [ -s "$candidate" ]; then printf %s "$candidate"; return; fi; done; }
with_gateway_ca() {
  {
    if [ -d "$1" ]; then for cert in "$1"/*; do if [ -f "$cert" ]; then cat "$cert"; echo; fi; done
    elif [ -n "$1" ]; then cat "$1"; echo; fi
    cat "$GATEWAY_CA"
  } > "$2"
}
certifi=$(python3 -c 'import certifi; print(certifi.where())' 2>/dev/null || true)
system=$(first "${SSL_CERT_FILE:-}" /etc/ssl/certs/ca-certificates.crt /etc/pki/tls/certs/ca-bundle.crt \
/etc/ssl/ca-bundle.pem /etc/ssl/cert.pem "$certifi")
with_gateway_ca "$system" "$CA_BUNDLE"
with_gateway_ca "$(first "${REQUESTS_CA_BUNDLE:-}" "${CURL_CA_BUNDLE:-}" "$system")" "$REQUESTS_CA_BUNDLE_OUT"
with_gateway_ca "$(first "${CURL_CA_BUNDLE:-}" "$system")" "$CURL_CA_BUNDLE_OUT"
with_gateway_ca "$(first "${NODE_EXTRA_CA_CERTS:-}")" "$NODE_EXTRA_CA_CERTS_OUT"
chmod 755 "${CA_BUNDLE%/*}"
chmod 644 "$GATEWAY_CA" "$CA_BUNDLE" "$REQUESTS_CA_BUNDLE_OUT" "$CURL_CA_BUNDLE_OUT" "$NODE_EXTRA_CA_CERTS_OUT"
printf %s "$system"
"""


@dataclass(frozen=True)
class TrustedCaPaths:
    """Where, under one directory the sandbox's user can write, the CA and the bundles built from it go.

    The directory differs by sandbox service: some images run as a non-root user that can't write ``/etc``, and some
    services only let a sandbox write under its workspace.
    """

    directory: str

    @property
    def ca(self) -> str:
        """The uploaded CA."""
        return f"{self.directory}/gateway-ca.pem"

    @property
    def ca_bundle(self) -> str:
        return f"{self.directory}/ca-bundle.pem"

    @property
    def requests_ca_bundle(self) -> str:
        return f"{self.directory}/requests-ca-bundle.pem"

    @property
    def curl_ca_bundle(self) -> str:
        return f"{self.directory}/curl-ca-bundle.pem"

    @property
    def node_extra_ca_certs(self) -> str:
        return f"{self.directory}/node-extra-ca-certs.pem"

    def script_env(self) -> dict[str, str]:
        """:data:`TRUST_CA_SCRIPT`'s environment: where it finds the CA and where it writes each bundle."""
        return {
            "GATEWAY_CA": self.ca,
            "CA_BUNDLE": self.ca_bundle,
            "REQUESTS_CA_BUNDLE_OUT": self.requests_ca_bundle,
            "CURL_CA_BUNDLE_OUT": self.curl_ca_bundle,
            "NODE_EXTRA_CA_CERTS_OUT": self.node_extra_ca_certs,
        }

    def trusted_env(self) -> dict[str, str]:
        """The environment every later command gets once the CA is trusted, so each TLS library finds its bundle.

        Its names are :data:`TRUSTED_CA_ENV_NAMES`.
        """
        return {
            "SSL_CERT_FILE": self.ca_bundle,
            "REQUESTS_CA_BUNDLE": self.requests_ca_bundle,
            "CURL_CA_BUNDLE": self.curl_ca_bundle,
            "NODE_EXTRA_CA_CERTS": self.node_extra_ca_certs,
        }
