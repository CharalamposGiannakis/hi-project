# Deploying the HI Scenario Builder

This runbook describes the existing single-server Linux Compose deployment in [`compose.deploy.yaml`](../compose.deploy.yaml). It runs the Svelte app behind Caddy, one FastAPI backend worker, and GraphDB 10.8.14. It does not provision a server or domain.

## Prepare the server

Install Docker Engine with the Compose plugin. The operator account needs permission to access the Docker daemon; prefix the Docker commands below with `sudo` where necessary. Allow enough memory for GraphDB's configured 1 GiB Java heap **plus** the database, Docker, backend, and web server overhead. Provide durable disk space for Docker volumes. Create DNS records for separate application and Workbench hostnames pointing to the server; allow inbound TCP 80 and 443 so Caddy can obtain and renew HTTPS certificates. Real-domain certificate issuance has not been verified by the local deployment tests.

For an initial deployment or update, obtain the reviewed ref and exact commit SHA from the project owner. From the repository root, fetch that ref, check for local changes, check out the reviewed commit, and confirm the SHA before building. Replace the two example values; resolve local changes without discarding `.env.deploy` or volumes, and do not force the checkout.

```bash
reviewed_ref='your-reviewed-branch-or-tag'
reviewed_commit='full-reviewed-commit-sha'
git fetch origin "$reviewed_ref"
git status --short
git switch --detach "$reviewed_commit"
git rev-parse HEAD
```

Use a private, owner-readable `.env.deploy` beside the Compose file. It is ignored by Git and excluded from Docker builds. Replace every placeholder in this example before starting:

```dotenv
APP_SITE_ADDRESS=https://<app-host>
WORKBENCH_SITE_ADDRESS=https://<workbench-host>
WORKBENCH_PUBLIC_URL=https://<workbench-host>
APP_AUTH_USER=<app-user>
APP_AUTH_PASSWORD_HASH='<app-bcrypt-hash>'
WORKBENCH_AUTH_USER=<operator-user>
WORKBENCH_AUTH_PASSWORD_HASH='<operator-bcrypt-hash>'
```

For AI interpretation, add `NEBULA_API_KEY` using the backend's Nebula credential. You can also set `NEBULA_MODEL` to override `FAST.gpt-oss:120b`. Compose passes these settings only to the backend. Update the backend service when rotating the key. Use `config -q` to check Compose configuration without displaying interpolated credentials.

For the Knowledge Explorer, optionally set `GRAPHDB_APPROVED_SCENARIO_IDS` to a comma-separated list of existing saved scenario IDs. Before configuring an ID, verify Ilaria's explicit scientific approval of the exact stored content. The setting supplies an operator designation without recorded approval evidence, reviewer identity, or version binding. Direct GraphDB edits can change designated content, so recheck approval after such edits and remove IDs whose approval no longer applies. The setting is passed only to the backend. If none of the listed graphs are available or the setting is empty, the Explorer offers the bundled experimental reference corpus. A configured list resolving to no available scenario graphs produces a visible warning. The API reserves listed IDs for approved content.

`APP_SITE_ADDRESS` and `WORKBENCH_SITE_ADDRESS` are Caddy site addresses; `WORKBENCH_PUBLIC_URL` is the browser-facing address returned by the API, not GraphDB's internal URL. Use different credentials for the app and Workbench. Generate each hash interactively with the pinned Caddy image:

```bash
docker run --rm -it caddy:2.11.6-alpine caddy hash-password
chmod 600 .env.deploy
```

Enter each password at Caddy's hidden prompt. Keep the resulting bcrypt hash **single-quoted** in `.env.deploy` so Compose does not expand its `$` characters. Do not place passwords on a command line. `HTTP_BIND` and `HTTPS_BIND` optionally override the default published ports 80 and 443; normal HTTPS deployment should use those defaults.

## Start and manually verify HTTPS

From the repository root on the server:

```bash
docker compose --env-file .env.deploy -f compose.deploy.yaml config -q
docker compose --env-file .env.deploy -f compose.deploy.yaml up -d --build --wait
docker compose --env-file .env.deploy -f compose.deploy.yaml ps
```

The backend starts after GraphDB is healthy, creates repository `hi` if needed, checks its `empty` ruleset and disabled `owl:sameAs` optimization, and loads the original ontology and HINT files into separate reference graphs. Every backend start refreshes those reference graphs; existing scenario graphs remain. Compose sets `GRAPHDB_URL=http://graphdb:7200`, `GRAPHDB_REPOSITORY=hi`, and `GRAPHDB_WORKBENCH_URL` from `WORKBENCH_PUBLIC_URL`; the backend's `GRAPHDB_TIMEOUT_SECONDS` defaults to 10. These internal connection settings are distinct from the public Workbench address. The built frontend calls same-origin `/api`, which Caddy forwards to the backend. Only Caddy publishes host ports; GraphDB has no host port in this deployment.

Open `https://<app-host>` and authenticate with the app account. In **Describe with AI**, choose **Write full description**, enter a synthetic scenario, and confirm the text appears in the JSON preview. With Nebula configured, choose **Convert to JSON using AI**. Inspect the candidate in the Structured Editor and confirm **Scenario JSON** contains the model, prompt version, and interpretation findings. Correct any issues the proposal introduced, then select **Validate Scenario** and check the N-Triples preview and SHACL report. If an existing scenario ID is known, check CQ1 at `https://<app-host>/api/scenarios/<scenario-id>/team` using the authenticated browser.

For an authorized write check, use `POST /scenarios` in the authenticated API documentation at `https://<app-host>/api/docs`. Use canonical JSON from **Download canonical JSON**, assign a fresh scenario ID, and confirm the response is `201`. Record the ID and graph IRI. Check CQ1 for that ID and use the returned Workbench link with the separate operator account to inspect the graph. Workbench may first ask you to select repository `hi`. After a planned container restart, query the same ID to check persistence.

These browser steps check the live HTTPS deployment manually. The automated Python and frontend tests use local services; the opt-in deployment test uses loopback HTTP. They do not verify real DNS, certificate issuance, or hosted HTTPS access.

## Storage, access, and updates

The development stack in [`compose.yaml`](../compose.yaml) starts only GraphDB, binds its unauthenticated port to `127.0.0.1:7200`, and uses `hi-project_graphdb-data`. The deployment stack uses `hi-project-deploy_graphdb-data` for GraphDB and separate `hi-project-deploy_caddy-data` and `hi-project-deploy_caddy-config` volumes for Caddy state. These are different Compose projects and volumes: development data does not appear in deployment automatically. Routine container restarts and Compose `down`/`up` retain named volumes; `down --volumes` removes them. Volumes are persistence, **not** a backup.

Feedback uses the additional `hi-project-deploy_feedback-data` volume mounted only in the backend at `/data/feedback`. The image initializes this directory for the existing non-root backend user, with private directory/file permissions. Keep `FEEDBACK_DIR=/data/feedback` in deployment. Local standalone startup defaults to ignored `.local/feedback`. Do not expose this directory through Caddy or mount it in the frontend or GraphDB.

For an update, repeat the reviewed-revision checkout above and review any ontology/HINT changes before rebuilding:

```bash
docker compose --env-file .env.deploy -f compose.deploy.yaml up -d --build --wait
docker compose --env-file .env.deploy -f compose.deploy.yaml ps
```

Repeat the browser validation and RDF check and retrieve a known scenario through CQ1. Run the API write check only when planned and authorized. Updating may briefly interrupt service. [Local GraphDB recovery](#local-graphdb-recovery-rehearsal) has been tested. Backing up and recovering the hosted research data still requires the separate production verification below.

To rotate either Caddy password, generate a replacement hash as above, update its `APP_AUTH_PASSWORD_HASH` or `WORKBENCH_AUTH_PASSWORD_HASH` value in `.env.deploy`, and recreate only the `web` service:

```bash
docker compose --env-file .env.deploy -f compose.deploy.yaml up -d --no-deps --force-recreate web
docker compose --env-file .env.deploy -f compose.deploy.yaml ps web
```

Check the new login at the affected HTTPS address and that the old password is rejected. Recreating `web` reads the changed environment without restarting `backend` or `graphdb`; a plain container restart would keep the old environment.

Caddy Basic Auth protects both the application (including `/api` write endpoints) and the separate Workbench hostname. It is shared-access protection, without per-researcher accounts or an audit trail. Give Workbench credentials only to trusted operators. The GraphDB service accepts unauthenticated connections on the internal Compose network, and Workbench users can perform administrator-level reads and writes, including changes that bypass the API's create-only policy. Pause API writes during direct Workbench edits. The backend must remain at **one worker and one instance**. Its save lock is process-local, and GraphDB 10.8 read-committed transactions allow concurrent independent writers to merge data. Multi-worker deployment needs a stronger coordination design.

## Feedback review and recovery

The app's existing authentication protects `POST /api/feedback`. There are no API endpoints to list or retrieve feedback, including by reference ID. Shared app credentials do not grant review access. Review requires trusted operator access to the server's Docker socket or private filesystem; this privilege also permits reading all feedback. The operator decides what to act on and whether to create a GitHub Issue. No automated scientific review or identity tracking is involved.

Review in a restricted operator terminal (JSON lines escape embedded terminal controls):

```bash
docker compose --env-file .env.deploy -f compose.deploy.yaml exec -T backend python -m infra.feedback review
```

Feedback is stored as immutable JSON records with server-generated IDs and UTC timestamps. Export a snapshot to approved restricted storage **outside Git**, accept it only on exit status zero, and transfer it to encrypted off-server storage using the same custody and retrieval discipline as GraphDB bundles:

```bash
umask 077
backup_dir='/approved/restricted/backup-directory'
docker compose --env-file .env.deploy -f compose.deploy.yaml exec -T backend python -m infra.feedback export > "$backup_dir/feedback.json"
# Require successful export before accepting or transferring this file.
```

The export contains the complete records, format version, and a SHA-256 of their canonical payload. Writes publish complete files atomically, so export can run while the app is available; submissions arriving during/after enumeration may require the next backup. GraphDB native/RDF bundles exclude feedback. Retain and retrieve both backups for migration, and freeze application writes for a final cutover capture. A checksum detects corruption, not an untrusted operator's modification. Treat feedback and its backups as potentially sensitive; agree access, retention and deletion arrangements before the research preview.

On the recovery server, build the reviewed backend image and restore the retrieved feedback export **before starting the application**, using a fresh feedback volume. Use the same Compose project and overlays as the target deployment (including `compose.restored.yaml` when adopting a restored GraphDB volume):

```bash
docker compose --env-file .env.deploy -f compose.deploy.yaml build backend
docker compose --env-file .env.deploy -f compose.deploy.yaml run --rm --no-deps --entrypoint python backend -m infra.feedback restore < "$backup_dir/feedback.json"
```

Restore validates the schema, checksum, unique identities, destination state, and complete restored content. It refuses unrelated existing records or replacement of an ID; repeating an identical or interrupted partial restore is safe. Keep failed recovery isolated and investigate before exposing the target. For an existing server, stop the backend first under an approved maintenance window. Never run restore alongside submissions. Routine updates/recreation retain feedback; `down --volumes` deletes its volume along with the other non-external volumes.

Observable acceptance: submit synthetic feedback from Home, confirm its receipt, return to the Builder without losing work, and review that receipt using the operator command. Confirm unauthenticated submission returns `401`, authenticated `GET /api/feedback` returns `405`, and `GET /api/feedback/<id>` returns `404`. On a disposable deployment, recreate the backend and verify the exported records persist, restore the export into a fresh directory/volume, and compare the complete records and checksum. `tests/test_feedback.py`, the frontend feedback integration test, and the opt-in deployment rehearsal cover these checks with synthetic data; hosted HTTPS and the actual off-server backup schedule remain operator checks.

## Local GraphDB recovery rehearsal

The [recovery Compose file](../compose.recovery.yaml) starts GraphDB 10.8.14 alone. Each project owns a separate named volume and Docker assigns a loopback port. The recovery CLI checks the local Docker socket, project role, container label, image, volume, port binding, and running Free edition. A restore requires an empty target. Use a fresh pair of project names for each rehearsal.

From the repository root in PowerShell with the [local Python environment](../README.md#local-setup-and-testing) installed, select the local Docker context. `desktop-linux` is the Docker Desktop Linux context on Windows. Run each block only after the preceding block succeeds.

```powershell
$context = 'desktop-linux'
$endpoint = docker --context $context context inspect $context --format '{{.Endpoints.docker.Host}}'
if ($LASTEXITCODE -ne 0 -or $endpoint -notmatch '^(npipe:////\./pipe/|unix:///)') { throw 'Use a local Docker socket context.' }
$id = [Guid]::NewGuid().ToString('N').Substring(0, 12)
$source = "hi-recovery-$id-source"
$target = "hi-recovery-$id-restore"
$bundle = Join-Path ([IO.Path]::GetTempPath()) "hi-recovery-$id-bundle"
$python = '.\.venv\Scripts\python.exe'

$volumes = docker --context $context volume ls --format '{{.Name}}'
if ($LASTEXITCODE -ne 0) { throw 'Could not list local volumes.' }
foreach ($project in @($source, $target)) {
    $containers = docker --context $context ps -aq --filter "label=com.docker.compose.project=$project"
    if ($LASTEXITCODE -ne 0 -or $containers -or $volumes -contains "${project}_graphdb-data") {
        throw 'Could not establish that the recovery project is fresh.'
    }
    docker --context $context compose -f compose.recovery.yaml -p $project up -d --wait --wait-timeout 180
    if ($LASTEXITCODE -ne 0) { throw 'GraphDB failed to start.' }
}
```

Seed the source with the checked-in reference graphs and S1–S7, plus one synthetic named graph and one default-context statement. Keep the source free of concurrent writers for the capture. The backup command creates a new bundle containing `hi.tar` and `manifest.json`. The manifest records the repository settings, explicit triple counts for every populated named graph and the default context, and the archive's SHA-256. Treat a failed command or a `.partial` file as an incomplete backup and retry with a new directory.

```powershell
& $python -m infra.recovery --context $context seed $source
if ($LASTEXITCODE -ne 0) { throw 'Seed failed.' }
& $python -m infra.recovery --context $context backup $source $bundle
if ($LASTEXITCODE -ne 0) { throw 'Backup failed.' }
& $python -m infra.recovery --context $context restore $target $bundle --canonical
if ($LASTEXITCODE -ne 0) { throw 'Restore or verification failed.' }
```

The restore checks the archive and SHA-256 before uploading it, then compares the recovered settings and populated graph inventory against the manifest. The stored default context is counted separately through RDF4J because GraphDB's SPARQL default can include named graph statements. `--canonical` also checks RDF equality up to blank-node renaming, SHACL, scenario identities, and CQ1 using the existing canonical verifier. Expect both references, all seven scenarios, the extra named graph with one triple, and one default-context triple. Run this before starting any backend or running `infra.graphdb setup`, which refreshes the reference graphs. To repeat just the checks, use `verify` in place of `restore`. Content changes that preserve counts in additional graphs require a separate RDF comparison.

If the restore request fails or verification fails after upload, use the cleanup command below for the disposable target project and its volume. Retry in a fresh recovery environment.

For an application check, point standalone FastAPI at the verified restore. Use the rehearsal shell with the variables from above and close it after cleanup so the GraphDB URL stays scoped to the rehearsal.

```powershell
$binding = docker --context $context compose -f compose.recovery.yaml -p $target port graphdb 7200
if ($LASTEXITCODE -ne 0 -or $binding -notmatch '^127\.0\.0\.1:[1-9][0-9]*$') { throw 'Unexpected recovery binding.' }
$env:GRAPHDB_URL = "http://$binding"
$env:GRAPHDB_REPOSITORY = 'hi'
& $python -m uvicorn hi_scenario.api:app --host 127.0.0.1 --port 0
```

From another shell, enter the FastAPI port printed by Uvicorn and check that CQ1 returns each restored scenario's team and role labels.

```powershell
$apiPort = Read-Host 'Uvicorn loopback port'
foreach ($scenario in 1..7) {
    Invoke-RestMethod "http://127.0.0.1:$apiPort/scenarios/s$scenario/team" | ConvertTo-Json -Depth 8
}
```

Stop the test backend. In the rehearsal shell, remove only the two project names created for this run.

```powershell
docker --context $context compose -f compose.recovery.yaml -p $target down --volumes
docker --context $context compose -f compose.recovery.yaml -p $source down --volumes
```

The native archive covers repository `hi`. GraphDB system data, Caddy state, deployment secrets, and unsaved JSON drafts are outside its scope. Keep bundles outside the checkout in restricted storage. Use only archives from trusted operators.

To rehearse the Azure capture transport locally, start a fresh recovery source and leave its repository list empty. Set `HI_AZURE_CAPTURE_TEST_PROJECT` to that source project and `HI_AZURE_CAPTURE_TEST_CONTEXT` to its local Docker context. Run `python -m pytest -s tests/test_azure_capture_live.py` from the recovery checkout. The test seeds the source, exercises a temporary transaction and the real in-container capture, and prints the verified fixture bundle path. It substitutes the Azure topology in the test process. Clean up only the disposable source when finished.

## Azure backup and isolated recovery

Production execution requires separate approval. The source tool uses the VM's local Docker socket and runs `curl` against loopback **inside the GraphDB container**. The existing local CLI remains the restore entry point and requires a fresh disposable Compose target. The bundle contains `hi.tar`, `source.nq` (a complete explicit RDF export), `manifest.json`, and `SHA256SUMS`. Treat all four as protected research data.

### 1. Preparation and approvals

- Approve the Azure VM resource identity and SSH host key, deployed Git SHA, maintenance window and maximum pause, restricted staging on encrypted disk, independent encrypted storage and custodians, retention, and the separate recovery host. Approve the source preflight, pause and resume, capture, transfer and retrieval, isolated restore and app checks, and cleanup before running those commands. Agree on any separate preservation of GraphDB Workbench system data and Caddy access settings.
- Use the trusted deployment record to confirm the exact SHA that built the running app. The checkout SHA and image IDs alone cannot identify the source of an already-built image. Have the reviewed recovery checkout available separately from the deployment checkout. The VM capture uses Python 3.11+ standard library, Git, Docker and the existing GraphDB image. The recovery host uses the project's existing Python dependencies and local Docker Compose.
- Confirm access and disk space for the archive, explicit export, off-VM copy, and a restored volume. Use an existing `tmux` installation or approved equivalent for the capture and keep a second authorized SSH session available. Confirm that API writes, Workbench updates, imports, deployment operations and direct Docker writers have drained. Check Workbench **Monitor → Queries and Updates** before pausing. Defer the operation if any write path cannot be paused.

### 2. Source preflight and backup execution

**Approval required.** Before scheduling the window, connect to the verified Azure VM and run this read-only preflight from the reviewed recovery checkout. Substitute the approved OS hostname, deployment checkout, and full deployed SHA. Use the same Python executable for capture. Preflight requires Python 3.11+, reports the repository digest and platform, and lists all populated named graphs and the default-context count. If a concurrent write causes inconsistent counts, retry preflight during a quiet period. Review the inventory, including S1–S7 and both reference graphs, and retain it in the restricted operator record. Save the full `graphdb`, `web`, and `backend` IDs. Resolve any discrepancy before scheduling capture. If Python is unsupported, select an approved existing interpreter or defer.

```bash
cd '/path/to/reviewed-recovery-checkout'
azure_host='<approved OS hostname>'
deployment='/path/to/active-deployment-checkout'
deployed_sha='<full deployed Git SHA>'
source_args=(--host "$azure_host" --deployment "$deployment" --revision "$deployed_sha")
capture_python='python3'  # Or an approved absolute interpreter path.
"$capture_python" -m infra.azure_backup check "${source_args[@]}"
```

**Approval required.** Start `tmux new-session -s hi-azure-backup` on the verified VM. Re-run the preflight block inside it so the variables are available and the IDs are current. Run capture during the approved window. Pausing Caddy and the backend temporarily interrupts both public entry points and prevents pending API save requests from starting a GraphDB write. GraphDB stays online. The capture requires zero open connections and active transactions, checks the complete explicit inventory against repository size, and checks that identity, pause, settings, and counts still match at the end. It takes a native backup of `hi` with GraphDB system data excluded. [GraphDB backup behavior](https://graphdb.ontotext.com/documentation/10.8/backup-and-restore.html#planning-a-backup) · [Docker container pause](https://docs.docker.com/reference/cli/docker/container/pause/)

```bash
web='<full web container ID from preflight>'
backend='<full backend container ID from preflight>'
bundle='/approved/private/staging/hi-azure-<unique-capture-id>'
pause_limit='<approved capture time limit, for example 180s>'
(
    set -euo pipefail
    umask 077
    d() { env -u DOCKER_HOST -u DOCKER_CONTEXT docker --host unix:///var/run/docker.sock "$@"; }
    confirm_container() {
        local id=$1 service=$2
        [[ "$id" =~ ^[0-9a-f]{64}$ ]] &&
        [[ "$(d container inspect --format '{{index .Config.Labels "com.docker.compose.project"}}/{{index .Config.Labels "com.docker.compose.service"}}/{{.State.Running}}/{{.State.Paused}}' "$id")" == "hi-project-deploy/$service/true/false" ]]
    }
    [[ "$(hostname)" == "$azure_host" ]]
    confirm_container "$web" web
    confirm_container "$backend" backend
    web_attempted=false
    backend_attempted=false
    resume_if_paused() {
        local state
        state=$(d container inspect --format '{{.State.Paused}}' "$1") || return 1
        case "$state" in
            true) d container unpause "$1" ;;
            false) return 0 ;;
            *) return 1 ;;
        esac
    }
    resume() {
        local status=0
        trap '' HUP INT TERM
        if "$backend_attempted"; then resume_if_paused "$backend" || status=1; fi
        if "$web_attempted"; then resume_if_paused "$web" || status=1; fi
        if (( status )); then printf '%s\n' 'Resume failed. Check the recorded container IDs immediately.' >&2; exit 1; fi
    }
    trap resume EXIT
    trap 'exit 129' HUP
    trap 'exit 130' INT
    trap 'exit 143' TERM
    web_attempted=true
    d container pause "$web"
    backend_attempted=true
    d container pause "$backend"
    timeout --foreground --kill-after=5s "$pause_limit" "$capture_python" -m infra.azure_backup capture "${source_args[@]}" \
        --paused-web "$web" --paused-backend "$backend" --bundle "$bundle"
)
```

**Interrupted session or capture.** Reconnect to the verified VM and use `tmux attach-session -t hi-azure-backup` to check the original run. Avoid a second capture while its status is uncertain. At the pause deadline, interrupt the capture in that session with `Ctrl+C`. If the session is gone or cleanup fails, use the approved second session and the recorded IDs below. A terminated SSH or `docker exec` client can leave `curl` running inside GraphDB until its 120-second request timeout, and the server-side backup can outlive `curl`. Treat any interrupted bundle as incomplete. Before retrying in a fresh directory, verify the original exec exited or wait past its request timeout, then confirm the recovery monitor is idle. [GraphDB recovery monitor](https://graphdb.ontotext.com/documentation/10.8/backup-and-restore.html#monitoring-your-recovery-operations)

**Approval required for emergency resume.** Set `azure_host`, `backend`, `web`, and `graphdb` from the approved preflight record in the second session. The block prints the live states, resumes paused services backend first, and reads the backup monitor. A successful JSON response of `{}` indicates no active backup or restore. Resolve any other response before retrying capture. For routine resume verification, use the same block with both services already unpaused. Compare `StartedAt` with preflight, then confirm an authorized `GET /api/scenarios/s1/team` and Workbench access through the normal HTTPS hostnames.

```bash
(
    set -euo pipefail
    d() { env -u DOCKER_HOST -u DOCKER_CONTEXT docker --host unix:///var/run/docker.sock "$@"; }
    state_format='{{index .Config.Labels "com.docker.compose.project"}}/{{index .Config.Labels "com.docker.compose.service"}}/{{.State.Running}}/{{.State.Paused}} {{.State.StartedAt}}'
    [[ "$(hostname)" == "$azure_host" ]]
    inspect_service() {
        local id=$1 service=$2 state
        [[ "$id" =~ ^[0-9a-f]{64}$ ]] || return 1
        state=$(d container inspect --format "$state_format" "$id") || return 1
        [[ "$state" == "hi-project-deploy/$service/true/"* ]] || return 1
        printf '%s\n' "$state"
    }
    for service in backend web; do
        id=${!service}
        state=$(inspect_service "$id" "$service")
        printf '%s\n' "$state"
        if [[ "$state" == "hi-project-deploy/$service/true/true "* ]]; then d container unpause "$id"; fi
        state=$(inspect_service "$id" "$service")
        printf '%s\n' "$state"
        [[ "$state" == "hi-project-deploy/$service/true/false "* ]]
    done
    inspect_service "$graphdb" graphdb
    d exec "$graphdb" curl --disable --noproxy '*' --fail --silent --show-error --max-time 15 --header 'Accept: application/json' \
        http://127.0.0.1:7200/rest/monitor/backup
)
```

### 3. Independent transfer and retrieval

**Approval required.** On the VM, run these checks as the same SSH account that will transfer the bundle. The directory and each file must belong to that account, be readable by it, and have private permissions. Resolve any ownership or access issue through the approved custody process before transfer. Record the hash of `SHA256SUMS` in the restricted operator record.

```bash
(
    set -euo pipefail
    [[ -d "$bundle" && ! -L "$bundle" && -O "$bundle" && -r "$bundle" && -x "$bundle" ]]
    [[ "$(stat -c '%a' -- "$bundle")" == 700 ]]
    cd "$bundle"
    [[ -z "$(find . -maxdepth 1 -name '*.partial' -print -quit)" ]]
    for file in hi.tar source.nq manifest.json SHA256SUMS; do
        [[ -f "$file" && ! -L "$file" && -O "$file" && -r "$file" ]]
        [[ "$(stat -c '%a' -- "$file")" == 600 ]]
    done
    sha256sum --check --strict SHA256SUMS
    sha256sum SHA256SUMS
)
```

Pull over SSH to an approved encrypted off-VM location. The PowerShell example uses an existing approved storage mount and a known SSH host key. Copy from that storage to a fresh protected recovery directory so the rehearsal uses the retrieved copy.

```powershell
$sshTarget = '<approved SSH user and host>'
$vmBundle = '/approved/private/staging/hi-azure-<unique-capture-id>'
$store = '<approved off-VM storage root>'
$retrieved = '<new protected recovery bundle path outside Git>'
$expectedHash = '<recorded SHA-256 of SHA256SUMS>'
$stored = Join-Path $store ($vmBundle.Split('/')[-1])
$python = '.\.venv\Scripts\python.exe'
if ((Test-Path -LiteralPath $stored) -or (Test-Path -LiteralPath $retrieved)) { throw 'Use fresh copy paths.' }
New-Item -ItemType Directory -Path $stored -ErrorAction Stop | Out-Null
$files = @('hi.tar', 'source.nq', 'manifest.json', 'SHA256SUMS')
$remoteFiles = $files | ForEach-Object { "${sshTarget}:$vmBundle/$_" }
scp -o StrictHostKeyChecking=yes @remoteFiles $stored
if ($LASTEXITCODE -ne 0) { throw 'Transfer failed.' }
foreach ($copy in @($stored, $retrieved)) {
    if ($copy -eq $retrieved) { Copy-Item -LiteralPath $stored -Destination $retrieved -Recurse -ErrorAction Stop }
    if ((Get-FileHash -Algorithm SHA256 -LiteralPath (Join-Path $copy 'SHA256SUMS')).Hash -ne $expectedHash) {
        throw 'Checksum list does not match the capture record.'
    }
    & $python -m infra.recovery_rdf check $copy
    if ($LASTEXITCODE -ne 0) { throw 'Bundle or source RDF inventory check failed.' }
}
```

### 4. Isolated restoration

**Approval required.** On the recovery host, start only a fresh restore target and leave its repository list empty. Pull the recorded Ontotext repository digest for the matching platform. Use the pinned tag only if it already points at a verified image or is absent and can be added. The restore command checks the running image's repository digest and exact platform before upload, then checks GraphDB 10.8.14 Free. If one daemon reports an index digest and the other a platform digest with no matching recorded reference, stop and resolve the image provenance. [Pull an image by digest](https://docs.docker.com/reference/cli/docker/image/pull/#pull-an-image-by-digest-immutable-identifier)

```powershell
$manifest = Get-Content -Raw -LiteralPath (Join-Path $retrieved 'manifest.json') | ConvertFrom-Json
$context = 'desktop-linux'  # Use the approved recovery host's local socket context.
$endpoint = docker --context $context context inspect $context --format '{{.Endpoints.docker.Host}}'
if ($LASTEXITCODE -ne 0 -or $endpoint -notmatch '^(npipe:////\./pipe/|unix:///)') { throw 'Use a local Docker socket context.' }
$target = 'hi-recovery-' + [Guid]::NewGuid().ToString('N').Substring(0, 12) + '-restore'
$volumes = docker --context $context volume ls --format '{{.Name}}'
if ($LASTEXITCODE -ne 0 -or $volumes -contains "${target}_graphdb-data") { throw 'Could not verify a fresh volume.' }
$containers = docker --context $context ps -aq --filter "label=com.docker.compose.project=$target"
if ($LASTEXITCODE -ne 0 -or $containers) { throw 'Could not verify a fresh project.' }
$sourceRef = $manifest.source.graphdb_repo_digests | Select-Object -First 1
if ($sourceRef -notmatch '^ontotext/graphdb@sha256:[0-9a-f]{64}$') { throw 'Missing approved Ontotext image digest.' }
docker --context $context image pull --platform $manifest.source.graphdb_platform $sourceRef
if ($LASTEXITCODE -ne 0) { throw 'Could not obtain the recorded image.' }
$tag = 'ontotext/graphdb:10.8.14'
$tagged = docker --context $context image ls --filter "reference=$tag" --format '{{.ID}}'
if ($LASTEXITCODE -ne 0) { throw 'Could not inspect the local image tag.' }
if (-not $tagged) {
    docker --context $context image tag $sourceRef $tag
    if ($LASTEXITCODE -ne 0) { throw 'Could not tag the verified image.' }
}
docker --context $context compose -f compose.recovery.yaml -p $target up -d --pull never --wait --wait-timeout 180
if ($LASTEXITCODE -ne 0) { throw 'Could not start the isolated target.' }
```

S1–S7 were imported and manually verified on the Azure deployment on November 5, 2026. Keep `--canonical` and use matching scenario definitions, ontology, HINT vocabulary, SHACL and application revision. On the recovery host, obtain the recorded deployed commit from the trusted Git remote if absent (`git fetch origin '<approved ref>'`). In the reviewed recovery checkout, compare the canonical inputs and create a detached worktree for the application smoke check. Resolve any differences before proceeding.

```powershell
$deployedSha = $manifest.source.deployed_revision
$appCheckout = '<new path for the deployed application worktree>'
if ($deployedSha -notmatch '^[0-9a-f]{40}$') { throw 'Missing full deployed Git SHA.' }
git cat-file -e "${deployedSha}^{commit}"
if ($LASTEXITCODE -ne 0) { throw 'The recorded deployed commit is unavailable.' }
git diff --exit-code $deployedSha -- examples ontology hi_scenario requirements.txt infra/hi-repository.ttl
if ($LASTEXITCODE -ne 0) { throw 'Resolve differences in the canonical inputs before restoring.' }
git worktree add --detach $appCheckout $deployedSha
if ($LASTEXITCODE -ne 0) { throw 'Could not prepare the matching application checkout.' }
$python = (Resolve-Path -LiteralPath $python).Path
& $python -m infra.recovery --context $context restore $target $retrieved --canonical
if ($LASTEXITCODE -ne 0) { throw 'Restore or canonical verification failed.' }
```

### 5. Verify data and application compatibility

Before any backend starts, compare the restored dataset with the captured RDF. This is the primary production recovery check and covers the complete explicit dataset, including noncanonical graphs and the default context. It allows serialization differences and blank-node renaming while preserving graph placement, literal lexical forms, datatypes, and shared blank-node identity. The verifier loads both exports and intermediate graphs into memory. Large exports require more RAM than their file sizes suggest, and symmetric blank-node structures can make comparison slow. It supports RDF 1.1 with IRI-named graphs. If preflight shows unexpected growth, rehearse resource use before the maintenance window. Stop for review on insufficient memory, excessive comparison time, or unsupported RDF constructs. [N-Quads dataset format](https://www.w3.org/TR/n-quads/)

```powershell
& $python -m infra.recovery_rdf verify --context $context $target $retrieved
if ($LASTEXITCODE -ne 0) { throw 'Restored RDF differs or could not be verified.' }
```

Require both checks to pass, including the reference graphs, S1–S7, SHACL, and CQ1. Then run the standalone FastAPI smoke test from `$appCheckout` with the absolute `$python` path and the isolated `$target` binding. Check CQ1 through the API for S1–S7 and a known additional app scenario if present, and check preview and SHACL for a canonical example. Record the source SHA, archive hash, copy checks, restored inventory, app results and elapsed times. Keep any failed recovery isolated and investigate before retrying in a fresh target.

### 6. Cleanup and acceptance

**Approval required.** Stop the test backend and run only the `$target` cleanup command from the local rehearsal on the recovery host. Review exact paths before removing incomplete transfers or VM staging. Retain the approved independent copy and verification record according to the agreed policy. Production recovery is established only after a retrieved off-VM copy passes all checks. Workbench system data, Caddy state and credentials, and unsaved JSON drafts require separate handling.

## Migration to another Linux host

The runtime uses Docker Compose, Caddy, FastAPI and GraphDB, with no Azure SDK, managed identity, Azure database or Azure storage dependency. Domain names and authentication settings come from the private environment file; the built frontend uses same-origin `/api`. The existing DuckDNS address is the current service address, not a runtime requirement. Keep the existing three-service architecture, production Compose project name `hi-project-deploy`, one backend worker and GraphDB 10.8.14 during migration. Migrate hosting separately from application or ontology upgrades.

### Infrastructure to confirm before deployment

VU SciCloud access is pending. Confirm these requirements with the infrastructure owner rather than assuming the Azure arrangement applies:

- A Linux server with Docker Engine, Compose, permission to use its local Docker socket, and support for the existing container networks and pause/resume procedure. Confirm CPU architecture against the captured GraphDB platform and repository digest. The verified native restore requires the matching image and platform; do not substitute another architecture or database version.
- Memory beyond the configured 1 GiB Java heap, and durable disk capacity for GraphDB, container builds, a backup archive, explicit RDF exports and isolated recovery. The full RDF comparison also needs RAM for both datasets. Size from the approved source inventory; a VM snapshot or an ephemeral root disk does not replace independent backups. Confirm encryption, custody, retention, and a recovery location independent of the application server.
- Authorized SSH/operator access, application and Workbench hostnames, firewall rules and TLS ownership. The current Caddy setup needs separate hostnames and inbound 80/443. If VU requires an institutional reverse proxy, different ingress, or restricted Workbench access, review that arrangement before changing Caddy; no VU-specific proxy or authentication configuration is assumed here. GraphDB and FastAPI must remain unpublished on host ports.
- Outbound access to the required container images and build registries, certificate services for the chosen TLS arrangement, and optionally `https://try.nebula.cs.vu.nl` for AI interpretation. Confirm any institutional proxy requirements; current HTTP clients do not use ambient proxy settings. Missing Nebula credentials leave structured editing, validation and graph exploration available.
- Owner-approved application revision and canonical inputs, scientific approval designations, secret provisioning and a cutover/rollback window. The repository bundle excludes GraphDB Workbench system data, Caddy state and credentials. Recreate these through the approved custody process or agree separately how to preserve them. Browser-only drafts and Explorer session scenarios must be exported by researchers before switching servers.

### Restore and attach verified storage

Use the approved source capture, independent transfer/retrieval, checksum, canonical and full-RDF comparison procedures above. Do not use an Azure disk snapshot as the application migration format. The source capture remains named `infra.azure_backup` for compatibility but uses only the Linux Docker socket, Git and container-local GraphDB. It also works on the same deployment topology on another Linux provider. Its optional `--graphdb-volume` selects an **explicitly approved** restored-volume name for both `check` and `capture`; omitting it preserves the original Azure volume requirement. Host, deployment revision, project, private network, image/platform, paused writers and idle-repository checks still apply.

On an approved new server, prepare the Python dependencies and the exact source GraphDB image as described under isolated restoration. A different or unrecorded digest/platform must fail verification, not be worked around. The following Linux sequence uses a trusted retrieved bundle outside Git and a fresh restore project. It does not operate on the Azure host. Run it before starting the new backend, which refreshes reference graphs. Use the original deployed application revision for recovery verification before considering a separate update.

```bash
set -euo pipefail
context=default
bundle='/approved/protected/retrieved-bundle'
target="hi-recovery-$(python3 -c 'import uuid; print(uuid.uuid4().hex[:12])')-restore"
endpoint=$(docker --context "$context" context inspect "$context" --format '{{.Endpoints.docker.Host}}')
[[ "$endpoint" == unix:///* ]]  # Never a remote Docker context or tunnel.
volumes=$(docker --context "$context" volume ls --format '{{.Name}}')
if grep -Fxq "${target}_graphdb-data" <<< "$volumes"; then
    printf '%s\n' 'Restore volume already exists; choose a fresh target.' >&2
    exit 1
fi
containers=$(docker --context "$context" ps -aq --filter "label=com.docker.compose.project=$target")
[[ -z "$containers" ]]

python3 -m infra.recovery_rdf check "$bundle"
docker --context "$context" compose -f compose.recovery.yaml -p "$target" up -d --pull never --wait --wait-timeout 180
python3 -m infra.recovery --context "$context" restore "$target" "$bundle" --canonical
python3 -m infra.recovery_rdf verify --context "$context" "$target" "$bundle"
```

Require every command to succeed. Retain the verification record and original bundle. A failed restore is disposable; investigate and retry with a new project. After verification, stop and remove **only** the recovery container/network, retaining its volume:

```bash
docker --context "$context" compose -f compose.recovery.yaml -p "$target" down
```

Record `${target}_graphdb-data` as `RESTORED_GRAPHDB_VOLUME` in the new server's private `.env.deploy`, alongside its approved hostnames, authentication hashes, optional Nebula settings and approval designations. Never run the recovery container and deployment GraphDB against that volume simultaneously. Use the storage-only overlay for initial deployment **and every later update/recreation**:

```bash
docker --context "$context" compose --env-file .env.deploy -f compose.deploy.yaml -f compose.restored.yaml config -q
docker --context "$context" compose --env-file .env.deploy -f compose.deploy.yaml -f compose.restored.yaml up -d --build --pull never --wait
docker --context "$context" compose --env-file .env.deploy -f compose.deploy.yaml -f compose.restored.yaml ps
```

The overlay attaches the already-existing verified volume as external storage. A missing volume causes startup to fail instead of silently creating an empty replacement, following [Compose external-volume semantics](https://docs.docker.com/reference/compose-file/volumes/#external). Omitting the overlay would select the ordinary deployment volume. Do not run the old recovery project's `down --volumes` cleanup after adoption. The external GraphDB volume is retained by deployment teardown; manage its retention separately. Plain `compose.deploy.yaml` deployments keep their existing volume behavior.

Before exposing the target, run the authenticated application checks above, including saved-scenario CQ1, Builder preview/SHACL, Explorer provenance and a container restart. Verify known additional scenario IDs as well as S1–S7. Confirm target HTTPS and both authentication boundaries on the actual VU ingress. Local HTTP tests cannot establish DNS, public reachability, institutional network access, certificate issuance or renewal.

### Local preparation and acceptance boundary

Without target access, run `python -m pytest -q tests/test_deploy_config.py tests/test_recovery.py tests/test_azure_recovery.py`. Configuration tests render synthetic settings without a daemon, real environment files or credentials. They check unchanged default storage, the required external restored volume, private service exposure and disposable test isolation. Repeat the local recovery/capture rehearsals above with synthetic data; they do not authorize production capture or establish recovery of the current Azure data.

For the automated synthetic recovery/container rehearsal used by GitHub Actions, run `python .github/scripts/rehearse.py` from the repository root with the Python dependencies installed and local Docker available. On Windows, pass `--context desktop-linux`. It builds the existing application images, uses only generated loopback test credentials and unique disposable projects, and removes its test resources and temporary bundles. It refuses remote contexts and existing project resources. It does not contact Azure, use production bundles or prove production recovery. The separate scheduled workflow also runs the existing local GraphDB concurrency/restart test on its fresh runner; it is not a deployment workflow.

The opt-in deployment smoke test requires an already-started, disposable `hi-deploy-test-<id>` project on a local Docker socket, with Caddy HTTP bound to `127.0.0.1:8080` and HTTPS also loopback-only. Use `http://app.localhost` and `http://workbench.localhost` as site addresses and `http://workbench.localhost:8080` as the public Workbench URL. Use generated **test-only** credentials (`researcher` and `graphadmin`) in a private test environment file outside Git. Set `HI_DEPLOY_LIVE=1`, `HI_DEPLOY_TEST_CONTEXT`, `HI_DEPLOY_TEST_PROJECT`, `HI_DEPLOY_ENV_FILE`, `HI_DEPLOY_TEST_PASSWORD` and `HI_DEPLOY_WORKBENCH_TEST_PASSWORD`; set `HI_DEPLOY_TEST_RESTORED=1` when testing the storage overlay. Run `python -m pytest -q tests/test_deploy_live.py`. It checks separate authentication, static assets and same-origin API, preview/SHACL, create-only save, CQ1, Workbench links and persistence through a restart, then removes only its random scenario graph. It refuses the normal deployment project and remote Docker contexts. For migration rehearsal, attach a verified **synthetic** restored volume, keep the recovery GraphDB stopped, and clean up only the named disposable projects after testing.

**Owner approval remains required** for Azure preflight/capture and any production pause, export, secret transfer/rotation, target exposure, DNS changes, cutover or Azure decommissioning. Confirm the source and target identities and record hashes/revisions before approving the window. Keep one authoritative writer: freeze and drain source writes for the final capture, verify the target, then switch access. If writes resume on Azure after capture, a fresh capture is needed before cutover. Retain Azure intact until the agreed acceptance and rollback period ends. After target writes begin, routing users back to an older Azure copy would lose new research data; rollback then requires an approved return-data/recovery plan. Verify independent backup and recovery from the new host before retiring Azure, supplying its approved external volume name to the capture tool.

## Troubleshooting

Check service state and the relevant logs, without printing the environment file or a full rendered Compose configuration containing password hashes:

```bash
docker compose --env-file .env.deploy -f compose.deploy.yaml ps
docker compose --env-file .env.deploy -f compose.deploy.yaml logs --tail=100 web
docker compose --env-file .env.deploy -f compose.deploy.yaml logs --tail=100 backend
docker compose --env-file .env.deploy -f compose.deploy.yaml logs --tail=100 graphdb
```

If HTTPS is unavailable, check both DNS records, inbound ports 80/443, and `web` logs. A `503` from save or CQ1 means GraphDB or repository access is unavailable; check `graphdb` and `backend` logs. A `502` means the backend received an unexpected GraphDB result. Invalid scenario data returns `422`; a missing saved ID returns `404`. After a save timeout, query that ID before retrying because the write may have succeeded. If Workbench opens its repository picker instead of the graph, choose `hi` and reopen the graph link.
