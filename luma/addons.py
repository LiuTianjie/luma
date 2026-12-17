"""Declarative Luma Addon catalog, config validation, placement, and manifest rendering.

Official addons (``dashboard``, ``builder``, ``eye``, ``observe``) ship their
declarative ``luma.addon/v1`` specs in ``luma/assets/addons/*.yaml``. Operators
and third-party developers can extend the catalog with local drop-in YAML files
(``LUMA_ADDONS_DIR`` or ``/opt/luma/addons``) or Control-registered custom
manifests (``state["customAddons"]``) using the exact same contract.
"""
from __future__ import annotations

import copy
import os
import re
import secrets
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

import yaml

from .errors import LumaError

ADDON_API_VERSION = "luma.addon/v1"
ADDON_ID_RE = re.compile(r"^[a-z][a-z0-9-]{0,31}$")
RESERVED_ADDON_IDS = frozenset({"summary", "register"})
STACK_NAME_RE = re.compile(r"^[a-z][a-z0-9-]{0,62}$")
SERVICE_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}$")
VOLUME_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}$")
DOMAIN_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?$")
ENV_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,63}$")
_TEMPLATE_TOKEN_RE = re.compile(r"(?<!\$)\{([a-zA-Z][a-zA-Z0-9_]*)\}")

OFFICIAL_ORDER = ("dashboard", "builder", "eye", "observe")
RESERVED_STACK_NAMES = frozenset({"luma-control", "traefik", "egress"})
RESERVED_STACK_PREFIXES = ("traefik-node-", "luma-storage")
RESERVED_VOLUME_NAMES = frozenset({
    "eye-data",
    "clickhouse-data",
    "collector-data",
    "log-shipper-data",
    "victoria-data",
    "victorialogs-data",
    "tempo-data",
    "observe-extensions",
    "luma-build-data",
})
RESERVED_VOLUME_PREFIXES = (
    "traefik_",
    "traefik-node-",
    "luma-",
    "victoria-",
    "victorialogs-",
    "grafana-",
    "tempo-",
    "alertmanager-",
    "log-shipper",
)
_FORBIDDEN_CUSTOM_VOLUME_KEYS = frozenset({"local", "localPath", "localNode", "local_path", "local_node"})
VALID_EXPOSURES = frozenset({"cn-edge", "node-edge", "external-edge", "tailscale-relay", "cloudflare-tunnel", "none"})
VALID_ADDON_KINDS = frozenset({"compose", "static-bundle"})
VALID_AUTH_MODES = frozenset({"none", "control-sso", "forward-auth", "builtin"})
NON_OFFICIAL_AUTH_MODES = frozenset({"none", "control-sso"})
VALID_REGION_STRATEGIES = frozenset({"manager", "public-ingress", "any"})
VALID_NODE_STRATEGIES = frozenset({"manager", "public-ingress", "max-memory"})
VALID_RENDER_MODES = frozenset({"declarative", "compose-bundle"})
VALID_DERIVED_VARS = frozenset({"publicUrl", "controlUrl", "originSuffixes", "pushHostOrRegistryHost"})
DEFAULT_DROPIN_ADDONS_DIR = Path("/opt/luma/addons")
DISK_WARNING_THRESHOLD_PERCENT = 85.0


def is_reserved_stack_name(stack: str) -> bool:
    clean = str(stack or "").strip().lower()
    return clean in RESERVED_STACK_NAMES or any(clean.startswith(prefix) for prefix in RESERVED_STACK_PREFIXES)


def is_reserved_volume_name(volume_name: str) -> bool:
    clean = str(volume_name or "").strip().lower()
    return clean in RESERVED_VOLUME_NAMES or any(clean.startswith(prefix) for prefix in RESERVED_VOLUME_PREFIXES)


def addons_assets_dir() -> Path:
    return Path(__file__).resolve().parent / "assets" / "addons"


def validate_addon_id(addon_id: str) -> str:
    clean = str(addon_id or "").strip().lower()
    if not ADDON_ID_RE.fullmatch(clean):
        raise LumaError(f"invalid addon id: {addon_id!r}")
    return clean


def _validate_safe_relpath(raw: str, *, field_name: str, source: str, allow_dot: bool = False) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    if "\x00" in text or "\\" in text or text.startswith(("/", "~")):
        raise LumaError(f"invalid {field_name} in {source}: path traversal or absolute path not allowed ({raw!r})")
    p = Path(text)
    if p.is_absolute():
        raise LumaError(f"invalid {field_name} in {source}: absolute path not allowed ({raw!r})")
    parts = text.split("/")
    if any(part == ".." for part in parts):
        raise LumaError(f"invalid {field_name} in {source}: '..' path traversal not allowed ({raw!r})")
    if not allow_dot and (text == "." or any(part in {"", "."} for part in parts)):
        raise LumaError(f"invalid {field_name} in {source}: invalid relative path ({raw!r})")
    if allow_dot and text != "." and any(part == "" for part in parts):
        raise LumaError(f"invalid {field_name} in {source}: invalid relative path ({raw!r})")
    return text


def _validate_url_path(raw: str, *, field_name: str, source: str, default: str) -> str:
    text = str(raw or default).strip()
    if not text.startswith("/") or text.startswith("//") or ".." in text or any(ch.isspace() for ch in text):
        raise LumaError(f"invalid {field_name} in {source}: {raw!r}")
    return text


def _normalize_i18n_text(raw: Any) -> Dict[str, str]:
    if isinstance(raw, Mapping):
        return {
            "en": str(raw.get("en") or "").strip(),
            "zh": str(raw.get("zh") or "").strip(),
        }
    return {"en": "", "zh": ""}


def _normalize_placement(raw: Any, *, source: str) -> Dict[str, Any]:
    data = raw if isinstance(raw, Mapping) else {}
    sub_prefix = str(data.get("subdomainPrefix") or "").strip().lower()
    if sub_prefix and not ADDON_ID_RE.fullmatch(sub_prefix):
        raise LumaError(f"invalid placement.subdomainPrefix in {source}: {sub_prefix!r}")
    region_strategy = str(data.get("regionStrategy") or "any").strip().lower()
    if region_strategy not in VALID_REGION_STRATEGIES:
        raise LumaError(
            f"invalid placement.regionStrategy in {source}: {region_strategy!r} "
            f"(expected one of {', '.join(sorted(VALID_REGION_STRATEGIES))})"
        )
    node_strategy = str(data.get("nodeStrategy") or "max-memory").strip().lower()
    if node_strategy not in VALID_NODE_STRATEGIES:
        raise LumaError(
            f"invalid placement.nodeStrategy in {source}: {node_strategy!r} "
            f"(expected one of {', '.join(sorted(VALID_NODE_STRATEGIES))})"
        )
    raw_by_preset = data.get("byPreset") if isinstance(data.get("byPreset"), Mapping) else {}
    by_preset: Dict[str, Dict[str, str]] = {}
    for pid, pval in raw_by_preset.items():
        if not isinstance(pval, Mapping):
            continue
        entry: Dict[str, str] = {}
        if pval.get("regionStrategy") not in (None, ""):
            rs = str(pval["regionStrategy"]).strip().lower()
            if rs not in VALID_REGION_STRATEGIES:
                raise LumaError(f"invalid placement.byPreset.{pid}.regionStrategy in {source}: {rs!r}")
            entry["regionStrategy"] = rs
        if pval.get("nodeStrategy") not in (None, ""):
            ns = str(pval["nodeStrategy"]).strip().lower()
            if ns not in VALID_NODE_STRATEGIES:
                raise LumaError(f"invalid placement.byPreset.{pid}.nodeStrategy in {source}: {ns!r}")
            entry["nodeStrategy"] = ns
        if entry:
            by_preset[str(pid).strip()] = entry
    return {
        "subdomainPrefix": sub_prefix,
        "regionStrategy": region_strategy,
        "nodeStrategy": node_strategy,
        "pinReason": _normalize_i18n_text(data.get("pinReason")),
        "byPreset": by_preset,
    }


def _validate_source_build_block(block: Any, *, field_name: str, source: str) -> Dict[str, str]:
    if not isinstance(block, Mapping):
        raise LumaError(f"invalid {field_name} in {source}: expected mapping")
    ctx = _validate_safe_relpath(
        str(block.get("context") or "."),
        field_name=f"{field_name}.context",
        source=source,
        allow_dot=True,
    )
    dockerfile = _validate_safe_relpath(
        str(block.get("dockerfile") or "Dockerfile"),
        field_name=f"{field_name}.dockerfile",
        source=source,
        allow_dot=False,
    )
    return {"context": ctx, "dockerfile": dockerfile}


def _validate_custom_volume_declaration(
    vol_name: Any,
    vol_cfg: Any,
    *,
    field_prefix: str,
    source: str,
) -> str:
    clean_vol = str(vol_name or "").strip()
    if not VOLUME_NAME_RE.fullmatch(clean_vol) or ".." in clean_vol:
        raise LumaError(f"invalid volume name {vol_name!r} in {field_prefix} ({source})")
    if is_reserved_volume_name(clean_vol):
        raise LumaError(f"reserved volume name {clean_vol!r} is not allowed for custom addons ({field_prefix} in {source})")
    if isinstance(vol_cfg, Mapping):
        for forbidden_key in _FORBIDDEN_CUSTOM_VOLUME_KEYS:
            if forbidden_key in vol_cfg and vol_cfg.get(forbidden_key) not in (None, False, "", {}):
                raise LumaError(
                    f"custom addon volume {clean_vol!r} cannot configure host local storage ({forbidden_key!r}) in {source}"
                )
        if vol_cfg.get("external"):
            raise LumaError(f"custom addon volume {clean_vol!r} cannot attach to external volumes in {source}")
    return clean_vol


def _validate_custom_service_spec(
    svc_cfg: Mapping[str, Any],
    *,
    declared_volumes: set[str],
    field_prefix: str,
    source: str,
) -> None:
    raw_net_mode = svc_cfg.get("network_mode")
    if raw_net_mode is not None:
        net_mode = str(raw_net_mode).strip().lower()
        if net_mode and net_mode != "bridge":
            raise LumaError(
                f"custom addon service {field_prefix} cannot use network_mode={net_mode!r} in {source}"
            )
    raw_volumes = svc_cfg.get("volumes")
    if raw_volumes is None:
        return
    if not isinstance(raw_volumes, list):
        raise LumaError(f"invalid volumes list on {field_prefix} in {source}")
    for entry in raw_volumes:
        if isinstance(entry, Mapping):
            vtype = str(entry.get("type") or "").strip().lower()
            src = str(entry.get("source") or "").strip()
            if vtype == "bind":
                raise LumaError(f"host bind mounts are not allowed for custom addons ({field_prefix} in {source})")
            if vtype and vtype != "volume":
                raise LumaError(
                    f"unsupported mount type {vtype!r} for custom addons ({field_prefix} in {source})"
                )
            if not src:
                continue
            if (
                src.startswith(("/", ".", "~"))
                or "/" in src
                or "\\" in src
                or ".." in src
                or "$" in src
                or "{" in src
            ):
                raise LumaError(
                    f"host bind mounts are not allowed for custom addons ({field_prefix} in {source}: {src!r})"
                )
            if not VOLUME_NAME_RE.fullmatch(src):
                raise LumaError(f"invalid volume name {src!r} on {field_prefix} in {source}")
            if is_reserved_volume_name(src):
                raise LumaError(
                    f"reserved volume name {src!r} is not allowed for custom addons ({field_prefix} in {source})"
                )
            if src not in declared_volumes:
                raise LumaError(
                    f"undeclared volume {src!r} on {field_prefix} must be declared in the addon's own volumes ({source})"
                )
        elif isinstance(entry, str):
            raw_str = entry.strip()
            if not raw_str:
                continue
            parts = raw_str.split(":")
            if len(parts) == 1:
                continue
            src = parts[0].strip()
            if not src:
                raise LumaError(f"invalid volume spec {entry!r} on {field_prefix} in {source}")
            if (
                src.startswith(("/", ".", "~"))
                or "/" in src
                or "\\" in src
                or ".." in src
                or "$" in src
                or "{" in src
            ):
                raise LumaError(
                    f"host bind mounts are not allowed for custom addons ({field_prefix} in {source}: {entry!r})"
                )
            if not VOLUME_NAME_RE.fullmatch(src):
                raise LumaError(f"invalid volume name {src!r} on {field_prefix} in {source}")
            if is_reserved_volume_name(src):
                raise LumaError(
                    f"reserved volume name {src!r} is not allowed for custom addons ({field_prefix} in {source})"
                )
            if src not in declared_volumes:
                raise LumaError(
                    f"undeclared volume {src!r} on {field_prefix} must be declared in the addon's own volumes ({source})"
                )
        else:
            raise LumaError(f"invalid volume mount entry on {field_prefix} in {source}")


def _normalize_render_spec(
    raw: Any,
    *,
    kind: str,
    source: str,
    spec_source: str,
    require_render: bool,
) -> Dict[str, Any]:
    if raw is None or raw == {}:
        if require_render and kind == "compose":
            raise LumaError(
                f"invalid addon spec in {source}: compose addons must declare a 'render' block "
                "(mode: 'declarative' or 'compose-bundle')"
            )
        return {}
    if not isinstance(raw, Mapping):
        raise LumaError(f"invalid render spec in {source}: expected a YAML mapping")
    mode = str(raw.get("mode") or "").strip().lower()
    if mode not in VALID_RENDER_MODES:
        raise LumaError(
            f"unsupported render.mode in {source}: {mode!r} "
            f"(expected one of {', '.join(sorted(VALID_RENDER_MODES))})"
        )

    if mode == "declarative":
        compose_filename = str(raw.get("composeFilename") or "docker-compose.yml").strip()
        if "/" in compose_filename or "\\" in compose_filename or ".." in compose_filename or not compose_filename:
            raise LumaError(f"invalid render.composeFilename in {source}: {compose_filename!r}")
        raw_req_cfg = raw.get("requiredConfig") if isinstance(raw.get("requiredConfig"), list) else []
        required_config = [str(k).strip() for k in raw_req_cfg if str(k or "").strip()]

        raw_derived = raw.get("derivedVars") if isinstance(raw.get("derivedVars"), Mapping) else {}
        derived_vars: Dict[str, str] = {}
        for var_name, kind_name in raw_derived.items():
            vn = str(var_name or "").strip()
            kn = str(kind_name or "").strip()
            if not vn:
                continue
            if kn not in VALID_DERIVED_VARS:
                raise LumaError(
                    f"invalid render.derivedVars.{vn} in {source}: {kn!r} "
                    f"(expected one of {', '.join(sorted(VALID_DERIVED_VARS))})"
                )
            derived_vars[vn] = kn

        raw_volumes = raw.get("volumes") if isinstance(raw.get("volumes"), Mapping) else {}
        volumes: Dict[str, Dict[str, Any]] = {}
        for vol_name, vol_cfg in raw_volumes.items():
            clean_vol = str(vol_name or "").strip()
            if not VOLUME_NAME_RE.fullmatch(clean_vol):
                raise LumaError(f"invalid render.volumes name in {source}: {vol_name!r}")
            if spec_source == "custom":
                _validate_custom_volume_declaration(
                    clean_vol,
                    vol_cfg,
                    field_prefix="render.volumes",
                    source=source,
                )
            volumes[clean_vol] = copy.deepcopy(dict(vol_cfg)) if isinstance(vol_cfg, Mapping) else {"initialize": "empty"}

        raw_services = raw.get("services")
        if not isinstance(raw_services, Mapping) or not raw_services:
            raise LumaError(f"invalid render.services in {source}: declarative mode requires at least one service")
        declared_volumes = set(volumes.keys())
        services: Dict[str, Dict[str, Any]] = {}
        for svc_name, svc_cfg in raw_services.items():
            clean_svc = str(svc_name or "").strip()
            if not SERVICE_NAME_RE.fullmatch(clean_svc):
                raise LumaError(f"invalid render.services name in {source}: {svc_name!r}")
            if not isinstance(svc_cfg, Mapping):
                raise LumaError(f"invalid render.services.{clean_svc} in {source}: expected mapping")
            normalized_svc = copy.deepcopy(dict(svc_cfg))
            if spec_source == "custom":
                _validate_custom_service_spec(
                    normalized_svc,
                    declared_volumes=declared_volumes,
                    field_prefix=f"render.services.{clean_svc}",
                    source=source,
                )
            if "sourceBuild" in normalized_svc and normalized_svc["sourceBuild"] is not None:
                normalized_svc["sourceBuild"] = _validate_source_build_block(
                    normalized_svc["sourceBuild"],
                    field_name=f"render.services.{clean_svc}.sourceBuild",
                    source=source,
                )
            if "presetOverrides" in normalized_svc and normalized_svc["presetOverrides"] is not None:
                if not isinstance(normalized_svc["presetOverrides"], Mapping):
                    raise LumaError(f"invalid render.services.{clean_svc}.presetOverrides in {source}")
                for pid, pov in normalized_svc["presetOverrides"].items():
                    if not isinstance(pov, Mapping):
                        raise LumaError(f"invalid presetOverride {pid!r} on service {clean_svc!r} in {source}")
                    if spec_source == "custom":
                        _validate_custom_service_spec(
                            pov,
                            declared_volumes=declared_volumes,
                            field_prefix=f"render.services.{clean_svc}.presetOverrides.{pid}",
                            source=source,
                        )
                    if "sourceBuild" in pov and pov["sourceBuild"] is not None:
                        pov["sourceBuild"] = _validate_source_build_block(
                            pov["sourceBuild"],
                            field_name=f"render.services.{clean_svc}.presetOverrides.{pid}.sourceBuild",
                            source=source,
                        )
            services[clean_svc] = normalized_svc

        return {
            "mode": "declarative",
            "composeFilename": compose_filename,
            "requiredConfig": required_config,
            "derivedVars": derived_vars,
            "volumes": volumes,
            "services": services,
        }

    # mode == "compose-bundle"
    bundle_dir_raw = str(raw.get("bundleDir") or "").strip()
    bundle_dir = ""
    if bundle_dir_raw:
        if spec_source == "custom":
            raise LumaError(
                f"invalid render.bundleDir in {source}: custom registered addons must provide inline "
                "'sidecarYaml' and 'composeYaml' rather than referencing server filesystem paths"
            )
        bundle_dir = _validate_safe_relpath(
            bundle_dir_raw,
            field_name="render.bundleDir",
            source=source,
            allow_dot=False,
        )
    sidecar_yaml = str(raw.get("sidecarYaml") or "")
    compose_yaml = str(raw.get("composeYaml") or "")
    if not bundle_dir and not (sidecar_yaml.strip() and compose_yaml.strip()):
        raise LumaError(
            f"invalid compose-bundle render spec in {source}: "
            "must provide both 'sidecarYaml' and 'composeYaml' (or 'bundleDir' for built-in specs)"
        )
    parsed_sc: Optional[Dict[str, Any]] = None
    parsed_cp: Optional[Dict[str, Any]] = None
    if sidecar_yaml.strip():
        try:
            loaded_sc = yaml.safe_load(sidecar_yaml)
        except yaml.YAMLError as exc:
            raise LumaError(f"invalid render.sidecarYaml in {source}: {exc}") from exc
        if not isinstance(loaded_sc, dict):
            raise LumaError(f"invalid render.sidecarYaml in {source}: expected YAML mapping")
        parsed_sc = loaded_sc
    if compose_yaml.strip():
        try:
            loaded_cp = yaml.safe_load(compose_yaml)
        except yaml.YAMLError as exc:
            raise LumaError(f"invalid render.composeYaml in {source}: {exc}") from exc
        if not isinstance(loaded_cp, dict) or not isinstance(loaded_cp.get("services"), dict):
            raise LumaError(f"invalid render.composeYaml in {source}: expected YAML mapping with 'services'")
        parsed_cp = loaded_cp

    if spec_source == "custom":
        if parsed_sc is not None and parsed_sc.get("volumes") is not None:
            sc_vols = parsed_sc.get("volumes")
            if not isinstance(sc_vols, Mapping):
                raise LumaError(f"invalid volumes block in render.sidecarYaml ({source})")
            for vol_name, vol_cfg in sc_vols.items():
                _validate_custom_volume_declaration(
                    vol_name,
                    vol_cfg,
                    field_prefix="render.sidecarYaml.volumes",
                    source=source,
                )
        declared_cp_volumes: set[str] = set()
        if parsed_cp is not None:
            cp_vols = parsed_cp.get("volumes")
            if cp_vols is not None:
                if not isinstance(cp_vols, Mapping):
                    raise LumaError(f"invalid volumes block in render.composeYaml ({source})")
                for vol_name, vol_cfg in cp_vols.items():
                    clean_vol = _validate_custom_volume_declaration(
                        vol_name,
                        vol_cfg,
                        field_prefix="render.composeYaml.volumes",
                        source=source,
                    )
                    declared_cp_volumes.add(clean_vol)
            for svc_name, svc_cfg in parsed_cp["services"].items():
                if not isinstance(svc_cfg, Mapping):
                    raise LumaError(
                        f"invalid render.composeYaml.services.{svc_name} in {source}: expected mapping"
                    )
                _validate_custom_service_spec(
                    svc_cfg,
                    declared_volumes=declared_cp_volumes,
                    field_prefix=f"render.composeYaml.services.{svc_name}",
                    source=source,
                )

    raw_bindings = raw.get("secretBindings") if isinstance(raw.get("secretBindings"), Mapping) else {}
    secret_bindings: Dict[str, List[str]] = {}
    for svc_name, env_list in raw_bindings.items():
        clean_svc = str(svc_name or "").strip()
        if not SERVICE_NAME_RE.fullmatch(clean_svc):
            raise LumaError(f"invalid render.secretBindings service in {source}: {svc_name!r}")
        if not isinstance(env_list, list):
            raise LumaError(f"invalid render.secretBindings.{clean_svc} in {source}: expected list")
        envs: List[str] = []
        for env_name in env_list:
            clean_env = str(env_name or "").strip()
            if not ENV_NAME_RE.fullmatch(clean_env):
                raise LumaError(f"invalid secret binding env name in {source}: {env_name!r}")
            envs.append(clean_env)
        secret_bindings[clean_svc] = envs

    return {
        "mode": "compose-bundle",
        "bundleDir": bundle_dir,
        "sidecarYaml": sidecar_yaml,
        "composeYaml": compose_yaml,
        "pinImages": bool(raw.get("pinImages", True)),
        "applyPrimaryPlacement": bool(raw.get("applyPrimaryPlacement", False)),
        "secretBindings": secret_bindings,
    }


def _normalize_spec(
    raw: Any,
    *,
    source: str = "<addon>",
    spec_source: str = "official",
    require_render: bool = False,
) -> Dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise LumaError(f"invalid addon spec in {source}: expected a YAML mapping")
    api_version = str(raw.get("apiVersion") or "").strip()
    if api_version != ADDON_API_VERSION:
        raise LumaError(f"unsupported addon apiVersion in {source}: {api_version!r} (expected {ADDON_API_VERSION})")
    addon_id = validate_addon_id(str(raw.get("id") or ""))
    if addon_id in RESERVED_ADDON_IDS:
        raise LumaError(f"reserved addon id in {source}: {addon_id!r}")
    name = str(raw.get("name") or addon_id).strip()
    stack = str(raw.get("stack") or f"luma-{addon_id}").strip()
    if not STACK_NAME_RE.fullmatch(stack):
        raise LumaError(f"invalid stack name in {source}: {stack!r}")
    if spec_source != "official":
        if is_reserved_stack_name(stack):
            raise LumaError(f"reserved stack name in {source}: {stack!r}")
        if stack in official_addon_stacks():
            raise LumaError(f"stack name {stack!r} in {source} conflicts with an official addon stack")
    primary_service = str(raw.get("primaryService") or addon_id).strip()
    if not SERVICE_NAME_RE.fullmatch(primary_service):
        raise LumaError(f"invalid primaryService in {source}: {primary_service!r}")
    source_dir = _validate_safe_relpath(
        str(raw.get("sourceDir") or ""),
        field_name="sourceDir",
        source=source,
        allow_dot=False,
    )

    auth = raw.get("auth") if isinstance(raw.get("auth"), Mapping) else {}
    auth_mode = str(auth.get("mode") or "none").strip()
    if auth_mode not in VALID_AUTH_MODES:
        raise LumaError(f"unsupported auth.mode in {source}: {auth_mode!r}")
    if spec_source != "official" and auth_mode not in NON_OFFICIAL_AUTH_MODES:
        raise LumaError(
            f"unsupported auth.mode in {source}: non-official addons may only use 'control-sso' or 'none' (got {auth_mode!r})"
        )
    callback_path = _validate_url_path(
        str(auth.get("callbackPath") or "/auth/callback"),
        field_name="auth.callbackPath",
        source=source,
        default="/auth/callback",
    )
    console_path = _validate_url_path(
        str(auth.get("consolePath") or "/"),
        field_name="auth.consolePath",
        source=source,
        default="/",
    )
    url_override_env = str(auth.get("urlOverrideEnv") or "").strip()
    if url_override_env and not ENV_NAME_RE.fullmatch(url_override_env):
        raise LumaError(f"invalid auth.urlOverrideEnv in {source}: {url_override_env!r}")
    if spec_source != "official" and url_override_env:
        raise LumaError(f"auth.urlOverrideEnv is restricted to official addons in {source}")
    needs_control_deploy_token = bool(auth.get("needsControlDeployToken", False))
    if spec_source != "official" and needs_control_deploy_token:
        raise LumaError(f"auth.needsControlDeployToken is restricted to official addons in {source}")

    ui = raw.get("ui") if isinstance(raw.get("ui"), Mapping) else {}
    presets = raw.get("presets") if isinstance(raw.get("presets"), list) else []
    schema = raw.get("configSchema") if isinstance(raw.get("configSchema"), list) else []
    auto_secrets = raw.get("autoSecrets") if isinstance(raw.get("autoSecrets"), list) else []
    raw_caps = raw.get("uiCapabilities") if isinstance(raw.get("uiCapabilities"), list) else []
    ui_capabilities = [str(c).strip() for c in raw_caps if str(c or "").strip()]
    raw_defaults = raw.get("defaultImages") if isinstance(raw.get("defaultImages"), Mapping) else {}
    default_images = {
        str(k).strip(): str(v).strip()
        for k, v in raw_defaults.items()
        if str(k or "").strip() and str(v or "").strip()
    }
    raw_req = raw.get("requirements") if isinstance(raw.get("requirements"), Mapping) else {}
    raw_by_preset = raw_req.get("byPreset") if isinstance(raw_req.get("byPreset"), Mapping) else {}
    by_preset: Dict[str, Dict[str, int]] = {}
    for pid, pval in raw_by_preset.items():
        if isinstance(pval, Mapping):
            entry: Dict[str, int] = {}
            for metric in ("minMemoryMb", "recommendedMemoryMb", "minCpu"):
                if pval.get(metric) not in (None, ""):
                    entry[metric] = int(pval[metric])
            if entry:
                by_preset[str(pid).strip()] = entry
    has_required_node = any(
        isinstance(f, Mapping) and str(f.get("key") or "") == "node" and bool(f.get("required"))
        for f in schema
    )
    requirements = {
        "minMemoryMb": int(raw_req.get("minMemoryMb") or 0),
        "recommendedMemoryMb": int(raw_req.get("recommendedMemoryMb") or 0),
        "minCpu": int(raw_req.get("minCpu") or 0),
        "stateful": bool(raw_req.get("stateful", False)),
        "pinPolicy": str(raw_req.get("pinPolicy") or ("required" if has_required_node else "optional")).strip(),
        "note": _normalize_i18n_text(raw_req.get("note")),
        "byPreset": by_preset,
    }
    raw_bundle = raw.get("bundle") if isinstance(raw.get("bundle"), Mapping) else {}
    bundle_default_url = str(raw_bundle.get("defaultUrl") or "").strip()
    bundle_manifest_url = str(raw_bundle.get("manifestUrl") or "").strip()
    for url_field, url_val in (("bundle.defaultUrl", bundle_default_url), ("bundle.manifestUrl", bundle_manifest_url)):
        if url_val and not url_val.startswith(("https://", "http://")):
            raise LumaError(f"invalid {url_field} in {source}: must be http:// or https://")

    kind = str(raw.get("kind") or "compose").strip().lower()
    if kind not in VALID_ADDON_KINDS:
        raise LumaError(f"unsupported addon kind in {source}: {kind!r}")
    if spec_source != "official" and kind != "compose":
        raise LumaError(
            f"unsupported addon kind in {source}: non-official addons must use kind 'compose' (got {kind!r})"
        )

    placement = _normalize_placement(raw.get("placement"), source=source)

    raw_sb = raw.get("sourceBuild") if isinstance(raw.get("sourceBuild"), Mapping) else {}
    source_build = {
        "useSourceCompose": bool(raw_sb.get("useSourceCompose", False)),
    }

    raw_int = raw.get("integrations") if isinstance(raw.get("integrations"), Mapping) else {}
    raw_cred_reuse = raw_int.get("credentialReuse")
    cred_reuse = [
        str(item).strip().lower()
        for item in (raw_cred_reuse if isinstance(raw_cred_reuse, list) else [])
        if str(item or "").strip()
    ]
    if spec_source != "official" and (cred_reuse or (raw_cred_reuse not in (None, [], ""))):
        raise LumaError(f"integrations.credentialReuse is restricted to official addons in {source}")
    integrations: Dict[str, Any] = {
        "credentialReuse": cred_reuse,
    }
    if raw_int.get("mirrorConfigEnvToSecrets"):
        integrations["mirrorConfigEnvToSecrets"] = True
    raw_post_check = raw_int.get("postInstallCheck")
    if isinstance(raw_post_check, Mapping) and str(raw_post_check.get("endpoint") or "").strip():
        ep = str(raw_post_check["endpoint"]).strip()
        if not ep.startswith("/v1/") or ".." in ep or any(ch.isspace() for ch in ep):
            raise LumaError(f"invalid integrations.postInstallCheck.endpoint in {source}: {ep!r}")
        integrations["postInstallCheck"] = {
            "endpoint": ep,
            "itemsKey": str(raw_post_check.get("itemsKey") or "items").strip(),
            "nextSteps": [str(step) for step in (raw_post_check.get("nextSteps") or []) if str(step or "").strip()],
        }

    raw_cap_meta = raw.get("capabilityMeta") if isinstance(raw.get("capabilityMeta"), Mapping) else {}
    capability_meta: Dict[str, Dict[str, str]] = {}
    for cap_key, cap_val in raw_cap_meta.items():
        ck = str(cap_key or "").strip()
        if ck and isinstance(cap_val, Mapping):
            capability_meta[ck] = _normalize_i18n_text(cap_val)

    render_spec = _normalize_render_spec(
        raw.get("render"),
        kind=kind,
        source=source,
        spec_source=spec_source,
        require_render=require_render,
    )

    normalized_presets: List[Dict[str, Any]] = []
    for p in presets:
        if isinstance(p, Mapping) and p.get("id"):
            pdict = copy.deepcopy(dict(p))
            if "inferWhen" in pdict and pdict["inferWhen"] is not None:
                if not isinstance(pdict["inferWhen"], Mapping):
                    raise LumaError(f"invalid preset.inferWhen in {source}: expected mapping")
                pdict["inferWhen"] = {str(k): str(v) for k, v in pdict["inferWhen"].items() if str(k or "").strip()}
            normalized_presets.append(pdict)

    return {
        "apiVersion": ADDON_API_VERSION,
        "id": addon_id,
        "name": name,
        "kind": kind,
        "source": spec_source,
        "required": bool(raw.get("required", False)) if spec_source == "official" else False,
        "category": str(raw.get("category") or "utility").strip(),
        "stack": stack,
        "primaryService": primary_service,
        "sourceDir": source_dir,
        "defaultImage": str(raw.get("defaultImage") or "").strip(),
        "defaultImages": default_images,
        "bundle": {
            "defaultUrl": bundle_default_url,
            "manifestUrl": bundle_manifest_url,
        },
        "uiCapabilities": ui_capabilities,
        "capabilityMeta": capability_meta,
        "requirements": requirements,
        "placement": placement,
        "sourceBuild": source_build,
        "integrations": integrations,
        "render": render_spec,
        "description": _normalize_i18n_text(raw.get("description")),
        "auth": {
            "mode": auth_mode,
            "callbackPath": callback_path,
            "consolePath": console_path,
            "cliAuth": str(auth.get("cliAuth") or "none").strip(),
            "controlUrlEnv": str(auth.get("controlUrlEnv") or "").strip(),
            "publicUrlEnv": str(auth.get("publicUrlEnv") or "").strip(),
            "urlOverrideEnv": url_override_env,
            "needsControlDeployToken": needs_control_deploy_token,
        },
        "ui": {
            "icon": str(ui.get("icon") or addon_id).strip(),
            "openMode": str(ui.get("openMode") or "external").strip(),
            "dashboardPath": str(ui.get("dashboardPath") or "").strip(),
            "healthPath": str(ui.get("healthPath") or "/healthz").strip(),
        },
        "presets": normalized_presets,
        "configSchema": [copy.deepcopy(dict(f)) for f in schema if isinstance(f, Mapping) and f.get("key")],
        "autoSecrets": [copy.deepcopy(dict(s)) for s in auto_secrets if isinstance(s, Mapping) and s.get("name")],
    }


def parse_addon_spec_dict(
    raw: Any,
    *,
    source: str = "<custom>",
    spec_source: str = "custom",
    require_render: bool = True,
) -> Dict[str, Any]:
    """Strictly validate a parsed ``luma.addon/v1`` mapping."""
    return _normalize_spec(raw, source=source, spec_source=spec_source, require_render=require_render)


def parse_addon_spec_yaml(
    text: str,
    *,
    source: str = "<custom>",
    spec_source: str = "custom",
    require_render: bool = True,
) -> Dict[str, Any]:
    """Parse and strictly validate a ``luma.addon/v1`` YAML manifest string."""
    if not isinstance(text, str) or not text.strip():
        raise LumaError(f"empty addon manifest in {source}")
    try:
        loaded = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise LumaError(f"failed to parse addon spec {source}: {exc}") from exc
    return _normalize_spec(loaded, source=source, spec_source=spec_source, require_render=require_render)


def load_addon_spec(path: Path, *, spec_source: str = "official") -> Dict[str, Any]:
    target = Path(path).expanduser()
    if not target.is_file():
        raise LumaError(f"addon spec file not found: {target}")
    try:
        loaded = yaml.safe_load(target.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise LumaError(f"failed to parse addon spec {target}: {exc}") from exc
    return _normalize_spec(loaded, source=str(target), spec_source=spec_source, require_render=False)


def official_addon_ids() -> frozenset[str]:
    directory = addons_assets_dir()
    ids: set[str] = set()
    if directory.is_dir():
        for path in sorted(directory.glob("*.yaml")):
            spec = load_addon_spec(path, spec_source="official")
            ids.add(spec["id"])
    return frozenset(ids)


def official_addon_stacks() -> frozenset[str]:
    directory = addons_assets_dir()
    stacks: set[str] = set()
    if directory.is_dir():
        for path in sorted(directory.glob("*.yaml")):
            spec = load_addon_spec(path, spec_source="official")
            stacks.add(spec["stack"])
    return frozenset(stacks)


def _resolve_dropin_dir(extra_dir: Optional[Path | str]) -> Optional[Path]:
    if extra_dir is not None:
        text = str(extra_dir).strip()
        return Path(text).expanduser() if text else None
    env_dir = str(os.environ.get("LUMA_ADDONS_DIR") or "").strip()
    if env_dir:
        return Path(env_dir).expanduser()
    return DEFAULT_DROPIN_ADDONS_DIR


def load_addon_catalog(
    custom_specs: Optional[Mapping[str, Any] | Iterable[Mapping[str, Any]]] = None,
    extra_dir: Optional[Path | str] = None,
) -> Dict[str, Dict[str, Any]]:
    """Load official built-in specs, local drop-in YAML specs, and Control-registered custom specs.

    Local drop-in and Control-registered custom specs can never overwrite official addon IDs
    or collide with reserved/existing stacks.
    """
    directory = addons_assets_dir()
    official: Dict[str, Dict[str, Any]] = {}
    if directory.is_dir():
        for path in sorted(directory.glob("*.yaml")):
            spec = load_addon_spec(path, spec_source="official")
            official[spec["id"]] = spec
    official_ids = frozenset(official.keys())
    official_stacks = frozenset(spec["stack"] for spec in official.values())
    stack_owners: Dict[str, str] = {spec["stack"]: spec["id"] for spec in official.values()}

    extras: Dict[str, Dict[str, Any]] = {}

    dropin_dir = _resolve_dropin_dir(extra_dir)
    if dropin_dir is not None and dropin_dir.is_dir():
        seen_paths = sorted(
            {p.resolve() for p in [*dropin_dir.glob("*.yaml"), *dropin_dir.glob("*.yml")] if p.is_file()}
        )
        for path in seen_paths:
            try:
                spec = load_addon_spec(path, spec_source="local")
            except LumaError:
                continue
            if (
                spec["id"] in official_ids
                or spec["stack"] in official_stacks
                or is_reserved_stack_name(spec["stack"])
            ):
                continue
            owner = stack_owners.get(spec["stack"])
            if owner is not None and owner != spec["id"]:
                continue
            if spec["id"] in extras:
                old_stack = extras[spec["id"]]["stack"]
                if stack_owners.get(old_stack) == spec["id"]:
                    stack_owners.pop(old_stack, None)
            extras[spec["id"]] = spec
            stack_owners[spec["stack"]] = spec["id"]

    if custom_specs:
        entries: List[Tuple[str, Any]] = []
        if isinstance(custom_specs, Mapping):
            entries = [(str(k), v) for k, v in sorted(custom_specs.items())]
        else:
            entries = [(str(i), item) for i, item in enumerate(custom_specs)]
        for key, raw_item in entries:
            try:
                if isinstance(raw_item, str):
                    spec = parse_addon_spec_yaml(
                        raw_item,
                        source=f"custom:{key}",
                        spec_source="custom",
                        require_render=False,
                    )
                elif isinstance(raw_item, Mapping):
                    spec = _normalize_spec(
                        raw_item,
                        source=f"custom:{key}",
                        spec_source="custom",
                        require_render=False,
                    )
                else:
                    continue
            except LumaError:
                continue
            if (
                spec["id"] in official_ids
                or spec["stack"] in official_stacks
                or is_reserved_stack_name(spec["stack"])
            ):
                continue
            owner = stack_owners.get(spec["stack"])
            if owner is not None and owner != spec["id"]:
                continue
            if spec["id"] in extras and extras[spec["id"]].get("source") == "local":
                continue
            if spec["id"] in extras:
                old_stack = extras[spec["id"]]["stack"]
                if stack_owners.get(old_stack) == spec["id"]:
                    stack_owners.pop(old_stack, None)
            extras[spec["id"]] = spec
            stack_owners[spec["stack"]] = spec["id"]

    ordered: Dict[str, Dict[str, Any]] = {}
    remaining_official = dict(official)
    for addon_id in OFFICIAL_ORDER:
        if addon_id in remaining_official:
            ordered[addon_id] = remaining_official.pop(addon_id)
    for addon_id in sorted(remaining_official):
        ordered[addon_id] = remaining_official[addon_id]
    for addon_id in sorted(extras):
        ordered[addon_id] = extras[addon_id]
    return ordered


def get_addon_spec(
    addon_id: str,
    *,
    custom_specs: Optional[Mapping[str, Any]] = None,
    extra_dir: Optional[Path | str] = None,
) -> Dict[str, Any]:
    clean = validate_addon_id(addon_id)
    catalog = load_addon_catalog(custom_specs=custom_specs, extra_dir=extra_dir)
    if clean not in catalog:
        available = ", ".join(catalog.keys()) or "(none)"
        raise LumaError(f"unknown addon {clean!r}; available addons: {available}")
    return catalog[clean]


def default_preset_id(spec: Mapping[str, Any]) -> str:
    presets = spec.get("presets") or []
    if presets and isinstance(presets[0], Mapping):
        return str(presets[0].get("id") or "default")
    return "default"


def get_preset(spec: Mapping[str, Any], preset_id: str = "") -> Dict[str, Any]:
    presets = [p for p in (spec.get("presets") or []) if isinstance(p, Mapping)]
    if not presets:
        return {"id": preset_id or "default"}
    wanted = str(preset_id or "").strip() or str(presets[0].get("id") or "default")
    for preset in presets:
        if str(preset.get("id") or "") == wanted:
            return dict(preset)
    valid = ", ".join(str(p.get("id")) for p in presets)
    raise LumaError(f"unknown preset {wanted!r} for addon {spec.get('id')}; valid presets: {valid}")


def infer_preset_from_values(spec: Mapping[str, Any], values: Mapping[str, Any]) -> str:
    """Return the first preset ID whose declarative ``inferWhen`` matches ``values`` (or ``""``)."""
    for preset in spec.get("presets") or []:
        if not isinstance(preset, Mapping):
            continue
        infer_when = preset.get("inferWhen")
        if isinstance(infer_when, Mapping) and infer_when:
            if all(str(values.get(str(k)) or "").strip() == str(v).strip() for k, v in infer_when.items()):
                pid = str(preset.get("id") or "").strip()
                if pid:
                    return pid
    return ""


def default_config_for_preset(spec: Mapping[str, Any], preset_id: str = "") -> Dict[str, Any]:
    preset = get_preset(spec, preset_id)
    defaults: Dict[str, Any] = {}
    for field in spec.get("configSchema") or []:
        if not isinstance(field, Mapping) or field.get("type") == "secret":
            continue
        key = str(field["key"])
        if "default" in field:
            defaults[key] = field["default"]
    if "defaultRegion" in preset and "region" in defaults:
        defaults["region"] = preset["defaultRegion"]
    if "defaultExposure" in preset and "exposure" in defaults:
        defaults["exposure"] = preset["defaultExposure"]
    if "defaultNode" in preset and "node" in defaults:
        defaults["node"] = preset["defaultNode"]
    return defaults


def effective_requirements(spec: Mapping[str, Any], preset_id: str = "") -> Dict[str, Any]:
    """Return effective resource requirements for ``spec`` and ``preset_id``."""
    raw = spec.get("requirements") if isinstance(spec.get("requirements"), Mapping) else {}
    out = {
        "minMemoryMb": int(raw.get("minMemoryMb") or 0),
        "recommendedMemoryMb": int(raw.get("recommendedMemoryMb") or 0),
        "minCpu": int(raw.get("minCpu") or 0),
        "stateful": bool(raw.get("stateful", False)),
        "pinPolicy": str(raw.get("pinPolicy") or "optional").strip(),
        "note": dict(raw.get("note") or {}) if isinstance(raw.get("note"), Mapping) else {"en": "", "zh": ""},
    }
    by_preset = raw.get("byPreset") if isinstance(raw.get("byPreset"), Mapping) else {}
    resolved = str(preset_id or "").strip() or default_preset_id(spec)
    override = by_preset.get(resolved) if isinstance(by_preset.get(resolved), Mapping) else None
    if override:
        for metric in ("minMemoryMb", "recommendedMemoryMb", "minCpu"):
            if override.get(metric) not in (None, ""):
                out[metric] = int(override[metric])
    return out


def effective_placement_strategy(
    spec: Mapping[str, Any],
    *,
    preset_id: str = "",
    exposure: str = "",
) -> Tuple[str, str, str]:
    """Resolve ``(resolved_preset, region_strategy, node_strategy)`` declaratively from ``spec['placement']``."""
    placement = spec.get("placement") if isinstance(spec.get("placement"), Mapping) else {}
    region_strategy = str(placement.get("regionStrategy") or "any").strip().lower()
    node_strategy = str(placement.get("nodeStrategy") or "max-memory").strip().lower()
    by_preset = placement.get("byPreset") if isinstance(placement.get("byPreset"), Mapping) else {}

    inferred_preset = infer_preset_from_values(spec, {"exposure": exposure}) if exposure else ""
    resolved_preset = str(preset_id or "").strip() or inferred_preset or default_preset_id(spec)

    override = by_preset.get(resolved_preset) if isinstance(by_preset.get(resolved_preset), Mapping) else None
    if override is None and inferred_preset and isinstance(by_preset.get(inferred_preset), Mapping):
        override = by_preset.get(inferred_preset)
    if override:
        if override.get("regionStrategy"):
            region_strategy = str(override["regionStrategy"]).strip().lower()
        if override.get("nodeStrategy"):
            node_strategy = str(override["nodeStrategy"]).strip().lower()
    return resolved_preset, region_strategy, node_strategy


def suggested_domain_for_addon(spec: Mapping[str, Any], control_domain: str) -> str:
    """Compute a suggested subdomain for ``spec`` using declarative ``placement.subdomainPrefix``."""
    if str(spec.get("kind") or "compose") == "static-bundle":
        return ""
    placement = spec.get("placement") if isinstance(spec.get("placement"), Mapping) else {}
    prefix = str(placement.get("subdomainPrefix") or "").strip().lower()
    if not prefix:
        return ""
    ctl_domain = str(control_domain or "").strip().lower().rstrip(".")
    if not ctl_domain or not DOMAIN_RE.fullmatch(ctl_domain):
        return ""
    if ctl_domain in {"localhost", "127.0.0.1"} or all(p.isdigit() for p in ctl_domain.split(".")):
        return ""
    parts = [p for p in ctl_domain.split(".") if p]
    if len(parts) < 2:
        return ""
    root = ".".join(parts[-2:]) if len(parts) >= 3 else ctl_domain
    candidate = f"{prefix}.{root}"
    return candidate if candidate != ctl_domain else ""


def _parse_disk_used_percent(node: Mapping[str, Any]) -> Optional[float]:
    raw = node.get("diskUsedPercent")
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = float(raw)
    except (ValueError, TypeError):
        return None
    if val != val or val < 0.0 or val > 100.0:
        return None
    return round(val, 1)


def recommend_addon_placement(
    spec: Mapping[str, Any],
    node_details: Sequence[Mapping[str, Any]],
    *,
    region: str = "",
    preset_id: str = "",
    exposure: str = "",
    manager_node: str = "",
) -> Dict[str, Any]:
    """Canonical single-source node & region placement engine driven by ``spec['placement']``.

    Ranks nodes in the target region according to readiness, disk headroom
    (penalizing nodes with ``diskUsedPercent >= 85``), placement strategy
    (``manager`` | ``public-ingress`` | ``max-memory``), and memory headroom.
    """
    nodes_list = [dict(n) for n in (node_details or []) if isinstance(n, Mapping)]
    resolved_preset, region_strategy, node_strategy = effective_placement_strategy(
        spec,
        preset_id=preset_id,
        exposure=exposure,
    )
    reqs = effective_requirements(spec, resolved_preset)
    pin_policy = str(reqs.get("pinPolicy") or "optional").strip().lower()
    min_mb = int(reqs.get("minMemoryMb") or 0)
    rec_mb = int(reqs.get("recommendedMemoryMb") or 0)

    effective_manager = str(manager_node or "").strip()
    if not effective_manager:
        mgr_entry = next((n for n in nodes_list if n.get("isManager")), None)
        effective_manager = str(mgr_entry.get("name") or "") if mgr_entry else ""
    manager_region = next(
        (str(n.get("region") or "").strip() for n in nodes_list if str(n.get("name") or "") == effective_manager),
        "",
    )
    regions_with_nodes = {str(n.get("region") or "").strip() for n in nodes_list if str(n.get("region") or "").strip()}
    pub_regions = [
        str(n.get("region") or "").strip()
        for n in nodes_list
        if n.get("publicIngressReady") and str(n.get("region") or "").strip()
    ]

    requested_region = str(region or "").strip()
    if requested_region and requested_region in regions_with_nodes:
        target_region = requested_region
    elif region_strategy == "manager":
        target_region = manager_region or (sorted(regions_with_nodes)[0] if regions_with_nodes else requested_region)
    elif region_strategy == "public-ingress":
        target_region = (
            pub_regions[0]
            if pub_regions
            else (manager_region or (sorted(regions_with_nodes)[0] if regions_with_nodes else requested_region))
        )
    else:
        target_region = manager_region or (sorted(regions_with_nodes)[0] if regions_with_nodes else requested_region)

    in_region = [n for n in nodes_list if str(n.get("region") or "").strip() == target_region] if target_region else list(nodes_list)

    def _rank_key(n: Mapping[str, Any]) -> Tuple[Any, ...]:
        name = str(n.get("name") or "")
        ready = 1 if n.get("ready") else 0
        is_mgr = 1 if (n.get("isManager") or (effective_manager and name == effective_manager)) else 0
        pub_ready = 1 if n.get("publicIngressReady") else 0
        mem_avail = int(n.get("memoryAvailableMb") or 0)
        mem_total = int(n.get("memoryTotalMb") or 0)
        disk_pct = _parse_disk_used_percent(n)
        disk_high = disk_pct is not None and disk_pct >= DISK_WARNING_THRESHOLD_PERCENT
        disk_healthy = 0 if disk_high else 1
        disk_tie = -(disk_pct if disk_high and disk_pct is not None else 0.0)

        if pin_policy == "manager":
            return (is_mgr, ready, disk_healthy, mem_avail, mem_total, disk_tie, name)
        if node_strategy == "public-ingress":
            return (ready, disk_healthy, pub_ready, mem_avail, mem_total, disk_tie, name)
        if node_strategy == "manager":
            return (ready, disk_healthy, is_mgr, mem_avail, mem_total, disk_tie, name)
        return (ready, disk_healthy, mem_avail, mem_total, disk_tie, name)

    ranked = sorted(in_region, key=_rank_key, reverse=True)
    recommended_node = str(ranked[0].get("name") or "") if ranked else ""

    evaluated: List[Dict[str, Any]] = []
    max_avail = max((int(n.get("memoryAvailableMb") or 0) for n in ranked), default=0)
    for n in ranked:
        name = str(n.get("name") or "")
        ready = bool(n.get("ready"))
        is_mgr = bool(n.get("isManager") or (effective_manager and name == effective_manager))
        pub_ready = bool(n.get("publicIngressReady"))
        mem_avail = int(n.get("memoryAvailableMb") or 0)
        mem_total = int(n.get("memoryTotalMb") or 0)
        disk_pct = _parse_disk_used_percent(n)
        disk_warning = bool(disk_pct is not None and disk_pct >= DISK_WARNING_THRESHOLD_PERCENT)
        memory_warning = bool(min_mb > 0 and mem_total > 0 and (mem_total < min_mb or (mem_avail > 0 and mem_avail < min_mb)))

        score = 50
        reasons: List[str] = []
        if ready:
            score += 20
        else:
            score -= 30
            reasons.append("agent_not_ready")
        if disk_warning:
            score -= 35
            reasons.append(f"high_disk_usage:{disk_pct}%")
        if memory_warning:
            score -= 20
            reasons.append("below_min_memory")
        elif rec_mb > 0 and mem_total > 0 and mem_avail >= rec_mb:
            score += 10
        if max_avail > 0 and mem_avail > 0:
            score += round(15 * (mem_avail / max_avail))
        if node_strategy == "public-ingress":
            if pub_ready:
                score += 15
                reasons.append("public_ingress_ready")
            else:
                reasons.append("no_public_ingress")
        elif node_strategy == "manager" and is_mgr:
            score += 15
            reasons.append("manager_node")
        score = max(0, min(100, score))

        evaluated.append({
            "name": name,
            "displayName": str(n.get("displayName") or name),
            "region": str(n.get("region") or ""),
            "isManager": is_mgr,
            "ready": ready,
            "agentStatus": str(n.get("agentStatus") or ""),
            "memoryTotalMb": mem_total,
            "memoryAvailableMb": mem_avail,
            "cpuCount": int(n.get("cpuCount") or 0),
            "publicIngressReady": pub_ready,
            "diskUsedPercent": disk_pct,
            "score": score,
            "recommended": name == recommended_node and bool(recommended_node),
            "diskWarning": disk_warning,
            "memoryWarning": memory_warning,
            "reasons": reasons,
        })

    return {
        "recommendedNode": recommended_node,
        "recommendedRegion": target_region,
        "preset": resolved_preset,
        "regionStrategy": region_strategy,
        "nodeStrategy": node_strategy,
        "requirements": reqs,
        "nodes": evaluated,
    }


def apply_cluster_smart_defaults(
    spec: Mapping[str, Any],
    preset_id: str,
    config: Mapping[str, Any],
    node_details: Sequence[Mapping[str, Any]],
    manager_node: str = "",
) -> Dict[str, Any]:
    """Adapt fresh unconfigured addon defaults to the live cluster's nodes & regions."""
    updated = dict(config)
    if not node_details:
        return updated

    current_region = str(updated.get("region") or "").strip()
    exposure = str(updated.get("exposure") or "").strip()
    _resolved_preset, region_strategy, _node_strategy = effective_placement_strategy(
        spec,
        preset_id=preset_id,
        exposure=exposure,
    )

    # Fresh unconfigured defaults have schema defaults (e.g. "cn"), not explicit operator choices.
    # For manager/public-ingress region strategies, let the placement engine select the optimal region.
    hint_region = ""
    if region_strategy == "any":
        hint_region = current_region
    elif region_strategy == "public-ingress":
        pub_regions = {
            str(n.get("region") or "").strip()
            for n in node_details
            if n.get("publicIngressReady") and str(n.get("region") or "").strip()
        }
        if current_region and current_region in pub_regions:
            hint_region = current_region

    rec = recommend_addon_placement(
        spec,
        node_details,
        region=hint_region,
        preset_id=preset_id,
        exposure=exposure,
        manager_node=manager_node,
    )
    target_region = str(rec.get("recommendedRegion") or "").strip()
    if target_region:
        updated["region"] = target_region
        if target_region != "cn" and exposure == "cn-edge":
            updated["exposure"] = "external-edge"
            exposure = "external-edge"

    has_node_field = any(
        isinstance(f, Mapping) and str(f.get("key") or "") == "node"
        for f in (spec.get("configSchema") or [])
    )
    if has_node_field:
        current_node = str(updated.get("node") or "").strip()
        node_in_region = any(
            str(n.get("name") or "") == current_node and str(n.get("region") or "") == target_region
            for n in node_details
        )
        if not current_node or not node_in_region:
            picked = str(rec.get("recommendedNode") or "").strip()
            if picked:
                updated["node"] = picked
    return updated


def derive_origin_suffixes(domain: str) -> str:
    """Derive sensible default allowed origin suffixes from a domain."""
    clean = str(domain or "").strip().lower().rstrip(".")
    if not clean or not DOMAIN_RE.fullmatch(clean):
        return "localhost,127.0.0.1"
    parts = [part for part in clean.split(".") if part]
    if len(parts) >= 3:
        root = "." + ".".join(parts[-2:])
    elif len(parts) == 2:
        root = "." + clean
    else:
        return "localhost,127.0.0.1"
    return f"{root},localhost,127.0.0.1"


def validate_addon_config(
    spec: Mapping[str, Any],
    incoming_config: Mapping[str, Any],
    *,
    incoming_secrets: Optional[Mapping[str, Any]] = None,
    existing_config: Optional[Mapping[str, Any]] = None,
    preset_id: str = "",
    regions: Optional[set[str]] = None,
    nodes: Optional[set[str]] = None,
    require_complete: bool = False,
) -> Tuple[str, Dict[str, Any], Dict[str, str]]:
    """Validate and normalize non-secret addon config and secret updates.

    Returns ``(resolved_preset, clean_config, secret_updates)`` where
    ``secret_updates`` maps uppercase environment variable names to string values
    (only non-empty updates; empty string signals leave-unchanged unless explicit).
    """
    resolved_preset = str(preset_id or "").strip() or default_preset_id(spec)
    preset = get_preset(spec, resolved_preset)
    base = default_config_for_preset(spec, resolved_preset)
    if existing_config:
        for k, v in existing_config.items():
            if v is not None:
                base[k] = v

    schema_by_key: Dict[str, Mapping[str, Any]] = {
        str(field["key"]): field
        for field in (spec.get("configSchema") or [])
        if isinstance(field, Mapping) and field.get("key")
    }
    clean_config: Dict[str, Any] = dict(base)
    secret_updates: Dict[str, str] = {}

    for key, raw_val in (incoming_config or {}).items():
        if key not in schema_by_key:
            raise LumaError(f"unknown config field {key!r} for addon {spec.get('id')}")
        field = schema_by_key[key]
        ftype = str(field.get("type") or "string")
        if ftype == "secret":
            env_name = str(field.get("env") or "").strip()
            if env_name and raw_val is not None and str(raw_val).strip():
                secret_updates[env_name] = str(raw_val).strip()
            continue
        clean_config[key] = _coerce_field_value(key, ftype, raw_val, field, regions=regions, nodes=nodes)

    for env_key, raw_val in (incoming_secrets or {}).items():
        clean_key = str(env_key or "").strip()
        if not ENV_NAME_RE.fullmatch(clean_key):
            raise LumaError(f"invalid secret name: {env_key!r}")
        if raw_val is not None:
            text = str(raw_val).strip()
            if text:
                secret_updates[clean_key] = text

    pin_reason = str(((spec.get("placement") or {}).get("pinReason") or {}).get("en") or "").strip()
    pin_policy = str((spec.get("requirements") or {}).get("pinPolicy") or "").strip().lower()

    # Re-validate all fields and requiredness
    for key, field in schema_by_key.items():
        ftype = str(field.get("type") or "string")
        if ftype == "secret":
            continue
        val = clean_config.get(key)
        if val not in (None, ""):
            clean_config[key] = _coerce_field_value(key, ftype, val, field, regions=regions, nodes=nodes)
        elif field.get("required") and (require_complete or key in (incoming_config or {})):
            if key == "node" and pin_reason:
                raise LumaError(f"addon {spec.get('id')!r} requires a pinned 'node': {pin_reason}")
            raise LumaError(f"addon {spec.get('id')} requires config field {key!r}")

    if require_complete and pin_policy == "required" and not str(clean_config.get("node") or "").strip():
        suffix = f": {pin_reason}" if pin_reason else ""
        raise LumaError(f"addon {spec.get('id')!r} requires a pinned 'node'{suffix}")
    if preset.get("defaultNode") and not clean_config.get("node") and pin_policy == "manager":
        clean_config["node"] = str(preset["defaultNode"])

    return resolved_preset, clean_config, secret_updates


def _coerce_field_value(
    key: str,
    ftype: str,
    raw_val: Any,
    field: Mapping[str, Any],
    *,
    regions: Optional[set[str]] = None,
    nodes: Optional[set[str]] = None,
) -> Any:
    if ftype == "integer":
        try:
            num = int(str(raw_val).strip())
        except (ValueError, TypeError) as exc:
            raise LumaError(f"config field {key!r} must be an integer") from exc
        if "min" in field and num < int(field["min"]):
            raise LumaError(f"config field {key!r} must be >= {field['min']}")
        if "max" in field and num > int(field["max"]):
            raise LumaError(f"config field {key!r} must be <= {field['max']}")
        return num
    if ftype == "boolean":
        if isinstance(raw_val, bool):
            return raw_val
        low = str(raw_val).strip().lower()
        if low in {"1", "true", "yes", "on"}:
            return True
        if low in {"0", "false", "no", "off"}:
            return False
        raise LumaError(f"config field {key!r} must be a boolean")
    text = str(raw_val if raw_val is not None else "").strip()
    if not text:
        return ""
    if ftype == "domain":
        if text.startswith(("http://", "https://")):
            text = re.sub(r"^https?://", "", text).rstrip("/")
        if "/" in text or ":" in text or not DOMAIN_RE.fullmatch(text):
            raise LumaError(f"config field {key!r} must be a bare domain hostname (e.g. app.example.com)")
        return text.lower()
    if ftype == "select":
        options = [str(opt) for opt in (field.get("options") or [])]
        if options and text not in options:
            raise LumaError(f"config field {key!r} must be one of: {', '.join(options)}")
        return text
    if ftype == "region":
        if regions is not None and text not in regions:
            raise LumaError(f"unknown region {text!r}; available regions: {', '.join(sorted(regions))}")
        return text
    if ftype == "node":
        if nodes is not None and text not in nodes:
            raise LumaError(f"unknown node {text!r}; available nodes: {', '.join(sorted(nodes))}")
        return text
    return text


def ensure_auto_secrets(
    spec: Mapping[str, Any],
    existing_scoped: Mapping[str, Any],
    *,
    rotate: bool = False,
) -> Dict[str, str]:
    """Generate any missing internal secrets declared in ``autoSecrets``.

    Returns only the newly generated key/value pairs so existing secrets remain
    untouched unless ``rotate=True``.
    """
    generated: Dict[str, str] = {}
    for entry in spec.get("autoSecrets") or []:
        if not isinstance(entry, Mapping):
            continue
        name = str(entry.get("name") or "").strip()
        if not name or not ENV_NAME_RE.fullmatch(name):
            continue
        if not rotate and str(existing_scoped.get(name) or "").strip():
            continue
        nbytes = max(16, int(entry.get("bytes") or 24))
        fmt = str(entry.get("format") or "hex").strip().lower()
        prefix = str(entry.get("prefix") or "")
        raw = secrets.token_urlsafe(nbytes) if fmt == "urlsafe" else secrets.token_hex(nbytes)
        generated[name] = f"{prefix}{raw}"
    return generated


def extract_compose_images(compose_yaml: str) -> Dict[str, str]:
    """Extract pinned service images from a previously deployed compose YAML."""
    if not compose_yaml or not compose_yaml.strip():
        return {}
    try:
        parsed = yaml.safe_load(compose_yaml)
    except yaml.YAMLError:
        return {}
    if not isinstance(parsed, dict):
        return {}
    services = parsed.get("services")
    if not isinstance(services, dict):
        return {}
    images: Dict[str, str] = {}
    for svc_name, svc in services.items():
        if isinstance(svc, dict):
            image = str(svc.get("image") or "").strip()
            if image:
                images[str(svc_name)] = image
    return images


def infer_config_from_deployment(
    spec: Mapping[str, Any],
    sidecar_yaml: str,
    compose_yaml: str = "",
) -> Tuple[str, Dict[str, Any]]:
    """Infer preset and non-secret addon config from an existing deployed manifest."""
    addon_id = str(spec.get("id") or "")
    preset_id = default_preset_id(spec)
    inferred: Dict[str, Any] = {}
    schema_by_key = {
        str(field["key"]): field
        for field in (spec.get("configSchema") or [])
        if isinstance(field, Mapping) and field.get("key")
    }

    sidecar: Dict[str, Any] = {}
    if sidecar_yaml and sidecar_yaml.strip():
        try:
            loaded = yaml.safe_load(sidecar_yaml)
            if isinstance(loaded, dict):
                sidecar = loaded
        except yaml.YAMLError:
            sidecar = {}

    compose: Dict[str, Any] = {}
    if compose_yaml and compose_yaml.strip():
        try:
            loaded = yaml.safe_load(compose_yaml)
            if isinstance(loaded, dict):
                compose = loaded
        except yaml.YAMLError:
            compose = {}

    if sidecar:
        if sidecar.get("region"):
            inferred["region"] = str(sidecar["region"]).strip()
        services = sidecar.get("services") if isinstance(sidecar.get("services"), dict) else {}
        primary_name = str(spec.get("primaryService") or addon_id)
        primary = services.get(primary_name) if isinstance(services.get(primary_name), dict) else sidecar
        if isinstance(primary, dict):
            if primary.get("domain"):
                inferred["domain"] = str(primary["domain"]).strip().lower()
            if primary.get("exposure"):
                inferred["exposure"] = str(primary["exposure"]).strip()
            if primary.get("node"):
                inferred["node"] = str(primary["node"]).strip()
            raw_cdn_val = primary.get("cdn")
            if raw_cdn_val:
                if isinstance(raw_cdn_val, Mapping):
                    cdn_raw = str(raw_cdn_val.get("provider") or "").strip().lower()
                else:
                    cdn_raw = str(raw_cdn_val).strip().lower()
                if cdn_raw:
                    if "cdn" in schema_by_key:
                        try:
                            inferred["cdn"] = _coerce_field_value(
                                "cdn",
                                str(schema_by_key["cdn"].get("type") or "string"),
                                cdn_raw,
                                schema_by_key["cdn"],
                            )
                        except LumaError:
                            pass
                    else:
                        inferred["cdn"] = cdn_raw

    # Declaratively infer preset using presets[i].inferWhen
    matched_preset = infer_preset_from_values(spec, inferred)
    if matched_preset:
        preset_id = matched_preset

    # Extract plain (non-${VAR}) environment values from primary compose service
    compose_services = compose.get("services") if isinstance(compose.get("services"), dict) else {}
    primary_compose = compose_services.get(str(spec.get("primaryService") or addon_id))
    env_map: Dict[str, str] = {}
    if isinstance(primary_compose, dict):
        raw_env = primary_compose.get("environment")
        if isinstance(raw_env, dict):
            for k, v in raw_env.items():
                if v is not None:
                    env_map[str(k)] = str(v)
        elif isinstance(raw_env, list):
            for entry in raw_env:
                if isinstance(entry, str) and "=" in entry:
                    k, v = entry.split("=", 1)
                    env_map[k.strip()] = v.strip()

    for field in spec.get("configSchema") or []:
        if not isinstance(field, Mapping) or field.get("type") == "secret":
            continue
        env_name = str(field.get("env") or "").strip()
        if not env_name or env_name not in env_map:
            continue
        val = env_map[env_name].strip()
        if not val or (val.startswith("${") and val.endswith("}")):
            continue
        key = str(field["key"])
        ftype = str(field.get("type") or "string")
        try:
            inferred[key] = _coerce_field_value(key, ftype, val, field)
        except LumaError:
            pass

    defaults = default_config_for_preset(spec, preset_id)
    defaults.update(inferred)
    return preset_id, defaults


def _secret_or_empty(env_name: str, secrets_present: set[str]) -> str:
    return f"${{{env_name}}}" if env_name in secrets_present else ""


def _expand_template(text: str, vars_ctx: Mapping[str, str]) -> str:
    def repl(match: re.Match[str]) -> str:
        name = match.group(1)
        if name in vars_ctx:
            return str(vars_ctx[name])
        return match.group(0)

    return _TEMPLATE_TOKEN_RE.sub(repl, text)


def _deep_merge(base: Dict[str, Any], override: Mapping[str, Any]) -> Dict[str, Any]:
    merged = copy.deepcopy(base)
    for k, v in override.items():
        if isinstance(v, Mapping) and isinstance(merged.get(k), dict):
            merged[k] = _deep_merge(merged[k], v)
        else:
            merged[k] = copy.deepcopy(v)
    return merged


def _build_render_vars(
    spec: Mapping[str, Any],
    render_spec: Mapping[str, Any],
    config: Mapping[str, Any],
    *,
    stack: str,
    preset_id: str,
    control_url: str,
) -> Dict[str, str]:
    addon_id = str(spec["id"])
    preset = get_preset(spec, preset_id)
    schema_defaults = default_config_for_preset(spec, preset_id)

    vars_ctx: Dict[str, str] = {
        "addonId": addon_id,
        "stack": stack,
        "preset": preset_id,
        "controlUrl": control_url.rstrip("/"),
    }

    for field in spec.get("configSchema") or []:
        if not isinstance(field, Mapping) or field.get("type") == "secret":
            continue
        key = str(field["key"])
        ftype = str(field.get("type") or "string")
        raw_val = config.get(key)
        default_val = schema_defaults.get(key, field.get("default"))
        if raw_val in (None, ""):
            if key == "region":
                resolved = str(preset.get("defaultRegion") or default_val or "cn").strip()
            elif key == "exposure":
                resolved = str(preset.get("defaultExposure") or default_val or "cn-edge").strip()
            elif key == "node":
                resolved = ""
            elif ftype == "integer" and default_val not in (None, ""):
                resolved = str(int(default_val))
            elif key in config:
                resolved = ""
            else:
                resolved = str(default_val if default_val is not None else "").strip()
        else:
            if ftype == "integer":
                resolved = str(int(raw_val))
            elif ftype == "domain":
                resolved = str(raw_val).strip().lower()
            elif ftype == "boolean":
                resolved = "true" if bool(raw_val) else "false"
            else:
                resolved = str(raw_val).strip()
        vars_ctx[key] = resolved

    # Preserve extra config keys even if not declared in configSchema (e.g. minimal custom specs)
    for key, raw_val in (config or {}).items():
        if key not in vars_ctx and raw_val is not None:
            vars_ctx[str(key)] = str(raw_val).strip()

    domain = str(vars_ctx.get("domain") or "").strip().lower()
    vars_ctx["domain"] = domain
    if "cdn" in vars_ctx:
        vars_ctx["cdn"] = vars_ctx["cdn"].lower()
    if "region" not in vars_ctx or not vars_ctx["region"]:
        vars_ctx["region"] = str(preset.get("defaultRegion") or "cn").strip()
    if "exposure" not in vars_ctx or not vars_ctx["exposure"]:
        vars_ctx["exposure"] = str(preset.get("defaultExposure") or "cn-edge").strip()

    # Built-in standard derived variables
    computed_derived: Dict[str, str] = {
        "publicUrl": f"https://{domain}" if domain else "",
        "controlUrl": control_url.rstrip("/"),
        "originSuffixes": str(config.get("autoOriginSuffixes") or "").strip() or derive_origin_suffixes(domain),
        "pushHostOrRegistryHost": (
            str(config.get("pushHost") or "").strip() or str(config.get("registryHost") or "").strip()
        ),
    }
    vars_ctx.update(computed_derived)

    raw_derived = render_spec.get("derivedVars") if isinstance(render_spec.get("derivedVars"), Mapping) else {}
    for var_name, kind_name in raw_derived.items():
        if str(kind_name) in computed_derived:
            vars_ctx[str(var_name)] = computed_derived[str(kind_name)]

    return vars_ctx


def _render_declarative(
    *,
    spec: Mapping[str, Any],
    render_spec: Mapping[str, Any],
    stack: str,
    preset_id: str,
    config: Mapping[str, Any],
    control_url: str,
    secrets_present: set[str],
    pinned_images: Mapping[str, str],
    for_source_build: bool,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    addon_id = str(spec["id"])
    vars_ctx = _build_render_vars(
        spec,
        render_spec,
        config,
        stack=stack,
        preset_id=preset_id,
        control_url=control_url,
    )

    for req_key in render_spec.get("requiredConfig") or []:
        if not str(vars_ctx.get(str(req_key)) or "").strip():
            if str(req_key) == "node":
                raise LumaError(f"addon {addon_id!r} requires a pinned 'node' before rendering manifests")
            raise LumaError(f"addon {addon_id!r} requires {req_key!r} before rendering manifests")

    # Apply presetOverrides matching either explicit preset_id or any preset whose inferWhen matches config
    inferred_preset = infer_preset_from_values(spec, vars_ctx)
    active_presets: List[str] = [preset_id]
    if inferred_preset and inferred_preset not in active_presets:
        active_presets.append(inferred_preset)

    compose_filename = str(render_spec.get("composeFilename") or "docker-compose.yml")
    volumes_spec = render_spec.get("volumes") if isinstance(render_spec.get("volumes"), Mapping) else {}
    services_spec = render_spec.get("services") if isinstance(render_spec.get("services"), Mapping) else {}

    sidecar_services: Dict[str, Dict[str, Any]] = {}
    compose_services: Dict[str, Dict[str, Any]] = {}

    for svc_name, base_svc in services_spec.items():
        if not isinstance(base_svc, Mapping):
            continue
        effective_svc = copy.deepcopy(dict(base_svc))
        overrides = effective_svc.pop("presetOverrides", None)
        if isinstance(overrides, Mapping):
            for ap in active_presets:
                ov = overrides.get(ap)
                if isinstance(ov, Mapping):
                    effective_svc = _deep_merge(effective_svc, ov)

        # Build sidecar entry for this service
        raw_sc = effective_svc.get("sidecar") if isinstance(effective_svc.get("sidecar"), Mapping) else {}
        svc_sidecar: Dict[str, Any] = {}
        for k, v in raw_sc.items():
            if isinstance(v, Mapping) and "value" in v:
                rendered_val = _expand_template(str(v["value"]), vars_ctx)
                omit_vals = v.get("omitIf") if isinstance(v.get("omitIf"), list) else [""]
                if rendered_val not in omit_vals:
                    svc_sidecar[str(k)] = rendered_val
            elif isinstance(v, str):
                rendered_val = _expand_template(v, vars_ctx)
                if k in {"node", "domain"} and rendered_val == "":
                    continue
                if k == "cdn" and rendered_val in {"", "none"}:
                    continue
                svc_sidecar[str(k)] = rendered_val
            else:
                svc_sidecar[str(k)] = copy.deepcopy(v)
        sidecar_services[str(svc_name)] = svc_sidecar

        # Resolve container image
        raw_img = effective_svc.get("image")
        if isinstance(raw_img, Mapping):
            local_fallback = str(raw_img.get("localFallback") or "").strip()
            fallback_img = str(raw_img.get("fallback") or "").strip()
            require_pinned = bool(raw_img.get("requirePinned", not bool(fallback_img)))
        elif isinstance(raw_img, str):
            local_fallback = raw_img.strip()
            fallback_img = raw_img.strip()
            require_pinned = False
        else:
            local_fallback = f"{stack}-{svc_name}:local"
            fallback_img = ""
            require_pinned = True

        if svc_name in pinned_images:
            resolved_image = pinned_images[svc_name]
        elif for_source_build:
            resolved_image = local_fallback or fallback_img or f"{stack}-{svc_name}:local"
        else:
            if require_pinned:
                src_hint = str(spec.get("sourceDir") or addon_id)
                raise LumaError(
                    f"addon {addon_id!r} has no deployed image yet; "
                    f"install from source with `luma addon install {addon_id} --source ./{src_hint}` or pass `--image`"
                )
            resolved_image = fallback_img or local_fallback

        svc_compose: Dict[str, Any] = {"image": resolved_image}
        if effective_svc.get("restart"):
            svc_compose["restart"] = str(effective_svc["restart"])
        if effective_svc.get("depends_on"):
            svc_compose["depends_on"] = copy.deepcopy(effective_svc["depends_on"])
        if effective_svc.get("ports"):
            svc_compose["ports"] = copy.deepcopy(effective_svc["ports"])
        if effective_svc.get("command"):
            svc_compose["command"] = copy.deepcopy(effective_svc["command"])
        if effective_svc.get("network_mode"):
            svc_compose["network_mode"] = str(effective_svc["network_mode"])
        if effective_svc.get("read_only") is not None:
            svc_compose["read_only"] = bool(effective_svc["read_only"])

        # Assemble environment map from env, configEnv, and secretEnv
        svc_env: Dict[str, str] = {}
        raw_env = effective_svc.get("env") if isinstance(effective_svc.get("env"), Mapping) else {}
        for ek, ev in raw_env.items():
            if isinstance(ev, Mapping):
                if "secret" in ev:
                    svc_env[str(ek)] = _secret_or_empty(str(ev["secret"]), secrets_present)
                elif "value" in ev:
                    expanded = _expand_template(str(ev["value"]), vars_ctx)
                    sec_fb = str(ev.get("secretFallback") or "").strip()
                    svc_env[str(ek)] = expanded or (_secret_or_empty(sec_fb, secrets_present) if sec_fb else "")
                else:
                    svc_env[str(ek)] = ""
            else:
                svc_env[str(ek)] = _expand_template(str(ev if ev is not None else ""), vars_ctx)

        raw_cfg_env = effective_svc.get("configEnv") if isinstance(effective_svc.get("configEnv"), Mapping) else {}
        for ek, cfg_ref in raw_cfg_env.items():
            if isinstance(cfg_ref, Mapping):
                var_key = str(cfg_ref.get("key") or cfg_ref.get("var") or "").strip()
                expanded = str(vars_ctx.get(var_key) or "")
                sec_fb = str(cfg_ref.get("secretFallback") or "").strip()
                svc_env[str(ek)] = expanded or (_secret_or_empty(sec_fb, secrets_present) if sec_fb else "")
            else:
                svc_env[str(ek)] = str(vars_ctx.get(str(cfg_ref)) or "")

        raw_sec_env = effective_svc.get("secretEnv")
        if isinstance(raw_sec_env, list):
            for env_name in raw_sec_env:
                clean_env = str(env_name or "").strip()
                if clean_env:
                    svc_env[clean_env] = _secret_or_empty(clean_env, secrets_present)
        elif isinstance(raw_sec_env, Mapping):
            for ek, sec_name in raw_sec_env.items():
                svc_env[str(ek)] = _secret_or_empty(str(sec_name), secrets_present)

        if svc_env:
            svc_compose["environment"] = svc_env
        if effective_svc.get("volumes"):
            svc_compose["volumes"] = copy.deepcopy(effective_svc["volumes"])
        if effective_svc.get("healthcheck"):
            svc_compose["healthcheck"] = copy.deepcopy(effective_svc["healthcheck"])
        if effective_svc.get("deploy"):
            svc_compose["deploy"] = copy.deepcopy(effective_svc["deploy"])
        if for_source_build and isinstance(effective_svc.get("sourceBuild"), Mapping):
            svc_compose["build"] = copy.deepcopy(dict(effective_svc["sourceBuild"]))

        compose_services[str(svc_name)] = svc_compose

    sidecar_doc: Dict[str, Any] = {
        "name": stack,
        "compose": compose_filename,
        "region": vars_ctx["region"],
    }
    if volumes_spec:
        sidecar_doc["volumes"] = copy.deepcopy(dict(volumes_spec))
    sidecar_doc["services"] = sidecar_services

    compose_doc: Dict[str, Any] = {"services": compose_services}
    if volumes_spec:
        compose_doc["volumes"] = {str(vol_name): None for vol_name in volumes_spec.keys()}

    return sidecar_doc, compose_doc


def _render_compose_bundle(
    *,
    spec: Mapping[str, Any],
    render_spec: Mapping[str, Any],
    stack: str,
    preset_id: str,
    config: Mapping[str, Any],
    secrets_present: set[str],
    pinned_images: Mapping[str, str],
    existing_sidecar_yaml: str,
    existing_compose_yaml: str,
    for_source_build: bool,
    source_dir: Optional[Path],
) -> Tuple[str, str]:
    addon_id = str(spec["id"])
    preset = get_preset(spec, preset_id)
    region = str(config.get("region") or preset.get("defaultRegion") or "cn").strip()

    if for_source_build and source_dir is not None:
        sidecar_path = source_dir / "luma.compose.yml"
        compose_path = source_dir / "docker-compose.yml"
        if not sidecar_path.is_file() or not compose_path.is_file():
            raise LumaError(f"{addon_id} source directory missing luma.compose.yml or docker-compose.yml: {source_dir}")
        sidecar_doc = yaml.safe_load(sidecar_path.read_text(encoding="utf-8"))
        if isinstance(sidecar_doc, dict):
            sidecar_doc["name"] = stack
            sidecar_doc["region"] = region
        return yaml.safe_dump(sidecar_doc, sort_keys=False, allow_unicode=True), compose_path.read_text(encoding="utf-8")

    raw_sidecar = existing_sidecar_yaml if existing_sidecar_yaml.strip() else ""
    raw_compose = existing_compose_yaml if existing_compose_yaml.strip() else ""

    if not raw_sidecar or not raw_compose:
        inline_sidecar = str(render_spec.get("sidecarYaml") or "")
        inline_compose = str(render_spec.get("composeYaml") or "")
        if inline_sidecar.strip() and inline_compose.strip():
            raw_sidecar = inline_sidecar
            raw_compose = inline_compose

    if not raw_sidecar or not raw_compose:
        bundle_dir = str(render_spec.get("bundleDir") or "").strip()
        if bundle_dir:
            assets_root = addons_assets_dir().resolve()
            bundled = (assets_root / bundle_dir).resolve()
            if bundled.is_relative_to(assets_root):
                bundled_sidecar = bundled / "luma.compose.yml"
                bundled_compose = bundled / "docker-compose.yml"
                if bundled_sidecar.is_file() and bundled_compose.is_file():
                    raw_sidecar = bundled_sidecar.read_text(encoding="utf-8")
                    raw_compose = bundled_compose.read_text(encoding="utf-8")

    if raw_sidecar.strip() and raw_compose.strip():
        sidecar_doc = yaml.safe_load(raw_sidecar)
        if isinstance(sidecar_doc, dict):
            sidecar_doc["name"] = stack
            sidecar_doc["region"] = region
            if render_spec.get("applyPrimaryPlacement"):
                services = sidecar_doc.get("services")
                primary_name = str(spec.get("primaryService") or addon_id)
                primary = services.get(primary_name) if isinstance(services, dict) else None
                if isinstance(primary, dict):
                    if config.get("domain"):
                        primary["domain"] = str(config["domain"]).strip().lower()
                    if config.get("exposure"):
                        primary["exposure"] = str(config["exposure"]).strip()
                    if config.get("node"):
                        primary["node"] = str(config["node"]).strip()
                    cdn_val = str(config.get("cdn") or "").strip().lower()
                    if cdn_val and cdn_val != "none":
                        primary["cdn"] = cdn_val
                    elif cdn_val == "none":
                        primary.pop("cdn", None)

        compose_doc = yaml.safe_load(raw_compose)
        pin_images = bool(render_spec.get("pinImages", True))
        if isinstance(compose_doc, dict) and isinstance(compose_doc.get("services"), dict):
            for svc_name, svc_cfg in compose_doc["services"].items():
                if isinstance(svc_cfg, dict):
                    svc_cfg.pop("build", None)
                    if pin_images and svc_name in pinned_images:
                        svc_cfg["image"] = pinned_images[svc_name]
            secret_bindings = (
                render_spec.get("secretBindings")
                if isinstance(render_spec.get("secretBindings"), Mapping)
                else {}
            )
            for svc_name, env_names in secret_bindings.items():
                svc_cfg = compose_doc["services"].get(svc_name)
                if not isinstance(svc_cfg, dict) or not isinstance(env_names, list):
                    continue
                for env_name in env_names:
                    clean_env = str(env_name or "").strip()
                    if clean_env and clean_env in secrets_present:
                        env = svc_cfg.setdefault("environment", {})
                        if isinstance(env, dict):
                            env[clean_env] = f"${{{clean_env}}}"
        return (
            yaml.safe_dump(sidecar_doc, sort_keys=False, allow_unicode=True),
            yaml.safe_dump(compose_doc, sort_keys=False, allow_unicode=True),
        )

    src_hint = str(spec.get("sourceDir") or addon_id)
    raise LumaError(
        f"addon {addon_id!r} requires deploying from source "
        f"(`luma addon install {addon_id} --source ./{src_hint}`) on first install"
    )


def render_addon_manifests(
    spec: Mapping[str, Any],
    config: Mapping[str, Any],
    *,
    preset_id: str = "",
    control_url: str = "",
    scoped_secrets: Optional[Mapping[str, Any]] = None,
    existing_compose_yaml: str = "",
    existing_sidecar_yaml: str = "",
    image_overrides: Optional[Mapping[str, str]] = None,
    for_source_build: bool = False,
    source_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Render Luma Compose sidecar + Docker Compose YAML declaratively for any addon.

    Preserves exact volume names so migrating or reconfiguring live stacks keeps
    all persistent data intact. When ``for_source_build=False``, preserves pinned
    immutable images from ``existing_compose_yaml`` or ``image_overrides``.
    """
    addon_id = str(spec["id"])
    stack = str(spec.get("stack") or f"luma-{addon_id}")
    resolved_preset = str(preset_id or "").strip() or default_preset_id(spec)
    secrets_present = {str(k) for k, v in (scoped_secrets or {}).items() if str(v or "").strip()}
    pinned_images: Dict[str, str] = {}
    if not for_source_build:
        for k, v in (spec.get("defaultImages") or {}).items():
            if str(v or "").strip():
                pinned_images[str(k)] = str(v).strip()
    pinned_images.update(extract_compose_images(existing_compose_yaml))
    if image_overrides:
        for k, v in image_overrides.items():
            if str(v or "").strip():
                pinned_images[str(k)] = str(v).strip()

    render_spec = spec.get("render") if isinstance(spec.get("render"), Mapping) else {}
    mode = str(render_spec.get("mode") or "").strip().lower()

    if mode == "declarative":
        sidecar_doc, compose_doc = _render_declarative(
            spec=spec,
            render_spec=render_spec,
            stack=stack,
            preset_id=resolved_preset,
            config=config,
            control_url=control_url,
            secrets_present=secrets_present,
            pinned_images=pinned_images,
            for_source_build=for_source_build,
        )
        sidecar_yaml = yaml.safe_dump(sidecar_doc, sort_keys=False, allow_unicode=True)
        compose_yaml = yaml.safe_dump(compose_doc, sort_keys=False, allow_unicode=True)
        return {
            "stack": stack,
            "preset": resolved_preset,
            "sidecarYaml": sidecar_yaml,
            "composeYaml": compose_yaml,
            "composeFilename": str(sidecar_doc.get("compose") or "docker-compose.yml"),
        }

    if mode == "compose-bundle":
        sidecar_yaml, compose_yaml = _render_compose_bundle(
            spec=spec,
            render_spec=render_spec,
            stack=stack,
            preset_id=resolved_preset,
            config=config,
            secrets_present=secrets_present,
            pinned_images=pinned_images,
            existing_sidecar_yaml=existing_sidecar_yaml,
            existing_compose_yaml=existing_compose_yaml,
            for_source_build=for_source_build,
            source_dir=source_dir,
        )
        return {
            "stack": stack,
            "preset": resolved_preset,
            "sidecarYaml": sidecar_yaml,
            "composeYaml": compose_yaml,
            "composeFilename": "docker-compose.yml",
        }

    raise LumaError(f"addon {addon_id!r} does not declare a render specification")
