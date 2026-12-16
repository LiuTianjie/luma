"""Command tree for the ``luma`` CLI.

Top-level commands are listed in ``COMMAND_GROUPS``; ``luma --help`` renders
that grouping, and every command and subcommand carries a one-line summary.
"""
from __future__ import annotations

import argparse
import difflib
import os
import re
import textwrap
from pathlib import Path

from .. import __version__
from ..agent import DEFAULT_AGENT_CONFIG
from ..profiles import PROFILES
from ..service import VALID_EXPOSURES
from .common import OUTPUT_FORMATS

COMMAND_GROUPS: tuple[tuple[str, tuple[tuple[str, str], ...]], ...] = (
    ("Get started", (
        ("init", "Create a service manifest"),
        ("login", "Save a Control endpoint and management token"),
        ("context", "List or switch saved Control logins"),
        ("doctor", "Check this machine, Control and nodes"),
        ("version", "Show CLI and Control versions"),
        ("skills", "Install and refresh version-paired AI agent skills"),
    )),
    ("Deploy", (
        ("validate", "Check a service manifest without contacting Control"),
        ("deploy", "Deploy a service manifest"),
        ("compose", "Deploy a Docker Compose application with a Luma sidecar"),
        ("import", "[retired; use 'luma builder submit|retry|cancel'] Build a Git repository on a builder node and deploy it"),
        ("build", "Build a local checkout, or inspect and retry build runs"),
        ("builder", "Submit remote builds and manage decoupled luma-build runners"),
        ("workflow", "Show or record how an application is built and deployed"),
    )),
    ("Operate", (
        ("status", "Show cluster, node and application health"),
        ("app", "Inspect, restart, roll back or remove deployed applications"),
        ("runner", "Join and manage this machine's persistent build runner"),
        ("observe", "Read platform health, application telemetry and alert evidence"),
        ("eye", "Query Luma Eye analytics, crashes and logs using your Luma login"),
        ("addon", "Install, configure and remove pluggable Luma addons (builder, eye, observe)"),
        ("secret", "Manage application secrets"),
    )),
    ("Cluster administration", (
        ("bootstrap", "Install the Luma manager on this machine"),
        ("update", "Update the CLI, the manager or every node"),
        ("node", "Join, list and remove nodes"),
        ("region", "Manage scheduling regions"),
        ("dns", "Manage DNS zones on Cloudflare, Alibaba Cloud DNS and DNSPod"),
        ("storage", "Plan local storage migration"),
        ("registry", "Manage registry credentials and the managed registry"),
        ("git-provider", "Manage saved GitHub and Gitea credentials"),
        ("cdn", "Check, refresh and clean up Alibaba Cloud ESA records"),
        ("passkey", "Enroll dashboard passkeys and manage browser sign-in"),
        ("user", "Manage RBAC users, roles, app scopes and passkey invites"),
        ("token", "Create, list and revoke scoped RBAC API tokens"),
        ("manager", "Repair manager networking, DNS and IP changes"),
        ("security", "Prepare and apply reviewed Nomad security migrations"),
    )),
)
SUMMARIES = {name: summary for _group, commands in COMMAND_GROUPS for name, summary in commands}


class LumaHelpFormatter(argparse.RawDescriptionHelpFormatter):
    """Wrap prose paragraphs; keep indented blocks such as examples as written."""

    def __init__(self, prog: str, width: int | None = None) -> None:
        super().__init__(prog, max_help_position=30, width=width)

    def add_argument(self, action: argparse.Action) -> None:
        super().add_argument(action)
        # Older argparse releases measure subcommand names two columns shallower
        # than they print them; newer ones do not. Take the printed width either way.
        if isinstance(action, argparse._SubParsersAction):
            widest = max((len(self._format_action_invocation(sub)) for sub in action._get_subactions()), default=0)
            self._action_max_length = max(self._action_max_length, self._current_indent + 2 + widest)

    def _fill_text(self, text: str, width: int, indent: str) -> str:
        paragraphs = []
        for block in text.split("\n\n"):
            if "\n" in block or block.startswith(" "):
                paragraphs.append(super()._fill_text(block, width, indent))
            else:
                paragraphs.append(textwrap.fill(block, width, initial_indent=indent, subsequent_indent=indent))
        return "\n\n".join(paragraphs)

    def _format_action_invocation(self, action: argparse.Action) -> str:
        # Python 3.13 stopped repeating a value's metavar after every alias.
        # Keep terminal help and generated docs identical on supported Pythons.
        if action.option_strings and action.nargs != 0:
            metavar = self._get_default_metavar_for_optional(action)
            value = self._format_args(action, metavar)
            return ", ".join(f"{option} {value}" for option in action.option_strings)
        return super()._format_action_invocation(action)


class LumaArgumentParser(argparse.ArgumentParser):
    """ArgumentParser with "did you mean" hints for mistyped commands."""

    def error(self, message: str) -> None:  # type: ignore[override]
        # Read the choices from the parser: Python 3.12.8+ stopped quoting them in the message.
        match = re.search(r"invalid choice: '([^']*)'", message)
        commands = [action for action in self._actions if isinstance(action, argparse._SubParsersAction)]
        if match and commands:
            choices = list(SUMMARIES) if self.prog == "luma" else list(commands[0].choices)
            close = difflib.get_close_matches(match.group(1), choices, n=1)
            message = f"unknown command '{match.group(1)}'"
            if close:
                message += f"; did you mean '{close[0]}'?"
            message += f"\nRun '{self.prog} --help' to see the available commands."
            self.exit(2, f"{self.prog}: error: {message}\n")
        super().error(message)


def _top_level_description() -> str:
    width = max(len(name) for name in SUMMARIES) + 2
    lines = ["Deploy containers to your own servers through Luma Control.", ""]
    for group, commands in COMMAND_GROUPS:
        lines.append(f"{group}:")
        lines.extend(f"  {name:<{width}}{summary}" for name, summary in commands)
        lines.append("")
    return "\n".join(lines).rstrip()


def _command(sub: argparse._SubParsersAction, name: str, summary: str = "", **kwargs) -> argparse.ArgumentParser:
    summary = summary or SUMMARIES[name]
    kwargs.setdefault("description", summary)
    return sub.add_parser(name, help=summary, formatter_class=LumaHelpFormatter, **kwargs)


def _commands(parser: argparse.ArgumentParser, dest: str) -> argparse._SubParsersAction:
    return parser.add_subparsers(dest=dest, required=True, metavar="<command>", title="commands")


def _add_log_filter_conditions(parser):
    parser.add_argument("--mode", default="", help="Observe search mode from 'luma app log-filter modes APP'")
    parser.add_argument("--field", default="", help="Exact JSON field path; requires --equals")
    parser.add_argument("--equals", default="", help="Exact JSON field value; requires --field")
    parser.add_argument("--task", default="", help="Exact task/service name within the stack")
    parser.add_argument("--stream", choices=("stdout", "stderr"), default="", help="Only this output stream; stderr is not a severity")
    parser.add_argument("--contains", default="", help="Literal substring; not a regular expression")
    parser.add_argument("--exclude", default="", help="Exclude a literal substring")


def build_parser() -> argparse.ArgumentParser:
    parser = LumaArgumentParser(
        prog="luma",
        usage="luma <command> [options]",
        description=_top_level_description(),
        epilog="Run 'luma <command> --help' for the options of a command.\nDocumentation: https://liutianjie.github.io/luma/",
        formatter_class=LumaHelpFormatter,
    )
    parser.add_argument("--version", action="version", version=f"luma {__version__}")
    parser.add_argument("--config", type=Path, default=None, help="Cluster config file, used on the manager (default: ./luma.yaml if present)")
    parser.add_argument("--env-file", type=Path, default=None, help="Load environment variables from this file (default: Luma settings from ./.env)")
    parser.add_argument("--no-env", action="store_true", help="Do not load ./.env or saved local settings")
    sub = parser.add_subparsers(dest="command", metavar="<command>", help=argparse.SUPPRESS, prog="luma")

    _add_get_started_commands(sub)
    _add_deploy_commands(sub)
    _add_operate_commands(sub)
    from .addons import add_parser as add_addon_parser
    add_addon_parser(sub, _command, _commands, _add_control_arguments, _add_output_arguments)
    from .eye import add_parser as add_eye_parser
    add_eye_parser(sub, _command, _commands, _add_control_arguments, _add_output_arguments)
    from .runner import add_parser as add_runner_parser
    add_runner_parser(sub, _command, _commands, _add_output_arguments)
    _add_cluster_commands(sub)
    from .security import add_parser as add_security_parser
    add_security_parser(sub)

    # Internal entry points used by installed node agents; never listed.
    node_agent = sub.add_parser("node-agent")
    node_agent_sub = node_agent.add_subparsers(dest="node_agent_command", required=True)
    node_agent_run = node_agent_sub.add_parser("run")
    node_agent_run.add_argument("--config", type=Path, default=DEFAULT_AGENT_CONFIG)
    node_agent_run.add_argument("--once", action="store_true")
    node_agent_run.add_argument("--poll-interval", type=int)
    node_agent_terminal = node_agent_sub.add_parser("terminal-supervisor")
    node_agent_terminal.add_argument("--config", type=Path, default=DEFAULT_AGENT_CONFIG)
    return parser


def _add_get_started_commands(sub: argparse._SubParsersAction) -> None:
    init = _command(
        sub, "init",
        description="Create a service manifest. Prompts for missing values in a terminal; "
        "without a terminal every value comes from flags or defaults.",
        epilog="Example: luma init --name web --image nginx:1.27 --region cn --exposure cn-edge --domain web.example.com --port 80",
    )
    init.add_argument("--name", help="Application name (default: app)")
    init.add_argument("--image", help="Container image (default: ghcr.io/your-org/<name>:latest)")
    init.add_argument("--region", help="Where the service runs: cn, global, home or a created region (default: cn)")
    init.add_argument("--exposure", choices=sorted(VALID_EXPOSURES), help="How traffic reaches the service (default: cn-edge)")
    init.add_argument("--domain", help="Public hostname for edge and tunnel exposures")
    init.add_argument("--port", type=int, help="Container port (default: 3000)")
    init.add_argument("--replicas", type=int, help="Number of instances (default: 1)")
    init.add_argument("--output", type=Path, help="Manifest path (default: <name>.yaml)")
    init.add_argument("--force", action="store_true", help="Overwrite an existing manifest")

    login = _command(sub, "login", epilog="Example: luma login https://luma.example.com --token-stdin < token.txt")
    login.add_argument("endpoint", help="Control URL, for example https://luma.example.com")
    login_token = login.add_mutually_exclusive_group()
    login_token.add_argument("--token", help="Management token (prefer --token-stdin or LUMA_DEPLOY_TOKEN)")
    login_token.add_argument("--token-stdin", action="store_true", help="Read the management token from stdin")
    login.add_argument("--insecure", action="store_true", help="Skip TLS verification for self-signed endpoints")
    login.add_argument("--resolve-ip", help="Connect to this IP while keeping the endpoint hostname as Host")
    _add_output_arguments(login)

    context = _command(sub, "context")
    context_sub = _commands(context, "context_command")
    context_list = _command(context_sub, "list", "List saved logins")
    _add_output_arguments(context_list)
    context_use = _command(context_sub, "use", "Switch the current login")
    context_use.add_argument("cluster", help="Cluster ID or name shown by 'luma context list'")
    _add_output_arguments(context_use)

    doctor = _command(sub, "doctor")
    doctor.add_argument("--local", action="store_true", help="Only inspect this machine's installation; do not contact Control")
    doctor.add_argument("--deep", action="store_true", help="Also run slower live checks on every node")
    _add_control_arguments(doctor)
    _add_output_arguments(doctor)

    version = _command(sub, "version")
    version.add_argument("--local", action="store_true", help="Only print the local CLI version")
    version.add_argument("--control-url", help="Control URL to check instead of the current login")
    version.add_argument("--insecure", action="store_true", help="Skip TLS verification for the Control check")
    version.add_argument("--resolve-ip", help="Connect to this IP while keeping the Control hostname as Host")


def _add_deploy_commands(sub: argparse._SubParsersAction) -> None:
    validate = _command(sub, "validate", epilog="Use 'luma deploy FILE --dry-run' to see the rendered Nomad job.")
    validate.add_argument("service", type=Path, metavar="FILE", help="Service manifest")
    _add_output_arguments(validate)

    deploy = _command(
        sub, "deploy",
        description="Deploy a service manifest through Luma Control. The image must already exist; "
        "use 'luma build local' or 'luma import' to build one.",
        epilog="Examples:\n  luma deploy app.yaml --dry-run\n  luma deploy app.yaml --env .env",
    )
    deploy.add_argument("service", type=Path, metavar="FILE", help="Service manifest")
    deploy.add_argument("--dry-run", action="store_true", help="Render the Nomad job locally and print it; nothing is deployed")
    deploy.add_argument("--env", dest="deploy_env_file", type=Path, help="Store the variables the manifest references from this .env file as application secrets")
    deploy.add_argument("--timeout", type=int, default=3000, help="Seconds to wait for Control (default: 3000)")
    deploy.add_argument("--skip-dns", action="store_true", help="Do not create or update Cloudflare DNS records")
    deploy.add_argument("--skip-orchestrator", action="store_true", help="Update routes and DNS without submitting the Nomad job")
    _add_legacy_engine_argument(deploy)
    _add_workflow_arguments(deploy)
    _add_control_arguments(deploy)
    _add_output_arguments(deploy)

    compose = _command(sub, "compose")
    compose_sub = _commands(compose, "compose_command")
    compose_init = _command(compose_sub, "init", "Create a Luma sidecar for a docker-compose.yml")
    compose_init.add_argument("--compose", type=Path, default=Path("docker-compose.yml"), help="Compose file (default: docker-compose.yml)")
    compose_init.add_argument("--output", type=Path, default=Path("luma.compose.yml"), help="Sidecar path (default: luma.compose.yml)")
    compose_validate = _command(compose_sub, "validate", "Check a Compose sidecar and the Compose file it references")
    compose_validate.add_argument("sidecar", type=Path, metavar="SIDECAR", help="Luma Compose sidecar, for example luma.compose.yml")
    compose_validate.add_argument("--import-mode", action="store_true", help="Allow services with build: as 'luma import' does")
    _add_control_arguments(compose_validate)
    _add_output_arguments(compose_validate)
    compose_deploy = _command(compose_sub, "deploy", "Deploy a Compose application")
    compose_deploy.add_argument("sidecar", type=Path, metavar="SIDECAR", help="Luma Compose sidecar, for example luma.compose.yml")
    compose_deploy.add_argument("--dry-run", action="store_true", help="Render the Nomad job and print it; nothing is deployed")
    compose_deploy.add_argument("--env", dest="deploy_env_file", type=Path, help="Store referenced variables from this .env file as application secrets")
    compose_deploy.add_argument("--timeout", type=int, default=3000, help="Seconds to wait for Control (default: 3000)")
    compose_deploy.add_argument("--skip-dns", action="store_true", help="Do not create or update Cloudflare DNS records")
    compose_deploy.add_argument("--skip-orchestrator", action="store_true", help="Update routes and DNS without submitting the Nomad job")
    _add_legacy_engine_argument(compose_deploy)
    _add_workflow_arguments(compose_deploy)
    _add_control_arguments(compose_deploy)
    _add_output_arguments(compose_deploy)

    import_cmd = _command(
        sub, "import",
        description=(
            "[retired; use 'luma builder submit|retry|cancel'] "
            "Build and deploy a Git repository on a builder node. Luma looks for a .luma.yml "
            "service manifest or a luma.compose.yml sidecar; Compose services with build: are "
            "built, pushed to the internal registry and deployed."
        ),
        epilog="Examples:\n  luma builder submit acme/web\n  luma builder submit https://gitea.example.com/acme/web.git --ref v1.2.0",
    )
    import_cmd.add_argument("repo", nargs="?", default="", help="Repository URL or owner/name (GitHub); omit with --provider-id and --repository")
    import_cmd.add_argument("--ref", default="", help="Branch or tag to build (default: the repository's default branch)")
    import_cmd.add_argument("--provider-id", default="", help="Saved Git provider credential, for example github:personal")
    import_cmd.add_argument("--repository", default="", help="Repository full name for --provider-id, for example owner/name")
    import_cmd.add_argument("--manifest", type=Path, help="Local manifest to use when the repository has none")
    import_cmd.add_argument("--compose-sidecar", default="", help="Repository-relative Compose sidecar to use instead of auto-discovery")
    import_cmd.add_argument("--region", default="", help="Override the manifest's region")
    import_cmd.add_argument("--exposure", default="", help="Override the manifest's exposure (single service)")
    import_cmd.add_argument("--domain", default="", help="Override the manifest's domain (single service)")
    import_cmd.add_argument("--port", type=int, default=None, help="Override the manifest's container port (single service)")
    import_cmd.add_argument("--env", dest="deploy_env_file", type=Path, help="Store variables from this .env file as application secrets")
    import_cmd.add_argument("--build-node", dest="build_node", default="", help="Pin a compatible builder; ARM builds still require a native ARM engine")
    import_cmd.add_argument("--platform", default="", help="Build platform (default: linux/amd64 or the manifest's build.platform)")
    import_cmd.add_argument("--context", dest="build_context", default="", help="Docker build context inside the repository (default: .)")
    import_cmd.add_argument("--dockerfile", default="", help="Dockerfile inside the repository (default: Dockerfile)")
    import_cmd.add_argument("--registry-host", dest="registry_host", default="", help="Registry host that nodes pull from (default: <build-node>:5000)")
    import_cmd.add_argument("--require-build-capability", dest="require_build_capabilities", action="append", default=[], help="Require a versioned Builder capability (repeatable); unsupported Control or Builder fails before deployment")
    import_cmd.add_argument("--proxy-mode", choices=("auto", "direct"), default="auto", help="Builder network: auto follows the node's region policy, direct disables the proxy")
    import_cmd.add_argument("--timeout", type=int, default=3600, help="Seconds to wait for build and deploy (default: 3600)")
    _add_workflow_arguments(import_cmd)
    _add_control_arguments(import_cmd)
    _add_output_arguments(import_cmd)

    build = _command(sub, "build")
    build_sub = _commands(build, "build_command")
    build_local = _command(
        build_sub, "local", "Build a local checkout with Docker Buildx, push it and deploy it",
        epilog="Example: luma build local . --platform linux/amd64",
    )
    build_local.add_argument("path", nargs="?", type=Path, default=Path("."), help="Project directory (default: .)")
    build_local.add_argument("--compose-sidecar", default="", help="Repository-relative Compose sidecar to use")
    build_local.add_argument("--region", default="", help="Override the manifest's region")
    build_local.add_argument("--exposure", default="", help="Override the manifest's exposure (single service)")
    build_local.add_argument("--domain", default="", help="Override the manifest's domain (single service)")
    build_local.add_argument("--port", type=int, default=None, help="Override the manifest's container port (single service)")
    build_local.add_argument("--platform", default="", help="Build platform, for example linux/amd64")
    build_local.add_argument("--builder", default="", help="Existing local Docker Buildx builder")
    build_local.add_argument("--proxy", default="", help="HTTP proxy for base image pulls and RUN steps")
    build_local.add_argument("--context", dest="build_context", default="", help="Docker build context inside the project")
    build_local.add_argument("--dockerfile", default="", help="Dockerfile inside the project")
    build_local.add_argument("--repo-url", default="", help="Project Git URL used to name the image (default: the origin remote)")
    build_local.add_argument("--registry-host", dest="registry_host", default="", help="Registry host for local build upload (overrides Control default)")
    build_local.add_argument("--registry-namespace", dest="registry_namespace", default="", help="Two-level registry namespace (e.g. luma for Aliyun ACR)")
    build_local.add_argument("--env", dest="deploy_env_file", type=Path, help="Store variables from this .env file as application secrets")
    build_local.add_argument("--timeout", type=int, default=7200, help="Seconds allowed for build and deploy (default: 7200)")
    _add_workflow_arguments(build_local)
    _add_control_arguments(build_local)
    _add_output_arguments(build_local)
    build_list = _command(build_sub, "list", "List recent build runs")
    _add_history_arguments(build_list, include_app=True)
    _add_control_arguments(build_list)
    _add_output_arguments(build_list)
    build_logs = _command(build_sub, "logs", "Show the step log of a build run")
    build_logs.add_argument("id", help="Build run ID from 'luma build list'")
    _add_pagination_arguments(build_logs)
    _add_control_arguments(build_logs)
    _add_output_arguments(build_logs)
    build_retry = _command(build_sub, "retry", "[retired; use 'luma builder submit|retry|cancel'] Run a recorded build again")
    build_retry.add_argument("id", help="Build run ID from 'luma build list'")
    build_retry.add_argument("--env", dest="deploy_env_file", type=Path, help="Store variables from this .env file as application secrets")
    build_retry.add_argument("--timeout", type=int, default=3600, help="Seconds to wait for build and deploy (default: 3600)")
    _add_workflow_arguments(build_retry)
    _add_control_arguments(build_retry)
    _add_output_arguments(build_retry)
    build_cancel = _command(build_sub, "cancel", "[retired; use 'luma builder submit|retry|cancel'] Cancel a running build")
    build_cancel.add_argument("id", help="Build run ID from 'luma build list'")
    _add_control_arguments(build_cancel)
    _add_output_arguments(build_cancel)
    build_config = _command(build_sub, "config", "Show or set builder nodes and the internal registry")
    build_config.add_argument("--node", action="append", dest="nodes", default=[], help="Builder node; repeat for several")
    build_config.add_argument("--default-node", default="", help="Preferred planner and fallback builder for builds without ARM")
    build_config.add_argument("--registry-host", default="", help="Registry host that nodes pull from, for example 10.0.0.5:5000")
    build_config.add_argument("--push-host", default="", help="Registry host that builds push to (the builder's mesh address, not localhost)")
    build_config.add_argument("--clear-registry", action="store_true", help="Clear internal Builder registry settings so nodes pull images directly")
    build_config.add_argument("--local-registry-host", default="", help="Registry host for 'luma build local' when internal Builder registry is disabled")
    build_config.add_argument("--registry-namespace", default="", help="Two-level registry namespace for 'luma build local' (e.g. luma for Aliyun ACR)")
    build_config.add_argument("--clear-local-registry", action="store_true", help="Clear local-build registry host and namespace settings")
    build_config.add_argument("--direct-egress-node", action="append", dest="direct_egress_nodes", default=None, help="Builder with direct internet access; repeat for several")
    build_config.add_argument("--clear-direct-egress", action="store_true", help="Clear the direct-egress builder list")
    _add_control_arguments(build_config)
    _add_output_arguments(build_config)

    from .builder import add_parser as add_builder_parser
    add_builder_parser(
        sub,
        _command,
        _commands,
        _add_control_arguments,
        _add_output_arguments,
        _add_workflow_arguments,
    )

    workflow = _command(
        sub, "workflow",
        description="Show or record how an application is built and deployed. Deploy, import and "
        "build commands compare themselves with the recorded workflow and stop on changes.",
    )
    workflow_sub = _commands(workflow, "workflow_command")
    workflow_list = _command(workflow_sub, "list", "List recorded workflows")
    workflow_show = _command(workflow_sub, "show", "Show an application's recorded command and notes")
    workflow_show.add_argument("name", help="Application name")
    workflow_record = _command(
        workflow_sub, "record", "Record a workflow without deploying",
        epilog="Example: luma workflow record web -- luma build local . --platform linux/amd64",
    )
    workflow_record.add_argument("name", help="Application name")
    workflow_record.add_argument("--note", dest="workflow_note", default=None, help="Why this workflow is used; never include secrets")
    workflow_record.add_argument("recipe_command", nargs="+", metavar="COMMAND", help="The luma command, after --")
    workflow_run = _command(workflow_sub, "run", "Run the recorded command from a local checkout")
    workflow_run.add_argument("name", help="Application name")
    workflow_run.add_argument("--path", type=Path, default=Path("."), help="Local project checkout (default: .)")
    _add_workflow_arguments(workflow_run)
    for workflow_parser in (workflow_list, workflow_show, workflow_record, workflow_run):
        _add_control_arguments(workflow_parser)
        _add_output_arguments(workflow_parser)


def _add_operate_commands(sub: argparse._SubParsersAction) -> None:
    status = _command(sub, "status")
    _add_control_arguments(status)
    _add_output_arguments(status)

    observe = _command(sub, "observe")
    observe_sub = _commands(observe, "observe_command")
    for name, help_text in (("status", "Read collection, query, storage and coverage health"),
                            ("app", "Read application health and telemetry freshness"),
                            ("alerts", "Read Control and Alertmanager alerts without changing notifications"),
                            ("tasks", "Query task executions, traces or correlated logs")):
        op = _command(observe_sub, name, help_text)
        if name in {"app", "tasks"}:
            op.add_argument("name", help="Application name")
            op.add_argument("--since", default="", help="Start: RFC3339, Unix seconds, or duration such as 1h (max 72h)")
            op.add_argument("--until", default="", help="Fixed end: RFC3339 or Unix seconds")
            for field in ("environment", "service", "instance"):
                op.add_argument("--" + field, default="", help="Filter by reported " + field)
        elif name == "alerts":
            op.add_argument("--app", dest="name", default="", help="Application filter")
        else:
            op.set_defaults(name="")
        if name == "tasks":
            op.add_argument("--keyword", default="", help="Literal log text or trace name filter")
            op.add_argument("--view", choices=("overview", "events", "traces", "trace", "logs"), default="overview", help="Evidence view to read")
            for field in ("trace-id", "task-id", "task-name", "queue"):
                op.add_argument("--" + field, default="", help="Filter by reported " + field.replace("-", " "))
            op.add_argument("--outcome", choices=("all", "problem"), default="all", help="All attempts or failures and retries")
            op.add_argument("--offset", type=int, default=0, help="Execution page offset returned by the previous query")
        _add_control_arguments(op)
        _add_output_arguments(op)

    app = _command(sub, "app", epilog="Examples:\n  luma app list\n  luma app logs web --follow\n  luma app rollback web")
    app_sub = _commands(app, "app_command")
    app_shell = _command(app_sub, "shell", "Open an interactive service container terminal through Luma")
    _add_shell_arguments(app_shell, "Full service name from 'luma app list'")
    app_list = _command(app_sub, "list", "List deployed services and their replica health")
    app_list.add_argument("--region", help="Only this region")
    app_list.add_argument("--app", dest="stack", help="Only this application")
    app_show = _command(app_sub, "show", "Show an application or one of its services")
    app_show.add_argument("name", help="Application or full service name")
    app_logs = _command(app_sub, "logs", "Read application logs")
    app_logs.add_argument("name", help="Full service name from 'luma app list'")
    app_logs.add_argument("--follow", "-f", action="store_true", help="Keep streaming new lines until interrupted")
    app_logs.add_argument("--tail", type=int, default=120, help="Recent lines to read across all sources, 1-500 (default: 120)")
    app_logs.add_argument("--previous", action="store_true", help="Read stopped allocations instead of running ones")
    app_logs.add_argument("--allocation", default="", help="Only this allocation ID")
    app_query = _command(app_sub, "log-query", "Search retained historical logs through luma-observe")
    app_query.add_argument("name", help="Application/stack ID from 'luma app list'")
    app_query.add_argument("--since", default="", help="RFC3339 with timezone, Unix seconds, or duration (default: 1h)")
    app_query.add_argument("--until", default="", help="End time, RFC3339 or Unix seconds (default: now); maximum range 24h")
    _add_log_filter_conditions(app_query)
    app_query.add_argument("--allocation", default="", help="Exact allocation ID")
    app_query.add_argument("--filter", default="", help="Use a saved filter from this application")
    app_query.add_argument("--errors", action="store_true", help="Match SDK failures/retries, error levels and error text; omit for traceback context")
    app_query.add_argument("--limit", type=int, default=100, help="Log lines per page, 1-500 (default: 100)")
    app_query.add_argument("--cursor", default="", help="Opaque nextCursor; omit all filters when continuing")
    filters = _commands(_command(app_sub, "log-filter", "Manage app-scoped, versioned historical log filters"), "filter_action")
    for action, help_text in (("modes", "List modes supported by the installed Observe reader"),
                              ("list", "List saved filters for one application"), ("history", "List retained revisions"),
                              ("save", "Create or update a filter"), ("rollback", "Restore a retained revision"),
                              ("delete", "Delete a filter and its retained revisions")):
        op = _command(filters, action, help_text)
        op.add_argument("name", help="Application/stack ID")
        if action not in ("modes", "list"):
            op.add_argument("filter_name", help="Filter name within this application")
        if action in ("save", "rollback", "delete"):
            op.add_argument("--expected-revision", type=int, required=True, help="Current revision; 0 to create")
        if action == "save":
            _add_log_filter_conditions(op)
        if action == "rollback":
            op.add_argument("--to-revision", type=int, required=True, help="Retained revision to restore")
        _add_control_arguments(op)
        _add_output_arguments(op)
    app_alerts = _command(app_sub, "alerts", "Read application alert incidents and their evidence summaries")
    app_alerts.add_argument("name", help="Application/stack ID")
    app_alerts.add_argument("--status", choices=("pending", "firing", "resolved", "closed"), default="", help="Only incidents with this alert status")
    _add_pagination_arguments(app_alerts)
    app_events = _command(app_sub, "events", "Show recent runtime events of the latest allocation")
    app_events.add_argument("name", help="Full service name from 'luma app list'")
    app_history = _command(app_sub, "history", "Page through build and deployment attempts")
    app_history.add_argument("name", nargs="?", default="", help="Only this application")
    app_history.add_argument("--kind", choices=("build", "deployment"), default="", help="Only this record type, or the type of --id")
    app_history.add_argument("--id", dest="record_id", help="Show one record and its step log; requires --kind")
    _add_history_arguments(app_history)
    app_versions = _command(app_sub, "versions", "List the Nomad job versions that 'luma app rollback' can restore")
    app_versions.add_argument("name", help="Application name")
    for operation in (app_list, app_show, app_logs, app_query, app_alerts, app_events, app_history, app_versions):
        _add_control_arguments(operation)
        _add_output_arguments(operation)
    skills = _command(sub, "skills", "Install or refresh the agent skills paired with this CLI")
    skills_sub = _commands(skills, "skills_command")
    skills_install = _command(skills_sub, "install", "Install the bundled skill suite and enable automatic updates")
    destination = skills_install.add_mutually_exclusive_group(required=True)
    destination.add_argument("--agent", choices=("codex", "claude", "all"), help="Assistant whose user-level skills directory should be managed")
    destination.add_argument("--path", help="Custom assistant skills directory, remembered for updates")
    skills_sync = _command(skills_sub, "sync", "Refresh existing skill suites; back up local modifications")
    for operation in (skills_install, skills_sync):
        operation.add_argument("--force", action="store_true", help="Restore bundled content even when the recorded version is current; back up edits")
        _add_output_arguments(operation)
    skills_status = _command(skills_sub, "status", "Show installed skill versions and local modifications without changing files")
    _add_output_arguments(skills_status)
    app_rollback = _command(
        app_sub, "rollback", "Restore a previous Nomad job version",
        description="Restore a previous Nomad job version. This does not restore application data.",
    )
    app_rollback.add_argument("name", help="Application name")
    app_rollback.add_argument("--to-version", type=int, default=None, help="Version from 'luma app versions' (default: the previous one)")
    _add_control_arguments(app_rollback)
    _add_output_arguments(app_rollback)
    app_restart = _command(app_sub, "restart", "Restart an application")
    app_restart.add_argument("stack", metavar="name", help="Application name")
    app_restart.add_argument("--service", default="", help="Only this service of a Compose application")
    app_restart.add_argument("--mode", choices=("recreate", "task"), default="", help="recreate replaces the allocation; task restarts in place")
    app_restart.add_argument("--timeout", type=int, default=120, help="Seconds to wait for Control (default: 120)")
    _add_control_arguments(app_restart)
    _add_output_arguments(app_restart)
    app_remove = _command(app_sub, "remove", "Remove an application, its routes and DNS records")
    app_remove.add_argument("service", metavar="name", help="Application name")
    app_remove.add_argument("--dry-run", action="store_true", help="Show what would be removed")
    app_remove.add_argument("--delete-storage", action="store_true", help="Also delete removable storage recorded for the deployment")
    app_remove.add_argument("--skip-dns", action="store_true", help="Keep Cloudflare DNS records")
    app_remove.add_argument("--skip-orchestrator", action="store_true", help="Keep the Nomad job running")
    app_remove.add_argument("--timeout", type=int, default=300, help="Seconds to wait for Control (default: 300)")
    _add_control_arguments(app_remove)
    _add_output_arguments(app_remove)

    secret = _command(
        sub, "secret",
        description="Manage application secrets. Manifests reference them as ${NAME}; the scope is the application name.",
    )
    secret_sub = _commands(secret, "secret_command")
    secret_list = _command(secret_sub, "list", "List secret names")
    _add_control_arguments(secret_list)
    _add_output_arguments(secret_list)
    secret_set = _command(secret_sub, "set", "Set a secret; prompts for the value when neither --value nor --value-stdin is given")
    secret_set.add_argument("name", help="Variable name, for example DATABASE_URL")
    secret_set.add_argument("--scope", default="", help="Application name the secret belongs to")
    secret_set.add_argument("--value", help="Secret value (visible in shell history; prefer the prompt or --value-stdin)")
    secret_set.add_argument("--value-stdin", action="store_true", help="Read the value from stdin")
    _add_control_arguments(secret_set)
    secret_import = _command(secret_sub, "import", "Import every variable of a .env file into an application scope")
    secret_import.add_argument("secrets_file", type=Path, metavar="ENV_FILE", help=".env file to import")
    secret_import.add_argument("--scope", required=True, help="Application name the secrets belong to")
    _add_control_arguments(secret_import)
    secret_remove = _command(secret_sub, "remove", "Remove a secret")
    secret_remove.add_argument("name", help="Variable name")
    secret_remove.add_argument("--scope", default="", help="Application name the secret belongs to")
    _add_control_arguments(secret_remove)


def _add_cluster_commands(sub: argparse._SubParsersAction) -> None:
    bootstrap = _command(
        sub, "bootstrap",
        description=(
            "Install the Luma manager on this Linux server: Docker, Nomad, Traefik, Luma Control and, "
            "when EGRESS_SUBSCRIPTION_URL is set, the egress proxy. Prompts for missing settings. "
            "Safe to rerun to repair a layer."
        ),
        epilog=(
            "Examples:\n"
            "  luma bootstrap\n"
            "  luma bootstrap --domain luma.example.com"
        ),
    )
    bootstrap.add_argument("--domain", default=None, help="Hostname for the Control API and dashboard (prompted interactively if omitted)")
    bootstrap.add_argument("--node", help="Manager node name from the cluster config (default: this host)")
    bootstrap.add_argument("--profile", choices=sorted(PROFILES), default="single-node", help="Roles installed on this host (default: single-node)")
    bootstrap.add_argument("--http-port", type=int, help="Public HTTP port for Traefik (default: 80)")
    bootstrap.add_argument("--https-port", type=int, help="Public HTTPS port for Traefik (default: 443)")
    bootstrap.add_argument("--skip-egress", action="store_true", help="Do not install the egress proxy")
    bootstrap.add_argument("--overwrite-control-state", action="store_true", help="Create new Control state and tokens instead of reusing the existing ones")
    bootstrap.add_argument("--no-wizard", action="store_true", help="Skip interactive post-bootstrap login, addon and skills prompts")

    update = _command(
        sub, "update",
        description=(
            "Update the local CLI. On a manager this also refreshes Luma Control, and on a joined "
            "node it refreshes the node agent."
        ),
        epilog="Examples:\n  luma update\n  luma update --install-ref v0.2.97\n  luma update fleet",
    )
    _add_update_arguments(update)
    _add_control_arguments(update)
    update_sub = update.add_subparsers(dest="update_command", required=False, metavar="[target]", title="targets")
    update_manager = _command(update_sub, "manager", "Force a manager control-plane refresh")
    _add_update_arguments(update_manager)
    _add_control_arguments(update_manager)
    update_fleet = _command(update_sub, "fleet", "Update Luma on every registered node with a ready agent")
    update_fleet.add_argument("--install-ref", dest="fleet_install_ref", help="Git ref installed on every node")
    update_fleet.add_argument("--all", action="store_true", help="Also list offline nodes as skipped")
    update_fleet.add_argument("--include-manager", action="store_true", help="Also update manager nodes")
    update_fleet.add_argument("--timeout", type=int, default=900, help="Per-node timeout in seconds (default: 900)")
    _add_control_arguments(update_fleet)
    _add_output_arguments(update_fleet)

    node = _command(sub, "node")
    node_sub = _commands(node, "node_command")
    node_shell = _command(node_sub, "shell", "Open an interactive node terminal through Luma")
    _add_shell_arguments(node_shell, "Node name or ID from 'luma node list'")
    node_exec = _command(node_sub, "exec", "Run a node command without a TTY; stream output and return its exit code")
    _add_shell_arguments(node_exec, "Node name or ID from 'luma node list'")
    node_exec.set_defaults(transport="relay")
    next(action for action in node_exec._actions if action.dest == "transport").help = "Connection route (default: relay; no node inbound connection required)"
    node_exec.add_argument("--timeout", type=float, default=300, help="Remote command deadline in seconds (default: 300; maximum: 86400)")
    node_exec.add_argument("--stdin", action="store_true", help="Forward stdin (otherwise send EOF immediately)")
    node_exec.add_argument("argv", nargs=argparse.REMAINDER, help="Executable and arguments after --; use sh -lc for shell syntax")
    node_exec.epilog = "Put Luma options before NODE. Example: luma node exec --timeout 30 NODE -- uname -a. No TTY or Tailscale required; defaults to relay."
    node_join = _command(
        node_sub, "join", "Join this machine to the cluster",
        epilog=(
            "Examples:\n"
            "  luma node join\n"
            "  luma node join https://luma.example.com --token <node-join-token> --region global --name sg-1"
        ),
    )
    node_join.add_argument("endpoint", nargs="?", default=None, help="Control URL (prompted interactively if omitted)")
    node_join.add_argument("--token", default=None, help="Node join token printed by 'luma bootstrap' (prompted interactively if omitted)")
    node_join.add_argument("--region", help="cn, global, home or a region from 'luma region create'")
    node_join.add_argument("--name", default=os.uname().nodename, help="Node name used by manifests' node field (default: hostname)")
    node_join.add_argument("--insecure", action="store_true", help="Skip TLS verification for self-signed endpoints")
    node_join.add_argument("--resolve-ip", help="Connect to this IP while keeping the endpoint hostname as Host")
    node_list = _command(node_sub, "list", "List registered nodes")
    _add_control_arguments(node_list)
    _add_output_arguments(node_list)
    node_status = _command(node_sub, "status", "Show node readiness, agent and resource details")
    node_status.add_argument("name", nargs="?", help="Only this node (name, hostname or alias)")
    _add_control_arguments(node_status)
    _add_output_arguments(node_status)
    node_ingress = _command(node_sub, "ingress", "Serve public traffic from a node itself (exposure: node-edge)")
    node_ingress_sub = _commands(node_ingress, "node_ingress_command")
    node_ingress_enable = _command(
        node_ingress_sub,
        "enable",
        "Run Traefik on the node and point node-edge DNS at its public IP; rerun to re-check or change the IP",
    )
    node_ingress_enable.add_argument("name", help="Node name")
    node_ingress_enable.add_argument("--public-ip", help="Address clients reach the node at (default: the address saved earlier)")
    _add_control_arguments(node_ingress_enable)
    _add_output_arguments(node_ingress_enable)
    node_ingress_disable = _command(node_ingress_sub, "disable", "Stop the node's Traefik once no node-edge deployment uses it")
    node_ingress_disable.add_argument("name", help="Node name")
    _add_control_arguments(node_ingress_disable)
    _add_output_arguments(node_ingress_disable)
    node_remove = _command(node_sub, "remove", "Unregister a node from Control")
    node_remove.add_argument("name", help="Node name")
    _add_control_arguments(node_remove)
    node_exit = _command(node_sub, "exit", "Stop Nomad on this machine and remove its Luma state")
    node_exit.add_argument("--endpoint", help="Control URL; also unregister this node")
    node_exit.add_argument("--token", help="Management or node join token used with --endpoint")
    node_exit.add_argument("--name", help="Node name to unregister (default: this node's registered name)")
    node_exit.add_argument("--tailscale", action="store_true", help="Also log out of Tailscale")
    node_exit.add_argument("--prune-docker", action="store_true", help="Also prune unused Docker containers, networks, images and volumes")
    node_exit.add_argument("--insecure", action="store_true", help="Skip TLS verification for self-signed endpoints")
    node_exit.add_argument("--resolve-ip", help="Connect to this IP while keeping the endpoint hostname as Host")
    _command(node_sub, "tailscale", "Install Tailscale on this machine and join the tailnet (needs TAILSCALE_AUTHKEY)")
    node_nomad_join = _command(node_sub, "nomad-join", "Ask a ready node's agent to reinstall Nomad and rejoin")
    node_nomad_join.add_argument("name", help="Node name")
    node_nomad_join.add_argument("--region", help="Override the node's registered region")
    node_nomad_join.add_argument("--server-addr", help="Nomad RPC address (default: the manager's join address)")
    node_nomad_join.add_argument("--timeout", type=int, default=1200, help="Seconds to wait (default: 1200)")
    _add_control_arguments(node_nomad_join)
    _add_output_arguments(node_nomad_join)

    dns = _command(sub, "dns")
    dns_sub = _commands(dns, "dns_command")
    dns_zone = _command(dns_sub, "zone", "List, add, check and remove DNS zones")
    dns_zone_sub = _commands(dns_zone, "dns_zone_command")
    dns_zone_list = _command(dns_zone_sub, "list", "List DNS zones, their provider and the applications using them")
    _add_control_arguments(dns_zone_list)
    _add_output_arguments(dns_zone_list)
    dns_zone_add = _command(
        dns_zone_sub,
        "add",
        "Add a zone; credentials are prompted for or read from the provider's standard environment variables",
    )
    dns_zone_add.add_argument("zone", help="Registered domain, for example example.cn")
    dns_zone_add.add_argument("--provider", required=True, choices=("cloudflare", "alidns", "dnspod"), help="DNS host of the zone")
    dns_zone_add.add_argument("--same-as", metavar="ZONE", help="Reuse the credentials of another zone on the same account")
    dns_zone_add.add_argument("--update", action="store_true", help="Replace the provider or credentials of an existing zone")
    _add_control_arguments(dns_zone_add)
    _add_output_arguments(dns_zone_add)
    dns_zone_check = _command(dns_zone_sub, "check", "Verify a zone's credentials and API access without changing records")
    dns_zone_check.add_argument("zone", help="Zone name")
    _add_control_arguments(dns_zone_check)
    _add_output_arguments(dns_zone_check)
    dns_zone_remove = _command(dns_zone_sub, "remove", "Remove an unused zone and its stored credentials")
    dns_zone_remove.add_argument("zone", help="Zone name")
    _add_control_arguments(dns_zone_remove)
    _add_output_arguments(dns_zone_remove)

    region = _command(sub, "region")
    region_sub = _commands(region, "region_command")
    region_list = _command(region_sub, "list", "List built-in and custom regions")
    _add_control_arguments(region_list)
    _add_output_arguments(region_list)
    region_create = _command(region_sub, "create", "Create a custom region")
    region_create.add_argument("name", help="Region name")
    region_create.add_argument("--egress", choices=("proxy", "direct"), default="proxy", help="Joins and image pulls use the manager proxy or go direct (default: proxy)")
    region_create.add_argument("--exposure", action="append", choices=("none", "tailscale-relay", "cloudflare-tunnel", "tcp-relay", "node-edge"), help="Allowed ingress; repeat for multiple modes (none is always allowed)")
    _add_control_arguments(region_create)
    _add_output_arguments(region_create)
    region_update = _command(region_sub, "update", "Update a custom region's egress and allowed ingress")
    region_update.add_argument("name", help="Region name")
    region_update.add_argument("--egress", choices=("proxy", "direct"), help="Replace the egress policy")
    region_update.add_argument("--exposure", action="append", choices=("none", "tailscale-relay", "cloudflare-tunnel", "tcp-relay", "node-edge"), help="Replace allowed ingress; repeat for multiple modes (none is always allowed)")
    _add_control_arguments(region_update)
    _add_output_arguments(region_update)
    region_remove = _command(region_sub, "remove", "Remove an unused custom region")
    region_remove.add_argument("name", help="Region name")
    _add_control_arguments(region_remove)
    _add_output_arguments(region_remove)

    storage = _command(sub, "storage")
    storage_sub = _commands(storage, "storage_command")
    storage_migrate = _command(storage_sub, "migrate", "Print a manual plan for moving a volume's data")
    storage_migrate.add_argument("sidecar", type=Path, metavar="SIDECAR", help="Luma Compose sidecar")
    storage_migrate.add_argument("--volume", required=True, help="Volume in the sidecar")
    storage_migrate.add_argument("--from-node", required=True, help="Node that holds the current data")
    storage_migrate.add_argument("--from-volume", required=True, help="Current Docker volume or path")
    _add_output_arguments(storage_migrate)

    registry = _command(sub, "registry")
    registry_sub = _commands(registry, "registry_command")
    registry_list = _command(registry_sub, "list", "List saved registry credentials")
    _add_control_arguments(registry_list)
    _add_output_arguments(registry_list)
    registry_login = _command(registry_sub, "login", "Save credentials for pulling private images")
    registry_login.add_argument("host", help="Registry host, for example ghcr.io")
    registry_login.add_argument("--username", required=True, help="Registry user name")
    registry_login.add_argument("--password-stdin", action="store_true", help="Read the password or token from stdin (otherwise prompt)")
    _add_control_arguments(registry_login)
    registry_remove = _command(registry_sub, "remove", "Remove saved registry credentials")
    registry_remove.add_argument("host", help="Registry host")
    _add_control_arguments(registry_remove)
    registry_serve = _command(registry_sub, "serve", "Deploy the managed registry on a Linux node")
    registry_serve.add_argument("--node", required=True, help="Ready Linux node that hosts the registry")
    registry_serve.add_argument("--port", type=int, default=5000, help="Host port (default: 5000)")
    registry_serve.add_argument("--domain", default="", help="TLS hostname; avoids reconfiguring Docker on every node")
    registry_serve.add_argument("--username", default="", help="Basic Auth user for --domain")
    registry_serve.add_argument("--password-stdin", action="store_true", help="Read the --domain password from stdin")
    registry_serve.add_argument("--image", default="", help="Registry image (default: registry:2)")
    registry_serve.add_argument("--name", default="", help="Service name (default: luma-registry)")
    registry_serve.add_argument("--no-activate", action="store_true", help="Do not make it the builders' push and pull registry")
    registry_serve.add_argument("--timeout", type=int, default=1800, help="Seconds to wait (default: 1800)")
    _add_control_arguments(registry_serve)
    _add_output_arguments(registry_serve)
    registry_images = _command(registry_sub, "images", "List images in the managed registry and their protection state")
    registry_images.add_argument("--refresh", action="store_true", help="Rescan the registry instead of using the cache")
    _add_control_arguments(registry_images)
    _add_output_arguments(registry_images)
    registry_delete = _command(registry_sub, "delete", "Queue a manifest for deletion after a protection check")
    registry_delete.add_argument("repository", help="Repository, for example acme/web")
    registry_delete.add_argument("digest", help="Manifest digest (sha256:...)")
    registry_delete.add_argument("--execute-now", action="store_true", help="Skip the grace period after a fresh protection check")
    _add_control_arguments(registry_delete)
    _add_output_arguments(registry_delete)
    registry_deletion = _command(registry_sub, "deletion", "Cancel, execute or restore a queued deletion")
    registry_deletion.add_argument("id", help="Deletion ID")
    registry_deletion.add_argument("action", choices=("cancel", "execute", "restore"), help="What to do")
    registry_deletion.add_argument("--force", action="store_true", help="Proceed despite warnings")
    _add_control_arguments(registry_deletion)
    _add_output_arguments(registry_deletion)
    registry_gc = _command(registry_sub, "gc", "Preview or run registry garbage collection (irreversible)")
    registry_gc.add_argument("--execute", action="store_true", help="Run it instead of previewing")
    registry_gc.add_argument("--force", action="store_true", help="Proceed despite warnings")
    _add_control_arguments(registry_gc)
    _add_output_arguments(registry_gc)
    registry_policy = _command(registry_sub, "policy", "Show or change the retention policy")
    registry_policy.add_argument("--mode", choices=("off", "recommend", "enforce"), help="off, recommend deletions, or enforce them")
    registry_policy.add_argument("--keep-last", type=int, help="Deprecated; count-based retention is no longer applied")
    registry_policy.add_argument("--max-age-days", type=int, help="Consecutive unused days before marking images as cleanup candidates (default: 7)")
    registry_policy.add_argument("--system-keep-last", type=int, help="Deprecated; system images follow the same inactivity policy")
    registry_policy.add_argument("--queue-grace-hours", type=int, help="Hours before queued deletions run")
    registry_policy.add_argument("--gc-grace-days", type=int, help="Days before garbage collection runs")
    registry_policy.add_argument("--warning-percent", type=int, help="Disk usage that raises a warning")
    registry_policy.add_argument("--critical-percent", type=int, help="Disk usage that raises a critical alert")
    registry_policy.add_argument("--emergency-percent", type=int, help="Disk usage that triggers emergency cleanup")
    _add_control_arguments(registry_policy)
    _add_output_arguments(registry_policy)

    cdn = _command(
        sub,
        "cdn",
        description=(
            "Manage Alibaba Cloud ESA (edge acceleration) for services. A service enables it with `cdn: esa` "
            "in its manifest; deploys then create the ESA site and record, point DNS at ESA, wait for the free "
            "certificate and refresh the cache. Store the RAM user key first with "
            "`luma secret set LUMA_ALIBABA_CLOUD_ACCESS_KEY_ID` and `luma secret set LUMA_ALIBABA_CLOUD_ACCESS_KEY_SECRET`."
        ),
    )
    cdn_sub = _commands(cdn, "cdn_command")
    cdn_check = _command(
        cdn_sub,
        "check",
        "Without a domain: verify the ESA setup. With a domain: audit how its pages are cached",
    )
    cdn_check.add_argument("domain", nargs="?", help="Public domain to audit, for example www.example.com (read-only)")
    cdn_check.add_argument("--path", action="append", default=[], dest="extra_paths", help="Extra URL path to audit; repeatable")
    _add_control_arguments(cdn_check)
    _add_output_arguments(cdn_check)
    cdn_status = _command(cdn_sub, "status", "List ESA records with CNAME and last refresh")
    _add_control_arguments(cdn_status)
    _add_output_arguments(cdn_status)
    cdn_purge = _command(cdn_sub, "purge", "Refresh the cache now")
    cdn_purge.add_argument("domain", help="Domain, for example app.example.com")
    cdn_purge.add_argument("paths", nargs="*", help="URL paths; a trailing /* refreshes a directory (default: the whole hostname)")
    _add_control_arguments(cdn_purge)
    _add_output_arguments(cdn_purge)
    cdn_remove = _command(cdn_sub, "remove", "Delete an ESA record that DNS no longer points at")
    cdn_remove.add_argument("domain", help="Domain, for example app.example.com")
    _add_control_arguments(cdn_remove)
    _add_output_arguments(cdn_remove)

    git_provider = _command(sub, "git-provider")
    git_provider_sub = _commands(git_provider, "git_provider_command")
    git_provider_list = _command(git_provider_sub, "list", "List saved provider credentials")
    _add_control_arguments(git_provider_list)
    _add_output_arguments(git_provider_list)
    git_provider_set = _command(git_provider_sub, "set", "Save a GitHub or Gitea access token")
    git_provider_set.add_argument("type", choices=("github", "gitea"), help="Provider type")
    git_provider_set.add_argument("account", help="Label, for example personal or work")
    git_provider_set.add_argument("--token-stdin", action="store_true", help="Read the token from stdin")
    git_provider_set.add_argument("--git-token", dest="provider_token", default="", help="Token (visible in shell history; prefer --token-stdin)")
    git_provider_set.add_argument("--username", default="", help="Git user name for HTTPS clones")
    git_provider_set.add_argument("--base-url", default="", help="API base URL; required for Gitea")
    git_provider_set.add_argument("--clone-base-url", default="", help="Clone URL base (default: derived from the base URL)")
    _add_control_arguments(git_provider_set)
    git_provider_remove = _command(git_provider_sub, "remove", "Remove a saved credential")
    git_provider_remove.add_argument("id", help="Credential ID, for example github:personal")
    _add_control_arguments(git_provider_remove)
    git_provider_repos = _command(git_provider_sub, "repos", "List repositories a credential can read")
    git_provider_repos.add_argument("id", help="Credential ID")
    _add_control_arguments(git_provider_repos)
    _add_output_arguments(git_provider_repos)
    git_provider_refs = _command(git_provider_sub, "refs", "List branches and tags of a repository")
    git_provider_refs.add_argument("id", help="Credential ID")
    git_provider_refs.add_argument("repository", help="Repository full name, for example owner/name")
    _add_control_arguments(git_provider_refs)
    _add_output_arguments(git_provider_refs)

    passkey = _command(
        sub, "passkey",
        description=(
            "Enroll dashboard passkeys and manage browser sign-in. The management token keeps "
            "working for the CLI and CI; these commands are also the recovery path when a browser "
            "cannot sign in."
        ),
    )
    passkey_sub = _commands(passkey, "passkey_command")
    passkey_enroll = _command(passkey_sub, "enroll", "Print a one-time link that adds a passkey from a browser")
    passkey_enroll.add_argument("--name", default="", help="Name for the new passkey, for example 'MacBook Touch ID'")
    _add_control_arguments(passkey_enroll)
    _add_output_arguments(passkey_enroll)
    passkey_list = _command(passkey_sub, "list", "List registered passkeys")
    _add_control_arguments(passkey_list)
    _add_output_arguments(passkey_list)
    passkey_remove = _command(passkey_sub, "remove", "Remove a passkey and end the browser sessions it opened")
    passkey_remove.add_argument("id", help="Passkey ID from 'luma passkey list'")
    _add_control_arguments(passkey_remove)
    passkey_require = _command(passkey_sub, "require", "Require a passkey for dashboard sign-in, or allow the token again")
    passkey_require.add_argument("mode", choices=("on", "off"), help="on: browsers must use a passkey; off: the token may also sign in")
    _add_control_arguments(passkey_require)
    passkey_sessions = _command(passkey_sub, "sessions", "List browser sessions")
    _add_control_arguments(passkey_sessions)
    _add_output_arguments(passkey_sessions)
    passkey_sign_out = _command(passkey_sub, "sign-out", "End browser sessions (all of them unless --session is given)")
    passkey_sign_out.add_argument("--session", default="", help="Session ID from 'luma passkey sessions'")
    _add_control_arguments(passkey_sign_out)

    user = _command(
        sub, "user",
        description="Manage RBAC users, built-in roles (owner, admin, deployer, viewer), app scopes, and passkey invites.",
    )
    user_sub = _commands(user, "user_command")
    user_list = _command(user_sub, "list", "List RBAC users")
    _add_control_arguments(user_list)
    _add_output_arguments(user_list)
    user_create = _command(user_sub, "create", "Create a new RBAC user")
    user_create.add_argument("username", help="Unique lowercase username (e.g. alice)")
    user_create.add_argument("--role", required=True, choices=("owner", "admin", "deployer", "viewer"), help="Built-in RBAC role")
    user_create.add_argument("--display-name", default="", help="Display name shown in the Dashboard")
    user_create.add_argument("--email", default="", help="Optional contact email")
    user_create.add_argument("--scopes", default="*", help="Comma-separated app scope patterns (default: '*'; e.g. 'bidai-*')")
    _add_control_arguments(user_create)
    _add_output_arguments(user_create)
    user_invite = _command(user_sub, "invite", "Generate a one-time passkey invite link for a user")
    user_invite.add_argument("user", help="User ID (usr_...) or username")
    user_invite.add_argument("--name", default="", help="Suggested passkey label, for example 'Alice MacBook'")
    _add_control_arguments(user_invite)
    _add_output_arguments(user_invite)
    user_set_role = _command(user_sub, "set-role", "Change a user's RBAC role")
    user_set_role.add_argument("user", help="User ID (usr_...) or username")
    user_set_role.add_argument("role", choices=("owner", "admin", "deployer", "viewer"), help="New built-in RBAC role")
    _add_control_arguments(user_set_role)
    _add_output_arguments(user_set_role)
    user_set_scopes = _command(user_sub, "set-scopes", "Set a user's allowed application glob patterns")
    user_set_scopes.add_argument("user", help="User ID (usr_...) or username")
    user_set_scopes.add_argument("scopes", help="Comma-separated app scope patterns (e.g. 'bidai-*,tifenxia-*' or '*')")
    _add_control_arguments(user_set_scopes)
    _add_output_arguments(user_set_scopes)
    user_disable = _command(user_sub, "disable", "Disable a user and revoke their active sessions and tokens")
    user_disable.add_argument("user", help="User ID (usr_...) or username")
    _add_control_arguments(user_disable)
    _add_output_arguments(user_disable)
    user_enable = _command(user_sub, "enable", "Re-enable a disabled user")
    user_enable.add_argument("user", help="User ID (usr_...) or username")
    _add_control_arguments(user_enable)
    _add_output_arguments(user_enable)

    token = _command(
        sub, "token",
        description="Create, list, and revoke scoped RBAC API tokens (ltk_...). Plaintext tokens are shown once on creation.",
    )
    token_sub = _commands(token, "token_command")
    token_list = _command(token_sub, "list", "List API tokens visible to the signed-in principal")
    _add_control_arguments(token_list)
    _add_output_arguments(token_list)
    token_create = _command(token_sub, "create", "Create a new scoped API token")
    token_create.add_argument("name", help="Descriptive name for this token (e.g. ci-bidai-deploy)")
    token_create.add_argument("--role", default="", choices=("owner", "admin", "deployer", "viewer"), help="Role for this token (default: caller's or target user's role)")
    token_create.add_argument("--user", default="", help="Owner user ID or username (default: current user)")
    token_create.add_argument("--kind", default="user", choices=("user", "service"), help="Token kind: user (default) or service")
    token_create.add_argument("--scopes", default="", help="Comma-separated app scope patterns (default: inherit from user)")
    token_create.add_argument("--permissions", default="", help="Optional comma-separated subset of atomic permissions")
    token_create.add_argument("--expires-days", type=float, default=None, help="Optional expiry in days (omitted = never expires)")
    _add_control_arguments(token_create)
    _add_output_arguments(token_create)
    token_revoke = _command(token_sub, "revoke", "Revoke an API token immediately")
    token_revoke.add_argument("id", help="Token ID (tok_...) from 'luma token list'")
    _add_control_arguments(token_revoke)
    _add_output_arguments(token_revoke)

    manager = _command(sub, "manager", description="Repair the manager. Run these on the manager itself.")
    manager_sub = _commands(manager, "manager_command")
    _command(manager_sub, "egress", "Install or refresh the egress proxy (needs EGRESS_SUBSCRIPTION_URL)")
    manager_cloudflare = _command(manager_sub, "cloudflare", "Point the cluster config at a Cloudflare zone")
    manager_cloudflare.add_argument("--zone", required=True, help="Zone name, for example example.com")
    manager_ip = _command(manager_sub, "ip-change", "Recover Control after the manager's public IPv4 address changes")
    manager_ip.add_argument("--old", dest="old_ip", required=True, help="Previous public IPv4 address")
    manager_ip.add_argument("--new", dest="new_ip", required=True, help="New public IPv4 address")
    manager_ip.add_argument("--domain", required=True, help="Control hostname, without scheme")
    manager_ip.add_argument("--dry-run", action="store_true", help="Show the recovery plan without changing anything")


def _add_legacy_engine_argument(parser: argparse.ArgumentParser) -> None:
    # Hidden: workflow recipes recorded by older CLIs may carry --engine nomad.
    parser.add_argument("--engine", choices=("nomad",), help=argparse.SUPPRESS)


def _add_pagination_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--limit", type=int, default=50, help="Records per page, 1-100 (default: 50)")
    parser.add_argument("--cursor", default="", help="nextCursor from the previous page with the same filters")


def _add_history_arguments(parser: argparse.ArgumentParser, *, include_app: bool = False) -> None:
    _add_pagination_arguments(parser)
    if include_app:
        parser.add_argument("--app", default="", help="Only this application")
    parser.add_argument("--status", default="", help="Only this recorded status")
    parser.add_argument("--source", choices=("build", "cli", "dashboard"), default="", help="Only records from this source")
    parser.add_argument("--since", default="", help="Created at or after (Unix seconds or RFC 3339)")
    parser.add_argument("--until", default="", help="Created at or before (Unix seconds or RFC 3339)")


def _add_workflow_arguments(parser: argparse.ArgumentParser) -> None:
    group = parser.add_argument_group("workflow options")
    group.add_argument("--workflow-app", default="", help="Application whose workflow to check, when a repository has several")
    group.add_argument("--accept-workflow-change", action="store_true", help="Proceed after reviewing the reported workflow differences")
    group.add_argument("--workflow-note", default=None, help="Record why this workflow is used; never include secrets")


def _add_shell_arguments(parser: argparse.ArgumentParser, name_help: str) -> None:
    parser.add_argument("name", help=name_help)
    parser.add_argument("--transport", choices=("auto", "direct", "relay"), default="auto",
                        help="Prefer direct TLS with Control relay fallback, or require one route (default: auto)")
    parser.add_argument("--diagnose", action="store_true", help="Print selected socket addresses and Control WebSocket RTT to stderr")
    _add_control_arguments(parser)
    parser.epilog = "Requires a local TTY. Ctrl-] disconnects; Ctrl-C is sent to the remote shell. No SSH is used."


def _add_control_arguments(parser: argparse.ArgumentParser) -> None:
    group = parser.add_argument_group("connection options")
    group.add_argument("--control-context", help="Use this saved login without switching to it")
    group.add_argument("--control-url", help="Control URL to use instead of the current login")
    group.add_argument("--token", help="Management token for --control-url (or set LUMA_DEPLOY_TOKEN)")
    group.add_argument("--insecure", action="store_true", help="Skip TLS verification for Control")
    group.add_argument("--resolve-ip", help="Connect to this IP while keeping the Control hostname as Host")


def _add_output_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--format", choices=OUTPUT_FORMATS, default="text", help="Output format (default: text)")
    parser.add_argument("--quiet", action="store_true", help="Only print the final result or error")


def _add_update_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--install-ref", help="Git tag, branch or commit to install (default: the latest release)")
    parser.add_argument("--domain", help="Control domain, when it changed (default: the domain in Control state)")
    parser.add_argument(
        "--detach",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Run a manager update in the background and log progress locally",
    )
    # The manager refresh shares code with bootstrap; these are fixed for updates.
    parser.set_defaults(node=None, profile="single-node", http_port=None, https_port=None,
                        skip_egress=False, overwrite_control_state=False)
