# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import ssl
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from nhx.common.private_ca import (
    CertificateError,
    KeyAndCertificate,
    create_ca,
    issue_server_certificate,
    renewal_deadline,
    verify_server_certificate,
)

NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)
DNS = ["api.helix.svc", "api.helix.svc.cluster.local", "localhost"]
IPS = ["127.0.0.1"]


@pytest.fixture(scope="module")
def ca():
    return create_ca("Helix test CA", now=NOW)


@pytest.fixture(scope="module")
def server(ca):
    return issue_server_certificate(ca, "api", dns_names=DNS, ip_addresses=IPS, now=NOW)


def _verify(server, ca, **kwargs):
    kwargs.setdefault("dns_names", DNS)
    kwargs.setdefault("ip_addresses", IPS)
    kwargs.setdefault("now", NOW + timedelta(days=1))
    verify_server_certificate(server.certificate_pem, server.key_pem, ca.certificate_pem, **kwargs)


def _sign(ca, *, names=("api.helix.svc",), server_auth=True, is_ca=False, subject_key_id=True):
    """Sign a leaf with `ca` the way a foreign tool might, to test shapes `issue_server_certificate` never makes."""
    key = ec.generate_private_key(ec.SECP256R1())
    ca_cert = x509.load_pem_x509_certificate(ca.certificate_pem)
    ca_key = serialization.load_pem_private_key(ca.key_pem, password=None)
    assert isinstance(ca_key, ec.EllipticCurvePrivateKey)
    builder = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "foreign")]))
        .issuer_name(ca_cert.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(NOW)
        .not_valid_after(NOW + timedelta(days=30))
        .add_extension(x509.BasicConstraints(ca=is_ca, path_length=None), critical=True)
    )
    if server_auth:
        builder = builder.add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
    if names:
        builder = builder.add_extension(x509.SubjectAlternativeName([x509.DNSName(n) for n in names]), critical=False)
    cert = builder.sign(ca_key, hashes.SHA256())
    return KeyAndCertificate(
        key_pem=key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        ),
        certificate_pem=cert.public_bytes(serialization.Encoding.PEM),
    )


def _ca_without_key_id():
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "No SKI CA")])
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(NOW)
        .not_valid_after(NOW + timedelta(days=365))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=False,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .sign(key, hashes.SHA256())
    )
    return KeyAndCertificate(
        key_pem=key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        ),
        certificate_pem=cert.public_bytes(serialization.Encoding.PEM),
    )


# --- what gets issued ---


def test_issued_certificate_verifies(ca, server):
    _verify(server, ca)


def test_certificate_covers_only_the_requested_names(server):
    cert = x509.load_pem_x509_certificate(server.certificate_pem)
    san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    assert sorted(san.get_values_for_type(x509.DNSName)) == sorted(DNS)
    assert [str(ip) for ip in san.get_values_for_type(x509.IPAddress)] == IPS
    usage = cert.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
    assert list(usage) == [ExtendedKeyUsageOID.SERVER_AUTH]
    assert cert.extensions.get_extension_for_class(x509.BasicConstraints).value.ca is False


def test_names_are_lowercased_and_deduplicated(ca):
    cert = issue_server_certificate(
        ca, "api", dns_names=["API.helix.svc", "api.helix.svc"], ip_addresses=["127.0.0.1", "127.0.0.1"], now=NOW
    )
    san = x509.load_pem_x509_certificate(cert.certificate_pem).extensions.get_extension_for_class(
        x509.SubjectAlternativeName
    )
    assert san.value.get_values_for_type(x509.DNSName) == ["api.helix.svc"]
    assert len(san.value.get_values_for_type(x509.IPAddress)) == 1


def test_ca_cannot_sign_sub_cas(ca):
    constraints = x509.load_pem_x509_certificate(ca.certificate_pem).extensions.get_extension_for_class(
        x509.BasicConstraints
    )
    assert constraints.value.ca is True
    assert constraints.value.path_length == 0


def test_each_issue_uses_a_fresh_key(ca, server):
    other = issue_server_certificate(ca, "api", dns_names=DNS, ip_addresses=IPS, now=NOW)
    assert other.key_pem != server.key_pem


def test_key_is_not_in_repr_equality_or_hash(ca):
    one = create_ca("A", now=NOW)
    same_certificate_other_key = KeyAndCertificate(key_pem=b"other", certificate_pem=one.certificate_pem)
    assert "PRIVATE KEY" not in repr(one)
    assert one == same_certificate_other_key
    assert hash(one) == hash(same_certificate_other_key)


def test_ca_without_subject_key_id_can_still_issue():
    old_ca = _ca_without_key_id()
    cert = issue_server_certificate(old_ca, "api", dns_names=DNS, now=NOW, lifetime=timedelta(days=30))
    verify_server_certificate(
        cert.certificate_pem, cert.key_pem, old_ca.certificate_pem, dns_names=DNS, now=NOW + timedelta(days=1)
    )


# --- a real TLS stack ---


def _handshake(server: KeyAndCertificate, ca: KeyAndCertificate, hostname: str) -> None:
    """Complete a TLS handshake in memory (no sockets): raises ssl.SSLError if the client rejects the server."""
    with tempfile.TemporaryDirectory() as directory:
        (Path(directory) / "tls.crt").write_bytes(server.certificate_pem)
        (Path(directory) / "tls.key").write_bytes(server.key_pem)
        server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server_context.load_cert_chain(Path(directory) / "tls.crt", Path(directory) / "tls.key")
    client_context = ssl.create_default_context(cadata=ca.certificate_pem.decode())
    to_server, to_client = ssl.MemoryBIO(), ssl.MemoryBIO()
    client = client_context.wrap_bio(to_client, to_server, server_hostname=hostname)
    peer = server_context.wrap_bio(to_server, to_client, server_side=True)
    done = {"client": False, "server": False}
    for _ in range(20):
        for side, endpoint in (("client", client), ("server", peer)):
            if done[side]:
                continue
            try:
                endpoint.do_handshake()
                done[side] = True
            except ssl.SSLWantReadError:
                pass
        if all(done.values()):
            return
    raise AssertionError("handshake did not finish")


@pytest.fixture(scope="module")
def live():
    # The real clock: OpenSSL checks validity against it, so these certificates cannot use NOW.
    live_ca = create_ca("Live CA")
    return live_ca, issue_server_certificate(live_ca, "api", dns_names=DNS, ip_addresses=IPS)


def test_tls_client_accepts_the_issued_chain(live):
    live_ca, live_server = live
    _handshake(live_server, live_ca, "api.helix.svc")
    _handshake(live_server, live_ca, "localhost")


def test_tls_client_rejects_a_name_that_is_not_in_the_certificate(live):
    live_ca, live_server = live
    with pytest.raises(ssl.SSLCertVerificationError, match="Hostname mismatch"):
        _handshake(live_server, live_ca, "other.example")


def test_tls_client_rejects_an_unknown_ca(live):
    _, live_server = live
    with pytest.raises(ssl.SSLCertVerificationError):
        _handshake(live_server, create_ca("Unrelated CA"), "api.helix.svc")


def test_verify_defaults_to_the_real_clock(live):
    live_ca, live_server = live
    verify_server_certificate(live_server.certificate_pem, live_server.key_pem, live_ca.certificate_pem, dns_names=DNS)


# --- verify: the CA ---


def test_unknown_ca_is_rejected(server):
    with pytest.raises(CertificateError, match="not issued by the given CA"):
        _verify(server, create_ca("Another CA", now=NOW))


def test_ca_with_same_name_but_different_key_is_rejected(server):
    with pytest.raises(CertificateError, match="not issued by the given CA"):
        _verify(server, create_ca("Helix test CA", now=NOW))


@pytest.mark.parametrize("real_first", [True, False])
def test_a_bundle_of_cas_is_accepted_when_one_of_them_signed_it(ca, server, real_first):
    other = create_ca("Retiring CA", now=NOW)
    pems = [ca.certificate_pem, other.certificate_pem] if real_first else [other.certificate_pem, ca.certificate_pem]
    _verify(server, KeyAndCertificate(key_pem=b"", certificate_pem=b"".join(pems)))


def test_a_bundle_without_the_signer_is_rejected(server):
    bundle = create_ca("One", now=NOW).certificate_pem + create_ca("Two", now=NOW).certificate_pem
    with pytest.raises(CertificateError, match="not issued by the given CA"):
        _verify(server, KeyAndCertificate(key_pem=b"", certificate_pem=bundle))


def test_a_leaf_certificate_is_not_accepted_as_a_ca(ca):
    leaf = issue_server_certificate(ca, "api", dns_names=DNS, lifetime=timedelta(days=30), now=NOW)
    with pytest.raises(CertificateError, match="not a CA certificate"):
        issue_server_certificate(leaf, "child", dns_names=["child.helix.svc"], lifetime=timedelta(days=10), now=NOW)
    child = _sign(leaf, names=["child.helix.svc"])
    with pytest.raises(CertificateError, match="not a CA certificate"):
        verify_server_certificate(
            child.certificate_pem,
            child.key_pem,
            leaf.certificate_pem,
            dns_names=["child.helix.svc"],
            now=NOW + timedelta(days=1),
        )


def test_expired_ca_is_rejected():
    short_ca = create_ca("Short CA", lifetime=timedelta(days=100), now=NOW)
    cert = issue_server_certificate(short_ca, "api", dns_names=DNS, lifetime=timedelta(days=100), now=NOW)
    with pytest.raises(CertificateError, match="CA certificate has expired"):
        verify_server_certificate(
            cert.certificate_pem,
            cert.key_pem,
            short_ca.certificate_pem,
            dns_names=DNS,
            now=NOW + timedelta(days=101),
        )


def test_an_expired_ca_cannot_issue():
    short_ca = create_ca("Short CA", lifetime=timedelta(days=10), now=NOW)
    with pytest.raises(CertificateError, match="CA certificate has expired"):
        issue_server_certificate(short_ca, "api", dns_names=DNS, now=NOW + timedelta(days=11))


def test_server_certificate_cannot_outlive_the_ca():
    short_ca = create_ca("Short CA", lifetime=timedelta(days=30), now=NOW)
    with pytest.raises(CertificateError, match="outlive the CA"):
        issue_server_certificate(short_ca, "api", dns_names=DNS, lifetime=timedelta(days=90), now=NOW)


def test_server_certificate_may_end_exactly_when_the_ca_does():
    short_ca = create_ca("Short CA", lifetime=timedelta(days=30), now=NOW)
    issue_server_certificate(short_ca, "api", dns_names=DNS, lifetime=timedelta(days=30), now=NOW)


def test_mismatched_ca_key_is_rejected(ca):
    other_ca = create_ca("Another CA", now=NOW)
    mixed = KeyAndCertificate(key_pem=other_ca.key_pem, certificate_pem=ca.certificate_pem)
    with pytest.raises(CertificateError, match="CA private key does not match"):
        issue_server_certificate(mixed, "api", dns_names=DNS, now=NOW)


# --- verify: the certificate ---


def test_extra_names_in_the_certificate_are_allowed(ca, server):
    _verify(server, ca, dns_names=["localhost"], ip_addresses=[])


def test_dns_names_match_case_insensitively_and_without_a_trailing_dot(ca, server):
    _verify(server, ca, dns_names=["API.helix.svc"])
    _verify(server, ca, dns_names=["api.helix.svc."])


@pytest.mark.parametrize(
    ("kwargs", "missing"),
    [
        ({"dns_names": ["other.helix.svc"]}, "other.helix.svc"),
        ({"ip_addresses": ["10.0.0.1"]}, "10.0.0.1"),
    ],
)
def test_missing_name_is_rejected(ca, server, kwargs, missing):
    with pytest.raises(CertificateError, match=missing):
        _verify(server, ca, **kwargs)


def test_certificate_without_names_is_rejected_even_when_none_are_asked_for(ca):
    nameless = _sign(ca, names=())
    with pytest.raises(CertificateError, match="no DNS or IP names"):
        _verify(nameless, ca, dns_names=[], ip_addresses=[])


def test_certificate_without_server_auth_is_rejected(ca):
    no_eku = _sign(ca, server_auth=False)
    with pytest.raises(CertificateError, match="server authentication"):
        _verify(no_eku, ca, dns_names=["api.helix.svc"], ip_addresses=[])


def test_a_ca_certificate_is_not_a_server_certificate(ca):
    with pytest.raises(CertificateError, match="CA certificate, not a server certificate"):
        verify_server_certificate(ca.certificate_pem, ca.key_pem, ca.certificate_pem, now=NOW + timedelta(days=1))


def test_mismatched_key_is_rejected_and_not_echoed(ca, server):
    other = issue_server_certificate(ca, "api", dns_names=DNS, ip_addresses=IPS, now=NOW)
    with pytest.raises(CertificateError, match="does not match the certificate") as excinfo:
        verify_server_certificate(
            server.certificate_pem, other.key_pem, ca.certificate_pem, dns_names=DNS, now=NOW + timedelta(days=1)
        )
    assert other.key_pem.decode().splitlines()[1] not in str(excinfo.value)


def test_expired_certificate_is_rejected(ca, server):
    with pytest.raises(CertificateError, match="certificate has expired"):
        _verify(server, ca, now=NOW + timedelta(days=91))


def test_not_yet_valid_certificate_is_rejected(ca, server):
    with pytest.raises(CertificateError, match="not valid yet"):
        _verify(server, ca, now=NOW - timedelta(days=1))


def test_validity_boundaries(ca, server):
    cert = x509.load_pem_x509_certificate(server.certificate_pem)
    _verify(server, ca, now=cert.not_valid_before_utc)
    _verify(server, ca, now=cert.not_valid_after_utc - timedelta(seconds=1))
    with pytest.raises(CertificateError, match="has expired"):
        _verify(server, ca, now=cert.not_valid_after_utc)


def test_a_time_without_a_zone_is_read_as_utc(ca, server):
    _verify(server, ca, now=datetime(2026, 1, 2))


# --- input checks: one error type, fixed messages ---


@pytest.mark.parametrize(
    "bad",
    [
        "",
        " api",
        "api.helix.svc ",
        "*.helix.svc",
        "a b.svc",
        "api..svc",
        "api.helix.svc.",
        "bücher.example",
        "a" * 64 + ".svc",
    ],
)
def test_invalid_dns_name_is_rejected(ca, bad):
    with pytest.raises(CertificateError, match="Invalid DNS name"):
        issue_server_certificate(ca, "api", dns_names=[bad], now=NOW)


def test_dns_name_over_253_characters_is_rejected(ca):
    name = ".".join(["a" * 60] * 5)
    with pytest.raises(CertificateError, match="Invalid DNS name"):
        issue_server_certificate(ca, "api", dns_names=[name], now=NOW)


def test_rejected_dns_name_is_truncated_in_the_message(ca):
    with pytest.raises(CertificateError) as excinfo:
        issue_server_certificate(ca, "api", dns_names=["x y" * 1000], now=NOW)
    assert len(str(excinfo.value)) < 300


def test_invalid_ip_is_rejected(ca):
    with pytest.raises(CertificateError, match="IP address is not valid"):
        issue_server_certificate(ca, "api", dns_names=DNS, ip_addresses=["not-an-ip"], now=NOW)


def test_certificate_needs_a_name(ca):
    with pytest.raises(CertificateError, match="at least one"):
        issue_server_certificate(ca, "api", now=NOW)


@pytest.mark.parametrize("common_name", ["", "x" * 65])
def test_common_name_length_is_checked(ca, common_name):
    with pytest.raises(CertificateError, match="common name"):
        create_ca(common_name, now=NOW)
    with pytest.raises(CertificateError, match="common name"):
        issue_server_certificate(ca, common_name, dns_names=DNS, now=NOW)


@pytest.mark.parametrize("lifetime", [timedelta(0), timedelta(days=-1)])
def test_non_positive_lifetime_is_rejected(ca, lifetime):
    with pytest.raises(CertificateError, match="must be positive"):
        issue_server_certificate(ca, "api", dns_names=DNS, lifetime=lifetime, now=NOW)
    with pytest.raises(CertificateError, match="must be positive"):
        create_ca("x", lifetime=lifetime, now=NOW)


def test_lifetime_beyond_the_calendar_is_rejected(ca):
    with pytest.raises(CertificateError, match="too long"):
        create_ca("x", lifetime=timedelta(days=3_000_000), now=NOW)
    with pytest.raises(CertificateError, match="too long"):
        issue_server_certificate(ca, "api", dns_names=DNS, lifetime=timedelta(days=3_000_000), now=NOW)


def test_garbage_certificate_is_rejected_without_echoing_it(ca, server):
    with pytest.raises(CertificateError, match="Could not read a PEM certificate") as excinfo:
        verify_server_certificate(b"-----BEGIN CERTIFICATE-----\nSECRET\n", server.key_pem, ca.certificate_pem)
    assert "SECRET" not in str(excinfo.value)


def test_garbage_key_is_rejected_without_echoing_it(ca, server):
    with pytest.raises(CertificateError, match="unencrypted PEM private key") as excinfo:
        verify_server_certificate(server.certificate_pem, b"SECRET", ca.certificate_pem)
    assert "SECRET" not in str(excinfo.value)


def test_encrypted_key_is_rejected(ca, server):
    key = serialization.load_pem_private_key(server.key_pem, password=None)
    encrypted = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.BestAvailableEncryption(b"password"),
    )
    with pytest.raises(CertificateError, match="unencrypted PEM private key"):
        verify_server_certificate(server.certificate_pem, encrypted, ca.certificate_pem)


# --- renewal ---


def test_renewal_deadline_is_the_start_of_the_final_third(ca):
    cert = issue_server_certificate(ca, "api", dns_names=DNS, lifetime=timedelta(days=90), now=NOW)
    loaded = x509.load_pem_x509_certificate(cert.certificate_pem)
    lifetime = loaded.not_valid_after_utc - loaded.not_valid_before_utc
    assert renewal_deadline(cert.certificate_pem) == loaded.not_valid_after_utc - lifetime / 3


def test_renewal_deadline_uses_the_issued_validity_not_the_requested_one(ca):
    cert = issue_server_certificate(ca, "api", dns_names=DNS, lifetime=timedelta(days=30), now=NOW)
    # About 20 days after issue (30 days minus a third), allowing for the 5-minute clock-skew allowance.
    assert abs(renewal_deadline(cert.certificate_pem) - (NOW + timedelta(days=20))) < timedelta(minutes=10)


@pytest.mark.parametrize("window", [0, -0.1, 1.5])
def test_invalid_renewal_window_is_rejected(server, window):
    with pytest.raises(CertificateError, match="renewal window"):
        renewal_deadline(server.certificate_pem, window)


def test_full_window_means_renew_from_the_start(server):
    cert = x509.load_pem_x509_certificate(server.certificate_pem)
    assert renewal_deadline(server.certificate_pem, 1) == cert.not_valid_before_utc
