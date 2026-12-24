# Who may call what: file-registry

Every public method of the canister (`ic_file_registry.did`), against every kind of caller. The expected answer comes
from the README and from what the method is for; `tests/test_access_table.py` calls each method as each caller and
compares. A method in the `.did` without a row, or a row without a method, fails that test.

Callers, as the test sets them up:

- **anonymous**: the anonymous principal.
- **stranger**: a signed-in principal with no grant.
- **publisher**: a publisher of the namespace the call names (`ext/pkg/1.0.0`; `uploads` for the chunked upload).
- **other publisher**: a publisher of another namespace (`ext/other/1.0.0`) only.
- **operator `*`**: the fleet publisher, granted the namespace `*`.
- **granter**: a principal on `_granters` (the marketplace).
- **approver**: a principal on `_approvers` (the marketplace's approval key).
- **realm**: a realm backend that reads packages; it holds no grant.
- **controller**: a controller of the canister.

Cells: `allowed`, `refused` (refused for lack of permission, and nothing stored changed), or `open Qn: code allows` /
`open Qn: code refuses` where the code does not do what the docs lead one to expect. The test holds an open cell to what
the code does today, so it stays visible until the question is decided. A row name with `[…]` is a second case of the
same method with other arguments.

| method | anonymous | stranger | publisher | other publisher | operator `*` | granter | approver | realm | controller | notes |
|---|---|---|---|---|---|---|---|---|---|---|
| list_namespaces | allowed | allowed | allowed | allowed | allowed | allowed | allowed | allowed | allowed | public catalog |
| list_files | allowed | allowed | allowed | allowed | allowed | allowed | allowed | allowed | allowed | public |
| get_file | allowed | allowed | allowed | allowed | allowed | allowed | allowed | allowed | allowed | public |
| get_file_size | allowed | allowed | allowed | allowed | allowed | allowed | allowed | allowed | allowed | public, like get_file |
| get_file_chunk | allowed | allowed | allowed | allowed | allowed | allowed | allowed | allowed | allowed | public, like get_file |
| get_file_size_icc | allowed | allowed | allowed | allowed | allowed | allowed | allowed | allowed | allowed | the same read for canisters |
| list_files_icc | allowed | allowed | allowed | allowed | allowed | allowed | allowed | allowed | allowed | the same read for canisters |
| get_file_chunk_icc | allowed | allowed | allowed | allowed | allowed | allowed | allowed | allowed | allowed | the same read for canisters |
| list_extensions | allowed | allowed | allowed | allowed | allowed | allowed | allowed | allowed | allowed | public package catalog |
| list_codices | allowed | allowed | allowed | allowed | allowed | allowed | allowed | allowed | allowed | public package catalog |
| latest_version | allowed | allowed | allowed | allowed | allowed | allowed | allowed | allowed | allowed | public package catalog |
| get_extension_manifest | allowed | allowed | allowed | allowed | allowed | allowed | allowed | allowed | allowed | public package catalog |
| get_stats | allowed | allowed | allowed | allowed | allowed | allowed | allowed | allowed | allowed | public |
| list_file_versions | allowed | allowed | allowed | allowed | allowed | allowed | allowed | allowed | allowed | public, like the file itself |
| get_file_at_version | allowed | allowed | allowed | allowed | allowed | allowed | allowed | allowed | allowed | public, like the file itself |
| get_acl | allowed | allowed | allowed | allowed | allowed | allowed | allowed | allowed | allowed | public by the README |
| get_namespace_approval | allowed | allowed | allowed | allowed | allowed | allowed | allowed | allowed | allowed | public: realms check it |
| get_namespace_approval_icc | allowed | allowed | allowed | allowed | allowed | allowed | allowed | allowed | allowed | the same read for canisters |
| store_file | refused | refused | allowed | refused | allowed | refused | refused | refused | allowed | publisher or controller |
| store_file [registry records] | refused | refused | refused | refused | open Q1: code allows | refused | refused | refused | open Q1: code allows | namespace `""`, path `_acl.json` |
| delete_file | refused | refused | allowed | refused | allowed | refused | refused | refused | allowed | publisher or controller |
| update_namespace | refused | refused | refused | refused | refused | refused | refused | refused | allowed | controller only |
| delete_namespace | refused | refused | refused | refused | refused | refused | refused | refused | allowed | controller only |
| grant_publish | refused | refused | refused | refused | refused | allowed | refused | refused | allowed | a granter, for a version namespace of a package the grantee publishes |
| set_namespace_approval | refused | refused | refused | refused | refused | refused | allowed | refused | open Q3: code allows | approver; the README does not list the method |
| revoke_publish | refused | refused | refused | refused | refused | refused | refused | refused | allowed | controller only |
| store_file_chunk | refused | refused | allowed | refused | allowed | refused | refused | refused | allowed | publisher or controller |
| finalize_chunked_file | refused | refused | allowed | refused | allowed | refused | refused | refused | allowed | publisher or controller |
| http_request | allowed | allowed | allowed | allowed | allowed | allowed | allowed | allowed | allowed | public HTTP; asks for an update |
| http_request_update | allowed | allowed | allowed | allowed | allowed | allowed | allowed | allowed | allowed | public HTTP |
| __get_candid_interface_tmp_hack | allowed | allowed | allowed | allowed | allowed | allowed | allowed | allowed | allowed | built in by basilisk; not called here |

## Open questions

- **Q1.** `store_file` (and the other writes) take any namespace text, `""` included, and write `/registry/<namespace>/<path>`. So a
  caller who may publish on namespace `""` (the operator on `*`, or a controller) can overwrite the registry's own
  records: `_acl.json`, `_approvals.json`, `_namespaces.json`. The README has the ACL changed only by `grant_publish` and
  `revoke_publish`, and approvals by an approver. I would expect every caller to be refused there.
- **Q2.** Not a cell: `finalize_chunked_file` stores the sha256 the uploader states, and an approval stays valid while the
  stored hashes are the approved ones. A publisher of an approved namespace can replace a file through a chunked upload
  that states the old hash, and the approval still holds. I would expect an approval to end when the content changes.
  Today a chunked upload works only into a namespace without `/` (its staging file sits under `_chunks/<namespace>…`,
  whose folders nothing creates), so package namespaces such as `ext/<id>/<version>` are not reached yet; they would be
  once that is fixed.
- **Q3.** `set_namespace_approval` is not in the README. Its docstring allows a controller as well as an approver. A
  controller's approval names the controller as approver, which realms do not trust by default.
