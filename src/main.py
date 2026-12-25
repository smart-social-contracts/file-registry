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
    Duration,
    ic,
    nat16,
    Opt,
    post_upgrade,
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


# _namespaces.json and _acl.json, as this canister version last read or wrote them, by path: every call reads them,
# several times, and parsing them grows with the number of namespaces, so each is parsed once a canister version (an
# upgrade empties the heap) and kept as it is written. Only _save_namespaces and _save_acl write them. A caller gets a
# copy it may change; a change counts once it is saved.
_shared_records = {}


def _shared_record(path: str) -> dict:
    if path not in _shared_records:
        try:
            with open(path, "r") as f:
                value = json.loads(f.read())
        except (FileNotFoundError, json.JSONDecodeError):
            value = {}
        _shared_records[path] = value if isinstance(value, dict) else {}
    return _shared_records[path]


def _keep_shared_record(path: str, value: dict) -> None:
    _ensure_dirs()
    with open(path, "w") as f:
        f.write(json.dumps(value))
    _shared_records[path] = _copy_record(value)


def _copy_record(value: dict) -> dict:
    """A copy of a namespaces or ACL record one level deep: entries are dicts or lists of scalars."""
    return {k: dict(v) if isinstance(v, dict) else list(v) if isinstance(v, list) else v for k, v in value.items()}


def _load_namespaces() -> dict:
    return _copy_record(_shared_record(NAMESPACES_FILE))


def _namespaces_read() -> dict:
    """The namespaces record itself, for a caller that only reads it: it must not be changed (_load_namespaces gives
    a copy to change and save)."""
    return _shared_record(NAMESPACES_FILE)


def _save_namespaces(ns: dict):
    _keep_shared_record(NAMESPACES_FILE, ns)


def _load_acl() -> dict:
    return _copy_record(_shared_record(ACL_FILE))


def _acl_read() -> dict:
    """The ACL record itself, for a caller that only reads it: it must not be changed (_load_acl gives a copy)."""
    return _shared_record(ACL_FILE)


def _save_acl(acl: dict):
    _keep_shared_record(ACL_FILE, acl)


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
    changes = {}
    while len(history) > MAX_VERSIONS:
        oldest = history.pop(0)
        vfp = _version_file(namespace, path, oldest["version"])
        try:
            os.remove(vfp)
        except FileNotFoundError:
            pass
        writer = _writer(oldest, namespace)
        changes[writer] = changes.get(writer, 0) - int(oldest.get("size", 0) or 0)
    file_info["history"] = history
    _add_publisher_bytes(changes)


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


# Who computed a file's sha256: the registry, from the bytes it received, or (a chunked file stored before the registry
# hashed chunks as they arrive) the uploader, whose stated hash was kept without checking it. Records written before
# this was kept say "unknown".
SHA256_BY_REGISTRY = "registry"
SHA256_BY_UPLOADER = "uploader"

# What one message hashes at most. The registry's SHA-256 is the one basilisk 0.14.2 gives a canister, in pure Python
# (its CPython template has no C hashlib): about 85,000 instructions a byte, so 256 KiB takes about 22 B of the 40 B
# one update may use, with room for the rest of the message. So store_file takes a file of at most this, a chunk is
# at most this, and the registry hashes a chunked file a chunk at a time as it arrives (store_file_chunk).
HASH_BYTES_PER_MESSAGE = 256 * 1024
# What the hash is fed at a time: the pure-Python update copies what it holds once per 64-byte block.
_HASH_PIECE = 4096


def _sha256_source(info: dict) -> str:
    return info.get("sha256_source") or "unknown"


def _hash_feed(h, data: bytes) -> None:
    for i in range(0, len(data), _HASH_PIECE):
        h.update(data[i:i + _HASH_PIECE])


def _sha256_hex(data: bytes) -> str:
    h = hashlib.sha256()
    _hash_feed(h, data)
    return h.hexdigest()


def _registry_sha256(info: dict) -> str:
    """The sha256 the registry computed of a file or kept copy, or "" when it has none of its own."""
    kept = str(info.get("sha256") or "")
    computed = _sha256_source(info) == SHA256_BY_REGISTRY
    return kept if computed and len(kept) == 64 and all(c in "0123456789abcdef" for c in kept) else ""


def _too_large_to_hash(what: str, size: int, how: str):
    """A refusal for data of ``size`` bytes when that is more than one message hashes; else None."""
    if size <= HASH_BYTES_PER_MESSAGE:
        return None
    return json.dumps({"error": f"{what} of {size:,} bytes is more than the {HASH_BYTES_PER_MESSAGE:,} bytes the "
                                f"registry hashes in one message: {how}"})


def _b64_size(data_b64: str) -> int:
    """The bytes base64 text decodes to, as near as its length tells, before it is decoded."""
    return len(data_b64) // 4 * 3 - data_b64[-2:].count("=")


def _guess_content_type(path: str) -> str:
    for ext, ct in CONTENT_TYPES.items():
        if path.endswith(ext):
            return ct
    return "application/octet-stream"


# ---------------------------------------------------------------------------
# Quotas
# ---------------------------------------------------------------------------
#
# A namespace holds at most so many files and bytes (its current files and the old copies kept in __versions), for
# everyone but a controller. A package namespace takes what a realm installs at most (INSTALL_FILES_MAX and
# INSTALL_BYTES_MAX in realms-gos; our largest package has 58 files and 0.6 MB); any other (a built frontend, a wasm,
# a release's list, branding) takes what a built frontend needs with room (ours: 122 files, 5.5 MB). A publisher
# who is neither a controller nor holds "*" creates at most so many namespaces and has at most so many bytes written
# by them, which a controller may raise for one principal (set_publisher_limit). What is stored already stays
# readable and is never removed: a namespace over a cap takes no write that keeps it over, and takes any delete.

# What a realm installs from one package at most (realms-gos api/extensions.py, INSTALL_FILES_MAX and
# INSTALL_BYTES_MAX), used twice: as what a package namespace may hold (_namespace_caps), and as the largest package
# the registry gives a digest; it refuses to hash a larger one, before it reads it (_package_digest).
PACKAGE_FILES_MAX, PACKAGE_BYTES_MAX = 100, 8_000_000
OTHER_FILES_MAX, OTHER_BYTES_MAX = 2_000, 50_000_000
PUBLISHER_NAMESPACES_MAX, PUBLISHER_BYTES_MAX = 200, 100_000_000
CHUNK_WINDOW = 8  # how far ahead of the next expected chunk one may arrive; our uploaders send them in order
# Chunked uploads one uploader may have in progress (not a controller): our widest uploader runs 8 in parallel.
UPLOADS_IN_PROGRESS_MAX = 32
STAGING_MAX_AGE = 24 * 3600 * 1_000_000_000  # ns: a chunked upload not finished in a day is removed
INDEX_BATCH = 10  # namespaces indexed per timer tick after an upgrade
# What a name and the text kept with a file may be, written now (our longest path is 70 bytes in 6 parts, our longest
# namespace 42 bytes in 4 parts), and what a namespace's index (_meta.json, its files and kept copies, which the
# byte caps above do not count) may grow to: ours are at most 43 KB.
PATH_BYTES_MAX, PATH_PARTS_MAX = 512, 32
NAMESPACE_BYTES_MAX, NAMESPACE_PARTS_MAX = 128, 8
PART_BYTES_MAX = 255  # one part of a path or namespace: what a file system takes as a name
CONTENT_TYPE_MAX = 255
NOTES_MAX = 4096
PACKAGE_INDEX_BYTES_MAX, OTHER_INDEX_BYTES_MAX = 256 * 1024, 1024 * 1024
# A package's manifest.json, written now (ours are at most 9,702 bytes), and one page of a catalogue listing as JSON.
MANIFEST_BYTES_MAX = 64 * 1024
LISTING_BYTES_MAX = 512 * 1024
# What one reply carries of a file, under the 2 MiB a reply may be: an HTTP body, and get_file's content in base64.
HTTP_BODY_MAX = 2_000_000
GET_FILE_MAX = 1_500_000


def _too_large_to_return(where: str, size: int, cap: int, what: str) -> str:
    return json.dumps({"error": f"{where} is {size:,} bytes, more than {what} carries ({cap:,}): read it in pieces "
                                "with get_file_chunk"})
_INDEX_ENTRY_BYTES = 300  # an index entry's fields besides its path and content type, as JSON, at most


def _registry_file(name: str) -> str:
    return os.path.join(REGISTRY_DIR, name)


def _load_json(path: str, default):
    try:
        with open(path, "r") as f:
            return json.loads(f.read())
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def _utf8_bytes(text: str) -> int:
    """The bytes ``text`` takes in UTF-8. Byte bounds are counted so: the canister's json writes non-ASCII as it is,
    not as \\u escapes, so the length of its JSON text is a count of characters."""
    return len(text.encode("utf-8", "surrogatepass"))


def _json_bytes(value) -> int:
    """The bytes of ``value``'s JSON text, as this Python writes it, in UTF-8."""
    return _utf8_bytes(json.dumps(value))


_HEX = frozenset("0123456789abcdefABCDEF")


def _unit(text, i):
    """The UTF-16 code unit of a ``\\uXXXX`` escape at ``text[i]``, or None."""
    digits = text[i + 2:i + 6]
    return int(digits, 16) if text.startswith("\\u", i) and len(digits) == 4 and set(digits) <= _HEX else None


def _paired(text):
    """JSON text with each escaped surrogate pair written as the character it stands for and each lone escaped
    surrogate as U+FFFD. Any other escape, an escaped backslash among them, is passed over whole. (Casals' ``paired``,
    src/model.py: the canister's json decodes an escaped pair into two surrogate code points, not into one character,
    and a str holding one cannot be kept, written or sent.)"""
    out, start, i = [], 0, text.find("\\")
    while i >= 0:
        unit = _unit(text, i)
        if unit is not None and 0xD800 <= unit <= 0xDFFF:
            low = _unit(text, i + 6) if unit <= 0xDBFF else None
            if low is not None and 0xDC00 <= low <= 0xDFFF:
                out += [text[start:i], chr(0x10000 + ((unit - 0xD800) << 10) + low - 0xDC00)]
                start = i + 12
            else:
                out += [text[start:i], "\ufffd"]
                start = i + 6
            i = start
        else:
            i += 6 if unit is not None else 2
        i = text.find("\\", i)
    return "".join(out) + text[start:]


def _loads(text):
    """json.loads of text somebody else wrote (a package's manifest.json): an escaped surrogate pair is read as the
    character it stands for and a lone one as U+FFFD, whatever the runtime's json does with them. (Casals' ``loads``.)"""
    if isinstance(text, (bytes, bytearray)):
        text = bytes(text).decode("utf-8")
    if "\\u" in text:
        text = _paired(text)
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:  # a lone surrogate as it is, which no Candid text carries but a str can
        text = "".join("\ufffd" if "\ud800" <= ch <= "\udfff" else ch for ch in text)
    return json.loads(text)


def _save_json(path: str, value) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(json.dumps(value))


def _namespace_caps(namespace: str) -> tuple:
    """``(files, bytes, what)``: what ``namespace`` may hold."""
    if namespace.split("/")[0] in DELEGABLE_KINDS:
        return PACKAGE_FILES_MAX, PACKAGE_BYTES_MAX, "a package"
    return OTHER_FILES_MAX, OTHER_BYTES_MAX, "a namespace"


def _usage(meta: dict) -> tuple:
    """``(files, bytes of the current files, bytes of the old copies kept)`` of a namespace's index."""
    files = meta.get("files", {})
    current = sum(int(info.get("size", 0) or 0) for info in files.values())
    kept = sum(int(h.get("size", 0) or 0) for info in files.values() for h in info.get("history", []))
    return len(files), current, kept


def _writer(entry: dict, namespace: str) -> str:
    """Who wrote a file or a kept copy: as recorded, else (written before this was kept) the namespace's owner."""
    return entry.get("by") or _namespaces_read().get(namespace, {}).get("owner", "")


def _publisher_limit(principal: str) -> tuple:
    """``(namespaces, bytes)`` ``principal`` may have, or None when no limit applies to it (a controller, or a
    principal that may publish on every namespace)."""
    if ic.is_controller(ic.caller()) or principal in _acl_read().get(WILDCARD_NAMESPACE, []):
        return None
    own = _load_json(_registry_file("_publisher_limits.json"), {}).get(principal) or {}
    return (int(own.get("namespaces", PUBLISHER_NAMESPACES_MAX)), int(own.get("bytes", PUBLISHER_BYTES_MAX)))


def _publisher_bytes() -> dict:
    return _load_json(_registry_file("_publishers.json"), {})


def _add_publisher_bytes(changes: dict) -> None:
    """Add each principal's byte change (negative for bytes removed) to what they have written."""
    changes = {p: d for p, d in changes.items() if p and d}
    if not changes:
        return
    totals = _publisher_bytes()
    for principal, delta in changes.items():
        total = int(totals.get(principal, 0)) + int(delta)
        if total > 0:
            totals[principal] = total
        else:
            totals.pop(principal, None)
    _save_json(_registry_file("_publishers.json"), totals)


def _limit_refusal(what: str, used: int, cap: int, unit: str, remedy: str) -> str:
    return json.dumps({"error": f"{what} would be {used:,} {unit}; the limit is {cap:,}: {remedy}"})


def _make_room(namespace: str, path: str, meta: dict, new_size: int, caller_str: str, finishing: str = "",
               content_type: str = "") -> tuple:
    """Before ``path`` of ``namespace`` is written with ``new_size`` bytes (and ``content_type``) by ``caller_str``:
    ``(refusal, keep)``. ``refusal`` is a JSON refusal when the namespace's caps, its index's cap or the writer's limit
    do not allow the write (else None), ``keep`` whether the version it replaces is to be kept as a copy. Old copies go,
    oldest first and the replaced version last, before a write is refused, for bytes and for room in the index alike:
    only the current files alone refuse it. The writer's limit counts their chunked uploads in progress too, but the one
    ``finishing`` (its staging key), whose bytes are ``new_size``. A controller is not limited."""
    if ic.is_controller(ic.caller()):
        return None, True
    files_cap, bytes_cap, kind = _namespace_caps(namespace)
    files = meta.get("files", {})
    old = files.get(path)
    count = len(files) + (0 if old else 1)
    current = sum(int(i.get("size", 0) or 0) for p, i in files.items() if p != path) + new_size
    if count > files_cap:
        return _limit_refusal(f"namespace {namespace}, {kind}, would hold {count} files: it", count, files_cap,
                              "files", "delete files it no longer needs, or publish fewer"), True
    if current > bytes_cap:
        return _limit_refusal(f"the current files of namespace {namespace}, {kind},", current, bytes_cap, "bytes",
                              "make them smaller, or delete files it no longer needs"), True
    candidates = sorted(((h.get("updated", 0), p, h) for p, i in files.items() for h in i.get("history", [])),
                        key=lambda k: k[0])
    if old:
        candidates.append((None, path, old))  # the version replaced, kept as a copy unless room is needed
    kept_bytes = sum(int(h.get("size", 0) or 0) for _t, _p, h in candidates)
    # The index after the write: an entry for the file, and one for the version it replaces, kept as a copy
    index_cap = PACKAGE_INDEX_BYTES_MAX if namespace.split("/")[0] in DELEGABLE_KINDS else OTHER_INDEX_BYTES_MAX
    entry_bytes = _json_bytes(path) + _json_bytes(content_type) + _INDEX_ENTRY_BYTES
    index = _json_bytes(meta) + 2 * entry_bytes
    drop = []
    for entry in candidates:
        if current + kept_bytes <= bytes_cap and index <= index_cap:
            break
        drop.append(entry)
        kept_bytes -= int(entry[2].get("size", 0) or 0)
        index -= entry_bytes if entry[0] is None else _json_bytes(entry[2]) + 2
    if index > index_cap:
        return _limit_refusal(f"the index of namespace {namespace}, its files and their kept copies,", index, index_cap,
                              "bytes", "delete files it no longer needs"), True
    changes = {}
    for _t, _p, h in drop:
        writer = _writer(h, namespace)
        changes[writer] = changes.get(writer, 0) - int(h.get("size", 0) or 0)
    limit = _publisher_limit(caller_str)
    if limit is not None:
        uploading = _unfinished_bytes(caller_str, finishing)
        after = int(_publisher_bytes().get(caller_str, 0)) + uploading + new_size + changes.get(caller_str, 0)
        if after > limit[1]:
            what = "the bytes you have published and are uploading" if uploading else "the bytes you have published"
            remedy = ("finish or abandon uploads in progress, delete files you no longer need, or ask the registry's "
                      "operator for a higher limit") if uploading else \
                "delete files you no longer need, or ask the registry's operator for a higher limit"
            return _limit_refusal(what, after, limit[1], "bytes", remedy), True
    keep = True
    for updated, p, h in drop:
        if updated is None:
            keep = False  # the version replaced is not kept
            continue
        try:
            os.remove(_version_file(namespace, p, h["version"]))
        except FileNotFoundError:
            pass
        files[p]["history"] = [x for x in files[p].get("history", []) if x is not h]
    _add_publisher_bytes(changes)
    return None, keep


def _unfinished_bytes(caller_str: str, except_key: str = "") -> int:
    """The bytes of ``caller_str``'s chunked uploads in progress, assembled and staged, but one."""
    return sum(int(st.get("size", 0)) + int(st.get("staged_bytes", 0)) for key, st in _active_uploads.items()
               if st.get("by") == caller_str and key != except_key)


def _upload_refusal(namespace: str, path: str, size: int, caller_str: str) -> str | None:
    """While a chunked upload of ``path`` comes in: a JSON refusal when its ``size`` bytes so far are already more than
    the namespace's current files or the uploader may take, with what they have published and their other uploads in
    progress, else None (finalize_chunked_file checks it all)."""
    if ic.is_controller(ic.caller()):
        return None
    _files_cap, bytes_cap, kind = _namespace_caps(namespace)
    others = sum(int(i.get("size", 0) or 0) for p, i in _load_meta(namespace).get("files", {}).items() if p != path)
    if others + size > bytes_cap:
        return _limit_refusal(f"the current files of namespace {namespace}, {kind}, with this upload,", others + size,
                              bytes_cap, "bytes", "make the file smaller, or delete files it no longer needs")
    limit = _publisher_limit(caller_str)
    if limit is not None:
        held = int(_publisher_bytes().get(caller_str, 0)) + _unfinished_bytes(caller_str, _staging_key(namespace, path))
        if held + size > limit[1]:
            return _limit_refusal("the bytes you have published and are uploading, with this upload,", held + size,
                                  limit[1], "bytes", "finish or abandon uploads in progress, delete files you no longer "
                                                     "need, or ask the registry's operator for a higher limit")
    return None


# What the listing routes read, kept as writes happen so that a paid GET does not walk every namespace: a namespace's
# file count and bytes in its _namespaces.json entry, and one catalogue record per package (below). A namespace stored
# before these were kept has no "file_count" yet: after an upgrade a timer indexes INDEX_BATCH of them at a time (which
# writes their catalogue records), and a write indexes the one it touches first.
#
# The catalogue: one record per package, so that a listing page reads only the packages it shows and a manifest write
# only its own package's record, however many packages there are.
#   _catalog/extensions/<id>/versions.json   {version: true}, the versions of ext/<id>/ that hold a manifest.json
#   _catalog/extensions/<id>/v/<version>.json the listed fields of that version's manifest (_manifest_summary)
#   _catalog/codices/<id>/versions.json      {"ext:<version>" | "codex:<version>": true}: ext/<id>/<version> whose
#                                             manifest says "kind": "codex", and legacy codex/<id>/<version>
# <id> is the package's id with "%" and "/" percent-encoded (an id may have parts: ext/<id>/<sub>/<version>); listings
# show the ids of one part only, as before. A registry that kept the whole catalogue in one _catalog.json has its
# records written after the upgrade, CATALOG_BATCH namespaces a timer tick (_catalog_migrate).

CATALOG_BATCH = 25
# A listed manifest as JSON, as it is kept and sent: the listing entry of a package is this, its id, its latest version
# and its list of versions.
SUMMARY_BYTES_MAX = 1536
# The listed fields, each at most so many bytes as JSON, in the order they are given up when the whole is still over
# SUMMARY_BYTES_MAX (the last first): what the realm's package pages and the marketplace read from a listing.
_LISTED_TEXT = (("name", 96), ("version", 40), ("kind", 16), ("url_path", 96), ("icon", 32), ("sidebar_label", 64),
                ("author", 64), ("license", 40), ("short_description", 200), ("description", 480),
                ("repository", 160), ("doc_url", 160))
_LISTED_CATEGORIES, _LISTED_CATEGORY_BYTES = 8, 40


def _json_cut(value: str, budget: int) -> str:
    """The longest start of ``value`` whose JSON is at most ``budget`` bytes in UTF-8."""
    if _json_bytes(value) <= budget:
        return value
    low, high = 0, len(value)
    while low < high:  # the longest prefix that fits
        mid = (low + high + 1) // 2
        if _json_bytes(value[:mid]) <= budget:
            low = mid
        else:
            high = mid - 1
    return value[:low]


def _manifest_summary(manifest) -> dict:
    """The fields of ``manifest`` a listing shows, at most SUMMARY_BYTES_MAX bytes as JSON in UTF-8; others are left
    out."""
    if not isinstance(manifest, dict):
        return {}
    summary = {}
    for key, budget in _LISTED_TEXT:
        value = manifest.get(key)
        if isinstance(value, str):
            summary[key] = _json_cut(value, budget)
        elif value is None and key == "url_path" and key in manifest:
            summary[key] = None  # a page-less extension says so
    if isinstance(manifest.get("show_in_sidebar"), bool):
        summary["show_in_sidebar"] = manifest["show_in_sidebar"]
    price = manifest.get("price_e8s")
    if isinstance(price, int) and not isinstance(price, bool) and 0 <= price < 2 ** 64:
        summary["price_e8s"] = price
    categories = manifest.get("categories")
    if isinstance(categories, list):
        summary["categories"] = [_json_cut(c, _LISTED_CATEGORY_BYTES) for c in categories if isinstance(c, str)][
            :_LISTED_CATEGORIES]
    for key in ["categories"] + [k for k, _ in reversed(_LISTED_TEXT)]:
        if _json_bytes(summary) <= SUMMARY_BYTES_MAX:
            break
        summary.pop(key, None)
    return summary


def _package_of(namespace: str):
    """``(kind, id, version)`` of a package version's namespace, ``ext/<id>/<version>`` or ``codex/<id>/<version>``
    (``<id>`` may have parts), else None."""
    for kind, prefix in (("ext", NS_PREFIX_EXT), ("codex", NS_PREFIX_CODEX)):
        if namespace.startswith(prefix) and "/" in namespace[len(prefix):]:
            package, version = namespace[len(prefix):].rsplit("/", 1)
            if package and version:
                return kind, package, version
    return None


def _catalog_name(package: str) -> str:
    return package.replace("%", "%25").replace("/", "%2F")


def _catalog_package(name: str) -> str:
    return name.replace("%2F", "/").replace("%25", "%")


def _keepable_name(value: str) -> bool:
    """Whether ``value`` can name a file of the catalogue."""
    return (bool(value) and value not in (".", "..") and "\0" not in value and "/" not in value
            and len(value.encode("utf-8", "surrogatepass")) <= PART_BYTES_MAX)


def _catalog_path(listing: str, package: str, *parts: str) -> str:
    return os.path.join(REGISTRY_DIR, "_catalog", listing, _catalog_name(package), *parts)


def _catalog_versions(listing: str, package: str) -> dict:
    if not _keepable_name(_catalog_name(package)):
        return {}
    versions = _load_json(_catalog_path(listing, package, "versions.json"), {})
    return versions if isinstance(versions, dict) else {}


def _save_catalog_versions(listing: str, package: str, versions: dict) -> None:
    path = _catalog_path(listing, package, "versions.json")
    if versions:
        _save_json(path, versions)
        return
    for gone in (path,):
        try:
            os.remove(gone)
        except FileNotFoundError:
            pass
    for folder in (_catalog_path(listing, package, "v"), _catalog_path(listing, package)):
        try:
            os.rmdir(folder)
        except OSError:
            pass


def _catalog_update(namespace: str) -> None:
    """Keep the catalogue records of ``namespace``, a package version, as its manifest.json now is (gone with it)."""
    package = _package_of(namespace)
    if package is None:
        return
    kind, name, version = package
    if not (_keepable_name(_catalog_name(name)) and _keepable_name(version + ".json")):
        return  # a name the catalogue cannot keep (stored before names were bounded): not listed
    manifest = _read_manifest(namespace) if _registered(namespace) else None
    if kind == "ext":
        versions = _catalog_versions("extensions", name)
        summary = _catalog_path("extensions", name, "v", version + ".json")
        if manifest is None:
            versions.pop(version, None)
            try:
                os.remove(summary)
            except FileNotFoundError:
                pass
        else:
            versions[version] = True
            _save_json(summary, _manifest_summary(manifest))
        _save_catalog_versions("extensions", name, versions)
    codex = manifest is not None and (kind == "codex" or manifest.get("kind") == "codex")
    versions = _catalog_versions("codices", name)
    key = f"{kind}:{version}"
    if codex != (key in versions):
        if codex:
            versions[key] = True
        else:
            versions.pop(key, None)
        _save_catalog_versions("codices", name, versions)


def _catalog_pending_file() -> str:
    return os.path.join(REGISTRY_DIR, "_catalog", "_pending.json")


def _start_catalog_migration() -> None:
    """After an upgrade from a registry that kept its whole catalogue in one _catalog.json: list the package
    namespaces whose records are to be written (the old file is not read), and remove it."""
    old = _registry_file("_catalog.json")
    if not os.path.exists(old):
        return
    _save_json(_catalog_pending_file(), sorted(ns for ns in _namespaces_read() if _package_of(ns)))
    os.remove(old)


def _catalog_migrate(batch: int = CATALOG_BATCH) -> int:
    """Write the catalogue records of up to ``batch`` package namespaces still to be carried over; returns how many
    are left."""
    pending = _load_json(_catalog_pending_file(), [])
    if not pending:
        return 0
    for namespace in pending[:batch]:
        try:
            _catalog_update(namespace)
        except Exception as e:  # one namespace that cannot be catalogued costs only itself
            ic.print(f"catalogue: {namespace} is left out of the listings until it is published again: {e}")
    rest = pending[batch:]
    if rest:
        _save_json(_catalog_pending_file(), rest)
    else:
        os.remove(_catalog_pending_file())
    return len(rest)


def _catalog_ids(listing: str) -> list:
    """The ids of the packages a listing shows, sorted: those of one part."""
    try:
        names = os.listdir(os.path.join(REGISTRY_DIR, "_catalog", listing))
    except FileNotFoundError:
        return []
    return sorted(p for p in (_catalog_package(n) for n in names) if "/" not in p)


def _extension_entry(package: str):
    """A package's listing entry as JSON text, None for none. The listed fields are the record's own JSON text, as
    _catalog_update wrote it: put in as they are, neither parsed nor written again."""
    versions = sorted(_catalog_versions("extensions", package), key=_parse_semver)
    if not versions:
        return None
    latest = versions[-1]
    try:
        with open(_catalog_path("extensions", package, "v", latest + ".json"), "r") as f:
            manifest = f.read()
    except (OSError, UnicodeDecodeError):
        manifest = "{}"
    if not (manifest.startswith("{") and manifest.endswith("}")):
        manifest = "{}"
    return (f'{{"ext_id": {json.dumps(package)}, "versions": {json.dumps(versions)}, "latest": {json.dumps(latest)}, '
            f'"manifest": {manifest}}}')


def _codex_entry(package: str):
    """A codex's listing entry as JSON text, None for none."""
    keys = _catalog_versions("codices", package)
    versions = sorted({k.split(":", 1)[1] for k in keys}, key=_parse_semver)
    if not versions:
        return None
    latest = versions[-1]
    return json.dumps({"codex_id": package, "versions": versions, "latest": latest,
                       "namespace_prefix": "ext" if f"ext:{latest}" in keys else "codex"})


def _listing_page(listing: str, after: str) -> tuple:
    """``(page, next)`` of ``listing`` ("extensions" or "codices"): the JSON text of a list of the packages after the
    id ``after``, by id, as many as fit in LISTING_BYTES_MAX bytes of UTF-8 (one at least), reading only their own
    records, and the ``after`` that gives the next page, or None when there is none."""
    build = _extension_entry if listing == "extensions" else _codex_entry
    entries, size, last = [], 2, None
    for package in _catalog_ids(listing):
        if after and package <= after:
            continue
        entry = build(package)
        if entry is None:
            continue
        entry_bytes = _utf8_bytes(entry)
        if entries and size + entry_bytes + 2 > LISTING_BYTES_MAX:
            return "[" + ", ".join(entries) + "]", last
        entries.append(entry)
        size += entry_bytes + 2
        last = package
    return "[" + ", ".join(entries) + "]", None


def _latest_version(kind: str, package: str) -> str:
    """The highest version of ``kind``/``package`` that holds a manifest.json ("" for none): from its catalogue record,
    and for a namespace whose record is not written yet (right after an upgrade) from the namespace itself."""
    if not isinstance(package, str) or not package:
        return ""
    if kind == "ext":
        versions = set(_catalog_versions("extensions", package))
    else:
        versions = {k.split(":", 1)[1] for k in _catalog_versions("codices", package) if k.startswith("codex:")}
    prefix = f"{kind}/{package}/"
    pending = set(_load_json(_catalog_pending_file(), []))
    not_started = os.path.exists(_registry_file("_catalog.json"))  # the carry-over's first step has not run yet
    for namespace, info in _namespaces_read().items():
        if namespace.startswith(prefix) and (not _indexed(info) or not_started or namespace in pending):
            version = namespace[len(prefix):]
            if version and "/" not in version and _read_manifest(namespace) is not None:
                versions.add(version)
    return sorted(versions, key=_parse_semver)[-1] if versions else ""


def _record_namespace(namespace: str, meta, manifest_changed: bool) -> None:
    """Keep what the listings read of ``namespace`` after a write: its counts from its index ``meta`` (None when the
    namespace is gone), and its catalogue record when ``manifest_changed``."""
    namespaces = _load_namespaces()
    if meta is not None and namespace in namespaces:
        count, current, kept = _usage(meta)
        namespaces[namespace].update(file_count=count, total_bytes=current, kept_bytes=kept)
        _save_namespaces(namespaces)
    if manifest_changed:
        _catalog_update(namespace)


def _indexed(info: dict) -> bool:
    return "file_count" in info


def _index_namespace(namespace: str) -> None:
    """Index a namespace stored before quotas were kept: its listing entry, and the bytes of its files and kept copies
    for whoever wrote them (its owner for those written before writers were recorded). Once only."""
    info = _namespaces_read().get(namespace)
    if info is None or _indexed(info):
        return
    meta = _load_meta(namespace)
    changes = {}
    for record in meta.get("files", {}).values():
        for entry in [record] + list(record.get("history", [])):
            writer = entry.get("by") or info.get("owner", "")
            changes[writer] = changes.get(writer, 0) + int(entry.get("size", 0) or 0)
    _add_publisher_bytes(changes)
    _record_namespace(namespace, meta, manifest_changed=True)


# Namespaces whose indexing failed in this canister version: not tried again until the next upgrade.
_index_failed = set()


def _index_pending(batch: int = INDEX_BATCH) -> int:
    """Index up to ``batch`` namespaces not indexed yet; returns how many are left. One that fails is logged and left
    unindexed (read as before the quotas) until the next upgrade, and costs only itself."""
    pending = [ns for ns, info in _namespaces_read().items() if not _indexed(info) and ns not in _index_failed]
    for namespace in pending[:batch]:
        try:
            _index_namespace(namespace)
        except Exception as e:
            _index_failed.add(namespace)
            ic.print(f"index: {namespace} is not indexed until the next upgrade: {e}")
    return max(0, len(pending) - batch)


# Timer steps that may fail in a row before the background work stops until the next upgrade.
INDEX_STEP_TRIES = 5
_index_step_failures = [0]


def _index_step() -> int:
    """One step of the work after an upgrade: start the catalogue carry-over when the old _catalog.json is there, then
    index and catalogue a few namespaces; how many are left."""
    _start_catalog_migration()
    return _index_pending() + _catalog_migrate()


def _schedule_index(delay_s: int = 0) -> None:
    def tick():
        # Whatever fails in a step, the step does not trap: a trap would undo the step and the next step's timer.
        try:
            left = _index_step()
            _index_step_failures[0] = 0
        except Exception as e:
            _index_step_failures[0] += 1
            tries = _index_step_failures[0]
            ic.print(f"index step failed ({tries} of {INDEX_STEP_TRIES} in a row): {e}")
            left = 1 if tries < INDEX_STEP_TRIES else 0
        if left > 0:
            _schedule_index(1)

    ic.set_timer(Duration(delay_s), tick)


@post_upgrade
def post_upgrade_() -> None:
    """Nothing stored is changed or refused by an upgrade: the namespaces stored before the quotas are indexed, and the
    catalogue records of a registry that kept one _catalog.json are written, in the background, a few at a time.

    Only the timer is set here. When post_upgrade runs the canister's files are not there yet (the file system is
    restored after it), so a file read here finds nothing, and a shared record read here would be kept empty."""
    _schedule_index(0)


def _bytes_of(namespace: str, records: list, sign: int) -> dict:
    """The bytes of file ``records`` and their kept copies, by writer, times ``sign``."""
    changes = {}
    for record in records:
        for entry in [record] + list(record.get("history", [])):
            writer = _writer(entry, namespace)
            changes[writer] = changes.get(writer, 0) + sign * int(entry.get("size", 0) or 0)
    return changes


def _namespace_limit_refusal(namespace: str, caller_str: str) -> str | None:
    """A JSON refusal when ``caller_str`` may not create ``namespace`` (it is new and they have created their limit
    of namespaces), else None."""
    namespaces = _namespaces_read()
    if namespace in namespaces:
        return None
    limit = _publisher_limit(caller_str)
    if limit is None:
        return None
    owned = sum(1 for info in namespaces.values() if info.get("owner") == caller_str) + 1
    if owned > limit[0]:
        return _limit_refusal("the namespaces you have created", owned, limit[0], "namespaces",
                              "publish into the ones you have, or ask the registry's operator for a higher limit")
    return None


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
# a namespace, in _meta.json and the __versions folder. A file written now may not take either name at any depth of
# its path, so that no folder of a namespace holds what reads like another namespace's records; a file stored before
# under such a name stays readable and deletable.
NAMESPACE_META_FILE = "_meta.json"
VERSIONS_FOLDER = "__versions"


def _registered(namespace) -> bool:
    """Whether ``namespace`` is a namespace of the registry, under exactly this name: the only names whose index the
    registry reads, and the only ones an approval may be recorded for."""
    return isinstance(namespace, str) and namespace in _namespaces_read()


def _bad_segment(value: str) -> bool:
    return any(s in ("", ".", "..") for s in value.split("/"))


def _not_plain_text(value: str) -> bool:
    """Whether ``value`` holds a control character (C0, DEL, C1) or a lone surrogate: what a package digest's
    ``path<TAB>hash<LF>`` lines cannot tell apart, and what has no UTF-8 bytes to hash (realms-gos package_path)."""
    return any(ord(ch) < 0x20 or 0x7F <= ord(ch) <= 0x9F or 0xD800 <= ord(ch) <= 0xDFFF for ch in value)


def _namespace_error(namespace: str, new: bool = False) -> str | None:
    """Why ``namespace`` cannot hold files, or None. ``new``: for a file written now."""
    if not isinstance(namespace, str) or not namespace:
        return "namespace is empty"
    if _bad_segment(namespace):
        return f"namespace '{namespace}' has an empty, '.' or '..' segment"
    if namespace.startswith("_"):
        return f"namespace '{namespace}' starts with '_', which the registry keeps for its own records"
    if new and _not_plain_text(namespace):
        return f"namespace {namespace[:200]!r} holds a control character or a lone surrogate"
    if new and (len(namespace.encode("utf-8")) > NAMESPACE_BYTES_MAX or namespace.count("/") >= NAMESPACE_PARTS_MAX):
        return (f"namespace '{namespace[:200]}' is longer than {NAMESPACE_BYTES_MAX} bytes or has more than "
                f"{NAMESPACE_PARTS_MAX} parts")
    return None


def _path_error(path: str, new: bool = False) -> str | None:
    """Why ``path`` cannot name a file inside a namespace, or None. ``new``: for a file written now, which takes
    neither of the registry's names at any depth (a read or a delete takes the names files were stored under)."""
    if not isinstance(path, str) or not path:
        return "path is empty"
    if _bad_segment(path):
        return f"path '{path}' has an empty, '.' or '..' segment"
    segments = path.split("/")
    if path == NAMESPACE_META_FILE or segments[0] == VERSIONS_FOLDER:
        return f"path '{path}' is a name the registry keeps for itself"
    if new and (NAMESPACE_META_FILE in segments or VERSIONS_FOLDER in segments):
        return (f"path '{path}' has a part named {NAMESPACE_META_FILE} or {VERSIONS_FOLDER}, which the registry keeps "
                "for its own records")
    if new and _not_plain_text(path):
        return f"path {path[:200]!r} holds a control character or a lone surrogate"
    if new and (len(path.encode("utf-8")) > PATH_BYTES_MAX or len(segments) > PATH_PARTS_MAX
                or any(len(part.encode("utf-8")) > PART_BYTES_MAX for part in segments)):
        return (f"path '{path[:200]}' is longer than {PATH_BYTES_MAX} bytes, has more than {PATH_PARTS_MAX} parts or "
                f"a part longer than {PART_BYTES_MAX} bytes")
    return None


def _content_type_error(content_type) -> str | None:
    """Why ``content_type`` (as a write states it) cannot be kept with a file, or None: a MIME type, printable ASCII."""
    if content_type is None:
        return None
    if (not isinstance(content_type, str) or len(content_type) > CONTENT_TYPE_MAX
            or any(not 0x20 <= ord(ch) <= 0x7E for ch in content_type)):
        return f"content_type must be a MIME type of at most {CONTENT_TYPE_MAX} printable ASCII characters"
    return None


def _manifest_refusal(namespace: str, path: str, size: int, content: bytes | None = None) -> str | None:
    """A JSON refusal when a package's manifest.json of ``size`` bytes (``content``, when it is whole) is not one the
    catalogue, the digest and get_extension_manifest can read, else None: at most MANIFEST_BYTES_MAX bytes, and a JSON
    object. Everyone is held to it."""
    if path != "manifest.json" or namespace.split("/")[0] not in DELEGABLE_KINDS:
        return None
    if size > MANIFEST_BYTES_MAX:
        return json.dumps({"error": f"a package's manifest.json is at most {MANIFEST_BYTES_MAX:,} bytes; this one "
                                    f"would be {size:,}: keep long texts in files of the package"})
    if content is not None:
        try:
            manifest = _loads(content)
        except (ValueError, UnicodeDecodeError, RecursionError):
            manifest = None
        if not isinstance(manifest, dict):
            return json.dumps({"error": "a package's manifest.json is a JSON object, in UTF-8, that does not nest too "
                                        "deep"})
    return None


def _overlap_error(namespace: str, path: str) -> str | None:
    """Why ``namespace``/``path`` would be a file of another namespace too, or None.

    A file is stored at ``<namespace>/<path>``, so ``ext/pkg`` + ``1.0.0/entry.py`` and ``ext/pkg/1.0.0`` +
    ``entry.py`` are the same file, though only one namespace's index would list it.
    """
    namespaces = _namespaces_read()
    place = f"{namespace}/{path}"
    for other in namespaces:
        if other != namespace and place.startswith(other + "/"):
            return f"'{place}' lies inside namespace '{other}'"
    if namespace in namespaces:
        return None
    for other, info in namespaces.items():
        if other.startswith(namespace + "/") and _holds_files(other, info):
            return f"namespace '{namespace}' would contain namespace '{other}'"
    return None


def _holds_files(namespace: str, info: dict) -> bool:
    """Whether ``namespace`` holds files: from the count its entry keeps, so that no index is read for a name a caller
    may not even write; its index only for one not indexed yet (right after an upgrade)."""
    if _indexed(info):
        return int(info.get("file_count", 0) or 0) > 0
    return bool(_load_meta(namespace).get("files"))


def _read_target_error(namespace, path=None) -> str | None:
    """A JSON error when ``namespace`` (and ``path`` in it) cannot name something to read, or None: a registered
    namespace, under exactly its name, and a path a file may have, so the registry's own records (``_acl.json``,
    ``_chunks``, a namespace's ``_meta.json`` and ``__versions``) and ``..`` segments are never read as files, and no
    folder of a namespace is read as a namespace of its own."""
    problem = _namespace_error(namespace) or (None if path is None else _path_error(path))
    if not problem and not _registered(namespace):
        problem = f"Not found: '{namespace}' is not a namespace of the registry"
    return json.dumps({"error": problem}) if problem else None


def _namespace_of(location: str):
    """``(namespace, path)`` for an HTTP ``location``: the longest registered namespace it lies in, and the file's path
    inside it ("" for the namespace itself); None when it lies in none."""
    best = None
    for namespace in _namespaces_read():
        if (location == namespace or location.startswith(namespace + "/")) and len(namespace) > len(best or ""):
            best = namespace
    return None if best is None else (best, location[len(best) + 1:])


def _write_target_error(namespace, path, new: bool = True) -> str | None:
    """A JSON error when a file may not be written (``new``) or deleted at ``namespace``/``path``, or None."""
    problem = _namespace_error(namespace, new) or _path_error(path, new) or _overlap_error(namespace, path)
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
    acl = _acl_read()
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
    acl = _acl_read()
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
    namespaces = _namespaces_read()
    result = []
    for ns_name, ns_info in namespaces.items():
        file_count, total_bytes = _listed_counts(ns_name, ns_info)
        result.append({
            "namespace": ns_name,
            "file_count": file_count,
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
    if not _namespace_error(namespace) and not _registered(namespace):
        return json.dumps([])  # no namespace of the registry: no files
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
        size = os.path.getsize(fp)
        if size > GET_FILE_MAX:  # before it is read
            return _too_large_to_return(f"{namespace}/{path}", size, GET_FILE_MAX, "get_file")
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
        # The hash kept when the file was written: a query cannot hash more than a few KB (5 B instructions).
        "sha256": file_info.get("sha256", ""),
        "sha256_source": _sha256_source(file_info),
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
    """The parsed manifest.json of a namespace, or None if absent/invalid. One over MANIFEST_BYTES_MAX (stored before
    the bound) is not read: {}, a package with nothing to show."""
    try:
        if os.path.getsize(_file_path(namespace, "manifest.json")) > MANIFEST_BYTES_MAX:
            return {}
        with open(_file_path(namespace, "manifest.json"), "r") as f:
            manifest = _loads(f.read())
    except (FileNotFoundError, json.JSONDecodeError, OSError, UnicodeDecodeError, RecursionError):
        return None
    return manifest if isinstance(manifest, dict) else None


def _listed_counts(namespace: str, info: dict) -> tuple:
    """``(files, bytes of the current files)`` of a namespace, as kept in its entry, or read from its index for one not
    indexed yet."""
    if _indexed(info):
        return int(info.get("file_count", 0)), int(info.get("total_bytes", 0))
    files = _load_meta(namespace).get("files", {})
    return len(files), sum(int(f.get("size", 0) or 0) for f in files.values())


def _split_package_namespace(ns_name: str, prefix: str):
    """"ext/voting/1.2.0" with prefix "ext/" -> ("voting", "1.2.0"); None otherwise."""
    if not ns_name.startswith(prefix):
        return None
    parts = ns_name[len(prefix):].split("/", 1)
    if len(parts) != 2 or not parts[0] or not parts[1] or "/" in parts[1]:
        return None
    return parts[0], parts[1]


def _after_of(args: str) -> str:
    try:
        after = json.loads(args or "{}").get("after") or ""
    except (ValueError, AttributeError):
        after = ""
    return after if isinstance(after, str) else ""


@query
def list_extensions() -> text:
    """List the extension packages with their versions, by ext_id: the first page, at most LISTING_BYTES_MAX bytes,
    which holds every package of a registry of our size; list_extensions_page gives the next ones.

    Returns JSON: [{"ext_id": str, "versions": [str], "latest": str,
                    "manifest": dict|null}, ...]
    `manifest` is the latest version's manifest.json, its listed fields only (_manifest_summary).
    """
    return _listing_page("extensions", "")[0]


@query
def list_extensions_page(args: text) -> text:
    """A page of list_extensions. Args (JSON): {"after": str} (an ext_id, or "" for the first page).
    Returns JSON: {"items": [as list_extensions], "next": str|null}: "next" is the "after" of the next page."""
    items, after = _listing_page("extensions", _after_of(args))
    return f'{{"items": {items}, "next": {json.dumps(after)}}}'


@query
def list_codices() -> text:
    """List the codex packages with their versions, by codex_id: the first page, at most LISTING_BYTES_MAX bytes;
    list_codices_page gives the next ones.

    Covers both namespace conventions:
      - `ext/{codex_id}/{version}` whose manifest declares "kind": "codex"
        (unified pipeline) — preferred;
      - `codex/{codex_id}/{version}` (legacy).

    Returns JSON: [{"codex_id": str, "versions": [str], "latest": str,
                    "namespace_prefix": "ext"|"codex"}, ...]
    `namespace_prefix` is that of the latest version — what clients should read.
    """
    return _listing_page("codices", "")[0]


@query
def list_codices_page(args: text) -> text:
    """A page of list_codices. Args (JSON): {"after": str} (a codex_id, or "" for the first page).
    Returns JSON: {"items": [as list_codices], "next": str|null}: "next" is the "after" of the next page."""
    items, after = _listing_page("codices", _after_of(args))
    return f'{{"items": {items}, "next": {json.dumps(after)}}}'


@query
def latest_version(args: text) -> text:
    """Resolve the latest version of an extension or codex.

    Args (JSON): {"category": "ext"|"codex", "item_id": str}
    Returns JSON: {"latest": str, "namespace": str} | {"error": str}
    """
    params = json.loads(args)
    category = params.get("category", "")
    item_id = params.get("item_id", "")
    if category not in ("ext", "codex"):
        return json.dumps({"error": f"Unknown category: {category}. Use 'ext' or 'codex'"})
    prefix = f"{category}/{item_id}/"

    version = _latest_version(category, item_id)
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
        version = _latest_version("ext", ext_id)
        if not version:
            return json.dumps({"error": f"No versions found for extension '{ext_id}'"})

    ns = f"{NS_PREFIX_EXT}{ext_id}/{version}"
    if not _registered(ns):
        return json.dumps({"error": f"manifest.json not found in {ns}"})
    try:
        size = os.path.getsize(_file_path(ns, "manifest.json"))
    except OSError:
        size = 0
    if size > MANIFEST_BYTES_MAX:
        return json.dumps({"error": f"manifest.json in {ns} is {size:,} bytes, more than the {MANIFEST_BYTES_MAX:,} a "
                                    "manifest may have: read it with get_file_chunk"})
    try:
        with open(_file_path(ns, "manifest.json"), "r") as f:
            manifest = _loads(f.read())
    except (FileNotFoundError, OSError):
        return json.dumps({"error": f"manifest.json not found in {ns}"})
    except (json.JSONDecodeError, UnicodeDecodeError, RecursionError):
        return json.dumps({"error": f"Invalid JSON in manifest.json for {ns}"})
    if not isinstance(manifest, dict):
        return json.dumps({"error": f"manifest.json in {ns} is not an object"})
    manifest["_version"] = version
    manifest["_namespace"] = ns
    return json.dumps(manifest)


@query
def get_stats() -> text:
    """Return overall registry statistics."""
    namespaces = _namespaces_read()
    total_files = 0
    total_bytes = 0
    for ns_name, ns_info in namespaces.items():
        file_count, size = _listed_counts(ns_name, ns_info)
        total_files += file_count
        total_bytes += size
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
    refused = _read_target_error(namespace, path)
    if refused:
        return refused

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
    refused = _read_target_error(namespace, path)
    if refused:
        return refused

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
        size = os.path.getsize(fp)
        if size > GET_FILE_MAX:  # before it is read
            return _too_large_to_return(f"version {version} of {namespace}/{path}", size, GET_FILE_MAX,
                                        "get_file_at_version")
        with open(fp, "rb") as f:
            content = f.read()
    except FileNotFoundError:
        return json.dumps({"error": f"Version {version} not found for {namespace}/{path}"})

    ct = file_info.get("content_type") or _guess_content_type(path)
    history = file_info.get("history", [])
    version_info = next((h for h in history if h["version"] == version), None)
    if version_info:
        ct = version_info.get("content_type", ct)
    # The hash kept when the version was written: a query cannot hash more than a few KB (5 B instructions).
    kept = file_info if version == current_version else (version_info or {})

    return json.dumps({
        "content_b64": base64.b64encode(content).decode("ascii"),
        "content_type": ct,
        "size": len(content),
        "sha256": kept.get("sha256", ""),
        "sha256_source": _sha256_source(kept),
        "version": version,
    })


@query
def get_acl() -> text:
    """Return the full publisher ACL: {namespace: [principal_str]}."""
    return json.dumps(_acl_read())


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
    if not _registered(namespace):
        return json.dumps(_approval_get_payload(namespace, None))  # no namespace of the registry: never approved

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
# docs/architecture/trust-and-registry.md, "The package digest"), computed here from the SHA-256 the registry computed
# of each file's bytes as they arrived (or, for a file stored before that, of the bytes it holds): a hash an uploader
# stated is never used. tests/fixtures/package-digest-vectors.json is the same file in realms-gos and
# here, with the digests of four packages that both compute.

PACKAGE_DIGEST_HEADER = "realms-gos/package-digest 1\n"
_READ_BLOCK = 1 << 16


class _NotHashedYet(Exception):
    """A package whose files the registry has no hash of its own for, more than one message hashes."""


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
    bytes. ``(None, why)`` for a namespace that is no package a realm would install.

    A file's SHA-256 is the one the registry computed as the file arrived (_registry_sha256), never one an uploader
    stated. A file it has none of its own for (stored before chunks were hashed as they arrive) is hashed now, while
    such files come to at most HASH_BYTES_PER_MESSAGE bytes; past that, _NotHashedYet names the files to upload
    again."""
    files = _load_meta(namespace).get("files", {})
    unplain = sorted(p for p in files if _not_plain_text(p))
    if unplain:  # stored before such paths were refused: their lines could read as another package's
        return None, (f"{namespace} holds a file path the realm does not take: {unplain[0][:200]!r} (no control "
                      "characters or lone surrogates): delete it, or publish the package again")
    if "manifest.json" not in files:
        return None, f"{namespace} holds no manifest.json, so no package"
    try:
        size = os.path.getsize(_file_path(namespace, "manifest.json"))
    except OSError:
        size = 0
    if size > MANIFEST_BYTES_MAX:
        return None, (f"{namespace}/manifest.json is {size:,} bytes, more than the {MANIFEST_BYTES_MAX:,} a manifest "
                      "may have: publish it again, smaller")
    try:
        with open(_file_path(namespace, "manifest.json"), "rb") as f:
            text = f.read(MANIFEST_BYTES_MAX + 1).decode("utf-8")
        if _paired(text).count("\ufffd") > text.count("\ufffd"):
            return None, (f"{namespace}/manifest.json escapes half of a character (a lone \\uD800-\\uDFFF), which no "
                          "two tools read alike: publish it with the character written as it is")
        manifest = _loads(text)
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
    hashes = {p: _registry_sha256(files[p]) for p in taken}
    unhashed = [p for p in taken if not hashes[p]]
    unhashed_size = sum(os.path.getsize(_file_path(namespace, p)) for p in unhashed)
    if unhashed_size > HASH_BYTES_PER_MESSAGE:
        raise _NotHashedYet(
            f"the registry has no hash of its own for {len(unhashed)} file{'s' * (len(unhashed) != 1)} of {namespace}, "
            f"{unhashed_size:,} bytes, "
            f"more than the {HASH_BYTES_PER_MESSAGE:,} it hashes in one message: upload them again, and it hashes "
            f"them as they arrive: {', '.join(unhashed)}")
    for p in unhashed:
        h = hashlib.sha256()
        with open(_file_path(namespace, p), "rb") as f:
            for block in iter(lambda: f.read(_READ_BLOCK), b""):
                _hash_feed(h, block)
        hashes[p] = h.hexdigest()
    lines = "".join(f"{p}\t{hashes[p]}\n" for p in taken)
    return "sha256:" + hashlib.sha256((PACKAGE_DIGEST_HEADER + lines).encode("utf-8")).hexdigest(), None


def _approval_digest_error(namespace: str, status: str, named: str, by_controller: bool):
    """``(digest, error)`` for a decision on ``namespace``: the digest the record keeps (the namespace's, computed now;
    None for a namespace that is no package), or why the decision is refused. An approval from an approver that is not
    a controller names the digest the reviewer saw (``named``); a controller may leave it out. A digest that is named
    must be the namespace's. A package the registry cannot hash in this message (_NotHashedYet) takes a rejection
    only."""
    try:
        computed, why = _package_digest(namespace)
    except _NotHashedYet as later:
        if status != "approved":
            return None, None
        return None, str(later)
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
    """Store a file of at most HASH_BYTES_PER_MESSAGE bytes, hashed by the registry. Caller must be a controller or
    namespace publisher. A larger file goes in chunks (store_file_chunk).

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
    stated_type = params.get("content_type") or None

    err = _write_target_error(namespace, path) or _require_publisher(namespace)
    if err:
        return err
    problem = _content_type_error(stated_type)
    if problem:
        return json.dumps({"error": problem})
    content_type = stated_type or _guess_content_type(path)
    how = "send it in chunks of at most that many bytes (store_file_chunk and finalize_chunked_file)"
    too_large = _too_large_to_hash("a file", _b64_size(content_b64), how)  # before it is decoded
    if too_large:
        return too_large

    try:
        content = base64.b64decode(content_b64)
    except Exception as e:
        return json.dumps({"error": f"Invalid base64: {e}"})
    too_large = (_too_large_to_hash("a file", len(content), how)
                 or _manifest_refusal(namespace, path, len(content), content))
    if too_large:
        return too_large

    caller_str = ic.caller().to_str()
    refused = _namespace_limit_refusal(namespace, caller_str)
    if refused:
        return refused
    _index_namespace(namespace)  # one stored before the quotas is counted before its counts change
    meta = _load_meta(namespace)
    refused, keep = _make_room(namespace, path, meta, len(content), caller_str, content_type=content_type)
    if refused:
        return refused
    _ensure_namespace_exists(namespace, caller_str)
    old_info = meta.get("files", {}).get(path)

    if keep:
        _archive_current_version(namespace, path, meta)

    fp = _file_path(namespace, path)
    os.makedirs(os.path.dirname(fp), exist_ok=True)
    with open(fp, "wb") as f:
        f.write(content)

    sha256 = _sha256_hex(content)
    now = ic.time()
    prev_version = old_info.get("current_version", 0) if old_info else 0
    new_version = prev_version + 1

    history = (old_info.get("history", []) if old_info else [])[:]
    if old_info and keep:
        history.append({
            "version": prev_version,
            "size": old_info.get("size", 0),
            "sha256": old_info.get("sha256", ""),
            "sha256_source": _sha256_source(old_info),
            "content_type": old_info.get("content_type", ""),
            "updated": old_info.get("updated", 0),
            "by": _writer(old_info, namespace),
        })

    meta.setdefault("files", {})[path] = {
        "size": len(content),
        "content_type": content_type,
        "sha256": sha256,
        "sha256_source": SHA256_BY_REGISTRY,
        "updated": now,
        "current_version": new_version,
        "history": history,
        "by": caller_str,
    }
    _trim_old_versions(namespace, path, meta)
    _save_meta(namespace, meta)
    _add_publisher_bytes({caller_str: len(content)})
    _record_namespace(namespace, meta, manifest_changed=path == "manifest.json")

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

    err = _write_target_error(namespace, path, new=False) or _require_publisher(namespace)
    if err:
        return err

    _index_namespace(namespace)
    fp = _file_path(namespace, path)
    try:
        os.remove(fp)
    except FileNotFoundError:
        return json.dumps({"error": f"Not found: {namespace}/{path}"})

    _delete_all_versions(namespace, path)

    meta = _load_meta(namespace)
    record = meta.get("files", {}).pop(path, None)
    _save_meta(namespace, meta)
    _add_publisher_bytes(_bytes_of(namespace, [record] if record else [], sign=-1))
    _record_namespace(namespace, meta, manifest_changed=path == "manifest.json")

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

    _index_namespace(namespace)
    meta = _load_meta(namespace)
    _add_publisher_bytes(_bytes_of(namespace, list(meta.get("files", {}).values()), sign=-1))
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
    _record_namespace(namespace, None, manifest_changed=True)

    acl = _load_acl()
    acl.pop(namespace, None)
    _save_acl(acl)

    return json.dumps({"ok": True, "namespace": namespace})


@query
def get_publisher_usage(args: text) -> text:
    """What a publisher has and may have: the namespaces it created, the bytes written by it (current files and kept
    copies, uploads in progress apart), and its limit (null for none: a controller or a principal on the "*" ACL is
    not limited, which this query cannot tell for a controller). Args (JSON): {"principal": str}."""
    principal = (json.loads(args).get("principal") or "").strip()
    if not principal:
        return json.dumps({"error": "principal is required"})
    namespaces = sum(1 for info in _namespaces_read().values() if info.get("owner") == principal)
    if principal in _acl_read().get(WILDCARD_NAMESPACE, []):
        limit = None
    else:
        own = _load_json(_registry_file("_publisher_limits.json"), {}).get(principal) or {}
        limit = {"namespaces": int(own.get("namespaces", PUBLISHER_NAMESPACES_MAX)),
                 "bytes": int(own.get("bytes", PUBLISHER_BYTES_MAX))}
    pending = sum(1 for info in _namespaces_read().values() if not _indexed(info))
    return json.dumps({"principal": principal, "namespaces": namespaces,
                       "bytes": int(_publisher_bytes().get(principal, 0)), "limit": limit,
                       "namespaces_not_counted_yet": pending})


@update
def set_publisher_limit(args: text) -> text:
    """Controller-only: what one publisher may have, instead of the defaults (PUBLISHER_NAMESPACES_MAX namespaces it
    created, PUBLISHER_BYTES_MAX bytes it wrote). Args (JSON): {"principal": str, "namespaces": int, "bytes": int}."""
    err = _require_controller()
    if err:
        return err
    params = json.loads(args)
    principal = (params.get("principal") or "").strip()
    namespaces, size = params.get("namespaces"), params.get("bytes")
    if not principal or principal == ANONYMOUS_PRINCIPAL:
        return json.dumps({"error": "principal is required"})
    if any(isinstance(v, bool) or not isinstance(v, int) or v < 0 for v in (namespaces, size)):
        return json.dumps({"error": "namespaces and bytes are whole numbers, 0 or more"})
    limits = _load_json(_registry_file("_publisher_limits.json"), {})
    limits[principal] = {"namespaces": namespaces, "bytes": size}
    _save_json(_registry_file("_publisher_limits.json"), limits)
    return json.dumps({"ok": True, "principal": principal, "namespaces": namespaces, "bytes": size})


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
    acl = _acl_read()
    for existing in set(_namespaces_read()) | set(acl):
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
        if ic.caller().to_str() not in _acl_read().get(GRANTERS_NAMESPACE, []):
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
    if not _registered(namespace):
        return json.dumps({"error": f"'{namespace}' is not a namespace of the registry: an approval is recorded for "
                                    "a namespace under exactly its name"})

    status = (params.get("status") or "").strip().lower()
    if status not in VALID_APPROVAL_STATUSES:
        return json.dumps({
            "error": f"status must be one of: {', '.join(sorted(VALID_APPROVAL_STATUSES))}",
        })
    notes = params.get("notes") or ""
    if not isinstance(notes, str) or len(notes) > NOTES_MAX:
        return json.dumps({"error": f"notes must be text of at most {NOTES_MAX} characters"})

    file_hashes = _current_file_hashes(namespace)
    if not file_hashes:
        return json.dumps({"error": f"Namespace '{namespace}' has no files"})

    # Computed and stored in this one message: nothing can write the files in between
    digest, refused = _approval_digest_error(namespace, status, str(params.get("digest") or "").strip(),
                                             bool(ic.is_controller(ic.caller())))
    if refused:
        return json.dumps({"error": refused})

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


_BASE32_ALPHABET = "abcdefghijklmnopqrstuvwxyz234567"


def _crc32(data: bytes) -> int:
    """The CRC-32 (IEEE) of ``data``, in plain Python: the canister's Python has no complete binascii."""
    crc = 0xFFFFFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ (0xEDB88320 if crc & 1 else 0)
    return crc ^ 0xFFFFFFFF


def _canonical_principal(text) -> bool:
    """Whether ``text`` is a principal in its canonical text form: the base32 of a CRC-32 and at most 29 bytes, in
    groups of five lowercase letters and digits joined by dashes. Plain Python, as the canister's Python can neither
    decode base32 nor compute a CRC-32 through binascii."""
    if not isinstance(text, str) or not text or len(text) > 63:
        return False
    raw = text.replace("-", "")
    if not raw or any(ch not in _BASE32_ALPHABET for ch in raw):
        return False
    value = bits = 0
    data = bytearray()
    for ch in raw:
        value = ((value << 5) | _BASE32_ALPHABET.index(ch)) & 0x1FFF
        bits += 5
        if bits >= 8:
            bits -= 8
            data.append((value >> bits) & 0xFF)
    if not 4 <= len(data) <= 33 or int.from_bytes(bytes(data[:4]), "big") != _crc32(bytes(data[4:])):
        return False
    value = bits = 0
    encoded = []
    for byte in data:
        value = ((value << 8) | byte) & 0x1FFF
        bits += 8
        while bits >= 5:
            bits -= 5
            encoded.append(_BASE32_ALPHABET[(value >> bits) & 31])
    if bits:
        encoded.append(_BASE32_ALPHABET[(value << (5 - bits)) & 31])
    encoded = "".join(encoded)
    return "-".join(encoded[k:k + 5] for k in range(0, len(encoded), 5)) == text


def _namespace_limit_of(principal: str):
    """How many namespaces ``principal`` may own, or None when no limit applies (a principal on "*")."""
    if principal in _acl_read().get(WILDCARD_NAMESPACE, []):
        return None
    own = _load_json(_registry_file("_publisher_limits.json"), {}).get(principal) or {}
    return int(own.get("namespaces", PUBLISHER_NAMESPACES_MAX))


@update
def hand_over_package(args: text) -> text:
    """Hand a package from one publisher to another: a controller or a principal on ``_granters`` (the marketplace,
    when a listing changes hands).

    Args (JSON): {"root": "<kind>/<id>", "from": P, "to": Q}. ``root`` is a package's root, exactly ``<kind>/<id>``
    with kind ext, codex or assistant; ``ext/<id>`` and ``codex/<id>`` are one package, as for grants. Every namespace
    under the root (``<root>`` itself and ``<root>/...``) must be published by P, by its own list: a "*" grant is not
    a namespace's own and moves nothing. Then, all at once: Q takes P's place in each namespace's list, Q becomes the
    owner of each namespace P owned (so they count toward Q's limit of namespaces, not P's), and P's chunked uploads
    under the root are dropped. P can then neither store, delete nor finish an upload there. Files and their kept
    copies stay credited to whoever wrote them, and approvals stay as they are, since no file changes.

    Returns {"ok": true, "root", "from", "to", "namespaces": [handed over]}; an empty list when nothing is published
    under the root yet. Refused, with nothing changed, for a malformed root, a Q that is not a principal in canonical
    text (or is anonymous, "*", a name of the registry's or P itself), a namespace under the root that is not P's, or
    when Q would own more namespaces than its limit.
    """
    caller = ic.caller().to_str()
    if not ic.is_controller(ic.caller()) and caller not in _acl_read().get(GRANTERS_NAMESPACE, []):
        return json.dumps({"error": "Unauthorized: caller is not a controller or a granter"})
    params = json.loads(args)
    root, giver, taker = params.get("root"), params.get("from"), params.get("to")
    parts = root.split("/") if isinstance(root, str) else []
    if len(parts) != 2 or parts[0] not in DELEGABLE_KINDS or not _is_id_segment(parts[1]):
        return json.dumps({"error": "root must be exactly <kind>/<id> (kind one of "
                                    f"{', '.join(DELEGABLE_KINDS)}), a package's root"})
    if not isinstance(giver, str) or not giver:
        return json.dumps({"error": "from must be the principal the package is handed over from"})
    if (not isinstance(taker, str) or taker == WILDCARD_NAMESPACE or taker.startswith("_")
            or taker == ANONYMOUS_PRINCIPAL or not _canonical_principal(taker)):
        return json.dumps({"error": "to must be a principal in its canonical text form, not anonymous, \"*\" or a "
                                    "name of the registry's"})
    if taker == giver:
        return json.dumps({"error": "from and to are the same principal"})

    # Check everything first: then write it all, or nothing
    kinds = PACKAGE_KINDS if parts[0] in PACKAGE_KINDS else (parts[0],)
    roots = [f"{kind}/{parts[1]}" for kind in kinds]
    acl, namespaces = _load_acl(), _load_namespaces()
    under = sorted(ns for ns in set(namespaces) | set(acl)
                   if any(ns == r or ns.startswith(r + "/") for r in roots))
    not_givers = [ns for ns in under if giver not in acl.get(ns, [])]
    if not_givers:
        return json.dumps({"error": f"'{not_givers[0]}' under {root} is not published by {giver}: only a package "
                                    "whose every namespace the giver publishes can be handed over"})
    owned = [ns for ns in under if namespaces.get(ns, {}).get("owner") == giver]
    limit = _namespace_limit_of(taker)
    if limit is not None and owned:
        would_own = sum(1 for info in namespaces.values() if info.get("owner") == taker) + len(owned)
        if would_own > limit:
            return _limit_refusal(f"the namespaces {taker} owns, with this package's,", would_own, limit, "namespaces",
                                  "the registry's operator raises its limit first (set_publisher_limit)")

    for ns in under:
        acl[ns] = [taker if x == giver else x for x in acl[ns]]
        acl[ns] = [x for k, x in enumerate(acl[ns]) if x not in acl[ns][:k]]  # once each
    for ns in owned:
        namespaces[ns]["owner"] = taker
    if under:
        _save_acl(acl)
    if owned:
        _save_namespaces(namespaces)
    uploads = _load_json(_uploads_file(), {})
    for key, record in list(uploads.items()):
        ns = (record or {}).get("namespace", "")
        if (record or {}).get("by") == giver and any(ns == r or ns.startswith(r + "/") for r in roots):
            _drop_staging(key)
    return json.dumps({"ok": True, "root": root, "from": giver, "to": taker, "namespaces": under})


# ---------------------------------------------------------------------------
# Chunked upload — for files larger than store_file takes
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
# The assembly and its SHA-256 go forward together, with the bytes of the next chunk, in order (_append_chunk): a
# chunk that came early waits staged on disk and is hashed only when it is appended, and a chunk sent again changes
# nothing. Hashing a chunk costs about 85,000 instructions a byte (see HASH_BYTES_PER_MESSAGE), so one message
# appends at most HASH_BYTES_PER_MESSAGE bytes; staged chunks past that wait for the next call, store_file_chunk or
# finalize_chunked_file, which carries on (_fold_staged). finalize_chunked_file keeps the registry's sha256, with
# sha256_source "registry", and refuses the file when the uploader states another.
_active_uploads = {}


def _append_chunk(assembly: str, st: dict, data: bytes) -> None:
    """Append the next chunk to the assembly and to its hash."""
    with open(assembly, "ab") as out:
        out.write(data)
    _hash_feed(st["hash"], data)
    st["size"] += len(data)
    st["next"] += 1


def _fold_staged(namespace: str, path: str, st: dict, budget: int) -> None:
    """Append the staged chunks that now come next, while the bytes appended stay within ``budget``; the others stay
    staged for the next call."""
    assembly = _assembly_path(namespace, path)
    while st["next"] in st["staged"]:
        staged = _chunk_file_path(namespace, path, st["next"])
        if os.path.getsize(staged) > budget:
            return
        with open(staged, "rb") as f:
            data = f.read()
        st["staged"].discard(st["next"])
        st["staged_bytes"] = st.get("staged_bytes", 0) - len(data)
        _append_chunk(assembly, st, data)
        os.remove(staged)
        budget -= len(data)


def _uploads_file() -> str:
    """When each chunked upload in progress started, by staging key: what _sweep_staging reads."""
    return os.path.join(CHUNKS_DIR, "_uploads.json")


def _drop_staging(key: str) -> None:
    """Remove an upload's staged chunks and assembly, and forget it."""
    _active_uploads.pop(key, None)
    try:
        names = os.listdir(CHUNKS_DIR)
    except FileNotFoundError:
        names = []
    for name in names:
        if name.startswith(key + "_"):
            try:
                os.remove(os.path.join(CHUNKS_DIR, name))
            except FileNotFoundError:
                pass
    uploads = _load_json(_uploads_file(), {})
    if uploads.pop(key, None) is not None:
        _save_json(_uploads_file(), uploads)


# What one sweep does at most, so that it stays a small part of the message that runs it however many uploads were left
# unfinished: the uploads it forgets, and the staged files it removes. The next chunk call goes on.
SWEEP_UPLOADS_MAX = 8
SWEEP_FILES_MAX = SWEEP_UPLOADS_MAX * (CHUNK_WINDOW + 2)


def _sweep_staging() -> None:
    """Remove chunked uploads started more than a day ago and never finished, and staging no upload in progress
    can use (an upgrade clears the uploads in progress, so their staging cannot be continued): at most
    SWEEP_UPLOADS_MAX uploads and SWEEP_FILES_MAX files a message, oldest first, writing the uploads' record once."""
    uploads = _load_json(_uploads_file(), {})
    now = ic.time()
    # One the heap no longer knows was cut short by an upgrade: it cannot be continued.
    stale = [key for key, record in uploads.items()
             if key not in _active_uploads or now - int((record or {}).get("started", 0) or 0) > STAGING_MAX_AGE]
    for key in stale[:SWEEP_UPLOADS_MAX]:
        _active_uploads.pop(key, None)
        uploads.pop(key, None)
    if stale:
        _save_json(_uploads_file(), uploads)
    known = set(uploads) | set(_active_uploads)
    try:
        names = os.listdir(CHUNKS_DIR)
    except FileNotFoundError:
        return
    removed = 0
    for name in names:
        if removed >= SWEEP_FILES_MAX:
            break
        if name != "_uploads.json" and name.split("_", 1)[0] not in known:
            try:
                os.remove(os.path.join(CHUNKS_DIR, name))
                removed += 1
            except (FileNotFoundError, IsADirectoryError):
                pass


@update
def store_file_chunk(args: text) -> text:
    """Upload one chunk of a large file, assembling and hashing it incrementally.

    Chunks are expected in order (0, 1, 2, …); out-of-order chunks are staged on
    disk and folded in once the gap is filled, at most HASH_BYTES_PER_MESSAGE bytes
    a message (see the note above _active_uploads). A chunk is at most
    HASH_BYTES_PER_MESSAGE bytes. Chunk 0 starts the upload again, for whoever
    sends it; the other chunks, with the total_chunks chunk 0 gave, and
    finalize_chunked_file are the starter's own.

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
    stated_type = params.get("content_type") or None

    err = _write_target_error(namespace, path) or _require_publisher(namespace)
    if err:
        return err
    problem = _content_type_error(stated_type)
    if problem:
        return json.dumps({"error": problem})
    content_type = stated_type or _guess_content_type(path)
    if total_chunks < 1 or not 0 <= chunk_index < total_chunks:
        return json.dumps({"error": f"chunk_index {chunk_index} is not one of the {total_chunks} chunks: "
                                    f"number them 0 to {max(total_chunks, 1) - 1}"})
    how = "send the file in chunks of at most that many bytes"
    too_large = _too_large_to_hash(f"chunk {chunk_index}", _b64_size(data_b64), how)  # before it is decoded
    if too_large:
        return too_large

    try:
        data = base64.b64decode(data_b64)
    except Exception as e:
        return json.dumps({"error": f"Invalid base64: {e}"})
    too_large = _too_large_to_hash(f"chunk {chunk_index}", len(data), how)
    if too_large:
        return too_large

    _ensure_dirs()
    _sweep_staging()
    key = _staging_key(namespace, path)
    assembly = _assembly_path(namespace, path)
    st = _active_uploads.get(key)

    # (Re)start the streaming assembly on chunk 0, or if heap state was lost.
    if chunk_index == 0 or st is None:
        caller_str = ic.caller().to_str()
        busy = sum(1 for k, other in _active_uploads.items() if other.get("by") == caller_str and k != key)
        if busy >= UPLOADS_IN_PROGRESS_MAX and not ic.is_controller(ic.caller()):
            return _limit_refusal("the uploads you have in progress", busy + 1, UPLOADS_IN_PROGRESS_MAX, "uploads",
                                  "finish some first (an upload not finished in a day is removed)")
        _drop_staging(key)
        open(assembly, "wb").close()  # truncate any prior partial assembly
        st = {
            "next": 0,
            "total": total_chunks,
            "content_type": content_type,
            "size": 0,
            "staged": set(),
            "staged_bytes": 0,
            "by": caller_str,
            "hash": hashlib.sha256(),  # of the assembly so far
        }
        _active_uploads[key] = st
        uploads = _load_json(_uploads_file(), {})
        uploads[key] = {"namespace": namespace, "path": path, "started": ic.time(), "by": caller_str}
        _save_json(_uploads_file(), uploads)

    # An upload is its starter's: chunk 0 starts one (again) for whoever sends it, the other chunks and finalize are
    # the starter's own, and its number of chunks is the one chunk 0 gave.
    if st.get("by") != ic.caller().to_str():
        return json.dumps({"error": f"Unauthorized: the upload of {namespace}/{path} in progress was started by "
                                    "another principal: start your own with chunk 0"})
    if total_chunks != st["total"]:
        return json.dumps({"error": f"total_chunks {total_chunks} is not the {st['total']} chunk 0 gave this upload: "
                                    "start it again with chunk 0"})
    if chunk_index > st["next"] + CHUNK_WINDOW:
        return json.dumps({"error": f"chunk {chunk_index} is more than {CHUNK_WINDOW} ahead of chunk {st['next']}, "
                                    "the next one expected: send the chunks in order"})
    so_far = st["size"] + st.get("staged_bytes", 0) + len(data)
    refused = _manifest_refusal(namespace, path, so_far) or _upload_refusal(namespace, path, so_far,
                                                                            ic.caller().to_str())
    if refused:
        _drop_staging(key)
        return refused

    budget = HASH_BYTES_PER_MESSAGE
    if chunk_index == st["next"]:
        _append_chunk(assembly, st, data)
        budget -= len(data)
    elif chunk_index > st["next"]:
        # Arrived early — stage on disk until the preceding chunks land.
        if chunk_index not in st["staged"]:
            with open(_chunk_file_path(namespace, path, chunk_index), "wb") as f:
                f.write(data)
            st["staged"].add(chunk_index)
            st["staged_bytes"] = st.get("staged_bytes", 0) + len(data)
    # chunk_index < next => duplicate/replay; already assembled, ignore.
    # Staged chunks that now come next, as far as this message may hash.
    _fold_staged(namespace, path, st, budget)

    return json.dumps({
        "ok": True,
        "chunk_index": chunk_index,
        "uploaded": st["next"],
        "total_chunks": total_chunks,
    })


@update
def finalize_chunked_file(args: text) -> text:
    """Finalize a streamed upload: promote the assembled file and record metadata.

    The file was assembled and hashed incrementally by store_file_chunk, so this
    is a cheap metadata operation, after appending the staged chunks still to come
    (at most HASH_BYTES_PER_MESSAGE bytes; a reply with "again": true asks to call
    it again). It keeps the registry's sha256, marked sha256_source "registry". An
    optional `sha256` the uploader states must be the same, or nothing is stored.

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
    if st.get("by") != ic.caller().to_str():
        return json.dumps({"error": f"Unauthorized: the upload of {namespace}/{path} in progress was started by "
                                    "another principal"})
    _fold_staged(namespace, path, st, HASH_BYTES_PER_MESSAGE)
    if st["next"] != st["total"]:
        if st["next"] in st["staged"]:
            return json.dumps({
                "error": f"Not finished yet: assembled {st['next']} of {st['total']} chunks; the others are here, "
                         "and finalize_chunked_file appends them a few at a time: call it again",
                "again": True, "uploaded": st["next"], "total_chunks": st["total"],
            })
        return json.dumps({
            "error": f"Incomplete upload: assembled {st['next']} of {st['total']} chunks"
        })

    assembly = _assembly_path(namespace, path)
    if not os.path.exists(assembly):
        _active_uploads.pop(key, None)
        return json.dumps({"error": f"Assembly file missing for {namespace}/{path}"})

    refused = _manifest_refusal(namespace, path, st["size"])
    if not refused and path == "manifest.json" and namespace.split("/")[0] in DELEGABLE_KINDS:
        with open(assembly, "rb") as f:  # at most MANIFEST_BYTES_MAX bytes
            refused = _manifest_refusal(namespace, path, st["size"], f.read())
    if refused:
        _drop_staging(key)
        return refused
    sha256 = st["hash"].hexdigest()
    stated = str(params.get("sha256") or "").strip().lower()
    if stated and stated != sha256:
        _drop_staging(key)
        return json.dumps({"error": f"{namespace}/{path}: the sha256 of the {st['size']:,} bytes the registry received "
                                    f"is {sha256}, not the {stated} stated; nothing was stored: upload the file again"})

    caller_str = ic.caller().to_str()
    refused = _namespace_limit_refusal(namespace, caller_str)
    if not refused:
        _index_namespace(namespace)
        meta = _load_meta(namespace)
        refused, keep = _make_room(namespace, path, meta, st["size"], caller_str, finishing=key,
                                   content_type=st["content_type"] or _guess_content_type(path))
    if refused:
        _drop_staging(key)
        return refused
    _ensure_namespace_exists(namespace, caller_str)
    old_info = meta.get("files", {}).get(path)

    if keep:
        _archive_current_version(namespace, path, meta)

    fp = _file_path(namespace, path)
    os.makedirs(os.path.dirname(fp), exist_ok=True)
    _move_file(assembly, fp)  # move, not copy where possible — avoids re-reading
    uploads = _load_json(_uploads_file(), {})
    if uploads.pop(key, None) is not None:
        _save_json(_uploads_file(), uploads)

    total_size = st["size"]
    content_type = st["content_type"] or _guess_content_type(path)
    _active_uploads.pop(key, None)

    now = ic.time()
    prev_version = old_info.get("current_version", 0) if old_info else 0
    new_version = prev_version + 1

    history = (old_info.get("history", []) if old_info else [])[:]
    if old_info and keep:
        history.append({
            "version": prev_version,
            "size": old_info.get("size", 0),
            "sha256": old_info.get("sha256", ""),
            "sha256_source": _sha256_source(old_info),
            "content_type": old_info.get("content_type", ""),
            "updated": old_info.get("updated", 0),
            "by": _writer(old_info, namespace),
        })

    meta.setdefault("files", {})[path] = {
        "size": total_size,
        "content_type": content_type,
        "sha256": sha256,
        "sha256_source": SHA256_BY_REGISTRY,
        "updated": now,
        "current_version": new_version,
        "history": history,
        "by": caller_str,
    }
    _trim_old_versions(namespace, path, meta)
    _save_meta(namespace, meta)
    _add_publisher_bytes({caller_str: total_size})
    _record_namespace(namespace, meta, manifest_changed=path == "manifest.json")

    return json.dumps({
        "ok": True,
        "namespace": namespace,
        "path": path,
        "size": total_size,
        "sha256": sha256,
        "sha256_source": SHA256_BY_REGISTRY,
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


_URL_SAFE = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~")


def _percent_decode(value: str) -> str:
    out, i = bytearray(), 0
    while i < len(value):
        ch = value[i]
        if ch == "%" and len(value) - i >= 3 and all(c in "0123456789abcdefABCDEF" for c in value[i + 1:i + 3]):
            out.append(int(value[i + 1:i + 3], 16))
            i += 3
            continue
        out.extend(b" " if ch == "+" else ch.encode("utf-8"))
        i += 1
    return out.decode("utf-8", "replace")


def _percent_encode(value: str) -> str:
    return "".join(ch if ch in _URL_SAFE else "".join(f"%{b:02X}" for b in ch.encode("utf-8", "replace"))
                   for ch in value)


def _query_value(query: str, name: str) -> str:
    """The value of ``name`` in a URL's query string, decoded, or ""."""
    for pair in query.split("&"):
        key, _, value = pair.partition("=")
        if _percent_decode(key) == name:
            return _percent_decode(value)
    return ""


def _handle_http(req: dict) -> dict:
    """Shared logic for http_request and http_request_update."""
    method = req["method"].upper()
    url = req["url"]
    path = url.split("?")[0].lstrip("/")
    query = url.split("?", 1)[1] if "?" in url else ""

    if method == "OPTIONS":
        return _http_response(204, b"", "text/plain")

    if not path:
        body = list_namespaces().encode("utf-8")
        return _http_response(200, body, "application/json")

    # Catalog routes the realm package manager fetches. These are not files. A page at a time, by id: ?after=<id> gives
    # the page after <id>, and X-Next-After the after of the next page while there is one.
    if path in ("api/extensions", "api/codices"):
        listing = "extensions" if path == "api/extensions" else "codices"
        items, after = _listing_page(listing, _query_value(query, "after"))
        headers = [("Access-Control-Expose-Headers", "X-Next-After")]
        if after is not None:
            headers.append(("X-Next-After", _percent_encode(after)))
        return _http_response(200, items.encode("utf-8"), "application/json", headers)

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
        size = os.path.getsize(fp)
        if size > HTTP_BODY_MAX:  # before it is read
            body = _too_large_to_return(f"{namespace}/{file_path}", size, HTTP_BODY_MAX, "one HTTP reply").encode()
            return _http_response(413, body, "application/json")
        with open(fp, "rb") as f:
            content = f.read()
    except (FileNotFoundError, IsADirectoryError):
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
