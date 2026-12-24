"""
IC File Registry — General-purpose on-chain file store

Stores arbitrary files indexed by (namespace, path) with:
  - HTTP serving with CORS (browser fetch / script src)
  - Inter-canister Candid query API (realm backends fetch Python/WASM)
  - Per-namespace publisher ACL
  - Chunked upload for files > 1 MB

Storage layout (persistent filesystem, survives upgrades):
  /registry/_namespaces.json                       index of all namespaces
  /registry/_acl.json                              {namespace: [principal_str, ...]}
  /registry/_approvals.json                        {namespace: approval record}

  /registry/{namespace}/_meta.json                 file index with version history
  /registry/{namespace}/{path}                     current file content
  /registry/{namespace}/__versions/{path}/v{N}     archived version blobs
  /registry/_chunks/                               temporary chunk staging area
"""

import base64
import hashlib
import json
import os
from typing import Tuple

from basilisk import (
    blob,
    ic,
    nat16,
    Opt,
    Principal,
    query,
    Record,
    text,
    update,
    Vec,
)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

REGISTRY_DIR = "/registry"
CHUNKS_DIR = "/registry/_chunks"
NAMESPACES_FILE = "/registry/_namespaces.json"
ACL_FILE = "/registry/_acl.json"
APPROVALS_FILE = "/registry/_approvals.json"
APPROVERS_NAMESPACE = "_approvers"
MAX_VERSIONS = 20
VALID_APPROVAL_STATUSES = frozenset({"approved", "rejected"})

MAX_VERSIONS = 20
ANONYMOUS_PRINCIPAL = "2vxsx-fae"
WILDCARD_NAMESPACE = "*"  # ACL key: publish on every namespace
# ACL key: principals (a marketplace) that may grant publish on one package
# version namespace at a time, under the rules in _delegated_grant_error.
GRANTERS_NAMESPACE = "_granters"
DELEGABLE_KINDS = ("ext", "codex", "assistant")
# The kinds a package of one id may be published under and still be one package (``list_codices`` reads both).
PACKAGE_KINDS = ("ext", "codex")
# basilisk's CPython has no `re` (its import hook hands back an empty stub).
_ALNUM = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789")


def _is_id_segment(s: str) -> bool:
    return bool(s) and s[0] in _ALNUM and all(c in _ALNUM or c in "_.-" for c in s)


def _is_semver(v: str) -> bool:
    """1.2.3, optionally followed by -pre or +build of [0-9A-Za-z.-]."""
    cut = min([i for i in (v.find("-"), v.find("+")) if i >= 0], default=len(v))
    core, suffix = v[:cut], v[cut + 1:]
    nums = core.split(".")
    if len(nums) != 3 or not all(n and all(c in "0123456789" for c in n) for n in nums):
        return False
    return cut == len(v) or (bool(suffix) and all(c in _ALNUM or c in ".-" for c in suffix))

CONTENT_TYPES = {
    ".py":   "text/plain",
    ".js":   "application/javascript",
    ".mjs":  "application/javascript",
    ".json": "application/json",
    ".html": "text/html",
    ".css":  "text/css",
    ".wasm": "application/wasm",
    ".txt":  "text/plain",
    ".md":   "text/markdown",
    ".svg":  "image/svg+xml",
    ".png":  "image/png",
    ".jpg":  "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif":  "image/gif",
    ".ico":  "image/x-icon",
    ".ts":   "text/plain",
    ".toml": "text/plain",
    ".yaml": "text/plain",
    ".yml":  "text/plain",
}

# ---------------------------------------------------------------------------
# HTTP types (for the http_request query endpoint)
# ---------------------------------------------------------------------------

Header = Tuple[str, str]


class HttpRequest(Record):
    method: str
    url: str
    headers: Vec["Header"]
    body: blob


class HttpResponseIncoming(Record):
    status_code: nat16
    headers: Vec["Header"]
    body: blob
    streaming_strategy: Opt[str]
    upgrade: Opt[bool]


# ---------------------------------------------------------------------------
# Storage helpers
# ---------------------------------------------------------------------------

def _ensure_dirs():
    os.makedirs(REGISTRY_DIR, exist_ok=True)
    os.makedirs(CHUNKS_DIR, exist_ok=True)


def _file_path(namespace: str, path: str) -> str:
    return os.path.join(REGISTRY_DIR, namespace, path.lstrip("/"))


def _meta_path(namespace: str) -> str:
    return os.path.join(REGISTRY_DIR, namespace, "_meta.json")


def _load_namespaces() -> dict:
    try:
        with open(NAMESPACES_FILE, "r") as f:
            return json.loads(f.read())
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _save_namespaces(ns: dict):
    _ensure_dirs()
    with open(NAMESPACES_FILE, "w") as f:
        f.write(json.dumps(ns))


def _load_acl() -> dict:
    try:
        with open(ACL_FILE, "r") as f:
            return json.loads(f.read())
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _save_acl(acl: dict):
    _ensure_dirs()
    with open(ACL_FILE, "w") as f:
        f.write(json.dumps(acl))


def _load_approvals() -> dict:
    try:
        with open(APPROVALS_FILE, "r") as f:
            return json.loads(f.read())
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _save_approvals(approvals: dict):
    _ensure_dirs()
    with open(APPROVALS_FILE, "w") as f:
        f.write(json.dumps(approvals))


def _current_file_hashes(namespace: str) -> dict:
    meta = _load_meta(namespace)
    return {
        path: info.get("sha256", "")
        for path, info in meta.get("files", {}).items()
    }


def _current_file_versions(namespace: str) -> dict:
    meta = _load_meta(namespace)
    return {
        path: info.get("current_version", 1)
        for path, info in meta.get("files", {}).items()
    }


def _content_matches(namespace: str, record: dict) -> bool:
    """Whether the namespace still holds exactly the files an approval ``record`` was given for.

    Each file must be at the version it had then, as well as have its hash: any write makes a new version, so it
    ends the approval, whatever hash it states. A record without versions predates them and matches nothing.
    """
    versions = record.get("file_versions")
    if not versions:
        return False
    return (_current_file_hashes(namespace) == (record.get("file_hashes") or {})
            and _current_file_versions(namespace) == versions)


def _approval_get_payload(namespace: str, record: dict | None) -> dict:
    if not record:
        return {"approved": False, "status": "unapproved", "namespace": namespace}

    status = record.get("status", "unapproved")
    snapshot = record.get("file_hashes") or {}
    matches = _content_matches(namespace, record)
    return {
        "namespace": namespace,
        "approved": status == "approved" and matches,
        "status": status,
        "content_matches": matches,
        "approver": record.get("approver", ""),
        "approved_at": record.get("approved_at", 0),
        "file_count": len(snapshot),
        "digest": record.get("digest", ""),
    }


def _load_meta(namespace: str) -> dict:
    try:
        with open(_meta_path(namespace), "r") as f:
            return json.loads(f.read())
    except (FileNotFoundError, json.JSONDecodeError):
        return {"files": {}}


def _save_meta(namespace: str, meta: dict):
    """Write a namespace's file index. Every write or delete of a file comes through here, so it also ends the
    namespace's approval."""
    ns_dir = os.path.join(REGISTRY_DIR, namespace)
    os.makedirs(ns_dir, exist_ok=True)
    with open(_meta_path(namespace), "w") as f:
        f.write(json.dumps(meta))
    _end_approval(namespace)


def _end_approval(namespace: str):
    """Mark the namespace's approval record ended, for good: only a new set_namespace_approval brings it back.

    Comparing versions alone would not do, since a deleted file starts again at version 1.
    """
    approvals = _load_approvals()
    record = approvals.get(namespace)
    if record and record.get("status") != "ended":
        record["status"] = "ended"
        record["ended_at"] = ic.time()
        _save_approvals(approvals)


def _versions_dir(namespace: str, path: str) -> str:
    return os.path.join(REGISTRY_DIR, namespace, "__versions", path.lstrip("/"))


def _version_file(namespace: str, path: str, version: int) -> str:
    return os.path.join(_versions_dir(namespace, path), f"v{version}")


def _archive_current_version(namespace: str, path: str, meta: dict):
    """If the file already exists, copy current blob into the version store."""
    file_info = meta.get("files", {}).get(path)
    if not file_info:
        return
    fp = _file_path(namespace, path)
    if not os.path.exists(fp):
        return
    version = file_info.get("current_version", 1)
    vdir = _versions_dir(namespace, path)
    os.makedirs(vdir, exist_ok=True)
    vfp = _version_file(namespace, path, version)
    with open(fp, "rb") as src, open(vfp, "wb") as dst:
        dst.write(src.read())


def _trim_old_versions(namespace: str, path: str, meta: dict):
    """Keep only the last MAX_VERSIONS entries in history."""
    file_info = meta.get("files", {}).get(path)
    if not file_info:
        return
    history = file_info.get("history", [])
    while len(history) > MAX_VERSIONS:
        oldest = history.pop(0)
        vfp = _version_file(namespace, path, oldest["version"])
        try:
            os.remove(vfp)
        except FileNotFoundError:
            pass
    file_info["history"] = history


def _delete_all_versions(namespace: str, path: str):
    """Remove the entire __versions directory for a file."""
    vdir = _versions_dir(namespace, path)
    if not os.path.isdir(vdir):
        return
    for fname in os.listdir(vdir):
        try:
            os.remove(os.path.join(vdir, fname))
        except FileNotFoundError:
            pass
    try:
        os.rmdir(vdir)
    except OSError:
        pass


# Who computed a file's sha256: the registry, from the bytes it stored, or the uploader of a chunked file, whose
# stated hash the registry keeps without checking it. Records written before this was kept say "unknown".
SHA256_BY_REGISTRY = "registry"
SHA256_BY_UPLOADER = "uploader"


def _sha256_source(info: dict) -> str:
    return info.get("sha256_source") or "unknown"


def _guess_content_type(path: str) -> str:
    for ext, ct in CONTENT_TYPES.items():
        if path.endswith(ext):
            return ct
    return "application/octet-stream"


def _ensure_namespace_exists(namespace: str, caller_str: str):
    namespaces = _load_namespaces()
    if namespace not in namespaces:
        namespaces[namespace] = {
            "namespace": namespace,
            "created": ic.time(),
            "owner": caller_str,
            "description": "",
        }
        _save_namespaces(namespaces)


# ---------------------------------------------------------------------------
# Where a file may be written
# ---------------------------------------------------------------------------

# The registry keeps its own records under top-level names that start with "_" (_acl.json, _chunks/, …) and, inside
# a namespace, in _meta.json and the __versions folder.
NAMESPACE_META_FILE = "_meta.json"
VERSIONS_FOLDER = "__versions"


def _bad_segment(value: str) -> bool:
    return any(s in ("", ".", "..") for s in value.split("/"))


def _namespace_error(namespace: str) -> str | None:
    """Why ``namespace`` cannot hold files, or None."""
    if not isinstance(namespace, str) or not namespace:
        return "namespace is empty"
    if _bad_segment(namespace):
        return f"namespace '{namespace}' has an empty, '.' or '..' segment"
    if namespace.startswith("_"):
        return f"namespace '{namespace}' starts with '_', which the registry keeps for its own records"
    return None


def _path_error(path: str) -> str | None:
    """Why ``path`` cannot name a file inside a namespace, or None."""
    if not isinstance(path, str) or not path:
        return "path is empty"
    if _bad_segment(path):
        return f"path '{path}' has an empty, '.' or '..' segment"
    if path == NAMESPACE_META_FILE or path.split("/")[0] == VERSIONS_FOLDER:
        return f"path '{path}' is a name the registry keeps for itself"
    return None


def _overlap_error(namespace: str, path: str) -> str | None:
    """Why ``namespace``/``path`` would be a file of another namespace too, or None.

    A file is stored at ``<namespace>/<path>``, so ``ext/pkg`` + ``1.0.0/entry.py`` and ``ext/pkg/1.0.0`` +
    ``entry.py`` are the same file, though only one namespace's index would list it.
    """
    namespaces = _load_namespaces()
    place = f"{namespace}/{path}"
    for other in namespaces:
        if other != namespace and place.startswith(other + "/"):
            return f"'{place}' lies inside namespace '{other}'"
    if namespace in namespaces:
        return None
    for other in namespaces:
        if other.startswith(namespace + "/") and _load_meta(other).get("files"):
            return f"namespace '{namespace}' would contain namespace '{other}'"
    return None


def _read_target_error(namespace, path=None) -> str | None:
    """A JSON error when ``namespace`` (and ``path`` in it) cannot name something to read, or None: the names a write
    may use, so the registry's own records (``_acl.json``, ``_chunks``, a namespace's ``_meta.json`` and ``__versions``)
    and ``..`` segments are never read as files."""
    problem = _namespace_error(namespace) or (None if path is None else _path_error(path))
    return json.dumps({"error": problem}) if problem else None


def _namespace_of(location: str):
    """``(namespace, path)`` for an HTTP ``location``: the longest registered namespace it lies in, and the file's path
    inside it ("" for the namespace itself); None when it lies in none."""
    best = None
    for namespace in _load_namespaces():
        if (location == namespace or location.startswith(namespace + "/")) and len(namespace) > len(best or ""):
            best = namespace
    return None if best is None else (best, location[len(best) + 1:])


def _write_target_error(namespace, path) -> str | None:
    """A JSON error when a file may not be written or deleted at ``namespace``/``path``, or None."""
    problem = _namespace_error(namespace) or _path_error(path) or _overlap_error(namespace, path)
    return json.dumps({"error": problem}) if problem else None


# ---------------------------------------------------------------------------
# Access control
# ---------------------------------------------------------------------------

def _require_controller() -> str | None:
    if not ic.is_controller(ic.caller()):
        return json.dumps({"error": "Unauthorized: caller is not a controller"})
    return None


def _require_publisher(namespace: str) -> str | None:
    if ic.is_controller(ic.caller()):
        return None
    caller = ic.caller().to_str()
    if caller == ANONYMOUS_PRINCIPAL:
        return json.dumps({"error": f"Unauthorized: not a publisher for namespace '{namespace}'"})
    acl = _load_acl()
    ns_acl = acl.get(namespace, [])
    if caller in ns_acl:
        return None
    # `grant_publish {"namespace": "*"}`: a fleet publisher — the operator that
    # runs `realms files publish` against every ext/… codex/… branding namespace.
    # Controllers are the conductor and the multisig, which cannot upload.
    if caller in acl.get(WILDCARD_NAMESPACE, []):
        return None
    return json.dumps({"error": f"Unauthorized: not a publisher for namespace '{namespace}'"})


def _require_approver() -> str | None:
    """Controller or publisher on the ``_approvers`` namespace may set approvals."""
    if ic.is_controller(ic.caller()):
        return None
    caller = ic.caller().to_str()
    acl = _load_acl()
    if caller in acl.get(APPROVERS_NAMESPACE, []):
        return None
    return json.dumps({
        "error": (
            "Unauthorized: caller is not a controller or "
            f"publisher on '{APPROVERS_NAMESPACE}'"
        ),
    })


# ---------------------------------------------------------------------------
# Public query endpoints
# ---------------------------------------------------------------------------

@query
def list_namespaces() -> text:
    """Return JSON list of all namespaces with file counts and sizes."""
    namespaces = _load_namespaces()
    result = []
    for ns_name, ns_info in namespaces.items():
        meta = _load_meta(ns_name)
        files = meta.get("files", {})
        total_bytes = sum(f.get("size", 0) for f in files.values())
        result.append({
            "namespace": ns_name,
            "file_count": len(files),
            "total_bytes": total_bytes,
            "created": ns_info.get("created", 0),
            "owner": ns_info.get("owner", ""),
            "description": ns_info.get("description", ""),
        })
    result.sort(key=lambda x: x["namespace"])
    return json.dumps(result)


@query
def list_files(args: text) -> text:
    """Return JSON list of files in a namespace.

    Args (JSON): {"namespace": str}
    """
    params = json.loads(args)
    namespace = params["namespace"]
    refused = _read_target_error(namespace)
    if refused:
        return refused
    meta = _load_meta(namespace)
    files = meta.get("files", {})
    result = [
        {
            "path": path,
            "size": info.get("size", 0),
            "content_type": info.get("content_type", "application/octet-stream"),
            "sha256": info.get("sha256", ""),
            "sha256_source": _sha256_source(info),
            "updated": info.get("updated", 0),
            "current_version": info.get("current_version", 1),
        }
        for path, info in files.items()
    ]
    result.sort(key=lambda x: x["path"])
    return json.dumps(result)


@query
def get_file(args: text) -> text:
    """Return file content as base64 + metadata.

    Args (JSON): {"namespace": str, "path": str}
    Returns JSON: {"content_b64": str, "content_type": str, "size": int, "sha256": str, "sha256_source": str}
    """
    params = json.loads(args)
    namespace = params["namespace"]
    path = params["path"].lstrip("/")
    refused = _read_target_error(namespace, path)
    if refused:
        return refused
    fp = _file_path(namespace, path)
    try:
        with open(fp, "rb") as f:
            content = f.read()
    except FileNotFoundError:
        return json.dumps({"error": f"Not found: {namespace}/{path}"})

    meta = _load_meta(namespace)
    file_info = meta.get("files", {}).get(path, {})
    return json.dumps({
        "content_b64": base64.b64encode(content).decode("ascii"),
        "content_type": file_info.get("content_type") or _guess_content_type(path),
        "size": len(content),
        "sha256": file_info.get("sha256") or hashlib.sha256(content).hexdigest(),
        "sha256_source": _sha256_source(file_info) if file_info.get("sha256") else SHA256_BY_REGISTRY,
    })


# ---------------------------------------------------------------------------
# Chunked download — lets another canister pull a large file (e.g. a WASM)
# one slice at a time, staying under the ~2 MiB inter-canister message budget.
# The `_icc` variants take positional text args because Basilisk's Candid
# encoder treats a JSON dict string `{...}` as a record on cross-canister calls.
# ---------------------------------------------------------------------------

# Per-chunk read cap. Base64-encoding a slice in WASI Python is instruction
# heavy, so keep chunks small (128 KB) to stay well under the per-message budget.
_MAX_CHUNK_READ_BYTES = 128 * 1024


@query
def get_file_size(args: text) -> text:
    """Return the byte size of a stored file.

    Args (JSON): {"namespace": str, "path": str}
    Returns JSON: {"size": int, "content_type": str, "sha256": str, "sha256_source": str} | {"error": str}
    """
    params = json.loads(args)
    namespace = params["namespace"]
    path = params["path"].lstrip("/")
    refused = _read_target_error(namespace, path)
    if refused:
        return refused

    fp = _file_path(namespace, path)
    try:
        size = os.path.getsize(fp)
    except FileNotFoundError:
        return json.dumps({"error": f"Not found: {namespace}/{path}"})

    meta = _load_meta(namespace)
    file_info = meta.get("files", {}).get(path, {})
    return json.dumps({
        "size": size,
        "content_type": file_info.get("content_type") or _guess_content_type(path),
        "sha256": file_info.get("sha256", ""),
        "sha256_source": _sha256_source(file_info),
    })


@query
def get_file_chunk(args: text) -> text:
    """Return a slice of a stored file as base64.

    Args (JSON): {"namespace": str, "path": str, "offset": int, "length": int}
    Returns JSON: {"content_b64": str, "offset": int, "length": int,
                   "total_size": int, "eof": bool} | {"error": str}
    """
    params = json.loads(args)
    namespace = params["namespace"]
    path = params["path"].lstrip("/")
    offset = int(params.get("offset", 0))
    length = int(params.get("length", _MAX_CHUNK_READ_BYTES))
    if length <= 0 or length > _MAX_CHUNK_READ_BYTES:
        length = _MAX_CHUNK_READ_BYTES
    refused = _read_target_error(namespace, path)
    if refused:
        return refused

    fp = _file_path(namespace, path)
    try:
        size = os.path.getsize(fp)
    except FileNotFoundError:
        return json.dumps({"error": f"Not found: {namespace}/{path}"})

    if offset < 0 or offset > size:
        return json.dumps({"error": f"Offset {offset} out of range (size={size})"})

    with open(fp, "rb") as f:
        f.seek(offset)
        chunk = f.read(length)

    return json.dumps({
        "content_b64": base64.b64encode(chunk).decode("ascii"),
        "offset": offset,
        "length": len(chunk),
        "total_size": size,
        "eof": (offset + len(chunk)) >= size,
    })


@query
def get_file_size_icc(namespace: text, path: text) -> text:
    """Inter-canister variant of get_file_size (positional text args)."""
    return get_file_size(json.dumps({"namespace": namespace, "path": path}))


@update
def list_files_icc(namespace: text) -> text:
    """Inter-canister list_files. Update (not query) so Casals can call it
    from provision — IC inter-canister calls from updates are updates."""
    return list_files(json.dumps({"namespace": namespace}))


@query
def get_file_chunk_icc(namespace: text, path: text, offset: text, length: text) -> text:
    """Inter-canister variant of get_file_chunk.

    `offset` and `length` are decimal strings; pass "0"/"" for length to use
    the default chunk size.
    """
    try:
        off = int(offset) if offset else 0
        ln = int(length) if length else _MAX_CHUNK_READ_BYTES
    except (TypeError, ValueError):
        return json.dumps({"error": "offset and length must be integers"})
    return get_file_chunk(json.dumps({
        "namespace": namespace,
        "path": path,
        "offset": off,
        "length": ln,
    }))


# ---------------------------------------------------------------------------
# Package catalog — convention-aware queries over the storage above (issue #3).
#
# Extension and codex packages live in namespaces `ext/{id}/{version}` (and
# legacy `codex/{id}/{version}`), each with a `manifest.json` at its root.
# Realm backends and the GaaS installer resolve "install hello_world" through
# these queries before pulling bytes with list_files_icc / get_file_chunk_icc.
#
# There is no staging step in this registry — a stored file is live — so a
# version counts as a package once its manifest.json exists; a namespace still
# mid-upload is never resolved as `latest`.
# ---------------------------------------------------------------------------

NS_PREFIX_EXT = "ext/"
NS_PREFIX_CODEX = "codex/"


def _parse_semver(version_str: str) -> tuple:
    """'1.2.3' -> (1, 2, 3); anything unparsable sorts first."""
    try:
        return tuple(int(p) for p in version_str.split("."))
    except (ValueError, AttributeError):
        return (0, 0, 0)


def _read_manifest(namespace: str):
    """The parsed manifest.json of a namespace, or None if absent/invalid."""
    try:
        with open(_file_path(namespace, "manifest.json"), "r") as f:
            manifest = json.loads(f.read())
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return None
    return manifest if isinstance(manifest, dict) else None


def _package_versions(namespaces: dict, prefix: str) -> list:
    """Versions under `prefix` (e.g. "ext/voting/") whose manifest.json exists,
    sorted by semver ascending."""
    versions = []
    for ns_name in namespaces:
        if not ns_name.startswith(prefix):
            continue
        version = ns_name[len(prefix):]
        if not version or "/" in version:
            continue
        if _read_manifest(ns_name) is None:
            continue
        versions.append(version)
    versions.sort(key=_parse_semver)
    return versions


def _find_latest_version(namespaces: dict, prefix: str) -> str:
    versions = _package_versions(namespaces, prefix)
    return versions[-1] if versions else ""


def _split_package_namespace(ns_name: str, prefix: str):
    """"ext/voting/1.2.0" with prefix "ext/" -> ("voting", "1.2.0"); None otherwise."""
    if not ns_name.startswith(prefix):
        return None
    parts = ns_name[len(prefix):].split("/", 1)
    if len(parts) != 2 or not parts[0] or not parts[1] or "/" in parts[1]:
        return None
    return parts[0], parts[1]


@query
def list_extensions() -> text:
    """List every extension package with its versions.

    Returns JSON: [{"ext_id": str, "versions": [str], "latest": str,
                    "manifest": dict|null}, ...]
    `manifest` is the latest version's manifest.json.
    """
    namespaces = _load_namespaces()
    extensions = {}
    for ns_name in namespaces:
        split = _split_package_namespace(ns_name, NS_PREFIX_EXT)
        if split is None:
            continue
        ext_id, version = split
        if _read_manifest(ns_name) is None:
            continue
        extensions.setdefault(ext_id, {"ext_id": ext_id, "versions": []})
        extensions[ext_id]["versions"].append(version)

    result = []
    for ext_id, info in sorted(extensions.items()):
        info["versions"].sort(key=_parse_semver)
        latest = info["versions"][-1]
        info["latest"] = latest
        info["manifest"] = _read_manifest(f"{NS_PREFIX_EXT}{ext_id}/{latest}")
        result.append(info)
    return json.dumps(result)


@query
def list_codices() -> text:
    """List every codex package with its versions.

    Covers both namespace conventions:
      - `ext/{codex_id}/{version}` whose manifest declares "kind": "codex"
        (unified pipeline) — preferred;
      - `codex/{codex_id}/{version}` (legacy).

    Returns JSON: [{"codex_id": str, "versions": [str], "latest": str,
                    "namespace_prefix": "ext"|"codex"}, ...]
    `namespace_prefix` is that of the latest version — what clients should read.
    """
    namespaces = _load_namespaces()
    codices = {}
    for ns_name in namespaces:
        if ns_name.startswith(NS_PREFIX_CODEX):
            prefix, tag = NS_PREFIX_CODEX, "codex"
        elif ns_name.startswith(NS_PREFIX_EXT):
            prefix, tag = NS_PREFIX_EXT, "ext"
        else:
            continue
        split = _split_package_namespace(ns_name, prefix)
        if split is None:
            continue
        manifest = _read_manifest(ns_name)
        if manifest is None:
            continue
        if tag == "ext" and manifest.get("kind") != "codex":
            continue
        codex_id, version = split
        entry = codices.setdefault(
            codex_id, {"codex_id": codex_id, "versions": [], "_prefixes": {}}
        )
        entry["versions"].append(version)
        entry["_prefixes"][version] = tag

    result = []
    for codex_id, info in sorted(codices.items()):
        info["versions"].sort(key=_parse_semver)
        latest = info["versions"][-1]
        info["latest"] = latest
        info["namespace_prefix"] = info.pop("_prefixes")[latest]
        result.append(info)
    return json.dumps(result)


@query
def latest_version(args: text) -> text:
    """Resolve the latest version of an extension or codex.

    Args (JSON): {"category": "ext"|"codex", "item_id": str}
    Returns JSON: {"latest": str, "namespace": str} | {"error": str}
    """
    params = json.loads(args)
    category = params.get("category", "")
    item_id = params.get("item_id", "")
    if category == "ext":
        prefix = f"{NS_PREFIX_EXT}{item_id}/"
    elif category == "codex":
        prefix = f"{NS_PREFIX_CODEX}{item_id}/"
    else:
        return json.dumps({"error": f"Unknown category: {category}. Use 'ext' or 'codex'"})

    version = _find_latest_version(_load_namespaces(), prefix)
    if not version:
        return json.dumps({"error": f"No versions found for {category}/{item_id}"})
    return json.dumps({"latest": version, "namespace": f"{prefix}{version}"})


@query
def get_extension_manifest(args: text) -> text:
    """Return the manifest.json of one extension version.

    Args (JSON): {"ext_id": str, "version": str|null}
      version null/""/"latest" resolves to the highest version present.
    Returns JSON: manifest dict + {"_version": str, "_namespace": str} | {"error": str}
    """
    params = json.loads(args)
    ext_id = params.get("ext_id", "")
    version = params.get("version") or ""
    if str(version).strip().lower() == "latest":
        version = ""

    if not version:
        version = _find_latest_version(_load_namespaces(), f"{NS_PREFIX_EXT}{ext_id}/")
        if not version:
            return json.dumps({"error": f"No versions found for extension '{ext_id}'"})

    ns = f"{NS_PREFIX_EXT}{ext_id}/{version}"
    try:
        with open(_file_path(ns, "manifest.json"), "r") as f:
            manifest = json.loads(f.read())
    except (FileNotFoundError, OSError):
        return json.dumps({"error": f"manifest.json not found in {ns}"})
    except json.JSONDecodeError:
        return json.dumps({"error": f"Invalid JSON in manifest.json for {ns}"})
    if not isinstance(manifest, dict):
        return json.dumps({"error": f"manifest.json in {ns} is not an object"})
    manifest["_version"] = version
    manifest["_namespace"] = ns
    return json.dumps(manifest)


@query
def get_stats() -> text:
    """Return overall registry statistics."""
    namespaces = _load_namespaces()
    total_files = 0
    total_bytes = 0
    for ns_name in namespaces:
        meta = _load_meta(ns_name)
        files = meta.get("files", {})
        total_files += len(files)
        total_bytes += sum(f.get("size", 0) for f in files.values())
    return json.dumps({
        "namespaces": len(namespaces),
        "total_files": total_files,
        "total_bytes": total_bytes,
    })


@query
def list_file_versions(args: text) -> text:
    """Return version history for a specific file.

    Args (JSON): {"namespace": str, "path": str}
    Returns JSON: [{"version": int, "size": int, "sha256": str, "sha256_source": str, "content_type": str,
                    "updated": int, "is_current": bool}]
    """
    params = json.loads(args)
    namespace = params["namespace"]
    path = params["path"].lstrip("/")

    meta = _load_meta(namespace)
    file_info = meta.get("files", {}).get(path)
    if not file_info:
        return json.dumps({"error": f"Not found: {namespace}/{path}"})

    history = file_info.get("history", [])
    result = [
        {
            "version": h["version"],
            "size": h.get("size", 0),
            "sha256": h.get("sha256", ""),
            "sha256_source": _sha256_source(h),
            "content_type": h.get("content_type", ""),
            "updated": h.get("updated", 0),
            "is_current": False,
        }
        for h in history
    ]
    result.append({
        "version": file_info.get("current_version", 1),
        "size": file_info.get("size", 0),
        "sha256": file_info.get("sha256", ""),
        "sha256_source": _sha256_source(file_info),
        "content_type": file_info.get("content_type", ""),
        "updated": file_info.get("updated", 0),
        "is_current": True,
    })
    return json.dumps(result)


@query
def get_file_at_version(args: text) -> text:
    """Return file content at a specific version.

    Args (JSON): {"namespace": str, "path": str, "version": int}
    Returns JSON: {"content_b64": str, "content_type": str, "size": int, "sha256": str, "sha256_source": str,
                   "version": int}
    """
    params = json.loads(args)
    namespace = params["namespace"]
    path = params["path"].lstrip("/")
    version = int(params["version"])

    meta = _load_meta(namespace)
    file_info = meta.get("files", {}).get(path)
    if not file_info:
        return json.dumps({"error": f"Not found: {namespace}/{path}"})

    current_version = file_info.get("current_version", 1)

    if version == current_version:
        fp = _file_path(namespace, path)
    else:
        fp = _version_file(namespace, path, version)

    try:
        with open(fp, "rb") as f:
            content = f.read()
    except FileNotFoundError:
        return json.dumps({"error": f"Version {version} not found for {namespace}/{path}"})

    ct = file_info.get("content_type") or _guess_content_type(path)
    history = file_info.get("history", [])
    version_info = next((h for h in history if h["version"] == version), None)
    if version_info:
        ct = version_info.get("content_type", ct)

    return json.dumps({
        "content_b64": base64.b64encode(content).decode("ascii"),
        "content_type": ct,
        "size": len(content),
        "sha256": hashlib.sha256(content).hexdigest(),
        "sha256_source": SHA256_BY_REGISTRY,
        "version": version,
    })


@query
def get_acl() -> text:
    """Return the full publisher ACL: {namespace: [principal_str]}."""
    return json.dumps(_load_acl())


@query
def get_namespace_approval(args: text) -> text:
    """Return marketplace approval state for a namespace.

    Args (JSON): {"namespace": str}
    """
    try:
        params = json.loads(args)
    except json.JSONDecodeError as e:
        return json.dumps({"error": f"Invalid JSON: {e}"})

    namespace = (params.get("namespace") or "").strip()
    if not namespace:
        return json.dumps({"error": "namespace is required"})

    approvals = _load_approvals()
    return json.dumps(_approval_get_payload(namespace, approvals.get(namespace)))


@query
def get_namespace_approval_icc(namespace: text) -> text:
    """Inter-canister variant of get_namespace_approval (positional text arg)."""
    return get_namespace_approval(json.dumps({"namespace": namespace}))


# ---------------------------------------------------------------------------
# The package digest an approval names
# ---------------------------------------------------------------------------
#
# What a realm's install computes over the files it takes from a package namespace (realms-gos
# docs/architecture/trust-and-registry.md, "The package digest"), computed here over the bytes the registry holds: a
# hash an uploader stated is never used. tests/fixtures/package-digest-vectors.json is the same file in realms-gos and
# here, with the digests of four packages that both compute.

PACKAGE_DIGEST_HEADER = "realms-gos/package-digest 1\n"
# A realm takes at most these in one install and refuses a larger package (realms-gos api/extensions.py,
# INSTALL_FILES_MAX and INSTALL_BYTES_MAX); the registry refuses to hash one, before it reads it.
PACKAGE_FILES_MAX = 100
PACKAGE_BYTES_MAX = 8_000_000
_HASH_BLOCK = 1 << 20


def _package_takes(path: str, manifest: dict) -> bool:
    """Whether a realm's install takes the file ``path`` of a package whose manifest is ``manifest``: of a codex
    (``"kind": "codex"``), ``manifest.json`` and ``backend/hooks.py``; of an extension, ``manifest.json``,
    ``backend/entry.py`` when the manifest sets ``backend``, and every ``frontend/**`` file."""
    if path == "manifest.json":
        return True
    if manifest.get("kind") == "codex":
        return path == "backend/hooks.py"
    return path.startswith("frontend/") or (path == "backend/entry.py" and bool(manifest.get("backend")))


def _package_digest(namespace: str) -> Tuple[str | None, str | None]:
    """``(digest, None)``: ``sha256:`` and the SHA-256 of the text a realm hashes, ``PACKAGE_DIGEST_HEADER`` then a
    line per file it takes, its path, a tab and the hex SHA-256 of the bytes held, in the order of the paths' UTF-8
    bytes. ``(None, why)`` for a namespace that is no package a realm would install."""
    files = _load_meta(namespace).get("files", {})
    if "manifest.json" not in files:
        return None, f"{namespace} holds no manifest.json, so no package"
    try:
        with open(_file_path(namespace, "manifest.json"), "rb") as f:
            manifest = json.loads(f.read(PACKAGE_BYTES_MAX + 1))
    except (OSError, ValueError, RecursionError):
        return None, f"{namespace}/manifest.json is not JSON"
    if not isinstance(manifest, dict):
        return None, f"{namespace}/manifest.json is not a record"
    try:
        taken = sorted((p for p in files if _package_takes(p, manifest)), key=lambda p: p.encode("utf-8"))
    except UnicodeEncodeError:
        return None, f"{namespace} holds a path that is not text"
    if len(taken) > PACKAGE_FILES_MAX:
        return None, (f"{namespace} holds {len(taken)} files a realm would install, more than the {PACKAGE_FILES_MAX} "
                      "it takes in one install")
    try:
        size = sum(os.path.getsize(_file_path(namespace, p)) for p in taken)
    except OSError:
        return None, f"{namespace} lists a file it does not hold"
    if size > PACKAGE_BYTES_MAX:
        return None, (f"{namespace} holds {size} bytes a realm would install, more than the {PACKAGE_BYTES_MAX} it "
                      "takes in one install")
    lines = []
    for p in taken:
        h = hashlib.sha256()
        with open(_file_path(namespace, p), "rb") as f:
            for block in iter(lambda: f.read(_HASH_BLOCK), b""):
                h.update(block)
        lines.append(f"{p}\t{h.hexdigest()}\n")
    return "sha256:" + hashlib.sha256((PACKAGE_DIGEST_HEADER + "".join(lines)).encode("utf-8")).hexdigest(), None


def _approval_digest_error(namespace: str, status: str, named: str, by_controller: bool):
    """``(digest, error)`` for a decision on ``namespace``: the digest the record keeps (the namespace's, computed now;
    None for a namespace that is no package), or why the decision is refused. An approval from an approver that is not
    a controller names the digest the reviewer saw (``named``); a controller may leave it out. A digest that is named
    must be the namespace's."""
    computed, why = _package_digest(namespace)
    if named and not (named.startswith("sha256:") and len(named) == 71
                      and all(ch in "0123456789abcdef" for ch in named[7:])):
        return None, "digest must be sha256: and 64 lowercase hex digits"
    if status != "approved":
        return computed, None
    if not named and not by_controller:
        return None, ("an approval names the package digest the reviewer saw (digest: sha256:...), which the registry "
                      "checks against the files it holds")
    if named and computed is None:
        return None, f"no package digest to check: {why}"
    if named and named != computed:
        return None, f"the files changed since the review: reviewed {named}, now {computed}"
    return computed, None


# ---------------------------------------------------------------------------
# Authenticated update endpoints
# ---------------------------------------------------------------------------

@update
def store_file(args: text) -> text:
    """Store a file. Caller must be a controller or namespace publisher.

    Args (JSON): {
        "namespace": str,
        "path": str,
        "content_b64": str,        (base64-encoded file content)
        "content_type": str        (optional, inferred from extension if absent)
    }
    """
    params = json.loads(args)
    namespace = params["namespace"]
    path = params["path"].lstrip("/")
    content_b64 = params["content_b64"]
    content_type = params.get("content_type") or _guess_content_type(path)

    err = _write_target_error(namespace, path) or _require_publisher(namespace)
    if err:
        return err

    try:
        content = base64.b64decode(content_b64)
    except Exception as e:
        return json.dumps({"error": f"Invalid base64: {e}"})

    caller_str = ic.caller().to_str()
    _ensure_namespace_exists(namespace, caller_str)

    meta = _load_meta(namespace)
    old_info = meta.get("files", {}).get(path)

    _archive_current_version(namespace, path, meta)

    fp = _file_path(namespace, path)
    os.makedirs(os.path.dirname(fp), exist_ok=True)
    with open(fp, "wb") as f:
        f.write(content)

    sha256 = hashlib.sha256(content).hexdigest()
    now = ic.time()
    prev_version = old_info.get("current_version", 0) if old_info else 0
    new_version = prev_version + 1

    history = (old_info.get("history", []) if old_info else [])[:]
    if old_info:
        history.append({
            "version": prev_version,
            "size": old_info.get("size", 0),
            "sha256": old_info.get("sha256", ""),
            "sha256_source": _sha256_source(old_info),
            "content_type": old_info.get("content_type", ""),
            "updated": old_info.get("updated", 0),
        })

    meta.setdefault("files", {})[path] = {
        "size": len(content),
        "content_type": content_type,
        "sha256": sha256,
        "sha256_source": SHA256_BY_REGISTRY,
        "updated": now,
        "current_version": new_version,
        "history": history,
    }
    _trim_old_versions(namespace, path, meta)
    _save_meta(namespace, meta)

    return json.dumps({
        "ok": True,
        "namespace": namespace,
        "path": path,
        "size": len(content),
        "sha256": sha256,
        "sha256_source": SHA256_BY_REGISTRY,
        "version": new_version,
    })


@update
def delete_file(args: text) -> text:
    """Delete a file. Caller must be a controller or namespace publisher.

    Args (JSON): {"namespace": str, "path": str}
    """
    params = json.loads(args)
    namespace = params["namespace"]
    path = params["path"].lstrip("/")

    err = _write_target_error(namespace, path) or _require_publisher(namespace)
    if err:
        return err

    fp = _file_path(namespace, path)
    try:
        os.remove(fp)
    except FileNotFoundError:
        return json.dumps({"error": f"Not found: {namespace}/{path}"})

    _delete_all_versions(namespace, path)

    meta = _load_meta(namespace)
    meta.get("files", {}).pop(path, None)
    _save_meta(namespace, meta)

    return json.dumps({"ok": True, "namespace": namespace, "path": path})


@update
def update_namespace(args: text) -> text:
    """Update namespace description. Controller only.

    Args (JSON): {"namespace": str, "description": str}
    """
    err = _require_controller()
    if err:
        return err

    params = json.loads(args)
    namespace = params["namespace"]
    description = params.get("description", "")

    namespaces = _load_namespaces()
    if namespace not in namespaces:
        return json.dumps({"error": f"Namespace '{namespace}' not found"})

    namespaces[namespace]["description"] = description
    _save_namespaces(namespaces)

    return json.dumps({"ok": True, "namespace": namespace})


@update
def delete_namespace(args: text) -> text:
    """Delete a namespace and all its files. Controller only.

    Args (JSON): {"namespace": str}
    """
    err = _require_controller()
    if err:
        return err

    params = json.loads(args)
    namespace = params["namespace"]

    namespaces = _load_namespaces()
    if namespace not in namespaces:
        return json.dumps({"error": f"Namespace '{namespace}' not found"})

    meta = _load_meta(namespace)
    for path in list(meta.get("files", {}).keys()):
        _delete_all_versions(namespace, path)
        fp = _file_path(namespace, path)
        try:
            os.remove(fp)
        except FileNotFoundError:
            pass

    try:
        os.remove(_meta_path(namespace))
    except FileNotFoundError:
        pass
    _end_approval(namespace)  # a namespace made later under this name starts unapproved

    del namespaces[namespace]
    _save_namespaces(namespaces)

    acl = _load_acl()
    acl.pop(namespace, None)
    _save_acl(acl)

    return json.dumps({"ok": True, "namespace": namespace})


def _delegated_grant_error(namespace: str, principal: str) -> str | None:
    """Why a granter may not give `principal` publish on `namespace`, or None.

    A granter only hands out `<kind>/<id>[/<sub>]/<version>` namespaces, and
    only to a principal that already publishes everything under
    `<kind>/<id>/`: otherwise a newcomer could add a "latest" version to a
    package someone else owns.
    """
    parts = namespace.split("/")
    if (
        len(parts) not in (3, 4)
        or parts[0] not in DELEGABLE_KINDS
        or not all(_is_id_segment(p) for p in parts[1:-1])
        or not _is_semver(parts[-1])
    ):
        return (
            "granters may only grant <kind>/<id>/<version> namespaces "
            f"(kind one of {', '.join(DELEGABLE_KINDS)}, semver version)"
        )
    if not principal or principal == ANONYMOUS_PRINCIPAL:
        return "principal is required"
    # A codex is listed from `ext/<id>` and from `codex/<id>` alike (list_codices), so the two are one package.
    kinds = PACKAGE_KINDS if parts[0] in PACKAGE_KINDS else (parts[0],)
    roots = [f"{kind}/{parts[1]}" for kind in kinds]
    acl = _load_acl()
    for existing in set(_load_namespaces()) | set(acl):
        for root in roots:
            if (existing == root or existing.startswith(root + "/")) and principal not in acl.get(existing, []):
                return f"'{root}' is already published by someone else"
    return None


@update
def grant_publish(args: text) -> text:
    """Grant publish access to a principal for a namespace.

    Controllers may grant anything. A principal on ``_granters`` may grant
    one package version namespace at a time (see _delegated_grant_error).

    Args (JSON): {"namespace": str, "principal": str}; namespace "*" grants
    every namespace (fleet publisher).
    """
    params = json.loads(args)
    namespace = params["namespace"]
    principal = params["principal"]

    if not ic.is_controller(ic.caller()):
        if ic.caller().to_str() not in _load_acl().get(GRANTERS_NAMESPACE, []):
            return json.dumps({"error": "Unauthorized: caller is not a controller or a granter"})
        err = _delegated_grant_error(namespace, principal)
        if err:
            return json.dumps({"error": f"Unauthorized: {err}"})

    acl = _load_acl()
    ns_acl = acl.setdefault(namespace, [])
    if principal not in ns_acl:
        ns_acl.append(principal)
        _save_acl(acl)

    return json.dumps({"ok": True, "namespace": namespace, "principal": principal})


@update
def set_namespace_approval(args: text) -> text:
    """Record a marketplace approval decision bound to current file hashes and to the package digest of the files.

    Args (JSON): {"namespace": str, "status": "approved"|"rejected", "notes": str, "digest": "sha256:<hex>"}
    Caller must be a controller or a publisher on ``_approvers``. An approval from an approver that is not a controller
    names the package digest the reviewer saw, and is refused unless it is the digest of the files held now; a
    controller may leave it out (_approval_digest_error). The record keeps the digest computed here, and
    ``get_namespace_approval`` returns it: a realm installs only a package whose digest it is.
    """
    err = _require_approver()
    if err:
        return err

    try:
        params = json.loads(args)
    except json.JSONDecodeError as e:
        return json.dumps({"error": f"Invalid JSON: {e}"})

    namespace = (params.get("namespace") or "").strip()
    if not namespace:
        return json.dumps({"error": "namespace is required"})

    status = (params.get("status") or "").strip().lower()
    if status not in VALID_APPROVAL_STATUSES:
        return json.dumps({
            "error": f"status must be one of: {', '.join(sorted(VALID_APPROVAL_STATUSES))}",
        })

    file_hashes = _current_file_hashes(namespace)
    if not file_hashes:
        return json.dumps({"error": f"Namespace '{namespace}' has no files"})

    # Computed and stored in this one message: nothing can write the files in between
    digest, refused = _approval_digest_error(namespace, status, str(params.get("digest") or "").strip(),
                                             bool(ic.is_controller(ic.caller())))
    if refused:
        return json.dumps({"error": refused})

    notes = params.get("notes") or ""
    caller_str = ic.caller().to_str()
    now = ic.time()

    approvals = _load_approvals()
    approvals[namespace] = {
        "status": status,
        "notes": notes,
        "approver": caller_str,
        "approved_at": now,
        "file_hashes": file_hashes,
        "file_versions": _current_file_versions(namespace),
        "digest": digest or "",
    }
    _save_approvals(approvals)

    return json.dumps({
        "ok": True,
        "namespace": namespace,
        "file_count": len(file_hashes),
        "status": status,
        "digest": digest or "",
    })


@update
def revoke_publish(args: text) -> text:
    """Revoke publish access from a principal for a namespace. Controller only.

    Args (JSON): {"namespace": str, "principal": str}
    """
    err = _require_controller()
    if err:
        return err

    params = json.loads(args)
    namespace = params["namespace"]
    principal = params["principal"]

    acl = _load_acl()
    ns_acl = acl.get(namespace, [])
    if principal in ns_acl:
        ns_acl.remove(principal)
        _save_acl(acl)

    return json.dumps({"ok": True, "namespace": namespace, "principal": principal})


# ---------------------------------------------------------------------------
# Chunked upload — for files > 1 MB (e.g. WASMs)
# ---------------------------------------------------------------------------

def _staging_key(namespace: str, path: str) -> str:
    """One name per (namespace, path), without "/": a staging file sits directly in _chunks, and two different
    uploads never share one."""
    return hashlib.sha256(json.dumps([namespace, path]).encode("utf-8")).hexdigest()


def _chunk_file_path(namespace: str, path: str, chunk_index: int) -> str:
    return os.path.join(CHUNKS_DIR, f"{_staging_key(namespace, path)}_{chunk_index:04d}")


def _assembly_path(namespace: str, path: str) -> str:
    return os.path.join(CHUNKS_DIR, f"{_staging_key(namespace, path)}__assembly")


def _move_file(src: str, dst: str) -> None:
    """Move src to dst. Prefer a metadata-only rename; fall back to a streamed
    copy if the WASI runtime lacks os.replace/os.rename (some builds do)."""
    if os.path.exists(dst):
        os.remove(dst)
    try:
        os.rename(src, dst)
        return
    except (AttributeError, OSError):
        pass
    with open(src, "rb") as r, open(dst, "wb") as w:
        while True:
            buf = r.read(1024 * 1024)
            if not buf:
                break
            w.write(buf)
    os.remove(src)


# In-memory state for chunked uploads in progress, keyed by _staging_key(namespace, path).
# This lives in the canister's Wasm heap, which persists between messages within
# a single canister version — so we assemble the file incrementally as chunks
# arrive, instead of re-reading the whole (potentially multi-MB) blob in one
# finalize message. The heap is cleared only on upgrade; if that happens
# mid-upload, the client re-uploads from chunk 0 (which resets the state below).
#
# NOTE: for a chunked upload the registry does NOT compute a SHA-256 over the
# content: hashing ~1 MB in one message exceeds the IC's single-message
# instruction limit under WASI CPython. The sha256 it keeps is the one the
# uploader states, unchecked, and replies mark it with sha256_source "uploader".
# A consumer that needs a hash it can trust computes it over the bytes it read
# (Casals checks the installed WASM's `module_hash`; a realm hashes the code it
# fetched). An approval does not rest on that hash: any write or delete of a
# file in the namespace, and deleting the namespace, marks its approval record
# ended, and only a new set_namespace_approval gives it back.
_active_uploads = {}


@update
def store_file_chunk(args: text) -> text:
    """Upload one chunk of a large file, assembling it incrementally.

    Chunks are expected in order (0, 1, 2, …); out-of-order chunks are staged on
    disk and folded in once the gap is filled. The assembled file advances with
    each in-order chunk, so finalize stays a cheap metadata-only operation.

    Args (JSON): {
        "namespace": str,
        "path": str,
        "chunk_index": int,
        "total_chunks": int,
        "data_b64": str,
        "content_type": str   (optional)
    }
    """
    params = json.loads(args)
    namespace = params["namespace"]
    path = params["path"].lstrip("/")
    chunk_index = int(params["chunk_index"])
    total_chunks = int(params["total_chunks"])
    data_b64 = params["data_b64"]
    content_type = params.get("content_type") or _guess_content_type(path)

    err = _write_target_error(namespace, path) or _require_publisher(namespace)
    if err:
        return err

    try:
        data = base64.b64decode(data_b64)
    except Exception as e:
        return json.dumps({"error": f"Invalid base64: {e}"})

    _ensure_dirs()
    key = _staging_key(namespace, path)
    assembly = _assembly_path(namespace, path)
    st = _active_uploads.get(key)

    # (Re)start the streaming assembly on chunk 0, or if heap state was lost.
    if chunk_index == 0 or st is None:
        open(assembly, "wb").close()  # truncate any prior partial assembly
        st = {
            "next": 0,
            "total": total_chunks,
            "content_type": content_type,
            "size": 0,
            "staged": set(),
        }
        _active_uploads[key] = st

    st["total"] = total_chunks

    if chunk_index == st["next"]:
        with open(assembly, "ab") as out:
            out.write(data)
        st["size"] += len(data)
        st["next"] += 1
        # Fold in any contiguous out-of-order chunks staged earlier.
        while st["next"] in st["staged"]:
            sfp = _chunk_file_path(namespace, path, st["next"])
            with open(sfp, "rb") as cf:
                buf = cf.read()
            with open(assembly, "ab") as out:
                out.write(buf)
            st["size"] += len(buf)
            os.remove(sfp)
            st["staged"].discard(st["next"])
            st["next"] += 1
    elif chunk_index > st["next"]:
        # Arrived early — stage on disk until the preceding chunks land.
        with open(_chunk_file_path(namespace, path, chunk_index), "wb") as f:
            f.write(data)
        st["staged"].add(chunk_index)
    # chunk_index < next => duplicate/replay; already assembled, ignore.

    return json.dumps({
        "ok": True,
        "chunk_index": chunk_index,
        "uploaded": st["next"],
        "total_chunks": total_chunks,
    })


@update
def finalize_chunked_file(args: text) -> text:
    """Finalize a streamed upload: promote the assembled file and record metadata.

    The file was assembled incrementally by store_file_chunk, so this is a cheap
    metadata operation (no full-file copy or hashing). The optional `sha256` is
    stored as supplied by the uploader, marked sha256_source "uploader" (see the
    note above store_file_chunk).

    Args (JSON): {"namespace": str, "path": str, "sha256": str (optional)}
    """
    params = json.loads(args)
    namespace = params["namespace"]
    path = params["path"].lstrip("/")

    err = _write_target_error(namespace, path) or _require_publisher(namespace)
    if err:
        return err

    key = _staging_key(namespace, path)
    st = _active_uploads.get(key)
    if st is None:
        return json.dumps({
            "error": f"No active upload for {namespace}/{path} "
                     f"(state lost — re-upload from chunk 0)"
        })
    if st["next"] != st["total"]:
        return json.dumps({
            "error": f"Incomplete upload: assembled {st['next']} of {st['total']} chunks"
        })

    assembly = _assembly_path(namespace, path)
    if not os.path.exists(assembly):
        _active_uploads.pop(key, None)
        return json.dumps({"error": f"Assembly file missing for {namespace}/{path}"})

    caller_str = ic.caller().to_str()
    _ensure_namespace_exists(namespace, caller_str)

    meta = _load_meta(namespace)
    old_info = meta.get("files", {}).get(path)

    _archive_current_version(namespace, path, meta)

    fp = _file_path(namespace, path)
    os.makedirs(os.path.dirname(fp), exist_ok=True)
    _move_file(assembly, fp)  # move, not copy where possible — avoids re-reading

    sha256 = (params.get("sha256") or "").strip().lower()
    total_size = st["size"]
    content_type = st["content_type"] or _guess_content_type(path)
    _active_uploads.pop(key, None)

    now = ic.time()
    prev_version = old_info.get("current_version", 0) if old_info else 0
    new_version = prev_version + 1

    history = (old_info.get("history", []) if old_info else [])[:]
    if old_info:
        history.append({
            "version": prev_version,
            "size": old_info.get("size", 0),
            "sha256": old_info.get("sha256", ""),
            "sha256_source": _sha256_source(old_info),
            "content_type": old_info.get("content_type", ""),
            "updated": old_info.get("updated", 0),
        })

    meta.setdefault("files", {})[path] = {
        "size": total_size,
        "content_type": content_type,
        "sha256": sha256,
        "sha256_source": SHA256_BY_UPLOADER,
        "updated": now,
        "current_version": new_version,
        "history": history,
    }
    _trim_old_versions(namespace, path, meta)
    _save_meta(namespace, meta)

    return json.dumps({
        "ok": True,
        "namespace": namespace,
        "path": path,
        "size": total_size,
        "sha256": sha256,
        "sha256_source": SHA256_BY_UPLOADER,
        "version": new_version,
    })


# ---------------------------------------------------------------------------
# HTTP endpoint — serve files with CORS headers
# GET /{namespace}/{path}  →  returns file content
# GET /                    →  returns namespaces JSON
# ---------------------------------------------------------------------------

def _http_response(status: int, body: bytes, content_type: str, extra_headers=None) -> dict:
    headers = [
        ("Access-Control-Allow-Origin", "*"),
        ("Access-Control-Allow-Methods", "GET, OPTIONS"),
        ("Access-Control-Allow-Headers", "Content-Type"),
        ("Content-Type", content_type),
        ("Content-Length", str(len(body))),
    ]
    if extra_headers:
        headers.extend(extra_headers)
    return {
        "status_code": status,
        "headers": headers,
        "body": body,
        "streaming_strategy": None,
        "upgrade": None,
    }


def _handle_http(req: dict) -> dict:
    """Shared logic for http_request and http_request_update."""
    method = req["method"].upper()
    url = req["url"]
    path = url.split("?")[0].lstrip("/")

    if method == "OPTIONS":
        return _http_response(204, b"", "text/plain")

    if not path:
        body = list_namespaces().encode("utf-8")
        return _http_response(200, body, "application/json")

    # Catalog routes the realm package manager fetches. These are not files.
    if path == "api/extensions":
        body = list_extensions().encode("utf-8")
        return _http_response(200, body, "application/json")
    if path == "api/codices":
        body = list_codices().encode("utf-8")
        return _http_response(200, body, "application/json")

    found = _namespace_of(path.rstrip("/"))
    refused = (json.dumps({"error": f"Not found: {path}"}) if found is None
               else _read_target_error(found[0], found[1] or None))
    if refused:
        return _http_response(404, refused.encode(), "application/json")

    namespace, file_path = found

    if not file_path:
        body = list_files(json.dumps({"namespace": namespace})).encode("utf-8")
        return _http_response(200, body, "application/json")

    fp = _file_path(namespace, file_path)
    try:
        with open(fp, "rb") as f:
            content = f.read()
    except FileNotFoundError:
        body = json.dumps({"error": f"Not found: {namespace}/{file_path}"}).encode()
        return _http_response(404, body, "application/json")

    meta = _load_meta(namespace)
    file_info = meta.get("files", {}).get(file_path, {})
    content_type = file_info.get("content_type") or _guess_content_type(file_path)

    return _http_response(200, content, content_type, [
        ("Cache-Control", "public, max-age=3600"),
    ])


@query
def http_request(req: HttpRequest) -> HttpResponseIncoming:
    """Signal the gateway to upgrade to an update call for certified responses."""
    return {
        "status_code": 200,
        "headers": [],
        "body": b"",
        "streaming_strategy": None,
        "upgrade": True,
    }


@update
def http_request_update(req: HttpRequest) -> HttpResponseIncoming:
    """Serve files over HTTP with CORS. Runs as update so response is certified."""
    return _handle_http(req)
