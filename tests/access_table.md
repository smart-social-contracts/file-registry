# Who may call what: file-registry

Every public method of the canister (`ic_file_registry.did`), against every kind of caller. The expected answer comes
from the README and from what the method is for; `tests/test_access_table.py` calls each method as each caller and
compares. A method in the `.did` without a row, or a row without a method, fails that test.

Callers, as the test sets them up:

- **anonymous**: the anonymous principal.
- **stranger**: a signed-in principal with no grant.
- **publisher**: a publisher of the namespace the call names (`ext/pkg/1.0.0`, and `ext/pkg` for the overlap case).
- **other publisher**: a publisher of another namespace (`ext/other/1.0.0`) only.
- **operator `*`**: the fleet publisher, granted the namespace `*`.
- **granter**: a principal on `_granters` (the marketplace).
- **approver**: a principal on `_approvers` (the marketplace's approval key).
- **realm**: a realm backend that reads packages; it holds no grant.
- **controller**: a controller of the canister.

Cells: `allowed`, `refused` (refused for lack of permission, and nothing stored changed), `invalid` (refused for every
caller because no file may have that name; a plain error, and nothing stored changed), or `open Qn: code allows` /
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
| list_extensions_page | allowed | allowed | allowed | allowed | allowed | allowed | allowed | allowed | allowed | public package catalog, a page at a time |
| list_codices | allowed | allowed | allowed | allowed | allowed | allowed | allowed | allowed | allowed | public package catalog |
| list_codices_page | allowed | allowed | allowed | allowed | allowed | allowed | allowed | allowed | allowed | public package catalog, a page at a time |
| latest_version | allowed | allowed | allowed | allowed | allowed | allowed | allowed | allowed | allowed | public package catalog |
| get_extension_manifest | allowed | allowed | allowed | allowed | allowed | allowed | allowed | allowed | allowed | public package catalog |
| get_stats | allowed | allowed | allowed | allowed | allowed | allowed | allowed | allowed | allowed | public |
| list_file_versions | allowed | allowed | allowed | allowed | allowed | allowed | allowed | allowed | allowed | public, like the file itself |
| get_file_at_version | allowed | allowed | allowed | allowed | allowed | allowed | allowed | allowed | allowed | public, like the file itself |
| get_acl | allowed | allowed | allowed | allowed | allowed | allowed | allowed | allowed | allowed | public by the README |
| get_namespace_approval | allowed | allowed | allowed | allowed | allowed | allowed | allowed | allowed | allowed | public: realms check it |
| get_namespace_approval_icc | allowed | allowed | allowed | allowed | allowed | allowed | allowed | allowed | allowed | the same read for canisters |
| store_file | refused | refused | allowed | refused | allowed | refused | refused | refused | allowed | publisher or controller |
| store_file [registry records] | invalid | invalid | invalid | invalid | invalid | invalid | invalid | invalid | invalid | namespace `""`, path `_acl.json` |
| store_file [inside another namespace] | invalid | invalid | invalid | invalid | invalid | invalid | invalid | invalid | invalid | namespace `ext/pkg`, path `1.0.0/new.txt`: a file of `ext/pkg/1.0.0` |
| delete_file | refused | refused | allowed | refused | allowed | refused | refused | refused | allowed | publisher or controller |
| delete_file [registry records] | invalid | invalid | invalid | invalid | invalid | invalid | invalid | invalid | invalid | namespace `""`, path `_acl.json` |
| update_namespace | refused | refused | refused | refused | refused | refused | refused | refused | allowed | controller only |
| delete_namespace | refused | refused | refused | refused | refused | refused | refused | refused | allowed | controller only |
| grant_publish | refused | refused | refused | refused | refused | allowed | refused | refused | allowed | a granter, for a version namespace of a package the grantee publishes |
| set_namespace_approval | refused | refused | refused | refused | refused | refused | allowed | refused | allowed | an approver, naming the package digest the reviewer saw; a controller may leave the digest out, and its record names the controller, whom realms do not trust by default |
| revoke_publish | refused | refused | refused | refused | refused | refused | refused | refused | allowed | controller only |
| hand_over_package | refused | refused | refused | refused | refused | allowed | refused | refused | allowed | a granter or a controller: the publisher's package `ext/pkg` to another principal |
| set_publisher_limit | refused | refused | refused | refused | refused | refused | refused | refused | allowed | controller only: one publisher's namespaces and bytes |
| get_publisher_usage | allowed | allowed | allowed | allowed | allowed | allowed | allowed | allowed | allowed | public: what a publisher has and may have |
| store_file_chunk | refused | refused | allowed | refused | allowed | refused | refused | refused | allowed | publisher or controller |
| store_file_chunk [registry records] | invalid | invalid | invalid | invalid | invalid | invalid | invalid | invalid | invalid | namespace `""`, path `_acl.json` |
| store_file_chunk [another's upload] | refused | refused | allowed | refused | refused | refused | refused | refused | refused | chunk 1 of the publisher's upload: only its starter goes on with an upload (chunk 0 starts one for anyone who may write) |
| finalize_chunked_file | refused | refused | allowed | refused | allowed | refused | refused | refused | allowed | publisher or controller, finalizing its own upload |
| finalize_chunked_file [another's upload] | refused | refused | allowed | refused | refused | refused | refused | refused | refused | the publisher's upload: only its starter finalizes it |
| finalize_chunked_file [registry records] | invalid | invalid | invalid | invalid | invalid | invalid | invalid | invalid | invalid | namespace `""`, path `_acl.json` |
| http_request | allowed | allowed | allowed | allowed | allowed | allowed | allowed | allowed | allowed | public HTTP; asks for an update |
| http_request_update | allowed | allowed | allowed | allowed | allowed | allowed | allowed | allowed | allowed | public HTTP |
| __get_candid_interface_tmp_hack | allowed | allowed | allowed | allowed | allowed | allowed | allowed | allowed | allowed | built in by basilisk; not called here |

## Open questions

None.

## Decided

- **Q1** (24 Dec): no caller may write a file outside one namespace's own folder. A namespace has plain segments and does
  not start with `_`; a path has plain segments and is not `_meta.json` or under `__versions/`; a write may not land in
  another namespace's folder, and a new namespace may not contain one that holds files.
- **Q2** (24 Dec): an approval ends with any write to the namespace, whatever hash the write states. It is bound to each
  file's version as well as its hash; one recorded without versions counts as not approved.
- **Q3** (24 Dec): a controller may record an approval; realms trust only the approvers they list. The README lists
  the method.
