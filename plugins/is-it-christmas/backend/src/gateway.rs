// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

//! Verify Helix assertions on the API routes only. Probes and pinned assets stay public.
use axum::{
    extract::{Path, Request, State},
    http::{header, Method, StatusCode},
    middleware::Next,
    response::Response,
};
use chrono::Utc;
use jsonwebtoken::{
    decode, decode_header,
    jwk::{JwkSet, KeyAlgorithm, PublicKeyUse},
    Algorithm, DecodingKey, Validation,
};
use serde::Deserialize;
use std::{
    collections::HashMap,
    env,
    sync::Arc,
    time::{Duration, Instant},
};
use tokio::sync::Mutex;

pub struct Verifier {
    audience: String,
    issuer: String,
    url: reqwest::Url,
    client: reqwest::Client,
    keys: Mutex<Option<(Instant, JwkSet)>>,
}

#[derive(Deserialize)]
struct Claims {
    sub: String,
    aud: String,
    workspace: String,
    access: String,
    jti: String,
    exp: i64,
    iat: i64,
}

impl Verifier {
    pub fn from_env(required: bool) -> Result<Option<Arc<Self>>, String> {
        let names = [
            "NHX_PLUGIN_AUDIENCE",
            "NHX_PLUGIN_ISSUER",
            "NHX_PLUGIN_JWKS_URL",
        ];
        if !required && names.iter().all(|n| env::var_os(n).is_none()) {
            return Ok(None);
        }
        let get = |name| {
            env::var(name)
                .ok()
                .filter(|v| !v.is_empty())
                .ok_or_else(|| format!("Missing {name} for gateway verification"))
        };
        let audience = get(names[0])?;
        if !audience
            .strip_prefix("nhx-plugin:")
            .is_some_and(|v| !v.is_empty())
        {
            return Err("Invalid plugin audience".into());
        }
        let url = reqwest::Url::parse(&get(names[2])?).map_err(|_| "Invalid plugin JWKS URL")?;
        let local = matches!(
            url.host_str(),
            Some("localhost" | "127.0.0.1" | "[::1]" | "host.docker.internal")
        );
        if !(url.scheme() == "https" || (url.scheme() == "http" && local))
            || !url.username().is_empty()
            || url.password().is_some()
            || url.fragment().is_some()
            || url.query().is_some()
        {
            return Err("Plugin JWKS must use HTTPS or the local development host".into());
        }
        Ok(Some(Arc::new(Self {
            audience,
            issuer: get(names[1])?,
            url,
            keys: Mutex::new(None),
            client: reqwest::Client::builder()
                .no_proxy()
                .redirect(reqwest::redirect::Policy::none())
                .timeout(Duration::from_secs(3))
                .build()
                .map_err(|_| "Cannot initialize JWKS client")?,
        })))
    }

    async fn signing_key(&self, kid: &str) -> Result<DecodingKey, StatusCode> {
        let mut cache = self.keys.lock().await;
        if !cache
            .as_ref()
            .is_some_and(|(t, _)| t.elapsed() < Duration::from_secs(60))
        {
            let unavailable = StatusCode::SERVICE_UNAVAILABLE;
            let mut response = self
                .client
                .get(self.url.clone())
                .send()
                .await
                .map_err(|_| unavailable)?;
            if !response.status().is_success() {
                return Err(unavailable);
            }
            let mut bytes = Vec::new();
            while let Some(chunk) = response.chunk().await.map_err(|_| unavailable)? {
                if bytes.len() + chunk.len() > 65536 {
                    return Err(unavailable);
                }
                bytes.extend_from_slice(&chunk);
            }
            *cache = Some((
                Instant::now(),
                serde_json::from_slice(&bytes).map_err(|_| unavailable)?,
            ));
        }
        let jwk = cache
            .as_ref()
            .and_then(|(_, set)| set.find(kid))
            .filter(|j| {
                j.common.public_key_use == Some(PublicKeyUse::Signature)
                    && j.common.key_algorithm == Some(KeyAlgorithm::RS256)
            })
            .ok_or(StatusCode::UNAUTHORIZED)?;
        DecodingKey::from_jwk(jwk).map_err(|_| StatusCode::UNAUTHORIZED)
    }
}

pub async fn verify(
    State(verifier): State<Arc<Verifier>>,
    Path(params): Path<HashMap<String, String>>,
    req: Request,
    next: Next,
) -> Result<Response, StatusCode> {
    let denied = StatusCode::UNAUTHORIZED;
    let mut auth = req.headers().get_all(header::AUTHORIZATION).iter();
    let token = auth
        .next()
        .and_then(|v| v.to_str().ok())
        .and_then(|v| v.strip_prefix("Bearer "))
        .filter(|s| s.len() <= 16384)
        .ok_or(denied)?;
    if auth.next().is_some() {
        return Err(denied);
    }
    let h = decode_header(token).map_err(|_| denied)?;
    if h.alg != Algorithm::RS256 || h.typ.as_deref() != Some("nhx-plugin-request+jwt") {
        return Err(denied);
    }
    let key = verifier
        .signing_key(h.kid.as_deref().filter(|k| !k.is_empty()).ok_or(denied)?)
        .await?;
    let mut validation = Validation::new(Algorithm::RS256);
    validation.leeway = 0;
    validation.set_audience(&[&verifier.audience]);
    validation.set_issuer(&[&verifier.issuer]);
    validation.set_required_spec_claims(&["iss", "aud", "sub", "exp"]);
    let c = decode::<Claims>(token, &key, &validation)
        .map_err(|_| denied)?
        .claims;
    authorize_claims(
        &c,
        &verifier.audience,
        params.get("workspace").map(String::as_str),
        req.method(),
        Utc::now().timestamp(),
    )?;
    Ok(next.run(req).await)
}

fn authorize_claims(
    c: &Claims,
    audience: &str,
    workspace: Option<&str>,
    method: &Method,
    now: i64,
) -> Result<(), StatusCode> {
    if c.aud != audience
        || c.sub.is_empty()
        || c.jti.is_empty()
        || c.iat > now
        || c.exp <= now
        || !matches!(c.exp.checked_sub(c.iat), Some(1..=60))
    {
        return Err(StatusCode::UNAUTHORIZED);
    }
    if workspace != Some(c.workspace.as_str())
        || c.access
            != if matches!(*method, Method::GET | Method::HEAD) {
                "read"
            } else {
                "write"
            }
    {
        return Err(StatusCode::FORBIDDEN);
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn scope_and_lifetime_must_match_after_signature_verification() {
        let claims = Claims {
            sub: "local-anonymous".into(),
            aud: "nhx-plugin:calendar".into(),
            workspace: "alpha".into(),
            access: "read".into(),
            jti: "request-1".into(),
            iat: 100,
            exp: 160,
        };
        for (aud, ws, method, now, expected) in [
            ("nhx-plugin:calendar", "alpha", Method::GET, 100, Ok(())),
            (
                "nhx-plugin:other",
                "alpha",
                Method::GET,
                101,
                Err(StatusCode::UNAUTHORIZED),
            ),
            (
                "nhx-plugin:calendar",
                "alpha",
                Method::GET,
                160,
                Err(StatusCode::UNAUTHORIZED),
            ),
            (
                "nhx-plugin:calendar",
                "alpha",
                Method::GET,
                99,
                Err(StatusCode::UNAUTHORIZED),
            ),
            (
                "nhx-plugin:calendar",
                "other",
                Method::GET,
                101,
                Err(StatusCode::FORBIDDEN),
            ),
            (
                "nhx-plugin:calendar",
                "alpha",
                Method::POST,
                101,
                Err(StatusCode::FORBIDDEN),
            ),
        ] {
            assert_eq!(
                authorize_claims(&claims, aud, Some(ws), &method, now),
                expected
            );
        }
    }
}
