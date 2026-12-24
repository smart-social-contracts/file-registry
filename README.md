# file-registry

General-purpose on-chain file storage for the Internet Computer.

> Part of the [Casals](https://github.com/smart-social-contracts/Casals) ecosystem: this is the
> durable, hash-addressed artifact registry that holds the authorized WASMs (and extension /
> codex / frontend bundles) Casals installs onto its stands. It is a standalone canister and can
> be used on its own. Generalized from the realms `file_registry`.

Stores arbitrary files (extensions, WASMs, codex scripts, frontend assets) indexed by `(namespace, path)` with:
- **HTTP serving with CORS** — browser `fetch()` / `<script src>` directly from the canister URL
- **Inter-canister Candid API** — realm backends fetch Python/WASM via `get_file` without HTTP outcalls
- **Per-namespace publisher ACL** — grant upload access per namespace without exposing full controller access
- **Chunked upload** — files > 500 KB are automatically split and reassembled (handles WASMs up to ~400 MB)
- **Internet Identity frontend** — browse, upload, manage via browser with II login

Built with [basilisk](https://github.com/smart-social-contracts/basilisk) — Python on the IC.

## Architecture

```
Browser / CLI
    │
    ├── HTTPS  →  GET /{namespace}/{path}    (CORS, public)
    └── Candid →  store_file / get_file / ...

Realm backend (inter-canister)
    └── Candid →  get_file("extensions/hello_world", "entry.py")
```

Files are stored in the canister's persistent filesystem (`/registry/...`), backed by `StableBTreeMap` in stable memory — survives upgrades automatically.

## API

### Public queries (no auth)
| Method | Args | Description |
|---|---|---|
| `list_namespaces()` | — | List all namespaces with file counts and sizes |
| `list_files(args)` | `{namespace}` | List files in a namespace |
| `get_file(args)` | `{namespace, path}` | Get file content (base64) + metadata |
| `get_stats()` | — | Overall storage statistics |
| `get_acl()` | — | Publisher ACL for all namespaces |
| `http_request(req)` | HTTP | Serve files via HTTP with CORS |

### Package catalog (no auth)

Extension and codex packages are plain namespaces that follow a convention: `ext/{id}/{version}`
(or legacy `codex/{id}/{version}`) with a `manifest.json` at the root. These queries resolve
"install `hello_world`" to a namespace, which callers then read with the generic API above.
A version counts as a package once its `manifest.json` exists, so a namespace still mid-upload
is never resolved as latest. (Issue [#3](https://github.com/smart-social-contracts/file-registry/issues/3).)

| Method | Args | Returns |
|---|---|---|
| `list_extensions()` | — | `[{ext_id, versions, latest, manifest}]` — `manifest` is the latest version's |
| `list_codices()` | — | `[{codex_id, versions, latest, namespace_prefix}]` — `ext/…` packages whose manifest has `"kind": "codex"`, plus legacy `codex/…` |
| `latest_version(args)` | `{category: "ext"\|"codex", item_id}` | `{latest, namespace}` |
| `get_extension_manifest(args)` | `{ext_id, version?}` | the manifest plus `_version` and `_namespace`; `version` null or `"latest"` picks the highest |

### Authenticated updates (publisher or controller)
| Method | Args | Description |
|---|---|---|
| `store_file(args)` | `{namespace, path, content_b64, content_type?}` | Upload file (≤ 500 KB) |
| `store_file_chunk(args)` | `{namespace, path, chunk_index, total_chunks, data_b64}` | Upload one chunk |
| `finalize_chunked_file(args)` | `{namespace, path}` | Assemble chunks into file |
| `delete_file(args)` | `{namespace, path}` | Delete a file |

### Controller or granter
| Method | Args | Description |
|---|---|---|
| `grant_publish(args)` | `{namespace, principal}` | Grant upload access. A principal on the `_granters` ACL (a marketplace) may grant only `<kind>/<id>[/<sub>]/<version>` namespaces (`kind` ext, codex or assistant; semver version), and only to a principal that already publishes every namespace under `<kind>/<id>/` (for `ext` and `codex`, under `ext/<id>/` and `codex/<id>/` both: a codex is listed from either) |

A controller makes a canister a granter with `grant_publish {"namespace": "_granters", "principal": "<canister id>"}`.

### Approver or controller
| Method | Args | Description |
|---|---|---|
| `set_namespace_approval(args)` | `{namespace, status: "approved"\|"rejected", notes?, digest?}` | Record a decision on every file of the namespace at its current version and hash, and on the package digest of its files (see [Hashes and approvals](#hashes-and-approvals)). The approver is a principal on the `_approvers` ACL (the marketplace), and an approval from it names the `digest` the reviewer saw. A controller may record one too, with or without the digest; the record names the caller as approver, and realms trust only the approvers they list. |

### Controller-only
| Method | Args | Description |
|---|---|---|
| `revoke_publish(args)` | `{namespace, principal}` | Revoke upload access |
| `set_publisher_limit(args)` | `{principal, namespaces, bytes}` | What one publisher may have, instead of the defaults (see Quotas) |
| `delete_namespace(args)` | `{namespace}` | Delete namespace + all files |
| `update_namespace(args)` | `{namespace, description}` | Update namespace metadata |

## Hashes and approvals

Every file record carries a `sha256` and a `sha256_source`. `"registry"` means the registry computed the hash from the
bytes it stored (`store_file`). `"uploader"` means the registry kept the hash a chunked upload stated in
`finalize_chunked_file`, without checking it: hashing a large file exceeds one message's instruction limit. Records
written before the field existed say `"unknown"`. A client that needs a hash it can trust computes it over the bytes
it reads.

`set_namespace_approval` records a decision for every file of a namespace at its current version and hash. Any write
or delete of a file in the namespace, and `delete_namespace`, marks the record `ended`, even a write of the same bytes
or one that states the approved hash; only a new `set_namespace_approval` brings it back. `get_namespace_approval`
reports `approved` only for a record that is not ended and whose files are still at their versions and hashes. An
approval recorded before versions were kept counts as not approved.

An approval also names the **package digest** of the files a realm installs from the namespace (realms-gos
`docs/architecture/trust-and-registry.md`, "The package digest"): of an extension its `manifest.json`,
`backend/entry.py` when the manifest sets `backend`, and every `frontend/**` file; of a codex (`"kind": "codex"`) its
`manifest.json` and `backend/hooks.py`. The registry computes it over the bytes it holds, never from a stated hash, in
the same message that stores the record, and `get_namespace_approval` returns it as `digest`; a realm installs only a
package whose digest that is.

- An approver that is not a controller must name the `digest` the reviewer saw. The registry refuses one that is not
  the digest of the files it holds: "the files changed since the review: reviewed sha256:…, now sha256:…".
- A controller may leave it out (our release and local tools publish and approve their own files in one call); a digest
  it names is checked the same way. The record keeps the computed digest either way.
- A namespace that holds no `manifest.json`, more than 100 files a realm would install or more than 8,000,000 of their
  bytes (a realm's limits for one install) has no digest: an approver's approval of it is refused, a controller's keeps
  `digest: ""`.
- An approval recorded before the digest was kept answers `digest: ""`, and realms no longer install from it: the
  namespace needs a new review.

`tests/fixtures/package-digest-vectors.json` is the same file as in realms-gos, with the digests of four packages that
both repositories' tests compute.

## HTTP serving

Files are served at:
```
https://{canister_id}.icp0.io/{namespace}/{path}
```

`{namespace}` is the longest namespace holding files that the URL starts with, so `/ext/agora/1.0.0/manifest.json`
is `manifest.json` of `ext/agora/1.0.0`. `/{namespace}/` lists its files. Reads take the names writes take: the
registry's own records (`_acl.json`, `_chunks/`, a namespace's `_meta.json` and `__versions/`) and `..` segments are
not served, over HTTP or by `get_file`, `get_file_size`, `get_file_chunk` and `list_files`.

With CORS headers — suitable for:
```html
<script type="module" src="https://{canister}.icp0.io/extensions/hello_world/main.js"></script>
```
```python
# Inter-canister (realm backend)
result = yield registry_canister.get_file('{"namespace": "extensions/hello_world", "path": "entry.py"}')
```

## CLI upload

```bash
# Single file
python3 scripts/upload_file.py \
  --canister <CANISTER_ID> \
  --namespace extensions/hello_world \
  --file ./hello_world/backend/entry.py \
  --network ic

# Entire directory
python3 scripts/upload_file.py \
  --canister <CANISTER_ID> \
  --namespace extensions/hello_world \
  --dir ./hello_world/ \
  --network ic
```

## Deploy

Deployed with [`icp-cli`](https://github.com/dfinity/icp-cli) (`icp.yaml`); **dfx is not used**.
The Basilisk backend WASM is built out-of-band and installed via the `prebuilt` recipe; the
SvelteKit frontend is built by the `asset-canister` recipe at deploy time.

```bash
# Install deps
pip install ic-basilisk-toolkit

# Build the backend WASM + deploy both canisters (local)
make deploy

# Mainnet
make deploy-ic
```

Under the hood `make deploy` runs:

```bash
# 1. Build the Basilisk backend WASM
CANISTER_CANDID_PATH=./ic_file_registry.did python3 -m basilisk ic_file_registry src/main.py
# 2. icp-cli builds the frontend (npm) and installs both canisters
icp deploy            # add --network ic for mainnet
```

### How the frontend finds its backend

The same `frontend/dist` is served locally and on mainnet, so the backend id is resolved at
runtime, in this order (`frontend/src/lib/api.ts`):

1. `PUBLIC_CANISTER_ID:ic_file_registry` in the `ic_env` cookie — set by icp-cli's asset
   canister, i.e. the `icp deploy` path above.
2. `globalThis.__CANISTER_IDS.file_registry` from `/canister_ids.js`, loaded by `app.html` —
   the path used when a Casals sheet publishes the dist into a plain certified-assets canister
   (`realms/casals.json`, stand `file-registry`, canister `fleet-file-registry-frontend`) and
   writes that file next to it.
3. `VITE_CANISTER_ID` at build time — only for a standalone `vite dev` server.

### Building the dist for a Casals sheet

```bash
make build            # backend wasm + frontend/dist
make build-frontend   # frontend/dist only (npm ci + vite build)
```

`make build` produces the wasm and `frontend/dist`. The Realms and GaaS sheets
install the published release instead of these local paths.

## Quotas

Everyone but a controller is held to these; what is stored already stays readable and is never removed by them.

| | files | bytes (current files and the old copies kept) |
|---|---|---|
| a package namespace (`ext/`, `codex/`, `assistant/`) | 100 | 8 MB, what a realm installs at most |
| any other namespace (a built frontend, a wasm, a release's list, branding) | 2,000 | 50 MB |

When a write would put a namespace over its bytes, its oldest kept copies go first (the version being replaced
last); only its current files alone refuse a write. A namespace over a cap takes any delete, and no write that keeps
it over.

A publisher that is neither a controller nor on the `*` ACL creates at most 200 namespaces and has at most 100 MB
written by it (each file and kept copy counts for whoever wrote it). `get_publisher_usage {principal}` (public)
says what it has and may have; `set_publisher_limit` changes that for one principal.

A chunked upload numbers its chunks 0 to `total_chunks - 1` and sends them at most 8 ahead of the next one expected;
one that is over a namespace's or its publisher's bytes is refused as its chunks come in, a publisher's unfinished
uploads counting with what it has published. An uploader that is not a controller has at most 32 uploads in progress.
An upload not finished in a day is removed with its staged chunks.

Every refusal says which limit, how much is used, and what to do.

The listings (`/`, `list_namespaces`, `list_extensions`, `list_codices`, `get_stats`) read what each write keeps
(a namespace's counts, a package's manifest), not every namespace. After an upgrade, the namespaces stored before are
counted in the background, ten at a time.

## File size limits

| Limit | Value |
|---|---|
| Per-file max (single call) | 500 KB |
| Per-file max (chunked) | ~400 MB (practical) |
| Per-file hard limit (stable memory) | 2 MB per chunk |
| Total storage | 50 MB default (soft limit, adjustable) |

Files > 500 KB are automatically uploaded in chunks by `scripts/upload_file.py` and the frontend.
