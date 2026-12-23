# Database Migration Validation Platform

## About

A database migration comparison tool with a React web interface, HTTP API and
Python CLI. It compares source and target metadata and data, then produces
plain-language HTML, Excel, CSV and JSON reports with persistent
per-run logs. It does not migrate data,
repair target databases or certify application behavior automatically.

The core validation engine contains **no** database-specific SQL. Every piece of
database-specific behaviour lives inside an adapter, so new databases are added by
writing an adapter and registering it — the engine never changes.

## Key Contributors

- **Owners**:
  - Ram Yerabotu ([ramyerrabotu@microsoft.com](mailto:ramyerrabotu@microsoft.com))
- **Reviewers**:
  - RK Iyer ([raiy@microsoft.com](mailto:raiy@microsoft.com))
- **Contributors**:
  - MuraliKrishnan N ([murn@microsoft.com](mailto:murn@microsoft.com))

## Table of Contents

- [About](#about)
- [Key Contributors](#key-contributors)
- [Application Features](#application-features)
- [Deployment](#deployment)
- [Local Installation Without Docker](#local-installation-without-docker)
- [Technical Documentation](#technical-documentation)

## Application Features

### Databases and connections

- Oracle, PostgreSQL, MySQL, Azure MySQL, SQL Server and Azure SQL, with connection
  tests before a run and Microsoft Entra ID sign-in for Azure PostgreSQL and Azure MySQL.

### Discovery and mapping

- Discovers schemas, tables, columns, indexes, constraints, sequences, views, routines,
  triggers and partitions.
- Matches source and target objects automatically, with optional manual mapping and
  include/exclude filters.
- Select tables using the object-scope checkboxes; the run summary lists included source
  tables in a scrollable list.
- Blocks a validation when no source tables are discovered.

### Validation

- Structure checks: tables, columns, datatypes, indexes, constraints and other objects.
- Data checks: row counts, numeric aggregates and checksums (and referential
  integrity through the API, CLI and configuration files).
- Custom source and target query assertions.
- Quick, Standard and Custom check selections in the UI (Full also in the API and CLI), and
  the optional row-by-row **full data comparison** as one more check of the same run and report,
  with one estimate for every selected check, parallel mode, cancel and resume.

### Full data comparison (row by row)

A check that compares every row, matched by key, with SHA-256 hashes. In the UI it is the last
check of the *Data* group; ticked together with other checks it runs after them, in the same run
and report, and ticked alone it runs by itself. NULLs are not counted per column: a value that
became NULL on one side only is reported with the row's key and the column, and says which side
holds the NULL.

Selecting the check displays a reminder about keys, indexes and using **Estimate time** before
running. The estimate is optional.

**Supported:**

- Oracle and PostgreSQL / Azure PostgreSQL, on either side (other engines are not supported).
- All mapped, non-key columns present on both sides; time-zone columns compared as UTC.
- Reports missing, extra, changed and duplicate rows, and which columns changed (including values
  that became NULL on the target, or NULLs that received a value).
- One pre-run time estimate for every selected check, parallel comparison, cancel and resume.
- No row values are stored; reports hold only keys, counts and column names.

**Requirements:**

- Each table needs a primary key, or a unique key on NOT NULL columns, in source and target.
- The key should be indexed in both source and target.
  - No index and under 10 million rows: runs, only slower.
  - No index and 10 million rows or more: skipped unless you choose **Allow anyway**.
- The target table must exist and its columns must map to the source.

**Not compared:**

- LOB columns (CLOB, NCLOB, BLOB, BFILE, LONG, LONG RAW) and XML columns.
- Columns with a datatype the type mapping does not know, such as PostgreSQL `timetz`.
- Columns missing in the target.
- Each omitted column is listed in the report with the reason, and the table gets a
  WARNING status.
- Tables with no usable key are reported as NOT_SUPPORTED.

**Good to know:**

- The source and target are not read from one snapshot, so rows changed during a long
  run can appear as differences.
- It runs on its own and does not include the standard checks (row counts, structure, checksums).

Details: [Full data compare](technical-docs/full-data-compare.md).

### Running and reporting

- Background runs with live per-table progress and a Cancel option; cancelled runs
  are reported as cancelled.
- Plain-language reports as HTML, Excel, CSV (zip) and JSON, with saved profiles,
  run history and per-run logs.
- React web interface, HTTP API and command-line interface.

Detailed behavior of each feature is in the [technical documentation](technical-docs/README.md).

## Deployment

The Migration Validator ships as a single-user, localhost-only Docker desktop
application. Alternatively, install directly on Windows or Linux using
[Local Installation Without Docker](#local-installation-without-docker).
There are two Docker deployment options:

1. **Run a pre-built image** — two architecture-specific images are already built and
   included under `Images4/`. Load the archive that matches your CPU and start it.
2. **Build the image from the Dockerfile** — compile the current source into a fresh
   image, then run it (or export it for distribution).

The Docker instructions below are for Windows; run the commands in PowerShell. No local Python or Node.js
installation is needed to run a supplied image.

### Prerequisites

- Docker Desktop running Linux containers, with Docker Compose v2 supporting `--wait`.
- Network/VPN/firewall access from Docker to both databases and Microsoft sign-in.
- An image matching your CPU architecture. The `v4.0` ARM64 build targets
  **linux/arm64**; Intel/AMD PCs need **linux/amd64**. Check your processor type in
  Windows Settings > System > About > System type.

Install [Docker Desktop for Windows](https://docs.docker.com/desktop/setup/install/windows-install/),
following your organization's installation policy and Docker's setup prompts. Restart
Windows if requested. Open Docker Desktop, wait until the engine is running with Linux
containers, then verify Docker is ready:

```powershell
docker version
docker compose version
```

The first command must show both Client and Server information. If either command
fails, resolve the error before continuing.

The image includes Oracle and PostgreSQL drivers. MySQL and SQL Server/Azure SQL
require additional Python/system drivers; selecting an engine does not install them.

### Option 1: Run a Pre-Built Image

Two tested images are provided under `Images4/`, one per CPU architecture:

| Architecture | Folder | Image archive | Image tag |
| --- | --- | --- | --- |
| ARM64 (`linux/arm64`) | `Images4/Migration-Validator-v4.0` | `migration-validator-v4.0-arm64.tar` | `migration-validator:v4.0` |
| AMD64 (`linux/amd64`) | `Images4/Migration-Validator-v4.0` | `migration-validator-v4.0-amd64.tar` | `migration-validator:v4.0-amd64` |

Each folder also ships the matching `docker-compose.yml`.

#### 1. Prepare the Files

Create `C:\MigrationValidator` and copy the `docker-compose.yml` and the `.tar`
archive for your architecture from the matching `Images4/` folder into it:

```text
C:\MigrationValidator\
    docker-compose.yml
    migration-validator-v4.0-arm64.tar
```

Use the ARM64 TAR for an ARM-based PC and the AMD64 TAR for an Intel/AMD PC. The
commands below expect the Compose file to be named `docker-compose.yml`.

#### 2. Load the Image (First Installation Only)

For the ARM64 release:

```powershell
Set-Location C:\MigrationValidator
docker load --input .\migration-validator-v4.0-arm64.tar
if ($LASTEXITCODE -ne 0) { throw "Image loading failed. Do not continue." }
$env:MV_IMAGE = "migration-validator:v4.0"
```

For the AMD64 release, use this block instead:

```powershell
Set-Location C:\MigrationValidator
docker load --input .\migration-validator-v4.0-amd64.tar
if ($LASTEXITCODE -ne 0) { throw "Image loading failed. Do not continue." }
$env:MV_IMAGE = "migration-validator:v4.0-amd64"
```

**Important:** Use the exact tag printed after `Loaded image:` as `MV_IMAGE`. The TAR
filename does not determine its image tag. The ARM64 release uses
`migration-validator:v4.0`, not `migration-validator:v4.0-arm64`.

#### 3. Start the Application

```powershell
$env:MV_PORT = "8000"
$env:MV_HOST_DATA_DIR = "$env:LOCALAPPDATA\MigrationValidator"
docker image inspect $env:MV_IMAGE --format '{{.Os}}/{{.Architecture}}'
if ($LASTEXITCODE -ne 0) { throw "Image tag not found. Check MV_IMAGE." }
New-Item -ItemType Directory -Force -Path $env:MV_HOST_DATA_DIR -ErrorAction Stop | Out-Null
docker compose -p migration-validator-desktop -f .\docker-compose.yml up -d --no-build --pull never --wait
if ($LASTEXITCODE -ne 0) { throw "Startup failed. Check the container logs." }
```

This starts the loaded image without building or downloading another image. Open
**http://localhost:8000** after the command succeeds. If port 8000 is already in use,
set `$env:MV_PORT = "8001"`, repeat the Compose startup command, and open
**http://localhost:8001** instead.

Saved profiles, history, reports, and logs are stored in
`%LOCALAPPDATA%\MigrationValidator`. Keep this folder; it is separate from the TAR.

### Option 2: Build the Image from the Dockerfile

Run from the repository root. The multi-stage build compiles the current React UI and
packages it with Python; no separate Vite server is used in Docker.

```powershell
docker build --progress plain -f docker/Dockerfile -t migration-validator:v4.0 .
$env:MV_IMAGE = "migration-validator:v4.0"
$env:MV_PORT = "8000"
$env:MV_HOST_DATA_DIR = "$env:LOCALAPPDATA\MigrationValidator"
docker image inspect $env:MV_IMAGE --format '{{.Os}}/{{.Architecture}}'
if ($LASTEXITCODE -ne 0) { throw "Image tag not found. Check MV_IMAGE." }
New-Item -ItemType Directory -Force -Path $env:MV_HOST_DATA_DIR -ErrorAction Stop | Out-Null
docker compose -p migration-validator-desktop -f docker/docker-compose.yml up -d --no-build --wait
```

Open **http://localhost:8000**. If local development occupies port 8000, set
`$env:MV_PORT = "8001"` before starting and open **http://localhost:8001** instead.
Use the same Compose project, port, image and data directory on subsequent commands.

Builds default to Microsoft package feeds (`packagefeedproxy.microsoft.io/npm/` and
`packagefeedproxy.microsoft.io/pypi/simple/`); Docker base images come from Docker Hub.
`NPM_REGISTRY` and `PIP_INDEX_URL` build arguments allow approved alternatives, though
the npm lockfile also contains resolved feed URLs. Do not disable TLS verification or
put credentials in build arguments.

For Intel/AMD recipients, build and test an AMD64 image separately (requires a builder
capable of that platform):

```powershell
docker buildx build --platform linux/amd64 --load -f docker/Dockerfile -t migration-validator:v4.0-amd64 .
```

#### Distribute a Built Image

On the publisher's machine, export the tested image. These example commands use the
ARM64 tag; substitute the AMD64 tag/archive for Intel/AMD recipients.

```powershell
docker save -o migration-validator-v4.0-arm64.tar migration-validator:v4.0
docker save -o migration-validator-v4.0-amd64.tar migration-validator:v4.0-amd64
```

Supply the archive, this README, and `docker/docker-compose.yml`. The recipient places
the Compose file beside the archive as `docker-compose.yml` and follows
[Option 1](#option-1-run-a-pre-built-image) to load and start it. `--no-build` is
required for archive installs: the supplied Compose file also has a source-build
configuration, but recipients do not need the source tree. Never send your development
catalog, passwords, tokens, `.env`, or credential caches.

### First Connection in Docker

1. Open the application at the chosen localhost port.
2. Enter source and target database details. For a database on the Windows host,
   use `host.docker.internal`, not `localhost`. For a remote database use its reachable
   DNS hostname. Docker networking and database firewall access must both work.
3. For Azure PostgreSQL Entra authentication, choose **Browser sign-in**, enter client
   and tenant IDs, and register the displayed callback as a **Single-page application**
   redirect URI. At port 8000 it is `http://localhost:8000/static/auth-callback.html`.
   Register the exact hostname, port and path you use; a Vite callback is different.
4. Pick saved connections (or enter details), test source and target separately, load
   and select the source/target schemas, then **Discover & match**, review scope/mappings,
   choose checks and run validation. Review individual results, not only run completion.

Leave local developer authentication disabled. Its UI option is currently visible
but rejected by the Docker backend. Do not mount Windows credential caches to enable
it. Optional `MV_ENTRA_CLIENT_ID`/`MV_ENTRA_TENANT_ID` deployment defaults apply only
when both website fields are empty; changing these defaults requires container
recreation and page reload. User-entered IDs need neither a rebuild nor a restart.

### Persistence and Data Storage

Compose mounts `%LOCALAPPDATA%\MigrationValidator` at `/app/data`, with SQLite at
`/app/data/catalog.sqlite3` and reports/logs in neighboring folders. On first startup
the database is initialized; image replacement does not recreate existing data.
Unknown catalog versions fail closed. Existing local development data is not imported
automatically. To use a different host folder, set this before starting Compose:

```powershell
$env:MV_HOST_DATA_DIR = "D:\MigrationValidator"
```

Use a local, non-synchronized directory. Never let local Python and Docker write to the
same catalog at the same time. For Linux hosts, explicitly set `MV_HOST_DATA_DIR` and
grant container UID 10001 write access. Reports can contain sensitive data; protect the
host directory and backups. The UI's **Back up catalog** copies SQLite only, not the
separate reports/logs. The complete implementation, import/restore procedures, scoped
rerun behavior, security limits and verification status are in
[Desktop persistence and reruns](documentation/desktop-persistence-and-reruns.md).

### Update to a New Version

Obtain the new TAR, its exact image tag, and matching Compose file from your provider.
Use the release matching your CPU architecture. Place the new TAR in
`C:\MigrationValidator`, keep the current Compose file until after the backup below,
start Docker Desktop, and wait for all validations to finish. Your saved runs, profiles
and reports live in the data folder, not in the image, so they are kept.

**A. Stop the current application.** Use one PowerShell window for all steps below, because
the variables are set per window. Set the installed image tag, original port, and data
folder (this example uses an AMD64 v3.0 installation being updated to v4.0):

```powershell
Set-Location C:\MigrationValidator
$env:MV_IMAGE = "migration-validator:v3.0-amd64"
$env:MV_PORT = "8000"
$env:MV_HOST_DATA_DIR = "$env:LOCALAPPDATA\MigrationValidator"
docker compose -p migration-validator-desktop -f .\docker-compose.yml stop
if ($LASTEXITCODE -ne 0) { throw "Stop failed. Do not continue." }
docker ps --format "table {{.Names}}\t{{.Image}}\t{{.Status}}"
```

For an existing ARM64 v3.0 install, use `migration-validator:v3.0`. If you
previously chose a different port or data folder, use those original values. The list
printed by `docker ps` must not show the old container. If it does (for example it was
started from another folder or project name), stop it by name with
`docker stop <name>` and `docker rm <name>` before continuing; otherwise port 8000 stays
in use.

**B. Back up saved data.** Keep the app stopped while backing up the entire folder:

```powershell
if (-not (Test-Path -LiteralPath (Join-Path $env:MV_HOST_DATA_DIR "catalog.sqlite3") -PathType Leaf)) {
    throw "Existing catalog not found. Verify the original data folder."
}
$backup = "$env:MV_HOST_DATA_DIR-backup-$(Get-Date -Format 'yyyyMMdd-HHmmss')-$([guid]::NewGuid().ToString('N').Substring(0, 8))"
Copy-Item -LiteralPath $env:MV_HOST_DATA_DIR -Destination $backup -Recurse -ErrorAction Stop
Copy-Item -LiteralPath .\docker-compose.yml -Destination (Join-Path $backup "previous-compose.yml") -ErrorAction Stop
Write-Host "Backup saved to: $backup"
```

This preserves the catalog, reports, logs, and previous Compose file. Ensure no other
application or container writes to this data folder during the backup.

**C. Load the new image.** Replace the Compose file with the new supplied file, keeping
the name `docker-compose.yml`. This example is an AMD64 v4.0 release; replace the TAR
filename and tag with the exact values supplied by your provider:

```powershell
docker load --input .\migration-validator-v4.0-amd64.tar
if ($LASTEXITCODE -ne 0) { throw "Image loading failed. Do not continue." }
$env:MV_IMAGE = "migration-validator:v4.0-amd64"
docker image inspect $env:MV_IMAGE --format '{{.Os}}/{{.Architecture}}'
if ($LASTEXITCODE -ne 0) { throw "New image tag not found. Check MV_IMAGE." }
```

Use the tag printed after `Loaded image:`. For an ARM64 release, use its ARM64 TAR and
supplied tag, for example `migration-validator:v4.0` (the ARM64 tag has no `-arm64`
suffix). Confirm the displayed
platform matches your computer: `linux/arm64` or `linux/amd64`.

**D. Start the new version.** Keep the same data folder, port, and Compose project:

```powershell
docker compose -p migration-validator-desktop -f .\docker-compose.yml up -d --no-build --pull never --force-recreate --wait
if ($LASTEXITCODE -ne 0) { throw "Update startup failed. Check the container logs." }
docker compose -p migration-validator-desktop -f .\docker-compose.yml ps
Invoke-RestMethod "http://localhost:$env:MV_PORT/api/health" -ErrorAction Stop
```

Loading a TAR alone does not update a running container; the command above replaces it
with the new image. Refresh the browser, confirm previous runs and profiles are
present, test both database connections, and run a small validation.

**If the update fails:** stop the application and contact your provider with the error
and image tag. Do not delete the saved-data folder. An update may change the catalog
format, so do not simply start the old image against updated data. To roll back:

```powershell
docker compose -p migration-validator-desktop -f .\docker-compose.yml down
# Keep the failed-update data aside and restore the backup taken in step B
# (this discards changes made after the backup)
Move-Item -LiteralPath $env:MV_HOST_DATA_DIR -Destination "$env:MV_HOST_DATA_DIR-failed-update"
Copy-Item -LiteralPath $backup -Destination $env:MV_HOST_DATA_DIR -Recurse
# Use the previous Compose file saved in the backup, and the old image tag
Copy-Item -LiteralPath (Join-Path $backup "previous-compose.yml") -Destination .\docker-compose.yml -Force
$env:MV_IMAGE = "migration-validator:v3.0-amd64"
docker compose -p migration-validator-desktop -f .\docker-compose.yml up -d --no-build --pull never --force-recreate --wait
```

The old image stays on the computer after the update, so it need not be loaded again.
Once the new version is confirmed working, you can remove it with
`docker image rm migration-validator:v3.0-amd64`.

### Status, Logs, and Troubleshooting

Check whether the application is running and healthy, view recent output, or stop it —
none of these commands delete the host data:

```powershell
docker compose -p migration-validator-desktop -f .\docker-compose.yml ps
docker compose -p migration-validator-desktop -f .\docker-compose.yml logs --tail 100
docker compose -p migration-validator-desktop -f .\docker-compose.yml down
```

`down` stops and removes the application container and its Compose network. It does not
delete the image or the saved-data folder. Wait for all validations to finish before
stopping; stopping Docker or shutting down the computer interrupts active validations,
which do not automatically resume. If the image is not found, run `docker image ls` and
check that `MV_IMAGE` matches a loaded tag.

From a source checkout, the desktop launcher is an alternative build/start workflow:

```powershell
.\docker\desktop.ps1
```

Use `-Port 8001` if needed, and `-Action Backup`, `-Action Stop`, `-Action Start`, or
`-Action Upgrade` for lifecycle operations. Keep the same `-HostDataDir` override
across actions when using a custom path. This launcher is not required by archive users.

## Local Installation Without Docker

Run the Python backend and built React UI directly on a Windows workstation,
Linux machine, or jumpbox. Docker is not required. These instructions describe
a single-user installation from source, not a managed PaaS deployment.

### Native Installation Prerequisites

- Obtain a trusted source checkout or source ZIP containing `pyproject.toml`,
  `app/`, and `config/type_mappings/`. Extract it to a local directory.
- Install Python 3.12 (the Docker runtime version). The project declares Python
  3.12+; newer interpreter/driver combinations need testing in your environment.
- Install Node.js 22 with npm to build the frontend. Node.js is not needed at
  runtime after the build; a separate Vite development server is not required.
- Allow access to the approved Python/npm package feeds and both databases.
  The npm lockfile contains Microsoft package-feed URLs; restricted networks may
  need an approved mirror/lockfile supplied by the provider. Do not disable TLS.
- Use accounts with SELECT and metadata visibility for the selected database scope.
- For SQL Server/Azure SQL, install Microsoft ODBC Driver 18 for SQL Server
  separately. On Linux, also install the distribution's unixODBC runtime; builds
  without a compatible `pyodbc` wheel may need compiler and development packages.

SQLite is accessed through Python's standard-library `sqlite3` module, not a
`pip install sqlite3` package. Official Windows Python installers include it;
Linux installations need Python with SQLite support. The verification commands
below check that support. If importing `sqlite3` fails, use your distribution's
Python/SQLite packages or a Python build compiled with SQLite support. Installing
the SQLite command-line utility alone does not repair a missing Python extension.
No separate database server or manually created catalog is needed: the app creates
its catalog and schema on first startup.

### Windows Installation

Use PowerShell. Replace the example source location with your extracted repository
folder. Create and activate a virtual environment so subsequent `python` and `pip`
commands use the isolated installation. The execution-policy change applies only
to the current PowerShell process.

```powershell
Set-Location C:\MigrationValidator
python --version
node --version
npm.cmd --version

python -m venv .venv
Set-ExecutionPolicy -Scope Process -ExecutionPolicy RemoteSigned
.\.venv\Scripts\Activate.ps1

python -m pip install --upgrade pip
python -m pip install -e ".[web,entra,oracle,postgresql]"
python -m pip check
python -c "import sqlite3; print(sqlite3.sqlite_version)"

npm.cmd --prefix app/web/frontend ci
npm.cmd --prefix app/web/frontend run build
```

Stop if any command fails. Confirm `python --version` reports Python 3.12 before
creating the environment. If it resolves to another version, use the absolute path
to the Python 3.12 executable in the `python -m venv .venv` command.

Configure a separate, persistent native data directory and start the application:

```powershell
$dataDir = Join-Path $env:LOCALAPPDATA "MigrationValidator-Native"
New-Item -ItemType Directory -Force -Path $dataDir, "$dataDir\reports", "$dataDir\logs" | Out-Null
$env:MV_CATALOG_PATH = Join-Path $dataDir "catalog.sqlite3"
$env:MV_REPORT_DIR = Join-Path $dataDir "reports"
$env:MV_RUN_LOG_DIR = Join-Path $dataDir "logs"
$env:MV_TYPE_MAPPINGS_DIR = Join-Path $PWD.Path "config\type_mappings"
$env:MV_WEB_HOST = "127.0.0.1"
$env:MV_WEB_PORT = "8000"
migration-validator-web
```

Open **http://127.0.0.1:8000**. In another PowerShell terminal, verify startup:

```powershell
Invoke-RestMethod http://127.0.0.1:8000/api/health
```

### Linux Installation

Install Python 3.12 with venv support and Node.js 22/npm using the distribution's
approved installation method. Use Bash and replace the source directory below.
Run installation and startup as a non-root user.

```bash
cd "$HOME/migration-validator"
python3.12 --version
node --version
npm --version

python3.12 -m venv .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install -e ".[web,oracle,postgresql,entra]"
.venv/bin/python -m pip check
.venv/bin/python -c "import sqlite3; print(sqlite3.sqlite_version)"

npm --prefix app/web/frontend ci
npm --prefix app/web/frontend run build
```

Stop if any command fails. Configure storage owned by the application user:

```bash
export MV_CATALOG_PATH="$HOME/.local/share/MigrationValidator-Native/catalog.sqlite3"
export MV_REPORT_DIR="$HOME/.local/share/MigrationValidator-Native/reports"
export MV_RUN_LOG_DIR="$HOME/.local/share/MigrationValidator-Native/logs"
export MV_TYPE_MAPPINGS_DIR="$PWD/config/type_mappings"
mkdir -p "$(dirname "$MV_CATALOG_PATH")" "$MV_REPORT_DIR" "$MV_RUN_LOG_DIR"
chmod 700 "$(dirname "$MV_CATALOG_PATH")" "$MV_REPORT_DIR" "$MV_RUN_LOG_DIR"
export MV_WEB_HOST=127.0.0.1
export MV_WEB_PORT=8000
.venv/bin/migration-validator-web
```

Open **http://127.0.0.1:8000** on that machine. From another terminal with curl:

```bash
curl --fail http://127.0.0.1:8000/api/health
```

### Native Startup, Connections, and Maintenance

`migration-validator-web` is the command installed by the `[project.scripts]`
entry in `pyproject.toml`. It calls `app.web.server.main`, which starts Uvicorn
with the FastAPI app and serves the built UI. Installing only Uvicorn or only
`requirements.txt` is insufficient. With the virtual environment activated, the
equivalent direct command is:

```text
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

`MV_WEB_HOST`/`MV_WEB_PORT` apply to the launcher; direct Uvicorn uses its command
arguments. Change the port if 8000 is occupied. These examples keep access local.
For a remote jumpbox, use an approved SSH tunnel or an authenticated HTTPS reverse
proxy. Do not expose port 8000 publicly: API/report endpoints have no built-in user
authentication, and reports can contain sensitive database values. Database Entra
sign-in is not authentication for access to this application.

- The default installation above includes Oracle and PostgreSQL drivers. To add
  MySQL, run the same virtual-environment Python with
  `-m pip install -e ".[mysql]"`; for SQL Server/Azure SQL use `".[sqlserver]"`
  and install ODBC Driver 18. An `all-drivers` extra is also available.
- Test source and target connections in the UI, discover/match objects, then run
  a small validation. For a database on the same machine use `localhost`, not
  Docker's `host.docker.internal`; for remote databases use reachable DNS names.
- For PostgreSQL Entra browser sign-in, follow
  [Microsoft Entra ID Authentication](technical-docs/entra-authentication.md) and register
  the exact callback shown in the UI. At the example URL it is
  `http://127.0.0.1:8000/static/auth-callback.html`.
- Environment variables above are terminal-session settings. On every restart,
  return to the source directory and reapply the storage and host/port settings.
  Alternatively, configure them in an approved service manager or local `.env`
  file. The backend reads `.env` from its working directory; do not distribute
  development `.env` files or credentials.
- Use one web-server process per catalog, without multiple workers or `--reload`.
  Keep storage local and non-synchronized. Never share a writable catalog between
  native Python and Docker, or between different installations.
- Wait for validations to finish, then press Ctrl+C to stop. Closing the server
  terminal interrupts active runs; they do not automatically resume. Unattended
  server operation requires an approved service manager, such as systemd on Linux.
- Before upgrades, stop the app and back up the entire native data folder.
  Update source, reinstall dependencies, rebuild the frontend, and restart with
  the same paths. Catalog upgrades may prevent use by older releases; rollback
  requires the previous code and the pre-upgrade data backup.

## Technical Documentation

Everything beyond the topics above lives in the [`technical-docs/`](technical-docs/README.md)
folder: supported engines, checksum and LOB behavior, correctness hardening, full data
compare, reports and exports, architecture, Microsoft Entra ID setup, the web UI, and
how to extend the application to a new database.

Disclaimer: This solution/tool is provided as open-source sample code and is provided “as is” without warranties or guarantees. The customer is responsible for reviewing, testing, securing, configuring, and validating the solution for their environment and requirements before deployment. The customer remains responsible for the operation, maintenance, security, compliance, and use of the solution in their environment. This project/assets are not officially supported by Microsoft.
