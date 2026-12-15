# Storage and operations requirements (`STO`)

**STO-01 (M1)** The storage-location wrapper `StorageLocation(url, storage_options)`
provides `open_read`, `write` (direct; staged writes use a unique `.hp-tmp`
path, see [operations](../../design/operations.md)), `md5` (streamed, 8 MiB chunks), `info` (size, mtime), `exists`,
`rm` and `list_files`. Tested on `file://` and `memory://`.
*Verify:* unit tests on `file://` and `memory://`.

**STO-02 (M3)** Azure Blob is the canonical cloud backend for the slow
integration tests: the STO-07 conformance suite runs against Azurite
(`mcr.microsoft.com/azure-storage/azurite`), as do indexing tests and the
Docker e2e test (DEP-03). Nothing in hp is specific to Azure apart from the
isolated table in `storage/backends.py` (STO-06).
*Verify:* integration tests against Azurite.

**STO-06 (M3)** Storage is generic over fsspec. `StorageLocation`, the client,
the services and the indexer use only the generic fsspec filesystem API
(`open`, `info`, `ls`, `exists`, `rm`, `mv`, `makedirs`, `copy`). The only
backend-specific knowledge — which protocols are object stores (for
`create_root: auto`), whether `mv` replaces its destination, and how to read a backend-reported md5 from `info`
metadata, native free-space queries and same-filesystem copy capability —
lives in one module, `heliopuddle/storage/backends.py`. Supported
out of the box through fsspec and the `heliopuddle[all]` extras: local
(`file://`), SMB (`smb://`), SFTP (`sftp://`), S3 (`s3://`), Azure Blob
(`az://`, `abfs://`) and GCS (`gs://`, `gcs://`). Any other fsspec backend works
once its package is installed. Creating a missing root follows STO-08.
*Verify:* a unit test fails if a protocol name or backend package appears in
`src/` outside `storage/backends.py`; a smoke test that each of the six target
protocols resolves to an importable fsspec filesystem class.

**STO-07 (M3)** One storage conformance suite runs unchanged against every test
backend: direct and staged writes (unique staging paths, abort on source
failure, replacing and non-replacing moves), read, md5, `info`, `exists`,
`rm`, recursive `list_files`, a missing prefix, a missing root (with
`create_root: false` a clear error and nothing created; `auto`/`true` as STO-08
says for the backend type) and paths outside the root rejected.
*Verify:* memory and local in unit tests; Azurite in integration tests.

**STO-08 (M3)** Each storage location has `create_root: auto | true | false`
(default `auto`). With `auto` a missing root is created for directory-style
backends (local, SMB, SFTP, any non-object store) but not for object stores
(S3, Azure, GCS); `true` always tries to create it; `false` never does. Roots
are checked and created at startup for every active storage location, and a
missing root that cannot be created stops startup with a message naming the
storage location and URL. A root that goes missing later is recreated per the
setting on the next write, or raises `StorageRootMissingError`. Only
`backends.is_object_store` decides `auto` (STO-06 holds). A local root that
is, contains or lies inside the server's data directory or config directory,
or contains an SQLite database file kept elsewhere, is refused (amended M7): it
would serve the signing key, the databases, the embedded Prefect server's
block secrets or the project files. The default project's storage inside the
data directory is the one exception. A literal one stops startup; one resolved from Prefect blocks makes
the storage location incomplete. Which other local roots are allowed at all is
STO-24.
*Verify:* unit tests on local/memory (auto creates, false errors, recreated on
write) and a fake object store (auto does not create); CLI start fails fast;
Azurite: `auto` does not create a container, `true` does.

**STO-09 (M3)** Path ownership ([operations](../../design/operations.md)). One operation at a time owns a
(project, path, storage location) through the copy state plus an `op_token`
and `op_deadline`: a new-file upload (`pending` with a token), an overwrite
(`overwriting`) or a delete (`deleting`). Other operations get `409 busy`; the
index skips owned paths. New files are written straight to the final path by
the reservation holder only, unless an object already exists there, when the
write is staged and published like an overwrite (an existing object is never
written over). Reserve, renew, abort and complete endpoints
exist; expired reservations are repaired without removing content that
matches the reserved hash.
*Verify:* deterministic phase-interleaving tests: two clients on an absent path
→ exactly one owns it and the winner's bytes and record survive; expiry and
takeover; crash before complete. Assertions cover store and DB state.

**STO-10 (M3)** Overwrite publication ([operations](../../design/operations.md)): at every step either the complete
original or the complete verified new content is at the final path; replacing
and non-replacing moves follow `backends.move_replaces`; orphaned staged and
backup files are repaired by the full index; on failure the copy returns to
`available` with the original.
*Verify:* fault injection at each publish step on a replacing and a
non-replacing fake filesystem and on Azurite; invariant: final hash ∈ {old,
new} and DB hash = store hash.

**STO-11 (M3)** Every staged write uses a unique `<path>.<id>.hp-tmp`; only its
owner cleans it up.
*Verify:* concurrent identical staged writes both behave correctly; no
cross-cleanup.

**STO-12 (M3)** A source failure part-way through a write never commits partial
bytes over an existing object; partial new-file uploads never become
`available` and are cleaned up.
*Verify:* a source that yields some bytes then raises, against a real s3fs
writer with network calls intercepted and against memory/local; the existing
final object is unchanged.

**STO-13 (M3)** A delete removes a store object only if it matches hp's last
observation of that copy, guarded by generation; a stale delete never removes
newer content.
*Verify:* interleaving tests (delete vs re-upload); storage-URL-change
scenario.

**STO-03 (M4)** A move never deletes the source before the destination hash
is verified. It snapshots source generation/hash and a changed source is
never deleted.
*Verify:* fault injection at each step (space check, copy, verify, mark
available, source delete); every pre-delete failure leaves the source intact
and its state unchanged. A failed store removal retains the source and uses
the guarded delete's incomplete state. Cover source changes during transfer,
renewal failure, changed endpoint URLs and repair after an interrupted move.

**STO-04 (M4)** Same-hash destinations are verified and marked available
without writing. Different hashes: skip a newer destination when
`update_only_if_newer`; otherwise replace with `overwrite`, else mark unknown
and report a skip. `check_for_space` (default true) requires source size plus
overhead (default 2GB), taking the smaller native/quota value.
*Verify:* table-driven unit tests.

**STO-14 (M4)** `backends.free_space(fs, path)` reports native free space for
local (`disk_usage`), SMB (volume-size query) and SFTP (`statvfs@openssh.com`).
Optional storage-location quota works on any backend: quota minus indexed
size. Object stores without quota are unlimited.
*Verify:* shared conformance tests on local and fake backends, plus Azurite
with quota.

**STO-15 (M6A)** **Symlinks are never followed.** Listing a local or SFTP
storage location skips symlinked files and directories and anything else that
is not a regular file or directory (FIFOs, sockets, devices; amended M7);
reading, writing, moving, deleting, `info` or `exists` of a path that is, or
lies below, a symlink inside the root, or that is such a special file, raises
`SymlinkError`. On SFTP each component is checked with `lstat` over the
connection. On local storage every read, write, move, delete and failed-write
cleanup, and the CDF/Parquet preview child, opens each directory below the
root without following links and acts relative to it (`openat`, `unlinkat`,
`renameat`), and local transfers stream through those opens instead of
`fs.copy`, so a link swapped in after the check cannot redirect them; a FIFO
is refused without blocking. An rclone `sftp` remote must set `skip_links = true` and a `local`
remote must not set `copy_links`, or the remote (and any remote wrapping it) is
refused as in STO-25. The root itself may be a symlink. A local delete
opens each directory below the root without following links and removes the
file relative to its directory, so a directory swapped for a link after the
check cannot redirect it (amended M7). A delete that meets a link leaves the
copy in the store and reports it `unknown`. Only `backends.py` knows which
protocols have links.
*Verify:* unit tests with links to a file and a directory outside the root and
a FIFO, on local storage and an SFTP stand-in, including a link swapped in
after the check and an API delete of a file behind a planted link; rclone
`skip_links`/`copy_links` refusals, direct, inline and overridden.

**STO-16 (M6A)** **Storage URLs are redacted.** The password in a storage URL's
user info (and secret query values) is replaced by `***` in every exception message
and log line that formats the URL, including startup errors and backend error text
quoted in them. Credentials belong in `storage_options` (`${ENV}`).
*Verify:* unit tests of `redact_url`, `redact_text`, the root-missing error and the
startup error.

**STO-05 (M7)** **rclone storage locations.** `rclone://<remote>/<path>`
is an fsspec backend (`heliopuddle.storage.rclone`) over a local `rclone rcd`
(STO-20). Reads stream with HTTP Range from `--rc-serve`. Writes spool to a
local file (computing md5) and commit with `operations/copyfile` from the
spool, so a failing source never reaches the remote. `mv` replaces an existing
destination. Free space comes from `operations/about` when the backend
reports it, otherwise it is unknown (the storage-location `quota` applies).
Each rclone storage location has `verify: auto | native | content | size`
(default `auto`): `native` compares the provider's own hash of the stored
object (`operations/stat` with hashes) with the same hash of the local spool
(`operations/hashsum`); `content` reads the destination back (md5); `size`
compares sizes; `auto` is `native` when the backend reports a hash and
`content` otherwise. A provider-computed hash of the stored bytes counts as
verifying the destination hash (STO-03). An rclone storage location cannot be
a project's first storage location (a literal URL is a config error; a block
or Secret that resolves to one makes the storage location incomplete) and is
never accessed directly by clients (`direct_access: false` in the API, decided
from the resolved URL and `false` while it cannot be resolved).
*Verify:* the STO-07 conformance suite through rclone's webdav backend against
a WebDAV container (integration); unit tests against a fake rc server for
spool, abort, verify modes, `about` fallbacks and errors.

**STO-17 (M7)** **SFTP through fsspec.** `sftp://` storage locations use
fsspec's `SFTPFileSystem` with no SFTP-specific code beyond the tables in
`storage/backends.py`.
*Verify:* the STO-07 conformance suite against an OpenSSH server container
(integration), plus replacing moves (`posix-rename`), `statvfs` free space, `create_root:
auto` creating the root, and key and password authentication.

**STO-18 (M7)** **Credentials from config, environment or Prefect.** In a
storage location's `url` and every string of its `storage_options`:
literal values, `${VAR}`/`${VAR:-default}` (resolved at load; an unset
variable stops startup, as before), and `{{ prefect.blocks.secret.<name> }}`
(a Prefect Secret block). A `${VAR}` value is literal text, never a
placeholder, even when it holds `{{` or `}}`; in the YAML (and a block's
basepath and settings) `{{{{` and `}}}}` are literal `{{` and `}}`. A value
that is only the placeholder takes the
secret's JSON value when it holds JSON (so a whole `storage_options` mapping
can come from one block). Blocks are resolved lazily when a storage location
is used and cached for 60s, so a block created after startup works without a
restart. A missing block, or Prefect being unreachable, never stops startup:
the storage location is `incomplete`, the startup root check skips it with a
warning (any other root-check failure of a storage location that uses blocks
is a warning too, since it is fixed in the Prefect UI), runs that use it fail with a message naming the file, field and
block, API calls that need it return `409 storage_location_incomplete`, the
storage-locations API returns `status: incomplete` and `problems`, and the UI
storage pages show a warning. Resolved values are redacted like the URL
(STO-16).
*Verify:* unit tests with a fake block resolver (expansion, JSON, cache expiry,
incomplete status, 409, UI warning); integration test on the Prefect harness:
start without the block, see the warning, create it, use the storage location
without a restart.

**STO-19 (M7)** **Prefect RemoteFileSystem blocks.** `block: <name>` on a storage
location loads a Prefect `RemoteFileSystem` block: `basepath` is the `url` and
`settings` the `storage_options`. Placeholders in the block's values and in
the inline `storage_options` are expanded (each once: a secret's own value is
never expanded), then the inline options are merged over the block's settings. `block` with `url` is a
config error. A missing block marks the storage location `incomplete`
(STO-18). When the root a block (or a whole-URL Secret) resolves to changes,
even after startup, the storage location is reset as for a changed `url`
(SVC-12): copies pending re-check, generations bumped, index progress
dropped, and an adoption full index is submitted at once to re-check them
(no restart needed). The comparison uses the credential-free root stored in
`storage_location.resolved_root`.
*Verify:* unit tests with a fake resolver (including a moved root resetting the
copies); integration test with a real block.

**STO-20 (M7)** **One rcd per rclone config, started locally.** Every
interaction with an rclone storage location runs inside the rclone session of
its config: hold one slot of the Prefect global concurrency limit
`rclone:<config>` (limit 1; `<config>` is the config block name or `file:<first 12 hex of the sha256 of the absolute path>`, since limit names cannot contain `/`),
start `rclone rcd` on this machine with a private temp copy of the config,
use it, stop it, save changed config back and release. So across all
processes and nodes only one rcd uses a given config at a time, and
different configs (normally different projects) run in parallel. The config
comes from `storage_options.config_block` (a prefect-managedfiletransfer
`RCloneConfigFileBlock` document: `remote_name`, `config_file_contents`) or
`storage_options.config_file`. A config rclone changed (a refreshed token) is
saved back to its block or file as soon as the change appears and again
after every session, including failed ones, merging only the keys rclone
changed into the source as it is then (a key also edited in the source
meanwhile keeps the source's value). Sessions are shared within a process and
re-entrant. A session whose rcd died closes and the next call starts a new
one. A session gives up its slot after `HELIOPUDDLE_RCLONE_MAX_HOLD` (default
`5m`): its calls in progress finish, and later calls wait for the slot again,
so other nodes get a turn. Flow tasks wait without limit; API requests wait
at most `HELIOPUDDLE_RCLONE_API_WAIT` (default `30s`) in all, one deadline for
every wait of the request (another session, the lock and rcd start) until
its response starts, and then return `503` with `Retry-After`; a request
that gives up never stops a session other callers use. A missing config
block marks the storage location `incomplete`.
*Verify:* unit tests (session lifecycle, write-back on failure, prompt and
merged write-back, re-entrancy, parallel sessions, a dead rcd, max hold, one
deadline per request); integration test with two processes
on one external Prefect: rcd lifetimes on one config never overlap, on two
configs they can.

**STO-21 (M7)** **Token write-back with a real rclone.** An OAuth remote whose
token has expired and whose `token_url` points at a fake local token endpoint
is refreshed by rclone during a session, and the new token is in the config
block after the session, even though the backend call itself fails.
*Verify:* integration test with a fake local token endpoint, a Prefect block
and the rclone binary.

**STO-23 (M7, amended M7A)** **A storage location can hold one project folder.**
`paths.project_subfolder: <folder>` (default empty: the whole project; moved
from the top-level `path_prefix` in M7A) says that the
storage location's root holds the project folder `<folder>`: the project path
`<folder>/x.csv` is stored at `<root>/x.csv`, and a path outside the folder can
never have a copy there. The mapping is in `StorageLocation` alone, so it
applies to every backend (fsspec or rclone), and every path in the API, the
DB, rules and listings stays a project path. The subfolder is a plain relative
folder (no `..`, `.`, empty segments, `\` or glob characters). The filtering
goes through `PathSettings.selects`: a rule never selects a file outside its
destination's subfolder; an upload or registration outside a storage
location's subfolder is refused with `422`; the index adopts files found under
the root as `<folder>/...`; the API reports `paths.project_subfolder` (Python
and DB name it `project_subfolder`) and `direct_access: false` (older clients
would map paths wrongly). A changed subfolder moves every copy, like a changed
`url` (SVC-12), restarts the rules into that storage location from a full run,
and stops an index started before it (the index identity is the URL, the
subfolder and the pattern hash, STO-26); copies left outside the new subfolder
read as not found. Two storage locations
of a project whose roots are the same place or nested in one store (same
filesystem, host, account or endpoint) are refused when the config loads, with
or without a subfolder: their files would be one object under two names. A root
resolved from a Prefect block is checked when used: a transfer whose source and
destination are one physical object is refused, whatever the two storage
locations' other options.
*Verify:* unit tests of the mapping, listing and validation on local and
memory storage; the overlap refusal at load and at transfer; a rule copying `upload_mirror/**` into a subfolder-limited local and a
subfolder-limited rclone (stand-in) storage location; index adoption; the 422; the
config-sync reset; integration test with the real rclone binary over WebDAV.
Every STO-23 test uses the `paths.project_subfolder` key since M7A.

**STO-24 (M7)** **Local roots are opt-in.** A local storage root (`file://`
or a bare path) is served only if it is, or is inside, a directory listed in
`HELIOPUDDLE_ALLOWED_LOCAL_ROOTS` (comma-separated absolute paths, default
empty) or one of the default project's storage directories
(`<data dir>/primary-storage`, `<data dir>/archive-storage`). Symbolic links
are resolved first, so a link inside an allowed directory that points out of
it is refused, and a link to an allowed directory is allowed. Any other local
root makes the storage location incomplete: a literal one stops startup
(exit code 2) with a message naming the root and the setting; one resolved
from Prefect blocks reports the problem until it is fixed. Starting
heliopuddle with a project file therefore never exposes a local directory
nobody opted in to. An allowed directory never overrides STO-08: a root that
is, or contains, the data or config directory is still refused. The Docker
image sets `HELIOPUDDLE_ALLOWED_LOCAL_ROOTS=/data`, its data volume. Remote
roots (object stores, SMB, SFTP, rclone remotes) are not affected.
*Verify:* unit tests: refused by default (URL and bare path), allowed
directory and below, several comma-separated entries, a sibling with the same
prefix refused, symbolic links both ways, the default project with no
setting, STO-08 still applies, remote roots unaffected, absolute paths only;
the e2e and integration servers set the variable.

**STO-25 (M7)** **File services never reach this machine.** An SFTP, FTP or
SMB storage location (`sftp://`, `ssh://`, `ftp://`, `smb://`; the host from
`storage_options.host` when set, else the URL) that names no host or whose
host is this machine is incomplete, as in STO-24: a literal one stops startup,
one resolved from Prefect blocks reports the problem. So is any root that
chains or wraps another filesystem (a `::` URL; the `simplecache`,
`filecache`, `blockcache`, `cached`, `dir`, `reference`, `zip`, `tar` and
similar protocols; `target_protocol`, `target_options`, `fs` or `fo` options),
since it reaches a filesystem no check sees. This machine is `localhost` and `*.localhost`, `localhost.localdomain`,
`ip6-localhost`, the loopback and unspecified addresses (`127.0.0.0/8`,
`0.0.0.0/8`, `::1`, `::`, IPv4-mapped forms) in any spelling a resolver accepts
(`127.1`, `2130706433`, `0x7f000001`, `[::1]`), this machine's host name and
its addresses (on Linux every interface address), and any name that resolves
to one of them (resolved once per process). An rclone remote is refused the
same way when its config is read, by the problem check and again when a
session starts: a `local` remote (its paths depend on where rclone runs); a
remote that wraps a local path (`remote = /srv/x`, `:local:/srv/x`, a union
upstream) unless the path is absolute and the server's local-root rules
(STO-24, STO-08) would allow it as a `file://` root; an `sftp`, `ftp`, `smb`, `hdfs`, `webdav` or `http` remote that
names no host (rclone would connect to this machine) or whose host is this
machine; an `sftp` remote that sets `ssh` (an external SSH command, which
could run anything); and any remote that wraps a refused one (`remote` or
`upstreams`, including inline `:sftp,host=...:` remotes and connection-string
overrides). Otherwise a file service would serve the server's own files,
bypassing the local-root allow-list.
*Verify:* unit tests: every loopback spelling, this machine's name, other
hosts and backends unaffected, `storage_options.host` winning, a literal
root stopping startup, wrapping and chained roots, rclone direct, `ssh`,
alias, inline, union and combine remotes refused by the problem check and by
the session, local and host-less remotes, interface addresses.

**STO-22 (M7)** **rcd is private.** rcd listens on a Unix socket in a 0700
temp directory (loopback TCP only where Unix sockets are unavailable), always
with a random per-session user and password, never with `--rc-no-auth`,
`--rc-web-gui` or metrics. hp calls only an allowlist of rc endpoints
(`operations/{list,stat,about,hashsum,copyfile,movefile,deletefile,mkdir,rmdir,purge}`,
`config/listremotes`, `core/version`, `core/quit` and `--rc-serve` reads). The
temp config is created 0600 and removed after the session. rcd is stopped
with the session and killed if hp dies. rcd credentials and config contents
never appear in logs, errors, the API or run parameters. rcd inherits no
`RCLONE_*` or `HELIOPUDDLE_*` variable (amended M7: the signing key, admin
password, database URL and OIDC secret stay in hp).
*Verify:* unit tests (allowlist, redaction, file modes, kill on exit);
integration test that a request without credentials gets `401`.

**STO-26 (M7A)** **A storage location can be limited by file patterns.**
`paths.include` and `paths.exclude` are optional lists of hp globs matched
against the project path with folder matching (`glob_match_tree`). A path is
selected if it is inside `paths.project_subfolder`, (`include` is omitted or
some include glob matches) and no exclude glob matches. Omitted lists mean
every path. `include: []`, an invalid glob or one over `MAX_GLOB_LENGTH` stops
startup, naming the file and field. `PathSettings.selects(path)` answers this,
and `StorageLocation` exposes it for every backend.
*Verify:* unit: truth table (file types, hidden files, `.git`, subfolders,
exclude beats include, project subfolder + patterns, temp names); config load
errors.
