// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

package nhxclient

import (
	"encoding/pem"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"testing"
)

func restoreDefaultTransport(t *testing.T) {
	t.Helper()
	transport := http.DefaultTransport.(*http.Transport)
	original := transport.TLSClientConfig
	t.Cleanup(func() {
		transport.TLSClientConfig = original
		transport.CloseIdleConnections()
	})
}

func TestTrustPlatformCAFromEnvTrustsPrivateCA(t *testing.T) {
	restoreDefaultTransport(t)
	server := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusNoContent)
	}))
	defer server.Close()

	if _, err := http.Get(server.URL); err == nil {
		t.Fatal("the private CA must not be trusted before configuration")
	}

	caFile := filepath.Join(t.TempDir(), "ca.crt")
	caPEM := pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: server.Certificate().Raw})
	if err := os.WriteFile(caFile, caPEM, 0o600); err != nil {
		t.Fatal(err)
	}
	t.Setenv(ClientSSLCertFileEnv, caFile)
	if err := TrustPlatformCAFromEnv(); err != nil {
		t.Fatal(err)
	}

	response, err := http.Get(server.URL)
	if err != nil {
		t.Fatalf("default client must trust the configured CA: %v", err)
	}
	response.Body.Close()
	if response.StatusCode != http.StatusNoContent {
		t.Fatalf("unexpected status %d", response.StatusCode)
	}
}

func TestTrustPlatformCAFromEnvUnsetLeavesTransport(t *testing.T) {
	restoreDefaultTransport(t)
	t.Setenv(ClientSSLCertFileEnv, "")
	before := http.DefaultTransport.(*http.Transport).TLSClientConfig
	if err := TrustPlatformCAFromEnv(); err != nil {
		t.Fatal(err)
	}
	if http.DefaultTransport.(*http.Transport).TLSClientConfig != before {
		t.Fatal("an unset variable must not change the default transport")
	}
}

func TestTrustPlatformCAFromEnvRejectsUnusableFile(t *testing.T) {
	restoreDefaultTransport(t)
	t.Setenv(ClientSSLCertFileEnv, filepath.Join(t.TempDir(), "missing.crt"))
	if err := TrustPlatformCAFromEnv(); err == nil {
		t.Fatal("a missing CA file must fail")
	}
	empty := filepath.Join(t.TempDir(), "empty.crt")
	if err := os.WriteFile(empty, []byte("not a certificate"), 0o600); err != nil {
		t.Fatal(err)
	}
	t.Setenv(ClientSSLCertFileEnv, empty)
	if err := TrustPlatformCAFromEnv(); err == nil {
		t.Fatal("a file without certificates must fail")
	}
}
