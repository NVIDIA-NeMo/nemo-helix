// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

package nhxclient

import (
	"crypto/tls"
	"crypto/x509"
	"fmt"
	"net/http"
	"os"
	"strings"
)

// ClientSSLCertFileEnv names a PEM CA bundle that signs the platform certificate,
// the same variable the Python platform clients read.
const ClientSSLCertFileEnv = "NHX_CLIENT_SSL_CERT_FILE"

// TrustPlatformCAFromEnv adds the NHX_CLIENT_SSL_CERT_FILE bundle to the roots of
// http.DefaultTransport, which every launcher platform client uses. The system
// roots stay trusted. It is a no-op when the variable is unset.
func TrustPlatformCAFromEnv() error {
	path := strings.TrimSpace(os.Getenv(ClientSSLCertFileEnv))
	if path == "" {
		return nil
	}
	transport, ok := http.DefaultTransport.(*http.Transport)
	if !ok {
		return fmt.Errorf("%s: default HTTP transport is %T, not *http.Transport", ClientSSLCertFileEnv, http.DefaultTransport)
	}
	pem, err := os.ReadFile(path)
	if err != nil {
		return fmt.Errorf("%s: %w", ClientSSLCertFileEnv, err)
	}
	roots, err := x509.SystemCertPool()
	if err != nil || roots == nil {
		roots = x509.NewCertPool()
	}
	if !roots.AppendCertsFromPEM(pem) {
		return fmt.Errorf("%s: %s contains no PEM certificates", ClientSSLCertFileEnv, path)
	}
	config := &tls.Config{MinVersion: tls.VersionTLS12}
	if transport.TLSClientConfig != nil {
		config = transport.TLSClientConfig.Clone()
	}
	config.RootCAs = roots
	transport.TLSClientConfig = config
	return nil
}
