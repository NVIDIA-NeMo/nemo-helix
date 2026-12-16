// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

package nhxclient

/*
nhxclient is a thin Go client library for interacting with the NeMo Helix API for limited use cases.

It is not intended to be a full-featured SDK, but rather to provide just enough functionality
to support the jobs-launcher service.
*/

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"unicode/utf8"
)

type HelixSecretAccessResponse struct {
	// ID is the Secret's ID; nil for the platform's environment-backed default NGC API key, which reports null.
	ID          *string `json:"id"`
	Name        string  `json:"name"`
	WorkspaceID string  `json:"workspace_id"`
	Value       string  `json:"value"`
}

// Principal holds the authentication context captured from the job creator.
// This is propagated to task containers via the NHX_PRINCIPAL environment variable (JSON).
// JSON fields match the Python Principal model, including an already delegated creator.
type Principal struct {
	ID                     string   `json:"id"`
	Email                  string   `json:"email,omitempty"`
	Groups                 []string `json:"groups,omitempty"`
	AccountID              string   `json:"account_id,omitempty"`
	AuthzAliases           []string `json:"authz_aliases,omitempty"`
	OnBehalfOf             string   `json:"on_behalf_of,omitempty"`
	OnBehalfOfEmail        string   `json:"on_behalf_of_email,omitempty"`
	OnBehalfOfGroups       []string `json:"on_behalf_of_groups,omitempty"`
	OnBehalfOfAccountID    string   `json:"on_behalf_of_account_id,omitempty"`
	OnBehalfOfAuthzAliases []string `json:"on_behalf_of_authz_aliases,omitempty"`
}

// PrincipalFromEnv creates a Principal from the NHX_PRINCIPAL environment variable.
// Returns nil if the env var is not set, is invalid JSON, or has no id field.
func PrincipalFromEnv() *Principal {
	jsonStr := os.Getenv("NHX_PRINCIPAL")
	if jsonStr == "" {
		return nil
	}

	var ctx Principal
	if err := json.Unmarshal([]byte(jsonStr), &ctx); err != nil {
		return nil
	}

	if ctx.ID == "" {
		return nil
	}

	return &ctx
}

func getSecretURL(baseURL, workspace, secretName string) string {
	return fmt.Sprintf("%s/apis/secrets/v2/workspaces/%s/secrets/%s/access", baseURL, url.PathEscape(workspace), url.PathEscape(secretName))
}

type SecretClient interface {
	GetSecret(ctx context.Context, workspaceID, secretName string) (*HelixSecretAccessResponse, error)
}

type secretClient struct {
	httpClient *http.Client
	principal  *Principal
	apiBaseURL string
	session    *Session
}

func NewSecretClient(apiBaseURL string, principal *Principal) SecretClient {
	return NewSecretClientWithHTTPClient(apiBaseURL, principal, http.DefaultClient)
}

func NewSecretClientWithHTTPClient(apiBaseURL string, principal *Principal, httpClient *http.Client) SecretClient {
	if httpClient == nil {
		httpClient = http.DefaultClient
	}
	return &secretClient{
		httpClient: safeHTTPClient(httpClient),
		session:    &Session{},
		principal:  principal,
		apiBaseURL: apiBaseURL,
	}
}

func NewSecretClientForEndpoint(endpoint Endpoint, principal *Principal) SecretClient {
	return NewSecretClientWithHTTPClient(endpoint.ConnectBaseURL, principal, endpoint.HTTPClient())
}

func (c *secretClient) GetSecret(ctx context.Context, workspaceID, secretName string) (*HelixSecretAccessResponse, error) {
	secretURL := getSecretURL(c.apiBaseURL, workspaceID, secretName)

	req, err := http.NewRequestWithContext(ctx, "GET", secretURL, nil)
	if err != nil {
		return nil, err
	}

	if req.URL.User != nil && !c.session.BearerMode() && (c.principal == nil || c.principal.ID == "") {
		return nil, fmt.Errorf("URL credentials are not supported for anonymous Secret requests")
	}

	resp, err := c.session.do(req, c.httpClient, c.principal)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()

	if resp.StatusCode != http.StatusOK {
		return nil, fmt.Errorf("failed to get secret: status code %d", resp.StatusCode)
	}

	// Decode by exact key: struct decoding would also take "ID" or "Value", which the Python runtime ignores. For a
	// repeated key both keep the last occurrence.
	// Exactly one JSON value in valid UTF-8, as Python's json.loads(body.decode("utf-8")) requires: a streaming decoder
	// would ignore trailing data and substitute U+FFFD for invalid bytes.
	body, err := io.ReadAll(resp.Body)
	if err != nil {
		// Not wrapped: a body read error can quote what the server sent, such as a malformed chunked trailer.
		return nil, fmt.Errorf("failed to read secret response")
	}
	if !utf8.Valid(body) {
		return nil, fmt.Errorf("failed to decode secret response: not valid UTF-8")
	}
	var fields map[string]json.RawMessage
	// Not wrapped: a JSON syntax error quotes a byte of the body, which can be credential material.
	if json.Unmarshal(body, &fields) != nil {
		return nil, fmt.Errorf("failed to decode secret response: malformed JSON")
	}
	// A missing ID is a malformed response, not the null of the env-backed default NGC key.
	rawID, ok := fields["id"]
	if !ok {
		return nil, fmt.Errorf("secret response has no id")
	}
	var id *string
	if err := json.Unmarshal(rawID, &id); err != nil {
		return nil, fmt.Errorf("secret response id is not a string or null")
	}
	// Unmarshalling null into a string leaves it empty without an error, so decode through a pointer.
	var value *string
	rawValue, ok := fields["value"]
	if !ok || json.Unmarshal(rawValue, &value) != nil || value == nil {
		return nil, fmt.Errorf("secret response has no string value")
	}
	// Go decodes a lone UTF-16 surrogate escape to U+FFFD, where Python keeps a byte no UTF-8 encoder produces.
	// Refuse it in both, so the two runtimes never inject different bytes.
	if hasLoneSurrogateEscape(rawID) || hasLoneSurrogateEscape(rawValue) {
		return nil, fmt.Errorf("failed to decode secret response: lone UTF-16 surrogate escape")
	}

	return &HelixSecretAccessResponse{
		ID:          id,
		Name:        secretName,
		WorkspaceID: workspaceID,
		Value:       *value,
	}, nil
}

// hasLoneSurrogateEscape reports whether a JSON token that json.Unmarshal accepted escapes a UTF-16 surrogate
// that is not half of a high-low pair.
func hasLoneSurrogateEscape(token []byte) bool {
	for i := 0; i < len(token); i++ {
		if token[i] != '\\' {
			continue
		}
		i++
		if token[i] != 'u' {
			continue
		}
		r := escapedCodeUnit(token[i+1 : i+5])
		i += 4
		switch {
		case r >= 0xDC00 && r <= 0xDFFF:
			return true
		case r >= 0xD800 && r <= 0xDBFF:
			if i+6 >= len(token) || token[i+1] != '\\' || token[i+2] != 'u' {
				return true
			}
			if low := escapedCodeUnit(token[i+3 : i+7]); low < 0xDC00 || low > 0xDFFF {
				return true
			}
			i += 6
		}
	}
	return false
}

// escapedCodeUnit decodes the four hex digits of a \u escape that json.Unmarshal has already validated.
func escapedCodeUnit(hex []byte) rune {
	var r rune
	for _, c := range hex {
		r <<= 4
		switch {
		case c >= '0' && c <= '9':
			r |= rune(c - '0')
		case c >= 'a' && c <= 'f':
			r |= rune(c - 'a' + 10)
		default:
			r |= rune(c - 'A' + 10)
		}
	}
	return r
}

func (s *Session) SecretClient(endpoint Endpoint, principal *Principal) SecretClient {
	c := NewSecretClientWithHTTPClient(endpoint.ConnectBaseURL, principal, s.clientForEndpoint(endpoint)).(*secretClient)
	c.session = s
	return c
}
