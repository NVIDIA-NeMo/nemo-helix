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

	body, err := io.ReadAll(resp.Body)
	if err != nil {
		// Not wrapped: a body read error can quote what the server sent, such as a malformed chunked trailer.
		return nil, fmt.Errorf("failed to read secret response")
	}
	var payload struct {
		ID    json.RawMessage `json:"id"`
		Value *string         `json:"value"`
	}
	// Not wrapped: a JSON syntax error quotes a byte of the body, which can be credential material.
	if json.Unmarshal(body, &payload) != nil {
		return nil, fmt.Errorf("failed to decode secret response: malformed JSON")
	}
	// A missing ID is a malformed response, not the null of the env-backed default NGC key.
	if payload.ID == nil {
		return nil, fmt.Errorf("secret response has no id")
	}
	var id *string
	if err := json.Unmarshal(payload.ID, &id); err != nil {
		return nil, fmt.Errorf("secret response id is not a string or null")
	}
	if payload.Value == nil {
		return nil, fmt.Errorf("secret response has no string value")
	}
	value := payload.Value

	return &HelixSecretAccessResponse{
		ID:          id,
		Name:        secretName,
		WorkspaceID: workspaceID,
		Value:       *value,
	}, nil
}

func (s *Session) SecretClient(endpoint Endpoint, principal *Principal) SecretClient {
	c := NewSecretClientWithHTTPClient(endpoint.ConnectBaseURL, principal, s.clientForEndpoint(endpoint)).(*secretClient)
	c.session = s
	return c
}
