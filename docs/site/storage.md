# Storage locations

A project stores its files in one or more storage locations. Each is an
[fsspec](https://filesystem-spec.readthedocs.io/) URL plus `storage_options`,
the keyword arguments for that backend:

```yaml
storage_locations:
  - name: primary
    url: file:///data/project
  - name: archive
    url: s3://my-bucket/project
    storage_options: { key: "${AWS_ACCESS_KEY_ID}", secret: "${AWS_SECRET_ACCESS_KEY}" }
```

The first storage location receives uploads. Others are filled by rules, by
indexing files that are already there, or both.

## Backends

| Backend | URL | Install |
|---|---|---|
| Local disk or mounted share | `file:///data/project` | included |
| SMB / Windows share | `smb://server/share/project` | `heliopuddle[smb]` |
| SFTP | `sftp://host/srv/project` | `heliopuddle[sftp]` |
| S3 and S3-compatible | `s3://bucket/project` | `heliopuddle[s3]` |
| Azure Blob / ADLS | `az://container/project` | `heliopuddle[azure]` |
| Google Cloud Storage | `gs://bucket/project` | `heliopuddle[gcs]` |
| rclone remote (SharePoint, OneDrive, Box, ...) | `rclone://remote/project` | the `rclone` program, see [rclone](#rclone-sharepoint-onedrive-box) |

`heliopuddle[all]` installs every backend, as the Docker image does. Any other
fsspec backend works once its package is installed.

## Local directories

heliopuddle serves every file below a storage location's root to the users
who may read the project, so local directories are opt-in: list the ones it
may use in `HELIOPUDDLE_ALLOWED_LOCAL_ROOTS`, as absolute paths separated by
commas. A local root (`file://...` or a plain path) must be one of them or
inside one; otherwise heliopuddle does not start and names the root.

```bash
export HELIOPUDDLE_ALLOWED_LOCAL_ROOTS=/data,/mnt/archive
```

- Symbolic links are followed first: a root that links out of an allowed
  directory is refused.
- The default project's storage (`primary-storage` and `archive-storage` in
  the data directory) needs no entry, and the Docker image already allows
  `/data`. Mount local data there, or add the path you mount it at.
- A root may never be, or contain, heliopuddle's data or config directory,
  even inside an allowed directory.
- A root that comes from a Prefect block is checked when the block is read:
  a disallowed one makes the storage location unusable until it is fixed.
- Other backends (SMB, SFTP, object stores, rclone) are not affected, except
  that SSH may not point back at the server (below).

### File services on this machine are refused

An SFTP, FTP or SMB storage location, or an rclone `sftp`, `ftp`, `smb`,
`webdav`, `http` or `hdfs` remote, whose host is the server itself
(`localhost`, `127.0.0.1` or any other loopback address, the server's own name
or addresses) or that names no host, is refused, because it would serve the
server's files without the allow-list above. Use a local root listed in
`HELIOPUDDLE_ALLOWED_LOCAL_ROOTS` instead. For the same reason rclone `local`
remotes are refused, and an rclone remote that points at a local folder
(`type = alias` with `remote = /srv/data`) is accepted only when that absolute
folder is one a `file://` storage location could use. rclone remotes that set `ssh` (a command rclone
would run) are refused too, as is any rclone remote that wraps a refused one
(alias, crypt, union, combine and so on).

Storage URLs that chain or wrap another filesystem (`simplecache::...`,
`dir://`, `zip://` and the like) are refused: use the wrapped filesystem's own
URL.

### Symbolic links and special files

heliopuddle never follows a symbolic link inside a storage location, and never
indexes or reads anything that is not a plain file (a FIFO, socket or device),
on local disk or over SFTP: such entries are skipped when indexing, and a read
or delete through one fails. An rclone `sftp` remote must set
`skip_links = true`, so that rclone skips them too, and an rclone `local`
remote must not set `copy_links`:

```ini
[drop]
type = sftp
host = data.example.org
skip_links = true
```

### Examples

```yaml
storage_locations:
  - name: share                     # SMB
    url: smb://fileserver/data/project
    storage_options: { username: "${SMB_USER}", password: "${SMB_PASSWORD}" }

  - name: remote                    # SFTP with a key
    url: sftp://data.example.org/srv/project
    storage_options: { username: archive, key_filename: /config/id_ed25519 }

  - name: remote-password           # SFTP with a password and a port
    url: sftp://data.example.org/srv/project
    storage_options: { username: archive, password: "${SFTP_PASSWORD}", port: 2222 }

  - name: s3                        # S3; credentials from the environment (below)
    url: s3://my-bucket/project

  - name: minio                     # S3-compatible
    url: s3://my-bucket/project
    storage_options:
      key: "${S3_KEY}"
      secret: "${S3_SECRET}"
      client_kwargs: { endpoint_url: https://s3.example.org }

  - name: azure
    url: az://archive/project
    storage_options: { connection_string: "${AZURE_STORAGE_CONNECTION_STRING}" }

  - name: gcs
    url: gs://my-bucket/project
    storage_options: { token: /config/gcs-service-account.json }
```

## Credentials

Credentials can come from four places, and they can be mixed.

### 1. In the file

Literal values in `storage_options`. Fine for settings that are not secret;
avoid it for passwords and keys, because the YAML is plain text.

### 2. From the environment

`${VAR}` and `${VAR:-default}` are replaced from the environment in `url` and
in every string of `storage_options` when the server starts. An unset variable
with no default stops the server with a message naming the file and field.
A variable's value is always used as it is: a `{{` or `}}` in it (say, in a
password) is never read as a Prefect placeholder (below).

Most backends also read their own variables and files when an option is not
given, so `storage_options` can be left out:

| Backend | Reads |
|---|---|
| S3 (s3fs) | `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AWS_SESSION_TOKEN`, `AWS_PROFILE`, `~/.aws/` |
| Azure (adlfs) | `AZURE_STORAGE_CONNECTION_STRING`, `AZURE_STORAGE_ACCOUNT_NAME` with `AZURE_STORAGE_ACCOUNT_KEY` or `AZURE_STORAGE_SAS_TOKEN` |
| GCS (gcsfs) | `GOOGLE_APPLICATION_CREDENTIALS`, then the default Google credentials |
| SFTP (paramiko) | keys in `~/.ssh/` and a running ssh-agent |

### 3. From a Prefect Secret block

Write `{{ prefect.blocks.secret.<name> }}`, Prefect's own placeholder syntax,
in `url` or any string of `storage_options`:

```yaml
  - name: share
    url: smb://fileserver/data/project
    storage_options:
      username: archive
      password: "{{ prefect.blocks.secret.smb-password }}"
```

The secret is used as stored: a password such as `12345` or `1.50` stays that
text. A value that is only a placeholder takes the secret's JSON value when it
holds a JSON object (or array), so one Secret block can supply a whole mapping:

```yaml
  - name: azure
    url: az://archive/project
    storage_options: "{{ prefect.blocks.secret.azure-archive }}"   # {"connection_string": "..."}
```

A secret is put into a URL as it is. If it holds a character with a meaning in
URLs (`/`, `?`, `#`, `@`, `[`, ...), the URL breaks: the storage location is
then incomplete, with a message saying so. Put such a password in
`storage_options` instead (`password: "{{ prefect.blocks.secret.<name> }}"`),
or store it percent-encoded (`/` as `%2F`) in the Secret.

Placeholders and `${VAR}` can be mixed in one value, for example
`url: "sftp://${SFTP_USER}:{{ prefect.blocks.secret.sftp-password }}@host/data"`.
To write a literal `{{` or `}}` in the file in `url` or `storage_options` (or in
a RemoteFileSystem block's base path or settings), double it: `{{{{` is `{{`
and `}}}}` is `}}`. Any other `{{` in the file that is not a placeholder is a
config error.

Create Secret blocks in the Prefect UI (Blocks, Secret) or in Python:

```python
from prefect.blocks.system import Secret

Secret(value="hunter2").save("smb-password")
Secret(value={"connection_string": "..."}).save("azure-archive")
```

### 4. From a Prefect RemoteFileSystem block

`block: <name>`, used instead of `url`, takes the whole storage location from
a Prefect `RemoteFileSystem` block: its base path is the URL and its settings
are the `storage_options`. Options written in the file are merged over the
block's settings:

```yaml
  - name: archive
    block: archive-s3
    storage_options: { key: "{{ prefect.blocks.secret.archive-key }}" }
```

Prefect stores a `RemoteFileSystem` block's settings as plain text, so keep
secrets in Secret blocks and refer to them with placeholders.

If you change the block's base path, heliopuddle treats it like a changed
`url`: it assumes the data moved with it, marks the copies there for a
re-check and starts a full index of the storage location straight away (no
restart needed). Until that index has run, those copies cannot be
downloaded.

### When a block is missing

The server starts even if a block does not exist yet, since you need it
running to create the block. Until the block exists, the storage location is
**incomplete**:

- its storage page and the storage list show a warning saying what is
  missing, with a link to Prefect's blocks page (file paths on the server
  are shortened to file names except for `hp-admin`; the server log has them
  in full);
- runs and requests that need it fail with the same message (the API answers
  `409` with `reason: storage_location_incomplete`); nothing is left half
  done, so the same request (a delete, an upload's complete) works once the
  block exists. A delete still removes the file's other copies;
- other storage locations work as normal.

The same goes for a block that exists but is wrong (an unknown protocol in its
base path, a root that does not exist): the server still starts, logs a
warning, and you fix the block in the Prefect UI. An unknown protocol also
shows as a problem on the storage page. Storage locations configured without
blocks still stop the server when their root is missing and cannot be
created. An rclone storage location's startup check waits at most
`HELIOPUDDLE_RCLONE_API_WAIT` for its config (another server may be using
it); a busy config or an unreachable remote is a warning, not an error.

Blocks are read when a storage location is used and cached for a minute, so a
block you create or change is picked up within a minute, without a restart.

Values taken from Secret blocks and the environment are hidden in logs and
error messages, and so are a RemoteFileSystem block's base-path password and
settings whose names look secret (`password`, `key`, `token`, `secret`, `sas`,
`connection_string`, ...). The API returns a storage location's URL and options only to users
with the `hp-client-storage-read-write` role.

## A storage location that holds one folder

A storage location can hold just one folder of the project instead of all of
it. Set `paths.project_subfolder` to that folder: the storage location's root then holds
what the project calls that folder.

Say `share` holds the whole project, including a folder `upload_mirror/`, and
a SharePoint library should receive only that folder, with its contents at the
top of the library:

```yaml
storage_locations:
  - name: share
    url: file:///data/project
  - name: sharepoint
    url: rclone://sharepoint/Shared Documents/upload_mirror
    paths:
      project_subfolder: upload_mirror
    storage_options: { config_block: sharepoint-rclone }

rules:
  - name: mirror-uploads
    action: copy
    source: share
    destination: sharepoint
    match:
      paths: ["upload_mirror/**"]
    schedule: "*/15 * * * *"
```

- `upload_mirror/2026/report.csv` is copied to
  `Shared Documents/upload_mirror/2026/report.csv` in SharePoint (the
  library's `upload_mirror` folder is the storage location's root).
- The file keeps one name everywhere in heliopuddle: its project path,
  `upload_mirror/2026/report.csv`. Files found in SharePoint by an index are
  added under `upload_mirror/` too.
- Files outside `upload_mirror/` never go to `sharepoint`: rules skip them
  (even a rule matching `**`), and uploading one there is refused.
- `project_subfolder` is a plain folder such as `upload_mirror` or `data/mirror`
  (no `..`, wildcards or leading `/`). Changing it later counts as moving the
  storage location: its copies are checked again, and rules into it start
  again from a full run.
- Clients transfer files in such a storage location through the API rather
  than directly.
- Give each storage location its own root. Two storage locations of one
  project whose roots are the same folder, or one inside the other, on the
  same store are refused when the config loads (with or without
  `project_subfolder`): `share` at `file:///data/project` and a mirror at
  `file:///data/project/upload_mirror` would hold the same files twice under
  two names, and moving a file from one to the other would delete it.

It works the same for every kind of storage location, not only rclone.

## Choosing which files a storage location holds

By default a storage location holds every file of the project. The `paths`
block can limit it with two lists of globs, `include` and `exclude`, next to
`project_subfolder` (see above):

```yaml
storage_locations:
  # Only one file type
  - name: cdf-archive
    url: file:///data/cdf
    paths:
      include: ["**/*.cdf"]

  # Everything except hidden files and .git
  - name: share
    url: file:///data/project
    paths:
      exclude: ["**/.*"]

  # Only some subfolders
  - name: published
    url: file:///data/published
    paths:
      include: [science, calibration]
```

How the globs work:

- They are heliopuddle globs matched against the project path (for example
  `science/2026/a.cdf`), anchored at the project root, and case-sensitive.
  With a `project_subfolder`, they are still matched against the project path,
  not the path inside the storage location's root.
- `*` stays within one folder and `?` is one character. `**/` crosses folders:
  `**/*.cdf` is every `.cdf` file at any depth, including at the top.
- A glob that names a folder covers everything below it: `include: [science]`
  is the same as `science/**`.
- A file is held when it is inside `project_subfolder`, matches some `include`
  glob (or `include` is omitted) and matches no `exclude` glob. `exclude`
  overrides `include`.
- Omitting `include` and `exclude` means all files. `include: []` would hold
  nothing, so it is refused when the configuration loads; so is an invalid
  glob.

What this means in practice:

- **The index** ignores files in the storage location that it does not hold:
  they are not added, hashed or marked removed. Folders that an `exclude`
  covers (such as `.git`) are not even walked.
- **The API and the client** refuse a file at a path that the storage location
  does not hold. `hp file add`, `add_file` and `sync_file` stop before writing
  anything with an error that names the storage location and the glob that
  failed (`PathNotSelectedError`, a `ValueError`); the API answers `422` to a
  registration or upload there. Reading, deleting and editing the metadata of
  files that are already recorded still works.
- **Rules** never copy or move a file into a storage location that does not
  hold it: such files are skipped (not counted, not retried), and a move leaves
  them in the source.
- **The storage page** in the web interface lists each storage location's
  project subfolder and globs, or "all files". The same block is the `paths`
  field (`project_subfolder`, `include`, `exclude`) of the storage-location
  record that the API and `HelioPuddleClient.list_storage_locations()` return.

### Changing the patterns

A change takes effect when the server restarts. Then an index run of that
storage location brings the catalogue in line:

- Records of files that the new patterns no longer hold are removed from the
  catalogue. A file with a copy in another storage location keeps that copy.
  Files on disk are never touched: every object stays where it is.
- Files that the new patterns newly include are adopted, as the index does for
  any file it finds.
- Until that run has finished, the storage-location record has
  `pruning_pending: true`, and the storage page says "pruning pending: the
  catalogue is being updated to the new patterns".
- A file whose last copy was removed from the catalogue, and that is included
  again later, comes back as a new file: its earlier metadata, content date
  and created-by are not restored.

## rclone (SharePoint, OneDrive, Box)

[rclone](https://rclone.org/) reaches more than seventy storage services. An
`rclone://` storage location names a remote from an rclone config and a path
on it:

```yaml
  - name: sharepoint
    url: rclone://sharepoint/Shared Documents/project
    storage_options: { config_block: sharepoint-rclone }
```

### The rclone config

Make the remote with rclone on any machine with a browser:

```bash
rclone config create sharepoint onedrive
```

then copy the remote's section of `rclone.conf` into a Prefect block of type
**RClone Remote Config File [ManagedFileTransfer]**, with fields `remote_name`
(`sharepoint`) and `config_file_contents` (the section). This is the block
prefect-managedfiletransfer uses, so existing blocks work as they are.
heliopuddle registers the block type with Prefect when the server starts, so
it is in the Prefect UI's block catalogue even on a fresh Prefect server.

On a single machine you can use a file instead: `config_file: /config/rclone.conf`.

When rclone refreshes an OAuth token, heliopuddle writes the new token back
to the block (or file) within about a second, and again after every session,
including failed ones. Only the keys rclone changed are written: edits you
make to the block meanwhile are kept, and if you changed the same key (say,
pasted a new token) your value wins.

!!! warning "The block holds your tokens in plain text"
    `config_file_contents` is an ordinary text field. Anyone who can read
    blocks in the Prefect UI can read the tokens; protect the Prefect UI.

### SharePoint and OneDrive

Use the `onedrive` backend. For a SharePoint document library, choose the
library when `rclone config` asks (`drive_type = documentLibrary`).

SharePoint changes some files after upload, mostly Office documents, so their
size and hash no longer match what was sent. heliopuddle notices this, does
not count the copy, and keeps the source. Data files are not affected.

### Box

For a server, prefer a Box JWT app (`box_config_file` and
`box_sub_type = enterprise`): Box's JWT authentication gets each token by
signing a new assertion and its documentation mentions no refresh token,
whereas a Box OAuth refresh token "can be used ... only once" and expires
after 60 days. File names on Box are case-insensitive and at most 255
characters.

### How heliopuddle runs rclone

heliopuddle runs `rclone rcd` itself, on the machine doing the work, only for
as long as it is needed:

- **One at a time per config.** A Prefect global concurrency limit,
  `rclone:<config block>`, makes sure that only one rclone uses a given config
  at a time across every heliopuddle process and machine, so two processes
  never refresh the same token. Storage locations with different config
  blocks, normally different projects, run in parallel. Work on one config is
  therefore serialised: plan rule schedules and batch sizes with that in mind.
- **Taking turns.** One heliopuddle process keeps a config while work keeps
  arriving, for at most `HELIOPUDDLE_RCLONE_MAX_HOLD` (default `5m`); then it
  finishes what it is doing and lets go, so other machines get a turn. If
  rclone stops unexpectedly, the next operation starts a new one.
- **Private.** rclone listens on a Unix socket in a private temporary
  directory with a new random password each time, and is stopped (and its
  temporary config deleted) `HELIOPUDDLE_RCLONE_IDLE` (default `2s`) after the
  work is done, or when heliopuddle exits. Uploads are staged in
  `<data dir>/rclone-spool`.
- **Requests.** A web request that needs an rclone storage location waits up
  to `HELIOPUDDLE_RCLONE_API_WAIT` in all for the config to be free, then
  answers `503` with `Retry-After`.

Restrictions:

- An rclone storage location cannot be a project's first storage location.
- Clients transfer files in rclone storage locations through the API, never
  directly.

### Checking copies

Box and SharePoint do not report an md5. Each rclone storage location sets
how a copy written there is checked, with `storage_options.verify`:

| `verify` | Check |
|---|---|
| `auto` (default) | `native` when the service reports a hash, otherwise `content` |
| `native` | the service's own hash of the stored file (Box SHA1, SharePoint and OneDrive QuickXorHash) against the same hash of what was sent; nothing is downloaded |
| `content` | download the copy and compare md5 |
| `size` | compare sizes only |

### The rclone program

The Docker image includes rclone. Elsewhere heliopuddle uses
`HELIOPUDDLE_RCLONE_BINARY` if set, then `rclone` on the `PATH`, and otherwise
downloads a pinned rclone release (its SHA256 checked) into the data
directory. Set `HELIOPUDDLE_RCLONE_AUTO_DOWNLOAD=false` to turn the download
off; a storage location then stays incomplete until rclone is installed.

heliopuddle needs rclone 1.76.0 or newer. An older `rclone` on the `PATH` (Debian
and Ubuntu packages are 1.60) is ignored in favour of the download; an older
`HELIOPUDDLE_RCLONE_BINARY` makes the rclone storage locations incomplete,
with the version in the problem. A failed download is retried after 10
minutes at the earliest.
