# Storage

hp stores files through [fsspec](https://filesystem-spec.readthedocs.io/).
**Any fsspec backend can be a storage location.** hp's own code uses only the
generic fsspec filesystem API — `open`, `info`, `find`, `exists`, `rm`, `mv`,
`makedirs`, `copy` — so the same code path serves a local disk, a network share, an
SFTP server or a cloud bucket.

## Supported backends

Out of the box (install `heliopuddle[all]`, as the Docker image does):

| Backend | URL form | Package (extra) |
|---|---|---|
| Local disk / mounted share | `file:///data` | fsspec (core) |
| SMB / Windows share | `smb://server/share/prefix` | smbprotocol (`smb`) |
| SFTP | `sftp://host/path` | paramiko, fsspec's SFTP dependency (`sftp`) |
| S3 and S3-compatible | `s3://bucket/prefix` | s3fs (`s3`) |
| Azure Blob / ADLS | `az://container/prefix`, `abfs://...` | adlfs (`azure`) |
| Google Cloud Storage | `gs://bucket/prefix` | gcsfs (`gcs`) |
| rclone remote (SharePoint, OneDrive, Box, ...) | `rclone://remote/path` | the rclone binary, see [rclone](#rclone) |

Any other fsspec implementation works once its package is installed; nothing
in hp needs to change.

Credentials and connection settings go in the storage location's
`storage_options`, passed straight to fsspec; see [Credentials](#credentials).

```yaml
storage_locations:
  - name: primary
    url: s3://my-bucket/project
    storage_options: { key: "${AWS_ACCESS_KEY_ID}", secret: "${AWS_SECRET_ACCESS_KEY}" }
  - name: share
    url: smb://fileserver/data/project
    storage_options: { username: "${SMB_USER}", password: "{{ prefect.blocks.secret.smb-password }}" }
  - name: remote
    url: sftp://data.example.org/srv/project
    storage_options: { username: "${SFTP_USER}", key_filename: /config/id_ed25519 }
  - name: azure
    block: azure-archive          # a Prefect RemoteFileSystem block
  - name: gcs
    url: gs://my-bucket/project
    storage_options: { token: /config/gcs-service-account.json }
  - name: sharepoint
    url: rclone://sharepoint/Shared Documents/project
    storage_options: { config_block: sharepoint-rclone }
```

Administrators receive the same URL and storage options from the API (with
Prefect block placeholders resolved) and write to the store directly, except
for rclone storage locations (`direct_access: false`), which clients always
reach through the API, so a client needs the same backend package installed
(`pip install heliopuddle[s3]`, ...).
In `local` and `oidc` auth modes these details require
`hp-client-storage-read-write` on the project (or `hp-admin`); storage-location
lists withhold the URL without that role. Ordinary readers/writers transfer
content through the API without receiving server credentials.
Trusted-proxy `header` mode retains direct access. See the
[auth security restriction](auth.md#backend-credentials-and-direct-file-access).

## Credentials

A storage location's credentials can come from four places; they can be mixed.

1. **Inline.** Literal values in `storage_options`. Fine for non-secret
   settings; avoid for secrets (the YAML is plain text).
2. **Environment.** `${VAR}` and `${VAR:-default}` in `url` and every string
   of `storage_options`, resolved when the config is loaded; an unset variable
   with no default stops startup. Backends also read their own variables and
   files when an option is not given: s3fs `AWS_ACCESS_KEY_ID`,
   `AWS_SECRET_ACCESS_KEY`, `AWS_PROFILE`; adlfs `AZURE_STORAGE_CONNECTION_STRING`,
   `AZURE_STORAGE_ACCOUNT_NAME`/`AZURE_STORAGE_ACCOUNT_KEY`; gcsfs
   `GOOGLE_APPLICATION_CREDENTIALS`; SFTP keys in `~/.ssh` or an ssh-agent.
3. **Prefect Secret block.** `{{ prefect.blocks.secret.<name> }}` (Prefect's
   own placeholder syntax) in `url` and every string of `storage_options`. A
   value that is only the placeholder takes the secret's JSON value when it
   holds JSON, so `storage_options: "{{ prefect.blocks.secret.azure-archive }}"`
   supplies a whole mapping.
4. **Prefect RemoteFileSystem block.** `block: <name>` (instead of `url`)
   loads a `RemoteFileSystem` block: `basepath` becomes the `url` and
   `settings` the `storage_options`; placeholders in the block's values and
   in the inline `storage_options` are expanded, then the inline options are
   merged over the settings. Prefect stores `settings` as plain
   text, so keep secrets in Secret blocks and reference them from the
   settings with placeholders.

Placeholders are checked for syntax when the config is loaded. Blocks are
resolved lazily, when a storage location is used, by
`storage/credentials.py` (`resolve` gives the URL and options;
`open_location` builds the `StorageLocation`; `location_problems` lists the
problems and never raises), with a 60s cache per block (missing and failed
lookups are cached too; the 60s count from the end of the lookup, which can
take a minute while Prefect retries; threads that want the same block at the
same time wait for one lookup; each caller gets its own copy of a cached
value), so a block created or changed after startup is picked
up without a restart. The Prefect lookups are a resolver the server registers
(`set_block_resolver`; `server/services/blocks.py`, installed after Prefect is
up and by flow-run processes); without one (unit tests, client) placeholders
are unresolvable. Other modules add problems for a resolved storage location
with `register_problem_check` (rclone uses it).

The resolver returns a Secret's value exactly as stored
(`value.get_secret_value()`, not Prefect's `Secret.get()`, which parses a
string as JSON and so turns a password `1.50` into the number `1.5`). A
whole-value placeholder takes a string secret as JSON only when it is a JSON
object or array, so a password such as `12345` stays a string; every string
inside such a value is registered for redaction on its own, and so is a Secret
that is a number as a whole (its text). Numbers and booleans inside a JSON
value are settings and are not registered (hiding `false` or `30` everywhere
would mangle messages). A
malformed placeholder is reported by field and expected syntax only, never by
value, which may hold an inline secret.

Text from `${VAR}` is literal. The loader expands `${VAR}` before the
placeholder syntax check runs, so it escapes the value
(`placeholders.escape_literal`: `{{` becomes `{{{{`, `}}` becomes `}}}}`);
the check and the resolver (`placeholders.substitute`, one left-to-right pass
over escapes and placeholders) read a doubled pair as a literal pair. So a
password `abc}}def` neither fails the check nor is resolved, and
`sftp://${USER}:{{ prefect.blocks.secret.pw }}@host` still resolves its
placeholder. The same escapes work in the YAML and in a RemoteFileSystem
block's `basepath` and `settings`; other stray braces from a block are kept as
they are. `display_url` shows escapes as the braces they stand for, so a URL
without placeholders is stored in the DB exactly as it resolves. A
storage location configured with `block:` shows as `prefect-block:<name>` in
logs, messages and the DB `storage_location.url` column; a `url` with
placeholders is stored unresolved. Inline options are merged over the block's
settings key by key (nested mappings merge recursively). Each source (the
`url`, the inline options, the block's `basepath` and `settings`) is expanded
exactly once, so a placeholder inside a Secret's value is literal text; a
string naming several missing blocks reports every one of them. Secrets are
substituted into a URL verbatim, so one holding `/`, `?`, `#`, `@` or `[` can
break it; a URL that resolves from blocks but cannot be parsed (`urlsplit`
and its port) makes the storage location incomplete with a message, which
quotes neither the URL nor the error, saying to move the credential into
`storage_options` or percent-encode it.

Because that configured `url` does not change when a block's base path (or a
whole-URL Secret) does, a moved root is detected on open instead:
`stores.note_root` (called by `store_for` with the root of the store it
opened, and by the index's `resolve_location`) compares the credential-free
resolved root (`credentials.root_identity`: scheme, host, port and path; it
never raises, and gives `unparseable:<scheme>` for a URL that cannot be
parsed) with `storage_location.resolved_root`, read under the row lock the
reset takes, so processes that see the same move reset once. The first one is
recorded; a different one
resets the storage location exactly as a changed `url` does
(`models.storage_location_moved`: copies pending re-check, generations
bumped, index progress dropped) and then, outside that transaction, submits
an index run of it at once (`deploy_adopt.submit_index_run_now`,
with an idempotency key, so processes that see the same move create
one run), since the copies would otherwise stay pending until the next start.
A failed submission is logged; the next start adopts it. A per-process cache skips the database while
the root is unchanged, and nothing is recorded while the blocks cannot be
resolved. A changed configured `url` (reset by `sync_config`) clears
`resolved_root`, so the first open afterwards records the new root instead of
resetting a second time.

**A missing block never stops startup**, because the user needs the server
running to create it. The storage location is **incomplete** instead:

- the startup root check skips it with a warning naming the file, field and
  block (storage locations that use blocks are checked once Prefect is up);
  any other failure of a storage location that uses blocks (a `ValueError`
  for an unknown protocol, a `TypeError` for a bad setting, a missing root
  with `create_root: false`, an unreachable host) is a warning too, since the
  fix is in the Prefect UI, which needs the server running. A block-resolved
  URL whose protocol no installed fsspec filesystem has
  (`fsspec.get_filesystem_class`) is also a problem, so it shows on the
  storage pages; the others show when the storage location is used.
  Storage locations without blocks still fail fast. rclone storage
  locations are checked in the same pass inside
  `rclone.wait_limit(HELIOPUDDLE_RCLONE_API_WAIT)`, so another node holding
  the config lock cannot block startup; a busy lock or failing remote is a
  warning, a missing root without blocks still a startup error;
- a run that uses it fails with the same message; other storage locations
  keep working;
- an API call that needs it returns `409` with
  `{detail, reason: "storage_location_incomplete", problems}`; the client
  transfers through the API (not directly) while a storage location is
  incomplete, so it gets that error too;
- the storage-locations API returns `status: ok | incomplete` and
  `problems: [str]`, and the UI's storage pages show a warning with the
  problems and a link to the Prefect blocks page.

Problems in API answers (both of the above) name absolute server paths (the
project file, an rclone `config_file`) by file name only, except for
`hp-admin` (`server/api/problems.py`); the server log keeps the full text.
Block names are shown, since the user needs them to create the block.

A missing rclone config block, a Prefect server that cannot be reached and an
rclone binary that cannot be found or downloaded make a storage location
incomplete in the same way.

Resolved values are treated like `${VAR}` values: redacted in logs and errors
(STO-16; resolved Secret values are registered with `storage/redact.py`, and
so are a RemoteFileSystem block's `basepath` password and every value under a
setting whose key looks secret, `redact.is_secret_key`: `password`, `*key*`,
`*token*`, `*secret*`, `sas`, `connection_string`, ...) and
returned only to `hp-client-storage-read-write` (`GET
/storage-locations/{name}` returns the resolved `url` and `storage_options`,
or the configured ones while incomplete).

## rclone

`rclone://<remote>/<path>` storage locations reach any
[rclone](https://rclone.org/) remote (SharePoint, OneDrive, Box, ...) through
an fsspec filesystem, `heliopuddle.storage.rclone.RcloneFileSystem`,
registered as the `rclone` protocol. It is a backend package like s3fs: it is
the only code besides `backends.py` that knows about rclone. It talks to a
local `rclone rcd` over HTTP (httpx).

### Configuration

`storage_options` takes exactly one config source:

- `config_block: <name>`: a Prefect block of the type prefect-managedfiletransfer
  defines, `RCloneConfigFileBlock` ("RClone Remote Config File
  [ManagedFileTransfer]", fields `remote_name` and `config_file_contents`).
  Existing blocks work unchanged; hp registers the same block type when that
  package is not installed and does not depend on it. `config_file_contents`
  is a plain string: anyone who can read Prefect blocks can read the tokens.
- `config_file: <path>`: an `rclone.conf` on this machine, for single-host
  setups.

and optionally `verify` (below). Make the remote with `rclone config` and paste
the file into the block. SharePoint is `type = onedrive` with
`drive_type = documentLibrary`; Box servers should prefer JWT
(`box_config_file`, `box_sub_type = enterprise`): Box documents JWT as
exchanging a newly signed assertion for each token and never mentions a
refresh token, whereas an OAuth refresh token "can be used ... only once".

### Sessions: one rcd per config, started locally

Every rclone call runs in the **rclone session** of its config
(`heliopuddle/storage/rclone/session.py`):

1. take one slot of the Prefect global concurrency limit `rclone:<config>`
   (limit 1, created on first use; `<config>` is the block name or
   `file:<first 12 hex of the sha256 of the absolute path>`, since limit names cannot contain `/`);
2. copy the config into a private temp config (0600 in a 0700 directory) and
   start `rclone rcd --rc-serve` on a Unix socket in that directory, with a
   random user and password;
3. run the calls, saving what rclone changes in the temp config (a refreshed
   OAuth token) back to the block or file as soon as it changes;
4. stop rcd, save rclone's changes once more, even after a failure, delete
   the temp directory and release the slot.

So across every process and node, at most one rcd uses a given config, and
refreshed tokens are never raced (a Box OAuth refresh token is single use).
Different configs, normally different projects, run in parallel.

A session has exactly one config (every storage location names one; nothing
uses several configs at once, so there is no merging of configs and no
duplicate-remote rule). A process has at most one session per config, shared
by every caller in the process (reference counted) and closed
`HELIOPUDDLE_RCLONE_IDLE` (default `2s`) after its last use, so a batch of
calls pays for one rcd start. A thread that uses two configs at once (a copy
between them) has two sessions and never waits for itself. The slot is held
by a session thread for the session's life; Prefect renews its lease, and a
dead holder's lease expires.

The session thread wakes every second (`poll`) and:

- **saves refreshed tokens promptly.** When the temp config's modification
  time or size changes it saves rclone's changes at once
  (`writeback.ConfigSync`), so a process killed later (SIGKILL, out of
  memory) does not lose a single-use refresh token. A save reloads the block
  or file and applies only the keys rclone changed, per remote and key; a key
  that was also edited in the source since the session read it keeps the
  source's value (logged as a warning), and other edits made meanwhile are
  kept. A failure to read the temp config or to save is logged and recorded
  in the session's `writeback_errors`; stopping rcd and saving are
  independent, so a failed stop never skips the final save.
- **replaces a dead rcd.** If rcd has exited, the session closes at once
  (releasing the slot) even while callers hold it; their calls fail, and the
  next call starts a new session. A call that could not connect to rcd
  (`RcdUnreachable`: it never reached rcd, so repeating it is safe) closes a
  session whose rcd has exited and is retried once in a new session.
- **gives the lock up after `HELIOPUDDLE_RCLONE_MAX_HOLD`** (default `5m`).
  Otherwise calls arriving within `idle` of each other would keep the slot
  forever and starve every other node. After `max_hold` the session drains:
  no new caller joins it (except threads already inside it, so a nested use
  never waits for itself), the calls inside finish, it closes and releases
  the slot, and the next caller starts a new session and waits for the slot
  again. A session closed this way leaves a handover of 10s
  (`rclone_hooks.HANDOVER`) before this process asks for the slot again;
  Prefect waiters poll the limit (`Retry-After` up to 30s), so another
  node's turn is likely, not guaranteed. A caller arriving while a session
  drains waits for its calls to finish (a long copy included).

One deadline bounds every wait of a call: for a draining or closing session,
the handover, the slot (a new session's thread gets the caller's remaining
time) and rcd to be ready. A caller out of time drops only its own
reference: a session other callers hold or are starting keeps going (a caller
with a longer budget whose shared session gave up on its slot tries again
within its own budget), and one nobody holds any more releases its slot
without starting rcd, or closes when idle.
Services wait for slots without limit; an API request waits at most
`HELIOPUDDLE_RCLONE_API_WAIT` (default `30s`) **in all**: the deadline is set
when the request starts (`wait_limit`, in `waits.py`) and shared by every
rclone call of the request (a delete touching several copies, a register
followed by its verify), and then it answers `503` with
`reason: rclone_busy` and `Retry-After`. Once a response has started
streaming, a `503` is no longer possible, so the middleware switches the
request to a fresh limit per call (`wait_per_call`): a download whose client
pauses longer than `idle`, or that outlives `max_hold`, re-acquires the slot
at its next read and may wait for it. `RcloneBusyError` is a `TimeoutError`
(an `OSError`), so the content, preview, upload and delete services and
routers re-raise it before their generic storage-failure handlers (a busy
delete leaves its copies owned until the operation lease expires, as any
interrupted delete). `RcloneBusyError` derives from the generic
`heliopuddle.storage.StorageBusyError` (`storage/busy.py`). The server names
only that and `heliopuddle.storage.wait_limit` / `wait_per_call` (in
`backends.py`, wrapping the rclone package's); apart from its wiring module
`server/services/rclone_hooks.py` it never imports the rclone package (a unit
test checks this). The wiring's problem check parses an rclone URL and its
options with the filesystem itself (`url_to_fs`, `RcloneFileSystem.split`).
Throughput on one config is serialised cluster-wide.

The lock and the block store are hooks the server registers
(`set_session_hooks`); without them (unit tests) a process-local lock and the
file config source are used.

`server start` registers the `RCloneConfigFileBlock` type with Prefect once
Prefect is up (`register_rclone_block_type`), so the block can be created in
the Prefect UI on a fresh server; a failure is a warning, never a startup
error. On shutdown it closes every open rclone session after the served
deployments stop and **before** Prefect stops (`close_rclone_sessions`),
because writing a refreshed token back to its block needs Prefect; a session
that does not close in time or a config that could not be saved is logged as
an error (the remote may need reconnecting).

A `config_file` is identified by its canonical path (`Path.resolve()`:
symlinks and `..` resolved), so two spellings of one file share one lock.

### Security

rcd's API can read and write anything rclone can reach, including every
configured remote's tokens, so:

- rcd listens only on a Unix socket in the session's 0700 temp directory
  (loopback TCP with the same auth where Unix sockets are unavailable, or
  where the socket path would be too long), with a random 32-byte user and
  password per session, never `--rc-no-auth`, `--rc-web-gui` or metrics. The
  user and password reach rcd as `RCLONE_RC_USER`/`RCLONE_RC_PASS` in its
  environment (readable only by its owner), not as `--rc-user`/`--rc-pass`
  (any local user can read a command line), and every inherited `RCLONE_*`
  variable is dropped, so none (such as `RCLONE_RC_NO_AUTH`) can loosen this,
  as is every `HELIOPUDDLE_*` variable, so hp's secrets never reach rclone
  (`process.rcd_environment`);
- only remotes defined in the storage location's own config can be addressed (the remote
  name is checked; rclone's on-the-fly `:backend:` and local paths are not),
  and a path with an empty, `.` or `..` segment is a `ValueError`;
- remotes that would reach this machine over SSH are refused (STO-25,
  `config.refused_remotes`): an `sftp` remote whose `host` is this machine,
  one with `ssh` set (rclone would run that command), and any remote whose
  `remote` or `upstreams` uses a refused one, an inline `:sftp,...:` remote or
  connection-string overrides that do. The problem check reports it (the
  storage location is incomplete) and the session refuses it again from the
  config it has just read, so a block changed after the check is caught;
- hp calls only `operations/{list,stat,about,hashsum,copyfile,movefile,deletefile,mkdir,rmdir,purge}`,
  `config/listremotes`, `core/version`, `core/quit` and `--rc-serve` GETs;
- rcd runs in its own process group, is stopped (SIGTERM; `core/quit` where
  there are no signals) with the session and killed if hp exits (atexit, and
  a parent-death signal on Linux, set between fork and exec with a `prctl`
  looked up in the parent, since `dlopen` after fork can deadlock); any
  failure while waiting for it to start stops it, and a reaped rcd is never
  signalled (its PID may have been reused);
- every rc call has a finite read timeout (10 minutes; the start-up probe 5s,
  within the start deadline), so a hung rcd cannot block a caller forever,
  except calls that move or hash whole objects (`copyfile`, `movefile`,
  `hashsum`, `purge`, and `stat` with hashes);
- the credentials and config contents never appear in logs, errors, the API
  or run parameters.

### Reads and writes

- Reads stream from `--rc-serve` (`GET /[remote:path]/file` with `Range`).
- Writes spool to a local file in a private (0700) directory under
  `<data dir>/rclone-spool` (not the system temp directory; the session
  directories, which hold rcd's Unix socket, stay in the system temp
  directory because the socket path is limited to about 100 bytes) while
  hashing it (md5); commit is `operations/copyfile` from the spool (rcd runs
  on the same machine), so the size is known and backends without streamed
  uploads (OneDrive/SharePoint) use their normal chunked upload with rclone's
  retries. The writer is a buffered (`AbstractBufferedFile`) writer, so
  `backends.begin_write` defers its commit like an object store's: a failing
  source never reaches the remote, abort deletes the spool, and `close()`
  after an abort cannot commit. If the copy or the verification fails, a
  destination the commit created is deleted.
- Neither a reader nor a writer pins a session: each range read and each
  commit runs in its own session use. The session, and with it the
  cluster-wide slot, stays open while calls keep arriving within `idle` of
  each other, for at most `max_hold`; a reader whose client pauses longer
  than `idle`, or that outlives `max_hold`, starts a new session at its next
  read and waits for the slot again. A copy between two rclone configs in
  one thread uses one session per config and cannot deadlock.
- Copies and moves pass `IgnoreTimes`: rclone otherwise treats an existing
  destination of the same size and modification time as already transferred
  (a move then just deletes the source).
- `mv` is `operations/movefile`, which replaces an existing destination
  (`move_replaces` is true).
- Free space is `operations/about`'s `free` when the backend reports it,
  otherwise unknown (the `quota` setting applies).
- Listing is `operations/list`; modification time is `ModTime`; there is no
  md5 for Box or OneDrive, so the indexer reads content as for SFTP. As
  fsspec expects, `ls` of a file is `[info]` and of a missing path raises
  `FileNotFoundError`; bucket-based backends list both as empty, so an
  empty listing below the remote's root is checked with `operations/stat`.
- A recursive `rm` (`operations/purge`) drops the verify records of
  everything below the directory, as `rm_file` drops the file's.
- An rcd error is a missing object (`FileNotFoundError`) only when rclone
  answers `404` (its "object not found" and "directory not found") or says
  "object not found", "directory not found" or "no such file or directory";
  any other "not found" (a drive, a tenant, a token) is an `RcloneError`, so
  it is never mistaken for an object that is already gone.

### Verify

Each rclone storage location has `verify: auto | native | content | size`
(default `auto`):

- `native`: compare the provider's own hash of the stored object
  (`operations/stat` with hashes: Box SHA1, OneDrive/SharePoint QuickXorHash)
  with the same hash of the local spool (`operations/hashsum`; for a remote
  that reports md5, the md5 computed while spooling). The first type the
  remote reports wins, in the order md5, sha1, quickxor, sha256, crc32c,
  dropbox, hidrive, mailru, whirlpool, crc32. No download. The size is checked
  too.
  QuickXorHash is not cryptographic, but it is computed by the provider from
  the stored bytes and catches corruption.
- `content`: read the destination back and compare md5 (the rule elsewhere).
- `size`: compare sizes only (the provider is asked for no hashes: some
  backends read the whole object to compute them).
- `auto`: `native` when the backend reports a hash type that the local
  backend can compute, else `content`.

hp still records the md5 (computed while spooling) as the file's hash. Each
process remembers, for the objects it wrote, the size, the native hash type
and value and the md5; `StorageLocation.md5` uses that md5 without reading
the object (`backends.verified_md5` → `fs.hp_verified_md5`) only while the
provider's hash (for `size`, the size) still matches; otherwise, and for
`content`, it reads the content. A record is reused only as far as the
*reading* storage location's `verify` allows, whichever mode wrote it:
`content` never reuses one, `native` and `auto` reuse only a native-hash
record, and `size` also reuses a size-only record. A
provider-computed hash of the stored bytes counts as verifying the
destination hash for STO-03. SharePoint changes some uploaded files (mainly
Office documents); `native` and `content` both detect it, and the transfer is
not committed, so the source is kept.

### The binary

The Docker image contains a pinned rclone. Elsewhere hp uses
`HELIOPUDDLE_RCLONE_BINARY`, then `rclone` on `PATH`, and otherwise downloads
the pinned release (`heliopuddle/storage/rclone/binary.py`) from
`https://downloads.rclone.org/v<ver>/rclone-v<ver>-<os>-<arch>.zip` into
`<data dir>/bin/rclone-v<ver>/`, checking its SHA256 against values pinned
in that module (rclone's `SHA256SUMS` are PGP-signed; pinning them avoids
needing gpg). `HELIOPUDDLE_RCLONE_AUTO_DOWNLOAD=false` disables it. A failure
makes the rclone storage locations incomplete. A failed download is
remembered for 10 minutes (`DOWNLOAD_RETRY_AFTER`) and not retried before,
so the problem check that runs on every storage-location listing does not
wait for the download on a host without network.

A configured or `PATH` binary must be at least `MIN_RCLONE_VERSION`
(1.76.0), read once per binary from `rclone version`: rcd cannot listen on a
Unix socket before 1.61, and before 1.76 `operations/stat` fails the whole
call when `hashTypes` names `crc32c`, which verify asks for (checked against
1.60.1 to 1.76.0). An older one on `PATH` (distribution packages are 1.60) is
skipped with a warning, falling through to the pinned download; an older
configured `HELIOPUDDLE_RCLONE_BINARY` is unavailable, which the problem check
reports. The pinned download is not version-checked.

### A storage location that holds one folder

See [Paths: project subfolder and file patterns](#paths-project-subfolder-and-file-patterns): an
rclone mirror of one project folder is the typical case.

### Constraints

- An rclone storage location cannot be a project's first storage location
  (it would put every upload and download on the config lock). A literal
  `rclone://` URL is a config error; a first storage location whose block or
  whole-URL Secret resolves to one is incomplete with that problem, checked
  on every resolution, so a block created after startup is caught too.
- Clients never reach rcd: the API reports `direct_access: false` and clients
  transfer through the API. The flag is decided from the resolved URL (only
  the flag is returned); a storage location that cannot be resolved reports
  `false`.

### Tests

There is no emulator for Box or SharePoint. The conformance suite runs through
rclone's `webdav` backend against a WebDAV server container (no md5 and no
streamed upload, like OneDrive), and token write-back is tested with an OAuth
remote whose `token_url` points at a fake local token endpoint. Spike results (rclone v1.76.0):
Unix-socket rc with httpx's UDS transport works and rejects requests without
credentials (`401`); `operations/copyfile` from a local absolute path and
`operations/hashsum` with `quickxor` or `sha1` on a local file work;
`--rc-serve` honours `Range` (`206`); `operations/movefile` replaces the
destination; `operations/about` fails with an error on backends without it.

## Paths: project subfolder and file patterns

Each storage location has an optional `paths` block (STO-23, STO-26) that says
which project paths it holds and where they live:

```yaml
storage_locations:
  - name: primary
    url: file:///data/primary
    paths:
      exclude: ["**/.*", "**/__pycache__"]   # hidden files and folders (.git too)
  - name: archive
    url: s3://bucket/archive
    paths:
      include: ["science", "calibration"]    # only these two top-level folders
      exclude: ["**/*.tmp"]
  - name: mirror
    url: rclone://box/mirror
    paths:
      project_subfolder: upload_mirror       # root holds upload_mirror/
      include: ["upload_mirror/**/*.cdf"]    # and only its .cdf files
```

`project_subfolder` defaults to `""` (the whole project), `include` to
everything and `exclude` to nothing. The block is `extra="forbid"`, as all
config is; the old top-level `path_prefix` is an unknown key and stops
startup.

### `PathSettings`

`PathSettings` (pydantic, `heliopuddle/storage/path_settings.py`) is a pure
value object: it depends only on `heliopuddle.globs` and `storage.paths`, so
config, the API schema, the client and `StorageLocation` all use the same
class (and it is safe at the client floors, DEP-18). Globs are hp's own
(`glob_match_tree`, the matcher rules use), matched against the **project
path**, also when there is a subfolder (`upload_mirror/**/*.cdf`, not
`**/*.cdf` relative to the root of the store). They are validated at load:
valid, at most `MAX_GLOB_LENGTH`, relative; `include: []` is refused because
it would exclude every file; the subfolder is a plain relative folder
(relative, `/`-separated, no empty, `.` or `..` segment, no `\`, no glob
character).

- `selects(path)`: inside `project_subfolder` AND (no `include`, or some
  include glob matches with `glob_match_tree`) AND no exclude glob matches.
  A staging name (`<path>.<token>.hp-tmp`) is matched by the path it stands
  for, so a temp file next to an included file is included and orphan
  sweeping still works.
- `rejection(path)`: the reason a path is not selected (naming the subfolder
  or the glob that failed), or `None` when it is selected. The API and the
  client use it for their error text.
- `may_contain(folder)`: conservative directory pruning for listings. False
  only when an exclude glob covers the folder, or when no include glob could
  match anything below it (using the globs' literal prefixes); true when in
  doubt.
- `patterns_hash`: `""` when there are no patterns; otherwise the sha256 of
  the sorted, de-duplicated include and exclude lists. The subfolder is not
  part of it (it has its own reset).

Two different meanings are kept apart. A path **outside the subfolder**
cannot exist in the storage location: it reads as gone
(`PathOutsideStorageLocation` is both a `ValueError` and a
`FileNotFoundError`). An **excluded** path may well exist on disk; it is only
ignored (not indexed, not written, not selected by rules), and `exists` and
reads still work for it.

### The subfolder mapping

A storage location may hold one project folder rather than the whole
project. With `paths.project_subfolder: upload_mirror`, its root holds what
the project calls `upload_mirror/`: the project path `upload_mirror/x.csv` is
stored at `<root>/x.csv`, and no path outside `upload_mirror/` can have a copy
there. Typical use: `storageA` (a share) holds the whole project and
`storageB` (an rclone remote) has its root at the equivalent of
`storageA/upload_mirror`, filled by a rule copying `upload_mirror/**`.

Only the mapping from a project path to a store path knows the subfolder. It
lives in `StorageLocation` (helpers in `storage/paths.py`), so it works for
every backend:

- every path argument is a project path; `full_path` strips the subfolder
  (`strip_project_subfolder`, with `normalise_project_subfolder` for the
  config value) and raises `PathOutsideStorageLocation` for a path outside
  it. A copy left outside a changed subfolder reads as gone (the index marks
  it, a delete completes, a read tries the next copy), and `exists` answers
  False; `covers(path)` asks without raising, and `dir_path(folder)` maps a
  project folder (the subfolder itself and its parents map to the root;
  `list_files` lists from it). Both validate paths the same way: only a whole
  `..` segment escapes the root, so names such as `..x` (in a path or a
  subfolder) are ordinary;
- `list_files(prefix)` takes a project listing prefix and yields project
  paths (`<prefix>/<rel>`); a listing prefix that is the folder or one of its
  parents lists the whole root (`listing_scope`), one outside it lists
  nothing, so the index adopts what it finds as `upload_mirror/...` and
  `index.recent.folders` keep working. A listed name that is not below
  the root cannot be mapped to a path, so it is skipped with a warning rather
  than guessed;
- staging names (`<path>.<token>.hp-tmp`) are project paths too, so they land
  next to the file inside the root.

### Around it

- **Rules** select with the destination's `PathSettings` (replacing the old
  `within` prefix argument of `select_candidates`), so a file the destination
  does not select is never selected, counted, retried or moved, and a move
  leaves it in its source. The SQL filter narrows by the subfolder
  (an index-friendly `LIKE '<subfolder>/%'` plus an exact
  `substr(path, 1, n) = '<subfolder>/'`, because SQLite's `LIKE` ignores case:
  `UPLOAD_MIRROR/x.csv` is not below `upload_mirror/`) and by the include
  globs' literal prefixes; Python applies the exact globs. Change triggers
  (`rule_notify`) use the same selection. See [rules](rules.md#selection-and-watermarks).
- **Same object:** a transfer whose source and destination paths are one
  physical object is refused (`transfer_io._refuse_same_object`). It compares
  `identity.same_object` keys (store and normalised path), not fsspec
  instance equality, which differs whenever the two storage locations'
  options differ (e.g. `auto_mkdir`); otherwise a move between nested roots
  would delete the only copy.
- **Uploads and registration** (register, upload reserve, overwrite) refuse a
  path the target storage location does not select with `422`
  (`loc: body.path`, naming the subfolder or glob) before anything is written
  or reserved (`api.errors.require_selected`, which uses
  `PathSettings.rejection`). Reads, deletes and metadata edits of existing
  records keep working until they are pruned.
- **Clients** get `paths: {project_subfolder, include, exclude}` in the
  storage-location record (`StorageLocationRead.paths`). The record uses
  `PathSettingsRecord`, a `PathSettings` that ignores unknown keys, so a
  server that adds a key under `paths` does not break an older client; the
  configuration keeps the strict `PathSettings`. The record also has
  `pruning_pending`: the row's `file_patterns_hash` differs from its
  `patterns_applied_hash`. `add_file` and `sync_file` (through
  `ClientBase._transfer_location(name, path)`, which holds the record) check
  `client._paths.check_selected` and raise `PathNotSelectedError` (a
  `ValueError`) before any byte is written or reserved, for direct and API
  transfers alike; without the record (no `hp-client-storage-read-write`) the
  server's `422` answers. The test fake does the same from its `storage_paths`
  argument, and answers `register_file` with the `422` the API gives. A storage location with a
  `project_subfolder` always reports `direct_access: false`, because a client
  released before `project_subfolder` would put files at `<root>/<project
  path>`: every client transfers through the API, so the client itself never
  maps paths. One with only patterns keeps direct access.
- **Identity and reset:** `storage_location.project_subfolder` (renamed from
  `path_prefix` by migration 0005; `0003` added it) is compared at config
  sync; a change moves every copy, so they are reset as for a changed `url`
  (SVC-12), and the incremental watermark of every rule into that storage
  location is dropped, so its next run is full. An index run checks the URL,
  the subfolder and the pattern hash together
  (`StorageLocationConfig.identity`), so one started before a change does not
  advance progress. A rule's saved continuation hashes the destination's
  whole `paths` block with its spec.
- **Pruning on a pattern change:** config sync compares `patterns_hash` with
  `storage_location.file_patterns_hash`. On a change it drops the index
  progress but not the copy observations, and the watermarks of every rule
  into the storage location, so the next start submits an index
  whose first step hard-deletes the catalogue rows of paths that are no
  longer selected. The store is never touched. See
  [indexing](indexing.md#prune-step-pattern-changes).
- **Validation:** the whole block is validated when the config loads
  (DEP-07); see `PathSettings` above.
- **Overlapping roots** are refused when the config loads
  (`ProjectConfig._refuse_overlapping_roots`): two storage locations of a
  project whose literal root URLs have equal `identity.root_key` stores
  (filesystem class plus `backends.endpoint`) and one path equal to or below
  the other. The rule is deliberately the simple one, subfolder or not:
  nested roots always give some files two names (`/data` and
  `/data/upload_mirror` name one object `upload_mirror/x.csv` and `x.csv`
  without a subfolder, or `upload_mirror/x.csv` twice with one), which
  confuses the index and lets a move or delete through one storage location
  remove the other's copy. Separate roots in one store (`/data/a` and
  `/data/ab`, two prefixes of one bucket) are fine. Roots resolved from
  Prefect blocks or placeholders are not known at load and rely on the
  transfer's same-object check.

## Backend-specific knowledge is isolated

Everything hp knows about particular backends is in one module,
`heliopuddle/storage/backends.py`, and nowhere else (a unit test fails
otherwise):

1. **Which protocols are object stores**, used for the default of
   `create_root` (below) and to know that only an object store's bucket or
   container (the root's first path segment) has to exist, its prefixes being
   implicit (`root_anchor`).
2. **How to read a backend-reported md5** from `info` metadata (`md5`,
   `content_md5`/`content_settings.content_md5`, GCS `md5Hash`, S3 single-part
   `ETag`), used only as an indexing shortcut (`native_md5`).
3. **Which `info` keys hold a modification time** (`mtime`, `last_modified`,
   `LastModified`, `updated`, `created`; a datetime, a POSIX timestamp or an
   ISO 8601 string) (`info_mtime`).

4. **Whether `mv` replaces an existing destination** (`move_replaces`), used
   by the overwrite publish step ([operations](operations.md#overwrite)).
   Local, memory and object stores replace, and so does SFTP (fsspec's `mv`
   is OpenSSH's atomic `posix-rename@openssh.com`); SMB does not
   (`NON_REPLACING_MOVE_PROTOCOLS`).
5. **How to write so that a failed source never commits** (`begin_write`,
   `finish_write`, `abort_write`, generic fsspec code in `storage/writes.py`
   re-exported by `backends.py`; see [Writes](#writes)).
6. **Native free space** (`free_space(fs, path) -> int | None`): local via
   `shutil.disk_usage`, SMB via a volume-size query, SFTP via the
   `statvfs@openssh.com` extension, rclone through the filesystem's own
   `hp_free_space` (`operations/about`); unknown/unlimited backends return None.
   Unexpected failures are reported, not silently treated as unlimited.
7. **Same-filesystem copy capability** (`same_filesystem`): only confirmed
   compatible connections use generic `fs.copy`; all other transfers stream.
8. **An md5 the backend vouches for** (`verified_md5`): the filesystem's own
   `hp_verified_md5` (rclone, see [Verify](#verify)), else None.
9. **Which storage options pick the store** a path is in (`endpoint`: host
   and port, S3 endpoint, Azure account, rclone config). `storage/identity.py`
   keys a path by filesystem class, those options and the normalised path, so
   two storage locations that reach one object through differently configured
   fsspec instances are still recognised as one object (`same_object`,
   `root_key`).
10. **Whether a path is a local file path** (`local_path`), for readers that
    need a real file (CDF and Parquet previews), and **which roots are local
    directories** (`local_root`, STO-08 and STO-24).
11. **How long to wait for a busy backend** (`wait_limit`, in `storage/busy.py`
    and re-exported): only rclone waits, for a config's lock (STO-20).
12. **Links and special files** (`list_dir`, `is_special_entry`,
    `unsafe_path`): local and SFTP entries examined without following links
    (STO-15).
13. **Which roots wrap another filesystem** (`wraps_another`: `::` chains,
    caches, `dir`, `reference`, archives) and **which reach a network service
    by host** (`service_host`: SFTP, FTP, SMB, WebDAV), so a root can be
    refused when it could reach local files or this machine (STO-24, STO-25).

It also registers the `rclone` protocol by import path (besides the
`fsspec.specs` entry point), so it resolves without a reinstall. hp's
`heliopuddle/storage/rclone/` package is a backend package like s3fs and is
exempt from the scan.

Adding support for a new backend never needs changes elsewhere; at most a line
in that module.

## Writes

New files at a path with no object are written directly to the final path; the
upload reservation guarantees no other hp operation touches that path
meanwhile. Overwrites, and new uploads over an existing object, are staged to
a unique `<path>.<token>.hp-tmp` and then published (see
[operations](operations.md)): hp never writes directly over an existing
object. The index never indexes a `*.hp-tmp` object; the index sweeps
those no operation owns (matched by their exact `<path>.<uuid>.hp-tmp` /
`<path>.<uuid>.hp-old.hp-tmp` shape).

`StorageLocation` has three write calls:

- `write(path, source)` writes `path` directly (the caller chooses the final
  or a staging path);
- `write_staged(path, token, source)` writes `staging_path(path, token)`
  (`<path>.<token>.hp-tmp`) and returns it. A token is unique per attempt, so
  concurrent attempts never share a file; on failure only that attempt's
  staging object is removed, never any other `*.hp-tmp` name, and the final
  path is never touched;
- `move(src, dst)` is the generic `fs.mv`; `move_replaces` says whether it
  replaces an existing `dst` on this backend.

The optional `write(..., check=...)` callback lets a server transfer recheck
its destination ownership before commit and before removing partial bytes.
Transfers also check while streaming; a stale writer must not clean up an
object belonging to the operation which took its path over. Native-copy
failures use the same guarded partial-object cleanup.

**A write whose source fails part-way is aborted, never committed.** The rule
is never to `close()` a file object whose source failed: in fsspec `close()`
commits, and `with` and `__del__` both call it. The helpers in `backends.py`:

- `begin_write(fs, path)` opens `"wb"`. A buffered writer
  (`fsspec.spec.AbstractBufferedFile`, which the object-store writers are) has
  `autocommit` set to False before any byte is written, so nothing is
  published until `finish_write`. Other file objects (local, memory, SFTP,
  SMB) write in place; they are not opened with `autocommit=False`, because
  those backends would then write to a temporary name of their own, outside
  the `.hp-tmp` convention.
- `finish_write(fobj)` closes, then commits a deferred writer.
- `abort_write(fobj)` (best effort, never raises): for a buffered writer,
  `discard()`, then the file object is marked closed and its buffer dropped,
  so neither `close()` nor its finaliser can commit; any other file object is
  closed to release its handle.

On a failure in the copy or in `finish_write`, `write` calls `abort_write`
and, for an in-place writer, removes the partial file if the path did not
exist before. Per backend:

| Backend | On a failed write |
|---|---|
| S3 | the multipart upload is aborted (`discard()`); a small write never left the buffer. The existing object is unchanged. |
| GCS | the resumable upload is cancelled (`discard()`). The existing object is unchanged. |
| Azure Blob | staged blocks are never committed (the block list is committed only on close) and expire on the service side. The existing blob is unchanged. |
| local, memory, SFTP, SMB | the file was written in place: a partial new file is removed. Overwrites never write the final path directly (they are staged), so an existing file is unchanged. |

The configured `create_root` value is also returned by the storage-locations
API, so clients behave the same way as the server.

### Roots

`create_root` is set per storage location: `auto` (default), `true` or
`false`.

- `auto`: directory-style backends (local disk, SMB, SFTP and any other
  non-object store) have a missing root created. Object stores (S3, Azure,
  GCS) do not: creating a bucket or container needs extra cloud permissions
  and choices such as region, so it is left to you and a missing one is a
  clear error.
- `true`: always try to create the root, including a bucket or container.
- `false`: never create it.

`StorageLocation.ensure_root()` does the check and the creation. A root is
created with one generic call, `fs.mkdir(<root anchor>, create_parents=True)`
(a `FileExistsError` is ignored), on the root anchor (`backends.root_anchor`:
the root directory itself, or on an object store the bucket or container).
`mkdir` is used rather than `makedirs` because some object-store backends
implement `makedirs` as a no-op, while their `mkdir` with `create_parents`
creates the bucket or container (verified on Azurite). The root is then
checked again; if it still does not exist, or creating it raised, the result is
`StorageRootMissingError` with the reason.

Roots are checked (and created per the setting) **at startup** for every
active storage location (every one in the project config), after the config
is synced into the database and before anything is served; a root that is
missing and cannot be created stops startup (exit code 2) with a message
naming the project, storage location and URL. Before every write
the root is checked again with `fs.exists` (on an object store the bucket or
container, elsewhere the root directory) and created per the setting, so a
root removed later is recreated or reported. Missing directories below the
root are created with `fs.makedirs(parent, exist_ok=True)` (a no-op on most
object stores; the root check comes first because some backends' `makedirs`
would create a missing bucket). A missing root raises `StorageRootMissingError`
(a `FileNotFoundError`) naming the storage location URL. Listing a missing root
yields nothing.

The only backend-specific input is `backends.is_object_store`.

A local root must also be allowed (STO-24): it is, or is inside, a directory in
`HELIOPUDDLE_ALLOWED_LOCAL_ROOTS` or one of the default project's storage
directories, and it is not, and does not contain, the data or config directory
(STO-08). `backends.local_root` says whether a URL is local; the checks are in
`server/services/protected_roots.py`. See
[deployment.md](deployment.md#zero-config-start-and-defaults).

An SFTP root must not connect back to this machine (STO-25): that would serve
the server's files with whatever its SSH account can read, around the
allow-list. `backends.ssh_host` gives the host (`storage_options.host` wins, as
in fsspec) and `storage/hosts.is_this_machine` decides: the `localhost` names,
loopback and unspecified addresses in every spelling `inet_aton`/`inet_pton`
accept, this machine's host name and addresses, and names resolving to them
(resolved once per process, so a DNS change later is not seen until restart).
The same problem-check hook reports it.

## Hashing

hp identifies content by md5, computed by hp in Python by streaming the file
(8 MiB chunks). It is a comparison hash: equal md5 and size means the same
content in any storage location. `file.hash_algo` records the algorithm so it
can change later.

A backend-reported md5 is metadata that any writer can set, and most backends
don't have one for every object (Azure only for single-shot uploads, S3 only
for single-part uploads, GCS not for composite objects, SFTP/SMB/local never).
So:

- for rclone storage locations, transfers verify per the storage location's
  `verify` setting ([rclone](#verify));
- the **indexer** may use a backend-reported md5 to avoid reading an object
  when adopting or re-indexing;
- **verify** and **accept** read the content (except rclone `native`/`size`).

## Listing

`StorageLocation.list_files(prefix)` streams one directory at a time through
`fs.ls(..., detail=True)` and yields relative paths with size, mtime
(`backends.info_mtime`) and the backend-reported md5 if any
(`backends.native_md5`). It neither materialises nor sorts the whole tree;
a missing prefix yields nothing, but a missing root raises
`StorageRootMissingError`: it is not the same as "no files". An entry that
cannot be used (a folder that cannot be listed, a name that is not valid UTF-8, an
impossible time) goes to `on_error` and the listing continues; only an error of
the root itself is raised. Backends whose "not found" is an error of their own
(SMB) are translated in one place, `storage/backend_errors.py`. The code is in
`storage/location_listing.py`.

### Symlinks and credentials (STO-15, STO-16)

On the local filesystem and over SFTP a link planted inside a root could point
at a file outside it (for example the auth secret, or another account's
`~/.ssh`), and a FIFO would block a reader forever. `backends.list_dir`,
`backends.is_special_entry` and `backends.unsafe_path` (the only code that knows
which protocols have links) let `StorageLocation` skip anything but regular
files and directories when listing and raise `SymlinkError` for any read,
write, move, delete, `info` or `exists` whose path is, or lies below, a link
inside the root, or is not a regular file. Local paths are examined with
`os.lstat`; SFTP paths with `lstat` over the connection (one round trip per
component), and SFTP listings carry each entry's own `mode` from
`listdir_iter`, because fsspec's SFTP types a FIFO as a file. The root itself
may be a link. Object stores have no links and return at no cost. On SFTP the
check and the operation are separate requests, so a link swapped in between
them is not caught; an rclone `sftp` remote must set `skip_links = true`, which
makes rclone itself skip links and special files (`config.refused_remotes`).

Checking first and acting after leaves a window in which a directory can be
swapped for a link. So on a local root every read, write, move, delete and
failed-write cleanup goes through `storage/nofollow.py` (`open_below`,
`rename_below`, `unlink_below`; the methods are in
`storage/location_writes.py`): each directory below the root is opened with
`O_NOFOLLOW` relative to the previous one, and the file is opened (`openat`
with `O_NOFOLLOW`, `O_NONBLOCK` so a FIFO cannot block, then refused unless
it is a regular file), renamed (`renameat`) or removed (`unlinkat`) relative
to the final directory. A link swapped in at any point makes the operation
fail with `SymlinkError`, never reach a file outside the root. Local
transfers stream through these opens instead of `fs.copy`
(`same_filesystem` is false for local storage), and the preview child opens
its file the same way. Platforms without `dir_fd` support (Windows) fall back
to the check and the fsspec call. The delete service treats `SymlinkError` as
"left in the store" (`unknown`), not as a store failure to retry.

A storage URL may embed a password (`sftp://user:pass@host/path`), but
**credentials belong in `storage_options`**, written as `${ENV}` references so
the YAML holds no secret. Whatever the URL, `storage/redact.py` (`redact_url`,
`redact_text`) hides the password (`sftp://user:***@host/path`) and secret query
values such as `sig=` in every exception message and log line that formats a
storage URL, and in backend error text quoted in startup errors.

## Tests

### Free space and quotas (M4)

An optional storage-location `quota`, such as `500GB`, applies to every
backend. Quota space is quota minus the indexed size of non-deleted copies in
that storage location. When both quota and a native value exist, the smaller
wins. Object stores without quotas have no space limit. Rule transfers check
file size plus `check_for_space_overhead` (default `2GB`) unless
`check_for_space` is false. Units such as `GB` are decimal; `GiB` is binary.
The location API exposes quota with the other validated config.

Native free-space behavior is tested with local storage and fakes for each
supported backend; quota behavior uses the shared conformance tests, including
Azurite. Transfer safety is independent of whether bytes were streamed or
copied within one filesystem: destination read-back verification is mandatory.

Local queries use the nearest existing ancestor when the root has not yet
been created. The SMB volume query uses the caller-available byte count, not
the volume's unrestricted free count. SFTP sends `statvfs@openssh.com` and
uses `f_bavail * f_frsize` (falling back to `f_bsize` when needed). A failed or
unsupported native query fails the space check; it never silently disables
the limit. `StorageLocation.free_space(quota=..., indexed_size=...)` combines
the native result and quota, flooring exhausted quotas at zero.

Same-filesystem copying requires matching implementation and connection
identity, plus an implemented generic copy operation. A shared protocol alone
is insufficient; different accounts or servers stream. Backends without an
implemented copy operation also stream on the same connection.

### Shared conformance suite

One conformance suite (`tests/storage_conformance.py`) runs unchanged against
every test backend: memory and local in the unit suite, Azure (Azurite) — the
canonical cloud backend — in the integration suite. It covers direct and
staged writes (unique staging paths), abort on a source failure, and both
move semantics: the move test follows `move_replaces`, and a test-only
memory filesystem whose `mv` refuses an existing destination exercises the
non-replacing branch in the unit suite. A test module subclasses
`StorageConformance` and provides two fixtures: `location_factory()` (a fresh,
empty root that exists) and `missing_root_factory(create_root)` (a root, or
bucket/container, that does not), so a new backend is tested by adding one
module with those fixtures. The object-store abort is also tested against the
real s3fs writer with its network calls intercepted
(`tests/unit/test_write_abort.py`).
