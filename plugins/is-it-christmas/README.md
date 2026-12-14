<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Is it Christmas? (a Rust community plugin)

An example NeMo Helix community plugin whose **backend is written in Rust**. It shows
that a plugin is a manifest plus HTTP, not Python: Helix never runs or imports this
code, it only proxies to it.

```
browser ──▶ Studio ──▶ Helix gateway ──▶ Rust server (axum, :6010)
                       /apis/plugins/is-it-christmas/...
```

| Piece | Where | What it does |
| --- | --- | --- |
| Backend | `backend/` | axum server: the API, the manifest, and the UI bundle |
| UI | `web/` | A page in Studio's React tree, built with the Studio plugin helper |

The server exposes:

- `GET /plugin.json`: the manifest Helix registers. The UI bundle's SHA-256 is computed
  from the file it serves, so the pin always matches.
- `GET /index.js`: the built UI bundle.
- `GET /v1/workspaces/{workspace}/is-it-christmas?date=YYYY-MM-DD`: the API. `date` is
  the caller's local date; it defaults to today in UTC.

- `GET /v1/workspaces/{workspace}/panic`: panics on purpose, to show what a Rust failure looks
  like end to end. The handler does `"ho ho ho".parse::<u32>().unwrap()`, catches the panic so
  the server keeps serving, and answers HTTP 500 with the text Rust itself prints, including
  `ParseIntError { kind: InvalidDigit }` and the `RUST_BACKTRACE` note. Rust also prints it to its
  own stderr. Try `nemo plugins call is-it-christmas panic`, or the "Trigger a Rust panic" link in
  the Studio page. The CLI retries 5xx responses, so one call shows up as three panics.

- `GET /v1/workspaces/{workspace}/stefan?mood=happy|sad` and `.../stefan-animated`: a still JPEG (the
  waving one for YES, the crying one for NO; shown under the answer) and an animated GIF (shown on the panic page), compiled into the binary from
  `backend/assets/` (web-sized copies of the originals). They answer **JSON with a `data:` URL**, not
  raw `image/jpeg`: the Helix gateway relays only JSON and text as-is and rewrites any other content
  type to an `application/octet-stream` download, which an `<img>` can't render. Studio's content
  security policy allows `data:` images. The animation is its own endpoint so the big image never
  rides in the panic's 500 body. `nemo plugins call is-it-christmas stefan` shortens the long value;
  add `-f json` for all of it.

There is no credential: the endpoint is public on loopback. A real plugin would add a
`credential` (a workspace secret sent as a bearer token), as the Phoenix plugin does.

## Run it yourself, and change the answer

The server is an ordinary process: run it in your own terminal and restart it freely. Helix
only needs the URL to answer, so a restart needs no re-registration.

```bash
cd plugins/is-it-christmas/backend
CHRISTMAS_OVERRIDE=no cargo run       # or yes, or auto (the default: follow the calendar)
```

| Variable | Default | What it does |
| --- | --- | --- |
| `CHRISTMAS_OVERRIDE` | `auto` | `yes` or `no` forces the answer (and the happy or sad Stefan). Anything else is an error. |
| `PORT` | `6010` | Port to listen on (loopback only). |
| `PUBLIC_URL` | `http://127.0.0.1:$PORT` | The address Helix uses in the manifest. Set it to a tap's address to route through one. |
| `BUNDLE_DIR` | `../dist` | Where the built UI lives. |

A forced answer says so: the JSON has `"forced": true` and the page notes it. Without the server
override you can still try dates: `nemo plugins call is-it-christmas -q date=2026-12-25`.

Changing `PUBLIC_URL`, the endpoints, or the UI changes the manifest, so after that:

```bash
nemo plugins preview  http://127.0.0.1:6010/plugin.json            # note the manifest sha256
nemo plugins uninstall is-it-christmas --yes
nemo plugins install  http://127.0.0.1:6010/plugin.json --manifest-sha256 <sha256> --yes
```

## Run it

```bash
# 1. Build the UI (once, and after any change under web/).
cd plugins/is-it-christmas/web && pnpm install && pnpm build

# 2. Start the backend (loopback only; PORT and PUBLIC_URL are optional).
cd ../backend && cargo run

# 3. Register it with a running platform, then open Studio.
nemo plugins preview http://127.0.0.1:6010/plugin.json
nemo plugins install http://127.0.0.1:6010/plugin.json
# Studio: Community -> Is it Christmas?
```

Without a built UI the manifest is API-only: no bundle, no nav entry.

Try the API directly, and through the gateway once installed:

```bash
curl "http://127.0.0.1:6010/v1/workspaces/default/is-it-christmas?date=2026-12-25"
curl "http://127.0.0.1:8080/apis/plugins/is-it-christmas/v2/workspaces/default/is-it-christmas"
```

## Build a deployment image locally

From the repository root, build the UI with the repository's pinned Node and
pnpm, then package it with the Rust API:

```bash
(cd plugins/is-it-christmas/web && pnpm install --frozen-lockfile && pnpm build)
docker build -t helix-local/is-it-christmas:dev plugins/is-it-christmas
docker image inspect --format '{{json .RepoDigests}}' helix-local/is-it-christmas:dev
```

Use the **repository digest**, not the tag or image config ID, in a deployable
manifest. If your Docker image store does not report a repository digest, push
to a registry accessible to your executor and use the digest returned by the
push. The image runs as a non-root user, serves `/health` and `/index.js` on
port 6010, and defaults to listening on all container interfaces. Running the
Rust binary outside the container still binds to loopback by default. The
bundled JS must match the manifest's SHA-256; rebuilding the UI can change it.

## Install the image through Helix

Start the local platform with `NEMO_PLUGINS_LOCAL_ADMIN=true`, `entities`,
`auth`, `plugins`, `deployments` and `studio` services, and the `deployments`
controller. Use auth-disabled, trusted loopback mode and the default Docker
executor. No user login or identity provider is needed. **A signing key is
needed**: before starting Helix, point `NHX_AUTH_TOKEN_SIGNING__PRIVATE_KEY_FILE`
at a platform-owned RSA PEM. For a disposable local demo with no existing key:

```bash
keydir=$(mktemp -d)
(umask 077; openssl genpkey -algorithm RSA -pkeyopt rsa_keygen_bits:2048 -out "$keydir/platform.pem")
export NHX_AUTH_TOKEN_SIGNING__PRIVATE_KEY_FILE="$keydir/platform.pem"
```

Keep the same private file across restarts; do not serve it from the manifest
publisher or give it to the workload. Remove the demo key after teardown. Build
Studio (`make bootstrap-studio`) before startup if you want to open the UI.
Verify that `curl -fsS http://localhost:8080/apis/auth/jwks | jq '.keys[].kid'`
shows the signing key ID. The managed image requires a gateway token on API
routes; `/health` and `/index.js` stay public for readiness and bundle fetches.

```bash
export NHX_BASE_URL=http://localhost:8080
image=$(docker image inspect --format '{{index .RepoDigests 0}}' helix-local/is-it-christmas:dev)
publisher=$(mktemp -d)
bash plugins/is-it-christmas/deploy-manifest.sh "$image" > "$publisher/plugin.json"
uv run python -m http.server 6011 --bind 127.0.0.1 --directory "$publisher"
```

In another terminal with the same `NHX_BASE_URL`, run `nemo plugins preview
http://127.0.0.1:6011/plugin.json`, then `nemo plugins install
http://127.0.0.1:6011/plugin.json` and review the consent prompt. The publisher
serves only the manifest: Helix launches the Rust API, probes `/health`, and
checks the UI hash before publishing navigation. Once the install is ready:

```bash
nemo plugins call is-it-christmas -q date=2026-12-25
# Open http://localhost:8080/studio/workspaces/default/plugin/is-it-christmas
nemo plugins installed -f json
```

Disable removes the workload and withdraws routes; enable creates a new
Deployment from the retained config without requiring the manifest publisher.
Uninstall also removes the config and registry record.

## Test

```bash
cd backend && cargo test
cd ../web && pnpm typecheck && pnpm test
```
