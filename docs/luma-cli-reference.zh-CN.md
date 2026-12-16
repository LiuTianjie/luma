# Luma CLI 命令参考 {#luma-cli-command-reference}

<!-- 由 scripts/generate-cli-reference.py 生成，请勿手动编辑。 -->

本页由当前 CLI 解析器自动生成，帮助文本保持英文原样，便于与终端输出逐项核对。
使用 `python scripts/generate-cli-reference.py` 重新生成，CI 通过 `--check` 校验。
按任务组织的说明见[快速上手](getting-started.zh-CN.md)、[部署应用](deploying.zh-CN.md)和[日常运维](operations.zh-CN.md)。
全局选项写在命令之前，命令选项写在命令之后。

## `luma`

```text
usage: luma <command> [options]

Deploy containers to your own servers through Luma Control.

Get started:
  init          Create a service manifest
  login         Save a Control endpoint and management token
  context       List or switch saved Control logins
  doctor        Check this machine, Control and nodes
  version       Show CLI and Control versions
  skills        Install and refresh version-paired AI agent skills

Deploy:
  validate      Check a service manifest without contacting Control
  deploy        Deploy a service manifest
  compose       Deploy a Docker Compose application with a Luma sidecar
  import        [retired; use 'luma builder submit|retry|cancel'] Build a Git repository on a builder node and deploy it
  build         Build a local checkout, or inspect and retry build runs
  builder       Submit remote builds and manage decoupled luma-build runners
  workflow      Show or record how an application is built and deployed

Operate:
  status        Show cluster, node and application health
  app           Inspect, restart, roll back or remove deployed applications
  runner        Join and manage this machine's persistent build runner
  observe       Read platform health, application telemetry and alert evidence
  eye           Query Luma Eye analytics, crashes and logs using your Luma login
  addon         Install, configure and remove pluggable Luma addons (builder, eye, observe)
  secret        Manage application secrets

Cluster administration:
  bootstrap     Install the Luma manager on this machine
  update        Update the CLI, the manager or every node
  node          Join, list and remove nodes
  region        Manage scheduling regions
  dns           Manage DNS zones on Cloudflare, Alibaba Cloud DNS and DNSPod
  storage       Plan local storage migration
  registry      Manage registry credentials and the managed registry
  git-provider  Manage saved GitHub and Gitea credentials
  cdn           Check, refresh and clean up Alibaba Cloud ESA records
  passkey       Enroll dashboard passkeys and manage browser sign-in
  user          Manage RBAC users, roles, app scopes and passkey invites
  token         Create, list and revoke scoped RBAC API tokens
  manager       Repair manager networking, DNS and IP changes
  security      Prepare and apply reviewed Nomad security migrations

arguments:
  -h, --help           show this help message and exit
  --version            show program's version number and exit
  --config CONFIG      Cluster config file, used on the manager (default: ./luma.yaml if present)
  --env-file ENV_FILE  Load environment variables from this file (default: Luma settings from
                       ./.env)
  --no-env             Do not load ./.env or saved local settings

Run 'luma <command> --help' for the options of a command.
Documentation: https://liutianjie.github.io/luma/
```

## `luma init`

```text
usage: luma init [-h] [--name NAME] [--image IMAGE] [--region REGION] [--exposure {cloudflare-tunnel,cn-edge,external-edge,node-edge,none,tailscale-relay,tcp-relay}] [--domain DOMAIN] [--port PORT] [--replicas REPLICAS] [--output OUTPUT] [--force]

Create a service manifest. Prompts for missing values in a terminal; without a terminal every value
comes from flags or defaults.

arguments:
  -h, --help                  show this help message and exit
  --name NAME                 Application name (default: app)
  --image IMAGE               Container image (default: ghcr.io/your-org/<name>:latest)
  --region REGION             Where the service runs: cn, global, home or a created region (default:
                              cn)
  --exposure {cloudflare-tunnel,cn-edge,external-edge,node-edge,none,tailscale-relay,tcp-relay}
                              How traffic reaches the service (default: cn-edge)
  --domain DOMAIN             Public hostname for edge and tunnel exposures
  --port PORT                 Container port (default: 3000)
  --replicas REPLICAS         Number of instances (default: 1)
  --output OUTPUT             Manifest path (default: <name>.yaml)
  --force                     Overwrite an existing manifest

Example: luma init --name web --image nginx:1.27 --region cn --exposure cn-edge --domain
web.example.com --port 80
```

## `luma login`

```text
usage: luma login [-h] [--token TOKEN | --token-stdin] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet] endpoint

Save a Control endpoint and management token

arguments:
  endpoint                    Control URL, for example https://luma.example.com

arguments:
  -h, --help                  show this help message and exit
  --token TOKEN               Management token (prefer --token-stdin or LUMA_DEPLOY_TOKEN)
  --token-stdin               Read the management token from stdin
  --insecure                  Skip TLS verification for self-signed endpoints
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the endpoint hostname as Host
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

Example: luma login https://luma.example.com --token-stdin < token.txt
```

## `luma context`

```text
usage: luma context [-h] <command> ...

List or switch saved Control logins

arguments:
  -h, --help  show this help message and exit

arguments:
  <command>
    list      List saved logins
    use       Switch the current login
```

## `luma context list`

```text
usage: luma context list [-h] [--format {text,json,ndjson}] [--quiet]

List saved logins

arguments:
  -h, --help                  show this help message and exit
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error
```

## `luma context use`

```text
usage: luma context use [-h] [--format {text,json,ndjson}] [--quiet] cluster

Switch the current login

arguments:
  cluster                     Cluster ID or name shown by 'luma context list'

arguments:
  -h, --help                  show this help message and exit
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error
```

## `luma doctor`

```text
usage: luma doctor [-h] [--local] [--deep] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet]

Check this machine, Control and nodes

arguments:
  -h, --help                  show this help message and exit
  --local                     Only inspect this machine's installation; do not contact Control
  --deep                      Also run slower live checks on every node
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma version`

```text
usage: luma version [-h] [--local] [--control-url CONTROL_URL] [--insecure] [--resolve-ip RESOLVE_IP]

Show CLI and Control versions

arguments:
  -h, --help                 show this help message and exit
  --local                    Only print the local CLI version
  --control-url CONTROL_URL  Control URL to check instead of the current login
  --insecure                 Skip TLS verification for the Control check
  --resolve-ip RESOLVE_IP    Connect to this IP while keeping the Control hostname as Host
```

## `luma validate`

```text
usage: luma validate [-h] [--format {text,json,ndjson}] [--quiet] FILE

Check a service manifest without contacting Control

arguments:
  FILE                        Service manifest

arguments:
  -h, --help                  show this help message and exit
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

Use 'luma deploy FILE --dry-run' to see the rendered Nomad job.
```

## `luma deploy`

```text
usage: luma deploy [-h] [--dry-run] [--env DEPLOY_ENV_FILE] [--timeout TIMEOUT] [--skip-dns] [--skip-orchestrator] [--workflow-app WORKFLOW_APP] [--accept-workflow-change] [--workflow-note WORKFLOW_NOTE] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet] FILE

Deploy a service manifest through Luma Control. The image must already exist; use 'luma build local'
or 'luma import' to build one.

arguments:
  FILE                        Service manifest

arguments:
  -h, --help                  show this help message and exit
  --dry-run                   Render the Nomad job locally and print it; nothing is deployed
  --env DEPLOY_ENV_FILE       Store the variables the manifest references from this .env file as
                              application secrets
  --timeout TIMEOUT           Seconds to wait for Control (default: 3000)
  --skip-dns                  Do not create or update Cloudflare DNS records
  --skip-orchestrator         Update routes and DNS without submitting the Nomad job
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --workflow-app WORKFLOW_APP
                              Application whose workflow to check, when a repository has several
  --accept-workflow-change    Proceed after reviewing the reported workflow differences
  --workflow-note WORKFLOW_NOTE
                              Record why this workflow is used; never include secrets

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host

Examples:
  luma deploy app.yaml --dry-run
  luma deploy app.yaml --env .env
```

## `luma compose`

```text
usage: luma compose [-h] <command> ...

Deploy a Docker Compose application with a Luma sidecar

arguments:
  -h, --help  show this help message and exit

arguments:
  <command>
    init      Create a Luma sidecar for a docker-compose.yml
    validate  Check a Compose sidecar and the Compose file it references
    deploy    Deploy a Compose application
```

## `luma compose init`

```text
usage: luma compose init [-h] [--compose COMPOSE] [--output OUTPUT]

Create a Luma sidecar for a docker-compose.yml

arguments:
  -h, --help         show this help message and exit
  --compose COMPOSE  Compose file (default: docker-compose.yml)
  --output OUTPUT    Sidecar path (default: luma.compose.yml)
```

## `luma compose validate`

```text
usage: luma compose validate [-h] [--import-mode] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet] SIDECAR

Check a Compose sidecar and the Compose file it references

arguments:
  SIDECAR                     Luma Compose sidecar, for example luma.compose.yml

arguments:
  -h, --help                  show this help message and exit
  --import-mode               Allow services with build: as 'luma import' does
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma compose deploy`

```text
usage: luma compose deploy [-h] [--dry-run] [--env DEPLOY_ENV_FILE] [--timeout TIMEOUT] [--skip-dns] [--skip-orchestrator] [--workflow-app WORKFLOW_APP] [--accept-workflow-change] [--workflow-note WORKFLOW_NOTE] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet] SIDECAR

Deploy a Compose application

arguments:
  SIDECAR                     Luma Compose sidecar, for example luma.compose.yml

arguments:
  -h, --help                  show this help message and exit
  --dry-run                   Render the Nomad job and print it; nothing is deployed
  --env DEPLOY_ENV_FILE       Store referenced variables from this .env file as application secrets
  --timeout TIMEOUT           Seconds to wait for Control (default: 3000)
  --skip-dns                  Do not create or update Cloudflare DNS records
  --skip-orchestrator         Update routes and DNS without submitting the Nomad job
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --workflow-app WORKFLOW_APP
                              Application whose workflow to check, when a repository has several
  --accept-workflow-change    Proceed after reviewing the reported workflow differences
  --workflow-note WORKFLOW_NOTE
                              Record why this workflow is used; never include secrets

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma import`

```text
usage: luma import [-h] [--ref REF] [--provider-id PROVIDER_ID] [--repository REPOSITORY] [--manifest MANIFEST] [--compose-sidecar COMPOSE_SIDECAR] [--region REGION] [--exposure EXPOSURE] [--domain DOMAIN] [--port PORT] [--env DEPLOY_ENV_FILE] [--build-node BUILD_NODE] [--platform PLATFORM] [--context BUILD_CONTEXT] [--dockerfile DOCKERFILE] [--registry-host REGISTRY_HOST] [--require-build-capability REQUIRE_BUILD_CAPABILITIES] [--proxy-mode {auto,direct}] [--timeout TIMEOUT] [--workflow-app WORKFLOW_APP] [--accept-workflow-change] [--workflow-note WORKFLOW_NOTE] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet] [repo]

[retired; use 'luma builder submit|retry|cancel'] Build and deploy a Git repository on a builder
node. Luma looks for a .luma.yml service manifest or a luma.compose.yml sidecar; Compose services
with build: are built, pushed to the internal registry and deployed.

arguments:
  repo                        Repository URL or owner/name (GitHub); omit with --provider-id and
                              --repository

arguments:
  -h, --help                  show this help message and exit
  --ref REF                   Branch or tag to build (default: the repository's default branch)
  --provider-id PROVIDER_ID   Saved Git provider credential, for example github:personal
  --repository REPOSITORY     Repository full name for --provider-id, for example owner/name
  --manifest MANIFEST         Local manifest to use when the repository has none
  --compose-sidecar COMPOSE_SIDECAR
                              Repository-relative Compose sidecar to use instead of auto-discovery
  --region REGION             Override the manifest's region
  --exposure EXPOSURE         Override the manifest's exposure (single service)
  --domain DOMAIN             Override the manifest's domain (single service)
  --port PORT                 Override the manifest's container port (single service)
  --env DEPLOY_ENV_FILE       Store variables from this .env file as application secrets
  --build-node BUILD_NODE     Pin a compatible builder; ARM builds still require a native ARM engine
  --platform PLATFORM         Build platform (default: linux/amd64 or the manifest's build.platform)
  --context BUILD_CONTEXT     Docker build context inside the repository (default: .)
  --dockerfile DOCKERFILE     Dockerfile inside the repository (default: Dockerfile)
  --registry-host REGISTRY_HOST
                              Registry host that nodes pull from (default: <build-node>:5000)
  --require-build-capability REQUIRE_BUILD_CAPABILITIES
                              Require a versioned Builder capability (repeatable); unsupported
                              Control or Builder fails before deployment
  --proxy-mode {auto,direct}  Builder network: auto follows the node's region policy, direct
                              disables the proxy
  --timeout TIMEOUT           Seconds to wait for build and deploy (default: 3600)
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --workflow-app WORKFLOW_APP
                              Application whose workflow to check, when a repository has several
  --accept-workflow-change    Proceed after reviewing the reported workflow differences
  --workflow-note WORKFLOW_NOTE
                              Record why this workflow is used; never include secrets

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host

Examples:
  luma builder submit acme/web
  luma builder submit https://gitea.example.com/acme/web.git --ref v1.2.0
```

## `luma build`

```text
usage: luma build [-h] <command> ...

Build a local checkout, or inspect and retry build runs

arguments:
  -h, --help  show this help message and exit

arguments:
  <command>
    local     Build a local checkout with Docker Buildx, push it and deploy it
    list      List recent build runs
    logs      Show the step log of a build run
    retry     [retired; use 'luma builder submit|retry|cancel'] Run a recorded build again
    cancel    [retired; use 'luma builder submit|retry|cancel'] Cancel a running build
    config    Show or set builder nodes and the internal registry
```

## `luma build local`

```text
usage: luma build local [-h] [--compose-sidecar COMPOSE_SIDECAR] [--region REGION] [--exposure EXPOSURE] [--domain DOMAIN] [--port PORT] [--platform PLATFORM] [--builder BUILDER] [--proxy PROXY] [--context BUILD_CONTEXT] [--dockerfile DOCKERFILE] [--repo-url REPO_URL] [--registry-host REGISTRY_HOST] [--registry-namespace REGISTRY_NAMESPACE] [--env DEPLOY_ENV_FILE] [--timeout TIMEOUT] [--workflow-app WORKFLOW_APP] [--accept-workflow-change] [--workflow-note WORKFLOW_NOTE] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet] [path]

Build a local checkout with Docker Buildx, push it and deploy it

arguments:
  path                        Project directory (default: .)

arguments:
  -h, --help                  show this help message and exit
  --compose-sidecar COMPOSE_SIDECAR
                              Repository-relative Compose sidecar to use
  --region REGION             Override the manifest's region
  --exposure EXPOSURE         Override the manifest's exposure (single service)
  --domain DOMAIN             Override the manifest's domain (single service)
  --port PORT                 Override the manifest's container port (single service)
  --platform PLATFORM         Build platform, for example linux/amd64
  --builder BUILDER           Existing local Docker Buildx builder
  --proxy PROXY               HTTP proxy for base image pulls and RUN steps
  --context BUILD_CONTEXT     Docker build context inside the project
  --dockerfile DOCKERFILE     Dockerfile inside the project
  --repo-url REPO_URL         Project Git URL used to name the image (default: the origin remote)
  --registry-host REGISTRY_HOST
                              Registry host for local build upload (overrides Control default)
  --registry-namespace REGISTRY_NAMESPACE
                              Two-level registry namespace (e.g. luma for Aliyun ACR)
  --env DEPLOY_ENV_FILE       Store variables from this .env file as application secrets
  --timeout TIMEOUT           Seconds allowed for build and deploy (default: 7200)
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --workflow-app WORKFLOW_APP
                              Application whose workflow to check, when a repository has several
  --accept-workflow-change    Proceed after reviewing the reported workflow differences
  --workflow-note WORKFLOW_NOTE
                              Record why this workflow is used; never include secrets

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host

Example: luma build local . --platform linux/amd64
```

## `luma build list`

```text
usage: luma build list [-h] [--limit LIMIT] [--cursor CURSOR] [--app APP] [--status STATUS] [--source {build,cli,dashboard}] [--since SINCE] [--until UNTIL] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet]

List recent build runs

arguments:
  -h, --help                  show this help message and exit
  --limit LIMIT               Records per page, 1-100 (default: 50)
  --cursor CURSOR             nextCursor from the previous page with the same filters
  --app APP                   Only this application
  --status STATUS             Only this recorded status
  --source {build,cli,dashboard}
                              Only records from this source
  --since SINCE               Created at or after (Unix seconds or RFC 3339)
  --until UNTIL               Created at or before (Unix seconds or RFC 3339)
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma build logs`

```text
usage: luma build logs [-h] [--limit LIMIT] [--cursor CURSOR] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet] id

Show the step log of a build run

arguments:
  id                          Build run ID from 'luma build list'

arguments:
  -h, --help                  show this help message and exit
  --limit LIMIT               Records per page, 1-100 (default: 50)
  --cursor CURSOR             nextCursor from the previous page with the same filters
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma build retry`

```text
usage: luma build retry [-h] [--env DEPLOY_ENV_FILE] [--timeout TIMEOUT] [--workflow-app WORKFLOW_APP] [--accept-workflow-change] [--workflow-note WORKFLOW_NOTE] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet] id

[retired; use 'luma builder submit|retry|cancel'] Run a recorded build again

arguments:
  id                          Build run ID from 'luma build list'

arguments:
  -h, --help                  show this help message and exit
  --env DEPLOY_ENV_FILE       Store variables from this .env file as application secrets
  --timeout TIMEOUT           Seconds to wait for build and deploy (default: 3600)
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --workflow-app WORKFLOW_APP
                              Application whose workflow to check, when a repository has several
  --accept-workflow-change    Proceed after reviewing the reported workflow differences
  --workflow-note WORKFLOW_NOTE
                              Record why this workflow is used; never include secrets

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma build cancel`

```text
usage: luma build cancel [-h] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet] id

[retired; use 'luma builder submit|retry|cancel'] Cancel a running build

arguments:
  id                          Build run ID from 'luma build list'

arguments:
  -h, --help                  show this help message and exit
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma build config`

```text
usage: luma build config [-h] [--node NODES] [--default-node DEFAULT_NODE] [--registry-host REGISTRY_HOST] [--push-host PUSH_HOST] [--clear-registry] [--local-registry-host LOCAL_REGISTRY_HOST] [--registry-namespace REGISTRY_NAMESPACE] [--clear-local-registry] [--direct-egress-node DIRECT_EGRESS_NODES] [--clear-direct-egress] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet]

Show or set builder nodes and the internal registry

arguments:
  -h, --help                  show this help message and exit
  --node NODES                Builder node; repeat for several
  --default-node DEFAULT_NODE
                              Preferred planner and fallback builder for builds without ARM
  --registry-host REGISTRY_HOST
                              Registry host that nodes pull from, for example 10.0.0.5:5000
  --push-host PUSH_HOST       Registry host that builds push to (the builder's mesh address, not
                              localhost)
  --clear-registry            Clear internal Builder registry settings so nodes pull images directly
  --local-registry-host LOCAL_REGISTRY_HOST
                              Registry host for 'luma build local' when internal Builder registry is
                              disabled
  --registry-namespace REGISTRY_NAMESPACE
                              Two-level registry namespace for 'luma build local' (e.g. luma for
                              Aliyun ACR)
  --clear-local-registry      Clear local-build registry host and namespace settings
  --direct-egress-node DIRECT_EGRESS_NODES
                              Builder with direct internet access; repeat for several
  --clear-direct-egress       Clear the direct-egress builder list
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma builder`

```text
usage: luma builder [-h] <command> ...

Submit remote builds and manage stateless BuildKit runners through the decoupled luma-build service.
Operator authentication reuses your current 'luma login' session.

arguments:
  -h, --help       show this help message and exit

arguments:
  <command>
    use            Save the default luma-build endpoint URL
    status         Show luma-build service health, registry target and online runners
    submit         Submit a Git repository build and optional Luma deployment
    list           List recent remote builds on luma-build
    logs           Show build details and BuildKit logs
    cancel         Cancel a queued or running build
    retry          Retry a previous remote build
    token          Issue tokens, list runners and delete runners
    runner         Run a build runner in the foreground (background service: luma runner join)
    git-cred       Manage dynamic Git pull credentials stored on luma-build
    registry-cred  Manage dynamic OCI registry push credentials on luma-build

Examples:
  luma builder use https://build.example.com
  luma builder submit acme/web --ref main
  luma runner join --url https://build.example.com --token lbr_xxx
```

## `luma builder use`

```text
usage: luma builder use [-h] [--control-context CONTROL_CONTEXT] [--format {text,json,ndjson}] [--quiet] endpoint

Save the default luma-build endpoint URL

arguments:
  endpoint                    luma-build base URL, for example https://build.example.com

arguments:
  -h, --help                  show this help message and exit
  --control-context CONTROL_CONTEXT
                              Associate this URL with a named Luma login context
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error
```

## `luma builder status`

```text
usage: luma builder status [-h] [--url BUILDER_URL] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet]

Show luma-build service health, registry target and online runners

arguments:
  -h, --help                  show this help message and exit
  --url BUILDER_URL           luma-build URL override (default: saved via 'luma builder use',
                              LUMA_BUILD_URL, or auto-discovered from Control)
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma builder submit`

```text
usage: luma builder submit [-h] [--ref REF] [--provider-id PROVIDER_ID] [--platform PLATFORM] [--runner RUNNER] [--compose-sidecar COMPOSE_SIDECAR] [--manifest-path MANIFEST_PATH] [--manifest MANIFEST] [--context CONTEXT] [--dockerfile DOCKERFILE] [--target TARGET] [--region REGION] [--node NODE] [--exposure EXPOSURE] [--domain DOMAIN] [--port PORT] [--env DEPLOY_ENV_FILE] [--no-deploy] [--no-cache] [--detach] [--workflow-app WORKFLOW_APP] [--accept-workflow-change] [--workflow-note WORKFLOW_NOTE] [--url BUILDER_URL] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet] source

Submit a Git repository build and optional Luma deployment

arguments:
  source                      Git repository URL or owner/name shorthand

arguments:
  -h, --help                  show this help message and exit
  --ref REF                   Branch, tag or 40-char commit SHA (default: main)
  --provider-id PROVIDER_ID   Saved Git credential ID, for example gitea:corp
  --platform PLATFORM         Target container platform, for example linux/amd64 or linux/arm64
  --runner RUNNER             Pin a specific registered runner name
  --compose-sidecar COMPOSE_SIDECAR
                              Repository-relative luma.compose.yml path
  --manifest-path MANIFEST_PATH
                              Repository-relative single-service manifest path (for example
                              luma.prod.api.yml)
  --manifest MANIFEST         Local manifest file to attach when the repository has none
  --context CONTEXT           Docker build context subdirectory inside the repository
  --dockerfile DOCKERFILE     Dockerfile path inside the repository
  --target TARGET             Dockerfile multi-stage target name
  --region REGION             Override Luma deployment region
  --node NODE                 Override Luma deployment target node
  --exposure EXPOSURE         Override Luma single-service exposure
  --domain DOMAIN             Override Luma single-service domain
  --port PORT                 Override Luma single-service container port
  --env DEPLOY_ENV_FILE       Runtime .env forwarded only to Luma Control on deploy
  --no-deploy                 Build and push image only without deploying to Luma Control
  --no-cache                  Disable BuildKit cache for this build
  --detach                    Return immediately after queueing the build
  --url BUILDER_URL           luma-build URL override (default: saved via 'luma builder use',
                              LUMA_BUILD_URL, or auto-discovered from Control)
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --workflow-app WORKFLOW_APP
                              Application whose workflow to check, when a repository has several
  --accept-workflow-change    Proceed after reviewing the reported workflow differences
  --workflow-note WORKFLOW_NOTE
                              Record why this workflow is used; never include secrets

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma builder list`

```text
usage: luma builder list [-h] [--status STATUS] [--repo REPO] [--limit LIMIT] [--url BUILDER_URL] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet]

List recent remote builds on luma-build

arguments:
  -h, --help                  show this help message and exit
  --status STATUS             Filter by status (queued, building, deploying, succeeded, failed,
                              canceled)
  --repo REPO                 Filter by repository substring
  --limit LIMIT               Maximum records to return, 1-200 (default: 25)
  --url BUILDER_URL           luma-build URL override (default: saved via 'luma builder use',
                              LUMA_BUILD_URL, or auto-discovered from Control)
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma builder logs`

```text
usage: luma builder logs [-h] [--follow] [--url BUILDER_URL] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet] id

Show build details and BuildKit logs

arguments:
  id                          Build ID from 'luma builder list'

arguments:
  -h, --help                  show this help message and exit
  --follow, -f                Stream live logs until the build finishes
  --url BUILDER_URL           luma-build URL override (default: saved via 'luma builder use',
                              LUMA_BUILD_URL, or auto-discovered from Control)
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma builder cancel`

```text
usage: luma builder cancel [-h] [--url BUILDER_URL] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet] id

Cancel a queued or running build

arguments:
  id                          Build ID to cancel

arguments:
  -h, --help                  show this help message and exit
  --url BUILDER_URL           luma-build URL override (default: saved via 'luma builder use',
                              LUMA_BUILD_URL, or auto-discovered from Control)
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma builder retry`

```text
usage: luma builder retry [-h] [--env DEPLOY_ENV_FILE] [--detach] [--url BUILDER_URL] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet] id

Retry a previous remote build

arguments:
  id                          Build ID to retry

arguments:
  -h, --help                  show this help message and exit
  --env DEPLOY_ENV_FILE       Updated runtime .env for Luma Control deployment
  --detach                    Return immediately after queueing the retry
  --url BUILDER_URL           luma-build URL override (default: saved via 'luma builder use',
                              LUMA_BUILD_URL, or auto-discovered from Control)
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma builder token`

```text
usage: luma builder token [-h] <command> ...

Issue tokens, list runners and delete runners

arguments:
  -h, --help  show this help message and exit

arguments:
  <command>
    create    Issue a scoped lbr_... token for a runner
    list      List registered runners and their heartbeat status
    delete    Delete a runner and invalidate its token immediately
```

## `luma builder token create`

```text
usage: luma builder token create [-h] [--weight WEIGHT] [--concurrency CONCURRENCY] [--cache-mode {read-write,read-only,local-only}] [--rotate] [--url BUILDER_URL] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet] name

Issue a scoped lbr_... token for a runner

arguments:
  name                        Runner name, for example x86-builder or arm64-builder

arguments:
  -h, --help                  show this help message and exit
  --weight WEIGHT             Scheduling weight when idle, 1-1000 (default: 100)
  --concurrency CONCURRENCY   Max concurrent builds on this runner, 1-16 (default: 1)
  --cache-mode {read-write,read-only,local-only}
                              Remote OCI cache policy; use read-only on low-upload home runners
                              (default: read-write)
  --rotate                    Rotate token if the runner name already exists
  --url BUILDER_URL           luma-build URL override (default: saved via 'luma builder use',
                              LUMA_BUILD_URL, or auto-discovered from Control)
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma builder token list`

```text
usage: luma builder token list [-h] [--url BUILDER_URL] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet]

List registered runners and their heartbeat status

arguments:
  -h, --help                  show this help message and exit
  --url BUILDER_URL           luma-build URL override (default: saved via 'luma builder use',
                              LUMA_BUILD_URL, or auto-discovered from Control)
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma builder token delete`

```text
usage: luma builder token delete [-h] [--url BUILDER_URL] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet] name

Delete a runner and invalidate its token immediately

arguments:
  name                        Runner name or ID

arguments:
  -h, --help                  show this help message and exit
  --url BUILDER_URL           luma-build URL override (default: saved via 'luma builder use',
                              LUMA_BUILD_URL, or auto-discovered from Control)
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma builder runner`

```text
usage: luma builder runner [-h] [--url RUNNER_URL] [--token RUNNER_TOKEN] [--token-stdin] [--state-dir STATE_DIR] [--proxy PROXY] [--no-proxy NO_PROXY] [--cache-mode {read-write,read-only,local-only}] [--cache-keep-gb CACHE_KEEP_GB] [--max-parallelism MAX_PARALLELISM] [--workers WORKERS] [--insecure] [--once]

Run a build runner in the foreground (background service: luma runner join)

arguments:
  -h, --help                  show this help message and exit
  --url RUNNER_URL            luma-build URL (or LUMA_BUILD_URL / saved builder URL)
  --token RUNNER_TOKEN        Runner token starting with lbr_ (or LUMA_RUNNER_TOKEN)
  --token-stdin               Read the runner token from stdin instead of putting it in shell
                              history
  --state-dir STATE_DIR       Persistent BuildKit metadata directory (default: ~/.luma-runner)
  --proxy PROXY               Local HTTP(S) proxy for Git and base image pulls (or
                              LUMA_RUNNER_PROXY)
  --no-proxy NO_PROXY         Hosts/CIDRs bypassing --proxy (or LUMA_RUNNER_NO_PROXY)
  --cache-mode {read-write,read-only,local-only}
                              Remote registry cache policy; omitted keeps the server policy
  --cache-keep-gb CACHE_KEEP_GB
                              Local BuildKit disk cache cap in GiB (default: 20)
  --max-parallelism MAX_PARALLELISM
                              Max parallel BuildKit steps; 0 uses the engine default
  --workers WORKERS           Concurrent worker slots, 1-16 (default: 1)
  --insecure                  Skip TLS verification for the luma-build endpoint
  --once                      Poll once, run at most one build and exit
```

## `luma builder git-cred`

```text
usage: luma builder git-cred [-h] <command> ...

Manage dynamic Git pull credentials stored on luma-build

arguments:
  -h, --help  show this help message and exit

arguments:
  <command>
    set       Save a Git credential on luma-build
    list      List dynamic Git credentials on luma-build
    remove    Remove a dynamic Git credential from luma-build
```

## `luma builder git-cred set`

```text
usage: luma builder git-cred set [-h] --host HOST [--username USERNAME] [--path-prefix PATH_PREFIX] [--token-stdin] [--url BUILDER_URL] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet] id

Save a Git credential on luma-build

arguments:
  id                          Credential ID, for example gitea:corp or github:main

arguments:
  -h, --help                  show this help message and exit
  --host HOST                 Git hostname, for example git.example.com or github.com
  --username USERNAME         Git HTTP username (default: x-access-token)
  --path-prefix PATH_PREFIX   Optional organization/owner prefix filter
  --token-stdin               Read the Git token from stdin
  --url BUILDER_URL           luma-build URL override (default: saved via 'luma builder use',
                              LUMA_BUILD_URL, or auto-discovered from Control)
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma builder git-cred list`

```text
usage: luma builder git-cred list [-h] [--url BUILDER_URL] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet]

List dynamic Git credentials on luma-build

arguments:
  -h, --help                  show this help message and exit
  --url BUILDER_URL           luma-build URL override (default: saved via 'luma builder use',
                              LUMA_BUILD_URL, or auto-discovered from Control)
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma builder git-cred remove`

```text
usage: luma builder git-cred remove [-h] [--url BUILDER_URL] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet] id

Remove a dynamic Git credential from luma-build

arguments:
  id                          Credential ID to remove

arguments:
  -h, --help                  show this help message and exit
  --url BUILDER_URL           luma-build URL override (default: saved via 'luma builder use',
                              LUMA_BUILD_URL, or auto-discovered from Control)
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma builder registry-cred`

```text
usage: luma builder registry-cred [-h] <command> ...

Manage dynamic OCI registry push credentials on luma-build

arguments:
  -h, --help  show this help message and exit

arguments:
  <command>
    set       Save an OCI registry push credential on luma-build
    list      List dynamic OCI registry credentials on luma-build
    remove    Remove a dynamic OCI registry credential from luma-build
```

## `luma builder registry-cred set`

```text
usage: luma builder registry-cred set [-h] --username USERNAME [--password-stdin] [--http] [--url BUILDER_URL] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet] host

Save an OCI registry push credential on luma-build

arguments:
  host                        Registry host, for example crpi-xxx.cn-
                              beijing.personal.cr.aliyuncs.com

arguments:
  -h, --help                  show this help message and exit
  --username USERNAME         Registry push username
  --password-stdin            Read registry password from stdin
  --http                      Force plain HTTP for an internal registry
  --url BUILDER_URL           luma-build URL override (default: saved via 'luma builder use',
                              LUMA_BUILD_URL, or auto-discovered from Control)
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma builder registry-cred list`

```text
usage: luma builder registry-cred list [-h] [--url BUILDER_URL] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet]

List dynamic OCI registry credentials on luma-build

arguments:
  -h, --help                  show this help message and exit
  --url BUILDER_URL           luma-build URL override (default: saved via 'luma builder use',
                              LUMA_BUILD_URL, or auto-discovered from Control)
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma builder registry-cred remove`

```text
usage: luma builder registry-cred remove [-h] [--url BUILDER_URL] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet] host

Remove a dynamic OCI registry credential from luma-build

arguments:
  host                        Registry host to remove

arguments:
  -h, --help                  show this help message and exit
  --url BUILDER_URL           luma-build URL override (default: saved via 'luma builder use',
                              LUMA_BUILD_URL, or auto-discovered from Control)
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma workflow`

```text
usage: luma workflow [-h] <command> ...

Show or record how an application is built and deployed. Deploy, import and build commands compare
themselves with the recorded workflow and stop on changes.

arguments:
  -h, --help  show this help message and exit

arguments:
  <command>
    list      List recorded workflows
    show      Show an application's recorded command and notes
    record    Record a workflow without deploying
    run       Run the recorded command from a local checkout
```

## `luma workflow list`

```text
usage: luma workflow list [-h] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet]

List recorded workflows

arguments:
  -h, --help                  show this help message and exit
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma workflow show`

```text
usage: luma workflow show [-h] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet] name

Show an application's recorded command and notes

arguments:
  name                        Application name

arguments:
  -h, --help                  show this help message and exit
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma workflow record`

```text
usage: luma workflow record [-h] [--note WORKFLOW_NOTE] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet] name COMMAND [COMMAND ...]

Record a workflow without deploying

arguments:
  name                        Application name
  COMMAND                     The luma command, after --

arguments:
  -h, --help                  show this help message and exit
  --note WORKFLOW_NOTE        Why this workflow is used; never include secrets
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host

Example: luma workflow record web -- luma build local . --platform linux/amd64
```

## `luma workflow run`

```text
usage: luma workflow run [-h] [--path PATH] [--workflow-app WORKFLOW_APP] [--accept-workflow-change] [--workflow-note WORKFLOW_NOTE] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet] name

Run the recorded command from a local checkout

arguments:
  name                        Application name

arguments:
  -h, --help                  show this help message and exit
  --path PATH                 Local project checkout (default: .)
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --workflow-app WORKFLOW_APP
                              Application whose workflow to check, when a repository has several
  --accept-workflow-change    Proceed after reviewing the reported workflow differences
  --workflow-note WORKFLOW_NOTE
                              Record why this workflow is used; never include secrets

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma status`

```text
usage: luma status [-h] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet]

Show cluster, node and application health

arguments:
  -h, --help                  show this help message and exit
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma observe`

```text
usage: luma observe [-h] <command> ...

Read platform health, application telemetry and alert evidence

arguments:
  -h, --help  show this help message and exit

arguments:
  <command>
    status    Read collection, query, storage and coverage health
    app       Read application health and telemetry freshness
    alerts    Read Control and Alertmanager alerts without changing notifications
    tasks     Query task executions, traces or correlated logs
```

## `luma observe status`

```text
usage: luma observe status [-h] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet]

Read collection, query, storage and coverage health

arguments:
  -h, --help                  show this help message and exit
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma observe app`

```text
usage: luma observe app [-h] [--since SINCE] [--until UNTIL] [--environment ENVIRONMENT] [--service SERVICE] [--instance INSTANCE] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet] name

Read application health and telemetry freshness

arguments:
  name                        Application name

arguments:
  -h, --help                  show this help message and exit
  --since SINCE               Start: RFC3339, Unix seconds, or duration such as 1h (max 72h)
  --until UNTIL               Fixed end: RFC3339 or Unix seconds
  --environment ENVIRONMENT   Filter by reported environment
  --service SERVICE           Filter by reported service
  --instance INSTANCE         Filter by reported instance
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma observe alerts`

```text
usage: luma observe alerts [-h] [--app NAME] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet]

Read Control and Alertmanager alerts without changing notifications

arguments:
  -h, --help                  show this help message and exit
  --app NAME                  Application filter
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma observe tasks`

```text
usage: luma observe tasks [-h] [--since SINCE] [--until UNTIL] [--environment ENVIRONMENT] [--service SERVICE] [--instance INSTANCE] [--keyword KEYWORD] [--view {overview,events,traces,trace,logs}] [--trace-id TRACE_ID] [--task-id TASK_ID] [--task-name TASK_NAME] [--queue QUEUE] [--outcome {all,problem}] [--offset OFFSET] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet] name

Query task executions, traces or correlated logs

arguments:
  name                        Application name

arguments:
  -h, --help                  show this help message and exit
  --since SINCE               Start: RFC3339, Unix seconds, or duration such as 1h (max 72h)
  --until UNTIL               Fixed end: RFC3339 or Unix seconds
  --environment ENVIRONMENT   Filter by reported environment
  --service SERVICE           Filter by reported service
  --instance INSTANCE         Filter by reported instance
  --keyword KEYWORD           Literal log text or trace name filter
  --view {overview,events,traces,trace,logs}
                              Evidence view to read
  --trace-id TRACE_ID         Filter by reported trace id
  --task-id TASK_ID           Filter by reported task id
  --task-name TASK_NAME       Filter by reported task name
  --queue QUEUE               Filter by reported queue
  --outcome {all,problem}     All attempts or failures and retries
  --offset OFFSET             Execution page offset returned by the previous query
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma app`

```text
usage: luma app [-h] <command> ...

Inspect, restart, roll back or remove deployed applications

arguments:
  -h, --help    show this help message and exit

arguments:
  <command>
    shell       Open an interactive service container terminal through Luma
    list        List deployed services and their replica health
    show        Show an application or one of its services
    logs        Read application logs
    log-query   Search retained historical logs through luma-observe
    log-filter  Manage app-scoped, versioned historical log filters
    alerts      Read application alert incidents and their evidence summaries
    events      Show recent runtime events of the latest allocation
    history     Page through build and deployment attempts
    versions    List the Nomad job versions that 'luma app rollback' can restore
    rollback    Restore a previous Nomad job version
    restart     Restart an application
    remove      Remove an application, its routes and DNS records

Examples:
  luma app list
  luma app logs web --follow
  luma app rollback web
```

## `luma app shell`

```text
usage: luma app shell [-h] [--transport {auto,direct,relay}] [--diagnose] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] name

Open an interactive service container terminal through Luma

arguments:
  name                        Full service name from 'luma app list'

arguments:
  -h, --help                  show this help message and exit
  --transport {auto,direct,relay}
                              Prefer direct TLS with Control relay fallback, or require one route
                              (default: auto)
  --diagnose                  Print selected socket addresses and Control WebSocket RTT to stderr

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host

Requires a local TTY. Ctrl-] disconnects; Ctrl-C is sent to the remote shell. No SSH is used.
```

## `luma app list`

```text
usage: luma app list [-h] [--region REGION] [--app STACK] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet]

List deployed services and their replica health

arguments:
  -h, --help                  show this help message and exit
  --region REGION             Only this region
  --app STACK                 Only this application
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma app show`

```text
usage: luma app show [-h] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet] name

Show an application or one of its services

arguments:
  name                        Application or full service name

arguments:
  -h, --help                  show this help message and exit
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma app logs`

```text
usage: luma app logs [-h] [--follow] [--tail TAIL] [--previous] [--allocation ALLOCATION] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet] name

Read application logs

arguments:
  name                        Full service name from 'luma app list'

arguments:
  -h, --help                  show this help message and exit
  --follow, -f                Keep streaming new lines until interrupted
  --tail TAIL                 Recent lines to read across all sources, 1-500 (default: 120)
  --previous                  Read stopped allocations instead of running ones
  --allocation ALLOCATION     Only this allocation ID
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma app log-query`

```text
usage: luma app log-query [-h] [--since SINCE] [--until UNTIL] [--mode MODE] [--field FIELD] [--equals EQUALS] [--task TASK] [--stream {stdout,stderr}] [--contains CONTAINS] [--exclude EXCLUDE] [--allocation ALLOCATION] [--filter FILTER] [--errors] [--limit LIMIT] [--cursor CURSOR] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet] name

Search retained historical logs through luma-observe

arguments:
  name                        Application/stack ID from 'luma app list'

arguments:
  -h, --help                  show this help message and exit
  --since SINCE               RFC3339 with timezone, Unix seconds, or duration (default: 1h)
  --until UNTIL               End time, RFC3339 or Unix seconds (default: now); maximum range 24h
  --mode MODE                 Observe search mode from 'luma app log-filter modes APP'
  --field FIELD               Exact JSON field path; requires --equals
  --equals EQUALS             Exact JSON field value; requires --field
  --task TASK                 Exact task/service name within the stack
  --stream {stdout,stderr}    Only this output stream; stderr is not a severity
  --contains CONTAINS         Literal substring; not a regular expression
  --exclude EXCLUDE           Exclude a literal substring
  --allocation ALLOCATION     Exact allocation ID
  --filter FILTER             Use a saved filter from this application
  --errors                    Match SDK failures/retries, error levels and error text; omit for
                              traceback context
  --limit LIMIT               Log lines per page, 1-500 (default: 100)
  --cursor CURSOR             Opaque nextCursor; omit all filters when continuing
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma app log-filter`

```text
usage: luma app log-filter [-h] <command> ...

Manage app-scoped, versioned historical log filters

arguments:
  -h, --help  show this help message and exit

arguments:
  <command>
    modes     List modes supported by the installed Observe reader
    list      List saved filters for one application
    history   List retained revisions
    save      Create or update a filter
    rollback  Restore a retained revision
    delete    Delete a filter and its retained revisions
```

## `luma app log-filter modes`

```text
usage: luma app log-filter modes [-h] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet] name

List modes supported by the installed Observe reader

arguments:
  name                        Application/stack ID

arguments:
  -h, --help                  show this help message and exit
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma app log-filter list`

```text
usage: luma app log-filter list [-h] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet] name

List saved filters for one application

arguments:
  name                        Application/stack ID

arguments:
  -h, --help                  show this help message and exit
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma app log-filter history`

```text
usage: luma app log-filter history [-h] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet] name filter_name

List retained revisions

arguments:
  name                        Application/stack ID
  filter_name                 Filter name within this application

arguments:
  -h, --help                  show this help message and exit
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma app log-filter save`

```text
usage: luma app log-filter save [-h] --expected-revision EXPECTED_REVISION [--mode MODE] [--field FIELD] [--equals EQUALS] [--task TASK] [--stream {stdout,stderr}] [--contains CONTAINS] [--exclude EXCLUDE] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet] name filter_name

Create or update a filter

arguments:
  name                        Application/stack ID
  filter_name                 Filter name within this application

arguments:
  -h, --help                  show this help message and exit
  --expected-revision EXPECTED_REVISION
                              Current revision; 0 to create
  --mode MODE                 Observe search mode from 'luma app log-filter modes APP'
  --field FIELD               Exact JSON field path; requires --equals
  --equals EQUALS             Exact JSON field value; requires --field
  --task TASK                 Exact task/service name within the stack
  --stream {stdout,stderr}    Only this output stream; stderr is not a severity
  --contains CONTAINS         Literal substring; not a regular expression
  --exclude EXCLUDE           Exclude a literal substring
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma app log-filter rollback`

```text
usage: luma app log-filter rollback [-h] --expected-revision EXPECTED_REVISION --to-revision TO_REVISION [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet] name filter_name

Restore a retained revision

arguments:
  name                        Application/stack ID
  filter_name                 Filter name within this application

arguments:
  -h, --help                  show this help message and exit
  --expected-revision EXPECTED_REVISION
                              Current revision; 0 to create
  --to-revision TO_REVISION   Retained revision to restore
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma app log-filter delete`

```text
usage: luma app log-filter delete [-h] --expected-revision EXPECTED_REVISION [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet] name filter_name

Delete a filter and its retained revisions

arguments:
  name                        Application/stack ID
  filter_name                 Filter name within this application

arguments:
  -h, --help                  show this help message and exit
  --expected-revision EXPECTED_REVISION
                              Current revision; 0 to create
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma app alerts`

```text
usage: luma app alerts [-h] [--status {pending,firing,resolved,closed}] [--limit LIMIT] [--cursor CURSOR] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet] name

Read application alert incidents and their evidence summaries

arguments:
  name                        Application/stack ID

arguments:
  -h, --help                  show this help message and exit
  --status {pending,firing,resolved,closed}
                              Only incidents with this alert status
  --limit LIMIT               Records per page, 1-100 (default: 50)
  --cursor CURSOR             nextCursor from the previous page with the same filters
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma app events`

```text
usage: luma app events [-h] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet] name

Show recent runtime events of the latest allocation

arguments:
  name                        Full service name from 'luma app list'

arguments:
  -h, --help                  show this help message and exit
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma app history`

```text
usage: luma app history [-h] [--kind {build,deployment}] [--id RECORD_ID] [--limit LIMIT] [--cursor CURSOR] [--status STATUS] [--source {build,cli,dashboard}] [--since SINCE] [--until UNTIL] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet] [name]

Page through build and deployment attempts

arguments:
  name                        Only this application

arguments:
  -h, --help                  show this help message and exit
  --kind {build,deployment}   Only this record type, or the type of --id
  --id RECORD_ID              Show one record and its step log; requires --kind
  --limit LIMIT               Records per page, 1-100 (default: 50)
  --cursor CURSOR             nextCursor from the previous page with the same filters
  --status STATUS             Only this recorded status
  --source {build,cli,dashboard}
                              Only records from this source
  --since SINCE               Created at or after (Unix seconds or RFC 3339)
  --until UNTIL               Created at or before (Unix seconds or RFC 3339)
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma app versions`

```text
usage: luma app versions [-h] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet] name

List the Nomad job versions that 'luma app rollback' can restore

arguments:
  name                        Application name

arguments:
  -h, --help                  show this help message and exit
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma app rollback`

```text
usage: luma app rollback [-h] [--to-version TO_VERSION] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet] name

Restore a previous Nomad job version. This does not restore application data.

arguments:
  name                        Application name

arguments:
  -h, --help                  show this help message and exit
  --to-version TO_VERSION     Version from 'luma app versions' (default: the previous one)
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma app restart`

```text
usage: luma app restart [-h] [--service SERVICE] [--mode {recreate,task}] [--timeout TIMEOUT] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet] name

Restart an application

arguments:
  name                        Application name

arguments:
  -h, --help                  show this help message and exit
  --service SERVICE           Only this service of a Compose application
  --mode {recreate,task}      recreate replaces the allocation; task restarts in place
  --timeout TIMEOUT           Seconds to wait for Control (default: 120)
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma app remove`

```text
usage: luma app remove [-h] [--dry-run] [--delete-storage] [--skip-dns] [--skip-orchestrator] [--timeout TIMEOUT] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet] name

Remove an application, its routes and DNS records

arguments:
  name                        Application name

arguments:
  -h, --help                  show this help message and exit
  --dry-run                   Show what would be removed
  --delete-storage            Also delete removable storage recorded for the deployment
  --skip-dns                  Keep Cloudflare DNS records
  --skip-orchestrator         Keep the Nomad job running
  --timeout TIMEOUT           Seconds to wait for Control (default: 300)
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma skills`

```text
usage: luma skills [-h] <command> ...

Install or refresh the agent skills paired with this CLI

arguments:
  -h, --help  show this help message and exit

arguments:
  <command>
    install   Install the bundled skill suite and enable automatic updates
    sync      Refresh existing skill suites; back up local modifications
    status    Show installed skill versions and local modifications without changing files
```

## `luma skills install`

```text
usage: luma skills install [-h] (--agent {codex,claude,all} | --path PATH) [--force] [--format {text,json,ndjson}] [--quiet]

Install the bundled skill suite and enable automatic updates

arguments:
  -h, --help                  show this help message and exit
  --agent {codex,claude,all}  Assistant whose user-level skills directory should be managed
  --path PATH                 Custom assistant skills directory, remembered for updates
  --force                     Restore bundled content even when the recorded version is current;
                              back up edits
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error
```

## `luma skills sync`

```text
usage: luma skills sync [-h] [--force] [--format {text,json,ndjson}] [--quiet]

Refresh existing skill suites; back up local modifications

arguments:
  -h, --help                  show this help message and exit
  --force                     Restore bundled content even when the recorded version is current;
                              back up edits
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error
```

## `luma skills status`

```text
usage: luma skills status [-h] [--format {text,json,ndjson}] [--quiet]

Show installed skill versions and local modifications without changing files

arguments:
  -h, --help                  show this help message and exit
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error
```

## `luma secret`

```text
usage: luma secret [-h] <command> ...

Manage application secrets. Manifests reference them as ${NAME}; the scope is the application name.

arguments:
  -h, --help  show this help message and exit

arguments:
  <command>
    list      List secret names
    set       Set a secret; prompts for the value when neither --value nor --value-stdin is given
    import    Import every variable of a .env file into an application scope
    remove    Remove a secret
```

## `luma secret list`

```text
usage: luma secret list [-h] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet]

List secret names

arguments:
  -h, --help                  show this help message and exit
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma secret set`

```text
usage: luma secret set [-h] [--scope SCOPE] [--value VALUE] [--value-stdin] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] name

Set a secret; prompts for the value when neither --value nor --value-stdin is given

arguments:
  name                        Variable name, for example DATABASE_URL

arguments:
  -h, --help                  show this help message and exit
  --scope SCOPE               Application name the secret belongs to
  --value VALUE               Secret value (visible in shell history; prefer the prompt or --value-
                              stdin)
  --value-stdin               Read the value from stdin

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma secret import`

```text
usage: luma secret import [-h] --scope SCOPE [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] ENV_FILE

Import every variable of a .env file into an application scope

arguments:
  ENV_FILE                    .env file to import

arguments:
  -h, --help                  show this help message and exit
  --scope SCOPE               Application name the secrets belong to

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma secret remove`

```text
usage: luma secret remove [-h] [--scope SCOPE] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] name

Remove a secret

arguments:
  name                        Variable name

arguments:
  -h, --help                  show this help message and exit
  --scope SCOPE               Application name the secret belongs to

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma addon`

```text
usage: luma addon [-h] <command> ...

Manage official and custom Luma addons with unified Luma Control SSO, automatic internal secret
generation, hot-swappable Dashboard bundles, and schema-driven configuration.

arguments:
  -h, --help   show this help message and exit

arguments:
  <command>
    list       List available addons, install status and SSO endpoints
    show       Show detailed configuration, secrets status and schema for an addon
    configure  Configure addon settings and auto-generate missing internal secrets
    install    Configure and deploy an addon (or hot-swap a static-bundle addon)
    rollback   Roll back a static-bundle addon (such as dashboard) to a previous release
    uninstall  Remove an optional addon deployment and revoke its Control SSO sessions

Examples:
  luma addon list
  luma addon install dashboard
  luma addon install dashboard --source ./dashboard-src
  luma addon rollback dashboard
  luma addon install eye --preset node-edge --domain eye.example.com --region global --node edge-1
  luma addon configure eye --set retentionDays=14 --apply
  luma addon uninstall eye
```

## `luma addon list`

```text
usage: luma addon list [-h] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet]

List available addons, install status and SSO endpoints

arguments:
  -h, --help                  show this help message and exit
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma addon show`

```text
usage: luma addon show [-h] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet] addon

Show detailed configuration, secrets status and schema for an addon

arguments:
  addon                       Addon identifier (for example dashboard, builder, eye, observe)

arguments:
  -h, --help                  show this help message and exit
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma addon configure`

```text
usage: luma addon configure [-h] [--preset PRESET] [--domain DOMAIN] [--region REGION] [--node NODE] [--exposure EXPOSURE] [--set KEY=VALUE] [--secret NAME=VALUE] [--use-registry HOST] [--use-git-provider ID] [--interactive] [--rotate-secrets] [--apply] [--timeout TIMEOUT] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet] addon

Configure addon settings and auto-generate missing internal secrets

arguments:
  addon                       Addon identifier

arguments:
  -h, --help                  show this help message and exit
  --preset PRESET             Deployment topology preset (see 'luma addon show <addon>')
  --domain DOMAIN             Public HTTPS hostname for the addon
  --region REGION             Target scheduling region
  --node NODE                 Optional pinned node name
  --exposure EXPOSURE         Traffic exposure mode (cn-edge, node-edge, external-edge, tailscale-
                              relay, cloudflare-tunnel, none)
  --set KEY=VALUE             Set a schema config field (repeatable)
  --secret NAME=VALUE         Set an addon secret value (repeatable)
  --use-registry HOST         Reuse a saved Control registry credential (host) instead of retyping
                              credentials
  --use-git-provider ID       Reuse a saved Control Git provider credential (repeatable)
  --interactive               Prompt interactively for configuration values
  --rotate-secrets            Regenerate auto-managed internal secrets
  --apply                     Redeploy the addon immediately using its pinned image or bundle
  --timeout TIMEOUT           Deployment timeout in seconds when --apply is set (default: 600)
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma addon install`

```text
usage: luma addon install [-h] [--preset PRESET] [--domain DOMAIN] [--region REGION] [--node NODE] [--exposure EXPOSURE] [--set KEY=VALUE] [--secret NAME=VALUE] [--use-registry HOST] [--use-git-provider ID] [--source SOURCE] [--bundle BUNDLE] [--version VERSION] [--image SERVICE=IMAGE] [--platform PLATFORM] [--rotate-secrets] [--timeout TIMEOUT] [--yes] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet] addon

Configure and deploy an addon (or hot-swap a static-bundle addon)

arguments:
  addon                       Addon identifier (dashboard, builder, eye, observe)

arguments:
  -h, --help                  show this help message and exit
  --preset PRESET             Deployment topology preset (see 'luma addon show <addon>')
  --domain DOMAIN             Public HTTPS hostname for the addon
  --region REGION             Target scheduling region
  --node NODE                 Optional pinned node name
  --exposure EXPOSURE         Traffic exposure mode (cn-edge, node-edge, external-edge, tailscale-
                              relay, cloudflare-tunnel, none)
  --set KEY=VALUE             Set a schema config field (repeatable)
  --secret NAME=VALUE         Set an addon secret value (repeatable)
  --use-registry HOST         Reuse a saved Control registry credential (host) instead of retyping
                              credentials
  --use-git-provider ID       Reuse a saved Control Git provider credential (repeatable)
  --source SOURCE             Local source checkout to build and deploy (static-bundle addons build
                              locally and upload directly without Docker)
  --bundle BUNDLE             Prebuilt .tar.gz static bundle to upload and hot-swap (for static-
                              bundle addons like dashboard)
  --version VERSION           Optional release version label when uploading a static bundle
  --image SERVICE=IMAGE       Pin a prebuilt image instead of building locally (repeatable)
  --platform PLATFORM         Target container platform when building from source (default:
                              linux/amd64)
  --rotate-secrets            Regenerate auto-managed internal secrets
  --timeout TIMEOUT           Build/deploy timeout in seconds (default: 7200)
  --yes, -y                   Skip interactive prompts and use flags/defaults
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma addon rollback`

```text
usage: luma addon rollback [-h] [--release RELEASE] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet] addon

Roll back a static-bundle addon (such as dashboard) to a previous release

arguments:
  addon                       Addon identifier (for example dashboard)

arguments:
  -h, --help                  show this help message and exit
  --release RELEASE           Specific release ID to activate (defaults to previous release)
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma addon uninstall`

```text
usage: luma addon uninstall [-h] [--purge-secrets] [--delete-storage] [--yes] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet] addon

Remove an optional addon deployment and revoke its Control SSO sessions

arguments:
  addon                       Addon identifier

arguments:
  -h, --help                  show this help message and exit
  --purge-secrets             Also delete scoped secrets stored for this addon
  --delete-storage            Also delete removable storage volumes (data loss)
  --yes, -y                   Confirm without prompting
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma eye`

```text
usage: luma eye [-h] <command> ...

Operate Luma Eye directly through your active `luma login` identity. The Eye endpoint is auto-
discovered from Control unless `--url` or `LUMA_EYE_URL` is provided.

arguments:
  -h, --help   show this help message and exit

arguments:
  <command>
    status     Check Luma Eye connectivity, auth mode and storage usage
    projects   List, create or delete monitored projects
    portfolio  Show cross-project traffic, crash-free rate and Web Vitals
    stats      Show overview metrics for a single project
    issues     List or resolve production crash issues
    logs       Search client error and warning logs

Examples:
  luma eye status
  luma eye projects list
  luma eye portfolio --since 24h
  luma eye stats demo-app --since 7d
  luma eye issues demo-app --status open
```

## `luma eye status`

```text
usage: luma eye status [-h] [--url EYE_URL] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet]

Check Luma Eye connectivity, auth mode and storage usage

arguments:
  -h, --help                  show this help message and exit
  --url EYE_URL               Override Luma Eye URL (default: auto-discovered from Control)
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma eye projects`

```text
usage: luma eye projects [-h] <command> ...

List, create or delete monitored projects

arguments:
  -h, --help  show this help message and exit

arguments:
  <command>
    list      List registered projects
    ensure    Create or update a project and return its public key / DSN
    delete    Delete a registered project
```

## `luma eye projects list`

```text
usage: luma eye projects list [-h] [--url EYE_URL] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet]

List registered projects

arguments:
  -h, --help                  show this help message and exit
  --url EYE_URL               Override Luma Eye URL (default: auto-discovered from Control)
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma eye projects ensure`

```text
usage: luma eye projects ensure [-h] [--name NAME] [--origins ORIGINS] [--rps RPS] [--url EYE_URL] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet] slug

Create or update a project and return its public key / DSN

arguments:
  slug                        Project slug (for example demo-app)

arguments:
  -h, --help                  show this help message and exit
  --name NAME                 Display name
  --origins ORIGINS           Comma-separated allowed HTTPS origins
  --rps RPS                   Ingest rate limit per second (default: 200)
  --url EYE_URL               Override Luma Eye URL (default: auto-discovered from Control)
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma eye projects delete`

```text
usage: luma eye projects delete [-h] [--url EYE_URL] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet] slug

Delete a registered project

arguments:
  slug                        Project slug

arguments:
  -h, --help                  show this help message and exit
  --url EYE_URL               Override Luma Eye URL (default: auto-discovered from Control)
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma eye portfolio`

```text
usage: luma eye portfolio [-h] [--since SINCE] [--url EYE_URL] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet]

Show cross-project traffic, crash-free rate and Web Vitals

arguments:
  -h, --help                  show this help message and exit
  --since SINCE               Lookback window such as 1h, 24h, 7d (default: 24h)
  --url EYE_URL               Override Luma Eye URL (default: auto-discovered from Control)
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma eye stats`

```text
usage: luma eye stats [-h] [--since SINCE] [--url EYE_URL] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet] project

Show overview metrics for a single project

arguments:
  project                     Project slug

arguments:
  -h, --help                  show this help message and exit
  --since SINCE               Lookback window (default: 24h)
  --url EYE_URL               Override Luma Eye URL (default: auto-discovered from Control)
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma eye issues`

```text
usage: luma eye issues [-h] [--since SINCE] [--status {open,resolved,ignored,all}] [--detail FINGERPRINT] [--resolve FINGERPRINT] [--url EYE_URL] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet] project

List or resolve production crash issues

arguments:
  project                     Project slug

arguments:
  -h, --help                  show this help message and exit
  --since SINCE               Lookback window (default: 7d)
  --status {open,resolved,ignored,all}
                              Issue status filter (default: open)
  --detail FINGERPRINT        Inspect symbolicated stack trace and breadcrumbs for one issue
  --resolve FINGERPRINT       Mark an issue resolved
  --url EYE_URL               Override Luma Eye URL (default: auto-discovered from Control)
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma eye logs`

```text
usage: luma eye logs [-h] [--level LEVEL] [--search SEARCH] [--trace TRACE] [--since SINCE] [--limit LIMIT] [--url EYE_URL] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet] project

Search client error and warning logs

arguments:
  project                     Project slug

arguments:
  -h, --help                  show this help message and exit
  --level LEVEL               Filter by log level (error, warn, info)
  --search SEARCH             Substring search
  --trace TRACE               Correlated W3C trace_id
  --since SINCE               Lookback window (default: 1h)
  --limit LIMIT               Maximum rows (default: 100)
  --url EYE_URL               Override Luma Eye URL (default: auto-discovered from Control)
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma runner`

```text
usage: luma runner [-h] <command> ...

Join and manage this machine's persistent build runner

arguments:
  -h, --help  show this help message and exit

arguments:
  <command>
    join      Install build tools, prepare BuildKit and join the background runner
    start     Start the configured runner and enable automatic startup
    stop      Stop the local runner and disable automatic startup; keep its configuration
    restart   Restart the configured runner service
    status    Show the local runner service state (remote presence: luma builder token list)
    logs      Read the local runner service logs
    run       Run in the foreground for debugging or inside a container

First: luma runner join --url https://build.example.com --token lbr_xxx
Then: luma runner stop / start / restart / status / logs --follow
```

## `luma runner join`

```text
usage: luma runner join [-h] [--url RUNNER_URL] [--token RUNNER_TOKEN] [--token-stdin] [--state-dir STATE_DIR] [--proxy PROXY] [--no-proxy NO_PROXY] [--cache-mode {read-write,read-only,local-only}] [--cache-keep-gb CACHE_KEEP_GB] [--max-parallelism MAX_PARALLELISM] [--workers WORKERS] [--insecure] [--format {text,json,ndjson}] [--quiet]

Install build tools, prepare BuildKit and join the background runner

arguments:
  -h, --help                  show this help message and exit
  --url RUNNER_URL            luma-build URL (or LUMA_BUILD_URL / saved builder URL)
  --token RUNNER_TOKEN        Runner token starting with lbr_ (or LUMA_RUNNER_TOKEN)
  --token-stdin               Read the runner token from stdin instead of putting it in shell
                              history
  --state-dir STATE_DIR       Persistent BuildKit metadata directory (default: ~/.luma-runner)
  --proxy PROXY               Local HTTP(S) proxy for Git and base image pulls (or
                              LUMA_RUNNER_PROXY)
  --no-proxy NO_PROXY         Hosts/CIDRs bypassing --proxy (or LUMA_RUNNER_NO_PROXY)
  --cache-mode {read-write,read-only,local-only}
                              Remote registry cache policy; omitted keeps the server policy
  --cache-keep-gb CACHE_KEEP_GB
                              Local BuildKit disk cache cap in GiB (default: 20)
  --max-parallelism MAX_PARALLELISM
                              Max parallel BuildKit steps; 0 uses the engine default
  --workers WORKERS           Concurrent worker slots, 1-16 (default: 1)
  --insecure                  Skip TLS verification for the luma-build endpoint
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error
```

## `luma runner start`

```text
usage: luma runner start [-h] [--format {text,json,ndjson}] [--quiet]

Start the configured runner and enable automatic startup

arguments:
  -h, --help                  show this help message and exit
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error
```

## `luma runner stop`

```text
usage: luma runner stop [-h] [--format {text,json,ndjson}] [--quiet]

Stop the local runner and disable automatic startup; keep its configuration

arguments:
  -h, --help                  show this help message and exit
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error
```

## `luma runner restart`

```text
usage: luma runner restart [-h] [--format {text,json,ndjson}] [--quiet]

Restart the configured runner service

arguments:
  -h, --help                  show this help message and exit
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error
```

## `luma runner status`

```text
usage: luma runner status [-h] [--format {text,json,ndjson}] [--quiet]

Show the local runner service state (remote presence: luma builder token list)

arguments:
  -h, --help                  show this help message and exit
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error
```

## `luma runner logs`

```text
usage: luma runner logs [-h] [--follow] [--lines LINES]

Read the local runner service logs

arguments:
  -h, --help               show this help message and exit
  --follow, -f             Follow new log output
  --lines LINES, -n LINES  Number of recent lines, 1-10000 (default: 100)
```

## `luma runner run`

```text
usage: luma runner run [-h] [--url RUNNER_URL] [--token RUNNER_TOKEN] [--token-stdin] [--state-dir STATE_DIR] [--proxy PROXY] [--no-proxy NO_PROXY] [--cache-mode {read-write,read-only,local-only}] [--cache-keep-gb CACHE_KEEP_GB] [--max-parallelism MAX_PARALLELISM] [--workers WORKERS] [--insecure] [--once]

Run in the foreground for debugging or inside a container

arguments:
  -h, --help                  show this help message and exit
  --url RUNNER_URL            luma-build URL (or LUMA_BUILD_URL / saved builder URL)
  --token RUNNER_TOKEN        Runner token starting with lbr_ (or LUMA_RUNNER_TOKEN)
  --token-stdin               Read the runner token from stdin instead of putting it in shell
                              history
  --state-dir STATE_DIR       Persistent BuildKit metadata directory (default: ~/.luma-runner)
  --proxy PROXY               Local HTTP(S) proxy for Git and base image pulls (or
                              LUMA_RUNNER_PROXY)
  --no-proxy NO_PROXY         Hosts/CIDRs bypassing --proxy (or LUMA_RUNNER_NO_PROXY)
  --cache-mode {read-write,read-only,local-only}
                              Remote registry cache policy; omitted keeps the server policy
  --cache-keep-gb CACHE_KEEP_GB
                              Local BuildKit disk cache cap in GiB (default: 20)
  --max-parallelism MAX_PARALLELISM
                              Max parallel BuildKit steps; 0 uses the engine default
  --workers WORKERS           Concurrent worker slots, 1-16 (default: 1)
  --insecure                  Skip TLS verification for the luma-build endpoint
  --once                      Poll once, run at most one build and exit
```

## `luma bootstrap`

```text
usage: luma bootstrap [-h] [--domain DOMAIN] [--node NODE] [--profile {cn-edge,egress-gateway,global-worker,home-node,single-node}] [--http-port HTTP_PORT] [--https-port HTTPS_PORT] [--skip-egress] [--overwrite-control-state] [--no-wizard]

Install the Luma manager on this Linux server: Docker, Nomad, Traefik, Luma Control and, when
EGRESS_SUBSCRIPTION_URL is set, the egress proxy. Prompts for missing settings. Safe to rerun to
repair a layer.

arguments:
  -h, --help                  show this help message and exit
  --domain DOMAIN             Hostname for the Control API and dashboard (prompted interactively if
                              omitted)
  --node NODE                 Manager node name from the cluster config (default: this host)
  --profile {cn-edge,egress-gateway,global-worker,home-node,single-node}
                              Roles installed on this host (default: single-node)
  --http-port HTTP_PORT       Public HTTP port for Traefik (default: 80)
  --https-port HTTPS_PORT     Public HTTPS port for Traefik (default: 443)
  --skip-egress               Do not install the egress proxy
  --overwrite-control-state   Create new Control state and tokens instead of reusing the existing
                              ones
  --no-wizard                 Skip interactive post-bootstrap login, addon and skills prompts

Examples:
  luma bootstrap
  luma bootstrap --domain luma.example.com
```

## `luma update`

```text
usage: luma update [-h] [--install-ref INSTALL_REF] [--domain DOMAIN] [--detach] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [target] ...

Update the local CLI. On a manager this also refreshes Luma Control, and on a joined node it
refreshes the node agent.

arguments:
  -h, --help                  show this help message and exit
  --install-ref INSTALL_REF   Git tag, branch or commit to install (default: the latest release)
  --domain DOMAIN             Control domain, when it changed (default: the domain in Control state)
  --detach                    Run a manager update in the background and log progress locally

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host

arguments:
  [target]
    manager                   Force a manager control-plane refresh
    fleet                     Update Luma on every registered node with a ready agent

Examples:
  luma update
  luma update --install-ref v0.2.97
  luma update fleet
```

## `luma update manager`

```text
usage: luma update manager [-h] [--install-ref INSTALL_REF] [--domain DOMAIN] [--detach] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP]

Force a manager control-plane refresh

arguments:
  -h, --help                  show this help message and exit
  --install-ref INSTALL_REF   Git tag, branch or commit to install (default: the latest release)
  --domain DOMAIN             Control domain, when it changed (default: the domain in Control state)
  --detach                    Run a manager update in the background and log progress locally

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma update fleet`

```text
usage: luma update fleet [-h] [--install-ref FLEET_INSTALL_REF] [--all] [--include-manager] [--timeout TIMEOUT] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet]

Update Luma on every registered node with a ready agent

arguments:
  -h, --help                  show this help message and exit
  --install-ref FLEET_INSTALL_REF
                              Git ref installed on every node
  --all                       Also list offline nodes as skipped
  --include-manager           Also update manager nodes
  --timeout TIMEOUT           Per-node timeout in seconds (default: 900)
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma node`

```text
usage: luma node [-h] <command> ...

Join, list and remove nodes

arguments:
  -h, --help    show this help message and exit

arguments:
  <command>
    shell       Open an interactive node terminal through Luma
    exec        Run a node command without a TTY; stream output and return its exit code
    join        Join this machine to the cluster
    list        List registered nodes
    status      Show node readiness, agent and resource details
    ingress     Serve public traffic from a node itself (exposure: node-edge)
    remove      Unregister a node from Control
    exit        Stop Nomad on this machine and remove its Luma state
    tailscale   Install Tailscale on this machine and join the tailnet (needs TAILSCALE_AUTHKEY)
    nomad-join  Ask a ready node's agent to reinstall Nomad and rejoin
```

## `luma node shell`

```text
usage: luma node shell [-h] [--transport {auto,direct,relay}] [--diagnose] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] name

Open an interactive node terminal through Luma

arguments:
  name                        Node name or ID from 'luma node list'

arguments:
  -h, --help                  show this help message and exit
  --transport {auto,direct,relay}
                              Prefer direct TLS with Control relay fallback, or require one route
                              (default: auto)
  --diagnose                  Print selected socket addresses and Control WebSocket RTT to stderr

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host

Requires a local TTY. Ctrl-] disconnects; Ctrl-C is sent to the remote shell. No SSH is used.
```

## `luma node exec`

```text
usage: luma node exec [-h] [--transport {auto,direct,relay}] [--diagnose] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--timeout TIMEOUT] [--stdin] name ...

Run a node command without a TTY; stream output and return its exit code

arguments:
  name                        Node name or ID from 'luma node list'
  argv                        Executable and arguments after --; use sh -lc for shell syntax

arguments:
  -h, --help                  show this help message and exit
  --transport {auto,direct,relay}
                              Connection route (default: relay; no node inbound connection required)
  --diagnose                  Print selected socket addresses and Control WebSocket RTT to stderr
  --timeout TIMEOUT           Remote command deadline in seconds (default: 300; maximum: 86400)
  --stdin                     Forward stdin (otherwise send EOF immediately)

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host

Put Luma options before NODE. Example: luma node exec --timeout 30 NODE -- uname -a. No TTY or
Tailscale required; defaults to relay.
```

## `luma node join`

```text
usage: luma node join [-h] [--token TOKEN] [--region REGION] [--name NAME] [--insecure] [--resolve-ip RESOLVE_IP] [endpoint]

Join this machine to the cluster

arguments:
  endpoint                 Control URL (prompted interactively if omitted)

arguments:
  -h, --help               show this help message and exit
  --token TOKEN            Node join token printed by 'luma bootstrap' (prompted interactively if
                           omitted)
  --region REGION          cn, global, home or a region from 'luma region create'
  --name NAME              Node name used by manifests' node field (default: hostname)
  --insecure               Skip TLS verification for self-signed endpoints
  --resolve-ip RESOLVE_IP  Connect to this IP while keeping the endpoint hostname as Host

Examples:
  luma node join
  luma node join https://luma.example.com --token <node-join-token> --region global --name sg-1
```

## `luma node list`

```text
usage: luma node list [-h] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet]

List registered nodes

arguments:
  -h, --help                  show this help message and exit
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma node status`

```text
usage: luma node status [-h] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet] [name]

Show node readiness, agent and resource details

arguments:
  name                        Only this node (name, hostname or alias)

arguments:
  -h, --help                  show this help message and exit
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma node ingress`

```text
usage: luma node ingress [-h] <command> ...

Serve public traffic from a node itself (exposure: node-edge)

arguments:
  -h, --help  show this help message and exit

arguments:
  <command>
    enable    Run Traefik on the node and point node-edge DNS at its public IP; rerun to re-check or
              change the IP
    disable   Stop the node's Traefik once no node-edge deployment uses it
```

## `luma node ingress enable`

```text
usage: luma node ingress enable [-h] [--public-ip PUBLIC_IP] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet] name

Run Traefik on the node and point node-edge DNS at its public IP; rerun to re-check or change the IP

arguments:
  name                        Node name

arguments:
  -h, --help                  show this help message and exit
  --public-ip PUBLIC_IP       Address clients reach the node at (default: the address saved earlier)
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma node ingress disable`

```text
usage: luma node ingress disable [-h] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet] name

Stop the node's Traefik once no node-edge deployment uses it

arguments:
  name                        Node name

arguments:
  -h, --help                  show this help message and exit
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma node remove`

```text
usage: luma node remove [-h] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] name

Unregister a node from Control

arguments:
  name                        Node name

arguments:
  -h, --help                  show this help message and exit

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma node exit`

```text
usage: luma node exit [-h] [--endpoint ENDPOINT] [--token TOKEN] [--name NAME] [--tailscale] [--prune-docker] [--insecure] [--resolve-ip RESOLVE_IP]

Stop Nomad on this machine and remove its Luma state

arguments:
  -h, --help               show this help message and exit
  --endpoint ENDPOINT      Control URL; also unregister this node
  --token TOKEN            Management or node join token used with --endpoint
  --name NAME              Node name to unregister (default: this node's registered name)
  --tailscale              Also log out of Tailscale
  --prune-docker           Also prune unused Docker containers, networks, images and volumes
  --insecure               Skip TLS verification for self-signed endpoints
  --resolve-ip RESOLVE_IP  Connect to this IP while keeping the endpoint hostname as Host
```

## `luma node tailscale`

```text
usage: luma node tailscale [-h]

Install Tailscale on this machine and join the tailnet (needs TAILSCALE_AUTHKEY)

arguments:
  -h, --help  show this help message and exit
```

## `luma node nomad-join`

```text
usage: luma node nomad-join [-h] [--region REGION] [--server-addr SERVER_ADDR] [--timeout TIMEOUT] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet] name

Ask a ready node's agent to reinstall Nomad and rejoin

arguments:
  name                        Node name

arguments:
  -h, --help                  show this help message and exit
  --region REGION             Override the node's registered region
  --server-addr SERVER_ADDR   Nomad RPC address (default: the manager's join address)
  --timeout TIMEOUT           Seconds to wait (default: 1200)
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma dns`

```text
usage: luma dns [-h] <command> ...

Manage DNS zones on Cloudflare, Alibaba Cloud DNS and DNSPod

arguments:
  -h, --help  show this help message and exit

arguments:
  <command>
    zone      List, add, check and remove DNS zones
```

## `luma dns zone`

```text
usage: luma dns zone [-h] <command> ...

List, add, check and remove DNS zones

arguments:
  -h, --help  show this help message and exit

arguments:
  <command>
    list      List DNS zones, their provider and the applications using them
    add       Add a zone; credentials are prompted for or read from the provider's standard
              environment variables
    check     Verify a zone's credentials and API access without changing records
    remove    Remove an unused zone and its stored credentials
```

## `luma dns zone list`

```text
usage: luma dns zone list [-h] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet]

List DNS zones, their provider and the applications using them

arguments:
  -h, --help                  show this help message and exit
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma dns zone add`

```text
usage: luma dns zone add [-h] --provider {cloudflare,alidns,dnspod} [--same-as ZONE] [--update] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet] zone

Add a zone; credentials are prompted for or read from the provider's standard environment variables

arguments:
  zone                        Registered domain, for example example.cn

arguments:
  -h, --help                  show this help message and exit
  --provider {cloudflare,alidns,dnspod}
                              DNS host of the zone
  --same-as ZONE              Reuse the credentials of another zone on the same account
  --update                    Replace the provider or credentials of an existing zone
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma dns zone check`

```text
usage: luma dns zone check [-h] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet] zone

Verify a zone's credentials and API access without changing records

arguments:
  zone                        Zone name

arguments:
  -h, --help                  show this help message and exit
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma dns zone remove`

```text
usage: luma dns zone remove [-h] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet] zone

Remove an unused zone and its stored credentials

arguments:
  zone                        Zone name

arguments:
  -h, --help                  show this help message and exit
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma region`

```text
usage: luma region [-h] <command> ...

Manage scheduling regions

arguments:
  -h, --help  show this help message and exit

arguments:
  <command>
    list      List built-in and custom regions
    create    Create a custom region
    update    Update a custom region's egress and allowed ingress
    remove    Remove an unused custom region
```

## `luma region list`

```text
usage: luma region list [-h] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet]

List built-in and custom regions

arguments:
  -h, --help                  show this help message and exit
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma region create`

```text
usage: luma region create [-h] [--egress {proxy,direct}] [--exposure {none,tailscale-relay,cloudflare-tunnel,tcp-relay,node-edge}] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet] name

Create a custom region

arguments:
  name                        Region name

arguments:
  -h, --help                  show this help message and exit
  --egress {proxy,direct}     Joins and image pulls use the manager proxy or go direct (default:
                              proxy)
  --exposure {none,tailscale-relay,cloudflare-tunnel,tcp-relay,node-edge}
                              Allowed ingress; repeat for multiple modes (none is always allowed)
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma region update`

```text
usage: luma region update [-h] [--egress {proxy,direct}] [--exposure {none,tailscale-relay,cloudflare-tunnel,tcp-relay,node-edge}] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet] name

Update a custom region's egress and allowed ingress

arguments:
  name                        Region name

arguments:
  -h, --help                  show this help message and exit
  --egress {proxy,direct}     Replace the egress policy
  --exposure {none,tailscale-relay,cloudflare-tunnel,tcp-relay,node-edge}
                              Replace allowed ingress; repeat for multiple modes (none is always
                              allowed)
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma region remove`

```text
usage: luma region remove [-h] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet] name

Remove an unused custom region

arguments:
  name                        Region name

arguments:
  -h, --help                  show this help message and exit
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma storage`

```text
usage: luma storage [-h] <command> ...

Plan local storage migration

arguments:
  -h, --help  show this help message and exit

arguments:
  <command>
    migrate   Print a manual plan for moving a volume's data
```

## `luma storage migrate`

```text
usage: luma storage migrate [-h] --volume VOLUME --from-node FROM_NODE --from-volume FROM_VOLUME [--format {text,json,ndjson}] [--quiet] SIDECAR

Print a manual plan for moving a volume's data

arguments:
  SIDECAR                     Luma Compose sidecar

arguments:
  -h, --help                  show this help message and exit
  --volume VOLUME             Volume in the sidecar
  --from-node FROM_NODE       Node that holds the current data
  --from-volume FROM_VOLUME   Current Docker volume or path
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error
```

## `luma registry`

```text
usage: luma registry [-h] <command> ...

Manage registry credentials and the managed registry

arguments:
  -h, --help  show this help message and exit

arguments:
  <command>
    list      List saved registry credentials
    login     Save credentials for pulling private images
    remove    Remove saved registry credentials
    serve     Deploy the managed registry on a Linux node
    images    List images in the managed registry and their protection state
    delete    Queue a manifest for deletion after a protection check
    deletion  Cancel, execute or restore a queued deletion
    gc        Preview or run registry garbage collection (irreversible)
    policy    Show or change the retention policy
```

## `luma registry list`

```text
usage: luma registry list [-h] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet]

List saved registry credentials

arguments:
  -h, --help                  show this help message and exit
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma registry login`

```text
usage: luma registry login [-h] --username USERNAME [--password-stdin] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] host

Save credentials for pulling private images

arguments:
  host                        Registry host, for example ghcr.io

arguments:
  -h, --help                  show this help message and exit
  --username USERNAME         Registry user name
  --password-stdin            Read the password or token from stdin (otherwise prompt)

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma registry remove`

```text
usage: luma registry remove [-h] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] host

Remove saved registry credentials

arguments:
  host                        Registry host

arguments:
  -h, --help                  show this help message and exit

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma registry serve`

```text
usage: luma registry serve [-h] --node NODE [--port PORT] [--domain DOMAIN] [--username USERNAME] [--password-stdin] [--image IMAGE] [--name NAME] [--no-activate] [--timeout TIMEOUT] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet]

Deploy the managed registry on a Linux node

arguments:
  -h, --help                  show this help message and exit
  --node NODE                 Ready Linux node that hosts the registry
  --port PORT                 Host port (default: 5000)
  --domain DOMAIN             TLS hostname; avoids reconfiguring Docker on every node
  --username USERNAME         Basic Auth user for --domain
  --password-stdin            Read the --domain password from stdin
  --image IMAGE               Registry image (default: registry:2)
  --name NAME                 Service name (default: luma-registry)
  --no-activate               Do not make it the builders' push and pull registry
  --timeout TIMEOUT           Seconds to wait (default: 1800)
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma registry images`

```text
usage: luma registry images [-h] [--refresh] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet]

List images in the managed registry and their protection state

arguments:
  -h, --help                  show this help message and exit
  --refresh                   Rescan the registry instead of using the cache
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma registry delete`

```text
usage: luma registry delete [-h] [--execute-now] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet] repository digest

Queue a manifest for deletion after a protection check

arguments:
  repository                  Repository, for example acme/web
  digest                      Manifest digest (sha256:...)

arguments:
  -h, --help                  show this help message and exit
  --execute-now               Skip the grace period after a fresh protection check
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma registry deletion`

```text
usage: luma registry deletion [-h] [--force] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet] id {cancel,execute,restore}

Cancel, execute or restore a queued deletion

arguments:
  id                          Deletion ID
  {cancel,execute,restore}    What to do

arguments:
  -h, --help                  show this help message and exit
  --force                     Proceed despite warnings
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma registry gc`

```text
usage: luma registry gc [-h] [--execute] [--force] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet]

Preview or run registry garbage collection (irreversible)

arguments:
  -h, --help                  show this help message and exit
  --execute                   Run it instead of previewing
  --force                     Proceed despite warnings
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma registry policy`

```text
usage: luma registry policy [-h] [--mode {off,recommend,enforce}] [--keep-last KEEP_LAST] [--max-age-days MAX_AGE_DAYS] [--system-keep-last SYSTEM_KEEP_LAST] [--queue-grace-hours QUEUE_GRACE_HOURS] [--gc-grace-days GC_GRACE_DAYS] [--warning-percent WARNING_PERCENT] [--critical-percent CRITICAL_PERCENT] [--emergency-percent EMERGENCY_PERCENT] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet]

Show or change the retention policy

arguments:
  -h, --help                  show this help message and exit
  --mode {off,recommend,enforce}
                              off, recommend deletions, or enforce them
  --keep-last KEEP_LAST       Deprecated; count-based retention is no longer applied
  --max-age-days MAX_AGE_DAYS
                              Consecutive unused days before marking images as cleanup candidates
                              (default: 7)
  --system-keep-last SYSTEM_KEEP_LAST
                              Deprecated; system images follow the same inactivity policy
  --queue-grace-hours QUEUE_GRACE_HOURS
                              Hours before queued deletions run
  --gc-grace-days GC_GRACE_DAYS
                              Days before garbage collection runs
  --warning-percent WARNING_PERCENT
                              Disk usage that raises a warning
  --critical-percent CRITICAL_PERCENT
                              Disk usage that raises a critical alert
  --emergency-percent EMERGENCY_PERCENT
                              Disk usage that triggers emergency cleanup
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma cdn`

```text
usage: luma cdn [-h] <command> ...

Manage Alibaba Cloud ESA (edge acceleration) for services. A service enables it with `cdn: esa` in
its manifest; deploys then create the ESA site and record, point DNS at ESA, wait for the free
certificate and refresh the cache. Store the RAM user key first with `luma secret set
LUMA_ALIBABA_CLOUD_ACCESS_KEY_ID` and `luma secret set LUMA_ALIBABA_CLOUD_ACCESS_KEY_SECRET`.

arguments:
  -h, --help  show this help message and exit

arguments:
  <command>
    check     Without a domain: verify the ESA setup. With a domain: audit how its pages are cached
    status    List ESA records with CNAME and last refresh
    purge     Refresh the cache now
    remove    Delete an ESA record that DNS no longer points at
```

## `luma cdn check`

```text
usage: luma cdn check [-h] [--path EXTRA_PATHS] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet] [domain]

Without a domain: verify the ESA setup. With a domain: audit how its pages are cached

arguments:
  domain                      Public domain to audit, for example www.example.com (read-only)

arguments:
  -h, --help                  show this help message and exit
  --path EXTRA_PATHS          Extra URL path to audit; repeatable
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma cdn status`

```text
usage: luma cdn status [-h] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet]

List ESA records with CNAME and last refresh

arguments:
  -h, --help                  show this help message and exit
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma cdn purge`

```text
usage: luma cdn purge [-h] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet] domain [paths ...]

Refresh the cache now

arguments:
  domain                      Domain, for example app.example.com
  paths                       URL paths; a trailing /* refreshes a directory (default: the whole
                              hostname)

arguments:
  -h, --help                  show this help message and exit
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma cdn remove`

```text
usage: luma cdn remove [-h] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet] domain

Delete an ESA record that DNS no longer points at

arguments:
  domain                      Domain, for example app.example.com

arguments:
  -h, --help                  show this help message and exit
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma git-provider`

```text
usage: luma git-provider [-h] <command> ...

Manage saved GitHub and Gitea credentials

arguments:
  -h, --help  show this help message and exit

arguments:
  <command>
    list      List saved provider credentials
    set       Save a GitHub or Gitea access token
    remove    Remove a saved credential
    repos     List repositories a credential can read
    refs      List branches and tags of a repository
```

## `luma git-provider list`

```text
usage: luma git-provider list [-h] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet]

List saved provider credentials

arguments:
  -h, --help                  show this help message and exit
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma git-provider set`

```text
usage: luma git-provider set [-h] [--token-stdin] [--git-token PROVIDER_TOKEN] [--username USERNAME] [--base-url BASE_URL] [--clone-base-url CLONE_BASE_URL] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] {github,gitea} account

Save a GitHub or Gitea access token

arguments:
  {github,gitea}              Provider type
  account                     Label, for example personal or work

arguments:
  -h, --help                  show this help message and exit
  --token-stdin               Read the token from stdin
  --git-token PROVIDER_TOKEN  Token (visible in shell history; prefer --token-stdin)
  --username USERNAME         Git user name for HTTPS clones
  --base-url BASE_URL         API base URL; required for Gitea
  --clone-base-url CLONE_BASE_URL
                              Clone URL base (default: derived from the base URL)

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma git-provider remove`

```text
usage: luma git-provider remove [-h] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] id

Remove a saved credential

arguments:
  id                          Credential ID, for example github:personal

arguments:
  -h, --help                  show this help message and exit

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma git-provider repos`

```text
usage: luma git-provider repos [-h] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet] id

List repositories a credential can read

arguments:
  id                          Credential ID

arguments:
  -h, --help                  show this help message and exit
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma git-provider refs`

```text
usage: luma git-provider refs [-h] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet] id repository

List branches and tags of a repository

arguments:
  id                          Credential ID
  repository                  Repository full name, for example owner/name

arguments:
  -h, --help                  show this help message and exit
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma passkey`

```text
usage: luma passkey [-h] <command> ...

Enroll dashboard passkeys and manage browser sign-in. The management token keeps working for the CLI
and CI; these commands are also the recovery path when a browser cannot sign in.

arguments:
  -h, --help  show this help message and exit

arguments:
  <command>
    enroll    Print a one-time link that adds a passkey from a browser
    list      List registered passkeys
    remove    Remove a passkey and end the browser sessions it opened
    require   Require a passkey for dashboard sign-in, or allow the token again
    sessions  List browser sessions
    sign-out  End browser sessions (all of them unless --session is given)
```

## `luma passkey enroll`

```text
usage: luma passkey enroll [-h] [--name NAME] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet]

Print a one-time link that adds a passkey from a browser

arguments:
  -h, --help                  show this help message and exit
  --name NAME                 Name for the new passkey, for example 'MacBook Touch ID'
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma passkey list`

```text
usage: luma passkey list [-h] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet]

List registered passkeys

arguments:
  -h, --help                  show this help message and exit
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma passkey remove`

```text
usage: luma passkey remove [-h] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] id

Remove a passkey and end the browser sessions it opened

arguments:
  id                          Passkey ID from 'luma passkey list'

arguments:
  -h, --help                  show this help message and exit

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma passkey require`

```text
usage: luma passkey require [-h] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] {on,off}

Require a passkey for dashboard sign-in, or allow the token again

arguments:
  {on,off}                    on: browsers must use a passkey; off: the token may also sign in

arguments:
  -h, --help                  show this help message and exit

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma passkey sessions`

```text
usage: luma passkey sessions [-h] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet]

List browser sessions

arguments:
  -h, --help                  show this help message and exit
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma passkey sign-out`

```text
usage: luma passkey sign-out [-h] [--session SESSION] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP]

End browser sessions (all of them unless --session is given)

arguments:
  -h, --help                  show this help message and exit
  --session SESSION           Session ID from 'luma passkey sessions'

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma user`

```text
usage: luma user [-h] <command> ...

Manage RBAC users, built-in roles (owner, admin, deployer, viewer), app scopes, and passkey invites.

arguments:
  -h, --help    show this help message and exit

arguments:
  <command>
    list        List RBAC users
    create      Create a new RBAC user
    invite      Generate a one-time passkey invite link for a user
    set-role    Change a user's RBAC role
    set-scopes  Set a user's allowed application glob patterns
    disable     Disable a user and revoke their active sessions and tokens
    enable      Re-enable a disabled user
```

## `luma user list`

```text
usage: luma user list [-h] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet]

List RBAC users

arguments:
  -h, --help                  show this help message and exit
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma user create`

```text
usage: luma user create [-h] --role {owner,admin,deployer,viewer} [--display-name DISPLAY_NAME] [--email EMAIL] [--scopes SCOPES] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet] username

Create a new RBAC user

arguments:
  username                    Unique lowercase username (e.g. alice)

arguments:
  -h, --help                  show this help message and exit
  --role {owner,admin,deployer,viewer}
                              Built-in RBAC role
  --display-name DISPLAY_NAME
                              Display name shown in the Dashboard
  --email EMAIL               Optional contact email
  --scopes SCOPES             Comma-separated app scope patterns (default: '*'; e.g. 'bidai-*')
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma user invite`

```text
usage: luma user invite [-h] [--name NAME] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet] user

Generate a one-time passkey invite link for a user

arguments:
  user                        User ID (usr_...) or username

arguments:
  -h, --help                  show this help message and exit
  --name NAME                 Suggested passkey label, for example 'Alice MacBook'
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma user set-role`

```text
usage: luma user set-role [-h] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet] user {owner,admin,deployer,viewer}

Change a user's RBAC role

arguments:
  user                        User ID (usr_...) or username
  {owner,admin,deployer,viewer}
                              New built-in RBAC role

arguments:
  -h, --help                  show this help message and exit
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma user set-scopes`

```text
usage: luma user set-scopes [-h] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet] user scopes

Set a user's allowed application glob patterns

arguments:
  user                        User ID (usr_...) or username
  scopes                      Comma-separated app scope patterns (e.g. 'bidai-*,tifenxia-*' or '*')

arguments:
  -h, --help                  show this help message and exit
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma user disable`

```text
usage: luma user disable [-h] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet] user

Disable a user and revoke their active sessions and tokens

arguments:
  user                        User ID (usr_...) or username

arguments:
  -h, --help                  show this help message and exit
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma user enable`

```text
usage: luma user enable [-h] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet] user

Re-enable a disabled user

arguments:
  user                        User ID (usr_...) or username

arguments:
  -h, --help                  show this help message and exit
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma token`

```text
usage: luma token [-h] <command> ...

Create, list, and revoke scoped RBAC API tokens (ltk_...). Plaintext tokens are shown once on
creation.

arguments:
  -h, --help  show this help message and exit

arguments:
  <command>
    list      List API tokens visible to the signed-in principal
    create    Create a new scoped API token
    revoke    Revoke an API token immediately
```

## `luma token list`

```text
usage: luma token list [-h] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet]

List API tokens visible to the signed-in principal

arguments:
  -h, --help                  show this help message and exit
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma token create`

```text
usage: luma token create [-h] [--role {owner,admin,deployer,viewer}] [--user USER] [--kind {user,service}] [--scopes SCOPES] [--permissions PERMISSIONS] [--expires-days EXPIRES_DAYS] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet] name

Create a new scoped API token

arguments:
  name                        Descriptive name for this token (e.g. ci-bidai-deploy)

arguments:
  -h, --help                  show this help message and exit
  --role {owner,admin,deployer,viewer}
                              Role for this token (default: caller's or target user's role)
  --user USER                 Owner user ID or username (default: current user)
  --kind {user,service}       Token kind: user (default) or service
  --scopes SCOPES             Comma-separated app scope patterns (default: inherit from user)
  --permissions PERMISSIONS   Optional comma-separated subset of atomic permissions
  --expires-days EXPIRES_DAYS
                              Optional expiry in days (omitted = never expires)
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma token revoke`

```text
usage: luma token revoke [-h] [--control-context CONTROL_CONTEXT] [--control-url CONTROL_URL] [--token TOKEN] [--insecure] [--resolve-ip RESOLVE_IP] [--format {text,json,ndjson}] [--quiet] id

Revoke an API token immediately

arguments:
  id                          Token ID (tok_...) from 'luma token list'

arguments:
  -h, --help                  show this help message and exit
  --format {text,json,ndjson}
                              Output format (default: text)
  --quiet                     Only print the final result or error

arguments:
  --control-context CONTROL_CONTEXT
                              Use this saved login without switching to it
  --control-url CONTROL_URL   Control URL to use instead of the current login
  --token TOKEN               Management token for --control-url (or set LUMA_DEPLOY_TOKEN)
  --insecure                  Skip TLS verification for Control
  --resolve-ip RESOLVE_IP     Connect to this IP while keeping the Control hostname as Host
```

## `luma manager`

```text
usage: luma manager [-h] <command> ...

Repair the manager. Run these on the manager itself.

arguments:
  -h, --help    show this help message and exit

arguments:
  <command>
    egress      Install or refresh the egress proxy (needs EGRESS_SUBSCRIPTION_URL)
    cloudflare  Point the cluster config at a Cloudflare zone
    ip-change   Recover Control after the manager's public IPv4 address changes
```

## `luma manager egress`

```text
usage: luma manager egress [-h]

Install or refresh the egress proxy (needs EGRESS_SUBSCRIPTION_URL)

arguments:
  -h, --help  show this help message and exit
```

## `luma manager cloudflare`

```text
usage: luma manager cloudflare [-h] --zone ZONE

Point the cluster config at a Cloudflare zone

arguments:
  -h, --help   show this help message and exit
  --zone ZONE  Zone name, for example example.com
```

## `luma manager ip-change`

```text
usage: luma manager ip-change [-h] --old OLD_IP --new NEW_IP --domain DOMAIN [--dry-run]

Recover Control after the manager's public IPv4 address changes

arguments:
  -h, --help       show this help message and exit
  --old OLD_IP     Previous public IPv4 address
  --new NEW_IP     New public IPv4 address
  --domain DOMAIN  Control hostname, without scheme
  --dry-run        Show the recovery plan without changing anything
```

## `luma security`

```text
usage: luma security [-h] {plan,review-job,prepare-acl,activate-acl,verify-acl,rotate,revoke,prepare-node,apply-node} ...

arguments:
  {plan,review-job,prepare-acl,activate-acl,verify-acl,rotate,revoke,prepare-node,apply-node}
    plan                Read Nomad versions, ACL state, peers and host-access requirements
    review-job          Create a grant for one exact, reviewed Nomad job specification
    prepare-acl         Create private credentials and policies offline; does not enable ACL
    activate-acl        Bootstrap/apply the prepared policies after servers enable ACL
    verify-acl          Verify anonymous denial and each installed service credential
    rotate              Publish a replacement role credential, retaining the old token
    revoke              Revoke a recorded retired service accessor after consumer verification
    prepare-node        Write a reviewable node config/firewall bundle without changing the host
    apply-node          Apply a reviewed node bundle, preserving backups and restarting only this
                        node

arguments:
  -h, --help            show this help message and exit
```

## `luma security plan`

```text
usage: luma security plan [-h] --output OUTPUT [--nomad-addr NOMAD_ADDR]

arguments:
  -h, --help            show this help message and exit
  --output OUTPUT       Private JSON file for the observed cluster plan
  --nomad-addr NOMAD_ADDR
                        Local Nomad origin; managed HTTPS is selected automatically
```

## `luma security review-job`

```text
usage: luma security review-job [-h] --job JOB --policy POLICY --reason REASON [--enforce]

arguments:
  -h, --help       show this help message and exit
  --job JOB        Private file containing the complete reviewed job
  --policy POLICY  Private workload policy file to update
  --reason REASON  Record why this exact job requires host access
  --enforce        Enable enforcement in the output policy
```

## `luma security prepare-acl`

```text
usage: luma security prepare-acl [-h] [--namespace NAMESPACES] [--enforce-workloads] [--nomad-addr NOMAD_ADDR] [--admin-dir ADMIN_DIR] [--service-dir SERVICE_DIR]

arguments:
  -h, --help            show this help message and exit
  --namespace NAMESPACES
                        Exact permitted namespace; repeat for multiple namespaces
  --enforce-workloads   Enable job admission when creating a new workload policy
  --nomad-addr NOMAD_ADDR
                        Local Nomad origin; managed HTTPS is selected automatically
  --admin-dir ADMIN_DIR
                        Host-only administrator credential directory outside Control's mount
  --service-dir SERVICE_DIR
                        Private service-role credential directory
```

## `luma security activate-acl`

```text
usage: luma security activate-acl [-h] [--nomad-addr NOMAD_ADDR] [--admin-dir ADMIN_DIR] [--service-dir SERVICE_DIR]

arguments:
  -h, --help            show this help message and exit
  --nomad-addr NOMAD_ADDR
                        Local Nomad origin; managed HTTPS is selected automatically
  --admin-dir ADMIN_DIR
                        Host-only administrator credential directory outside Control's mount
  --service-dir SERVICE_DIR
                        Private service-role credential directory
```

## `luma security verify-acl`

```text
usage: luma security verify-acl [-h] [--nomad-addr NOMAD_ADDR] [--service-dir SERVICE_DIR]

arguments:
  -h, --help            show this help message and exit
  --nomad-addr NOMAD_ADDR
                        Local Nomad origin; managed HTTPS is selected automatically
  --service-dir SERVICE_DIR
                        Private service-role credential directory
```

## `luma security rotate`

```text
usage: luma security rotate [-h] --role {control,traefik,exporter,logs,agent} [--nomad-addr NOMAD_ADDR] [--admin-dir ADMIN_DIR] [--service-dir SERVICE_DIR]

arguments:
  -h, --help            show this help message and exit
  --role {control,traefik,exporter,logs,agent}
                        Service role whose credential will be replaced
  --nomad-addr NOMAD_ADDR
                        Local Nomad origin; managed HTTPS is selected automatically
  --admin-dir ADMIN_DIR
                        Host-only administrator credential directory outside Control's mount
  --service-dir SERVICE_DIR
                        Private service-role credential directory
```

## `luma security revoke`

```text
usage: luma security revoke [-h] --accessor ACCESSOR [--nomad-addr NOMAD_ADDR] [--admin-dir ADMIN_DIR]

arguments:
  -h, --help            show this help message and exit
  --accessor ACCESSOR   Previously retired accessor ID to revoke after all consumers update
  --nomad-addr NOMAD_ADDR
                        Local Nomad origin; managed HTTPS is selected automatically
  --admin-dir ADMIN_DIR
                        Host-only administrator credential directory outside Control's mount
```

## `luma security prepare-node`

```text
usage: luma security prepare-node [-h] --output OUTPUT --name NAME --region REGION --role {server,client} --mesh-ip MESH_IP [--server SERVER] [--rpc-peer RPC_PEER] [--http-peer HTTP_PEER] [--serf-peer SERF_PEER] [--os {linux,darwin}] [--mesh-interface MESH_INTERFACE] [--host-access {isolated,trusted}] [--version {1.9.7,2.1.1}] [--stage-acl] [--replace-config] [--base-config BASE_CONFIG] [--tls-ca TLS_CA] [--tls-cert TLS_CERT] [--tls-key TLS_KEY]

arguments:
  -h, --help            show this help message and exit
  --output OUTPUT       Private file in which to save the reviewable node bundle
  --name NAME           Registered Luma node name
  --region REGION       Existing Luma scheduling region
  --role {server,client}
                        Nomad role of this host
  --mesh-ip MESH_IP     This host's literal Tailscale address
  --server SERVER       Enrolled server RPC address; repeat for each server
  --rpc-peer RPC_PEER   Exact mesh peer allowed to reach RPC; repeat as needed
  --http-peer HTTP_PEER
                        Exact control-plane mesh peer allowed to reach the HTTP API
  --serf-peer SERF_PEER
                        Exact server mesh peer allowed to reach Serf
  --os {linux,darwin}   Operating system of the target host
  --mesh-interface MESH_INTERFACE
                        Verified macOS Tailscale utun interface
  --host-access {isolated,trusted}
                        Whether this reviewed host may run jobs with persistent host volumes
  --version {1.9.7,2.1.1}
                        1.9.7 is for temporary ACL/network containment only; it is not installed
  --stage-acl           Stage network/config only, leaving ACL disabled on a legacy node
  --replace-config      Acknowledge replacing the reviewed existing nomad.hcl
  --base-config BASE_CONFIG
                        Existing config whose digest must match when applying
  --tls-ca TLS_CA       Path to the enrolled CA certificate on the target host
  --tls-cert TLS_CERT   Path to this node's TLS certificate
  --tls-key TLS_KEY     Path to this node's private TLS key; never pass key contents
```

## `luma security apply-node`

```text
usage: luma security apply-node [-h] --bundle BUNDLE --expected-sha256 EXPECTED_SHA256

arguments:
  -h, --help            show this help message and exit
  --bundle BUNDLE       Reviewed private node bundle to apply
  --expected-sha256 EXPECTED_SHA256
                        SHA-256 of the exact reviewed bundle
```
