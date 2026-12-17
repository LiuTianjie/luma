import json
import tempfile
import unittest
from pathlib import Path

from luma.config import LumaConfig
from luma.errors import LumaError
from luma.nomad_render import render_nomad_job, render_control_job, render_traefik_job, render_egress_job, _healthcheck_url
from luma.service import load_service


class NomadRenderTests(unittest.TestCase):
    def config(self):
        return LumaConfig(
            {
                "defaults": {
                    "entrypoint": "websecure",
                    "certResolver": "letsencrypt",
                }
            },
            None,
        )

    def load(self, content: str):
        tmp = tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False)
        try:
            tmp.write(content)
            tmp.close()
            return load_service(Path(tmp.name))
        finally:
            Path(tmp.name).unlink(missing_ok=True)

    def render(self, content: str, secrets=None):
        service = self.load(content)
        return render_nomad_job(self.config(), service, as_json=False, secrets=secrets)["Job"]

    def test_proxy_injects_real_egress_url_not_consul_name(self):
        # proxy: true must inject the caller-provided real gateway address, and
        # NOT a *.service.consul name (Luma runs no Consul -> never resolves).
        service = self.load(
            """
name: app
image: ghcr.io/acme/app:latest
region: home
exposure: tailscale-relay
domain: app.example.com
port: 8080
proxy: true
"""
        )
        job = render_nomad_job(
            self.config(), service, as_json=False, egress_proxy_url="http://100.64.0.1:7890"
        )["Job"]
        env = job["TaskGroups"][0]["Tasks"][0]["Env"]
        self.assertEqual(env["HTTP_PROXY"], "http://100.64.0.1:7890")
        self.assertEqual(env["HTTPS_PROXY"], "http://100.64.0.1:7890")
        self.assertNotIn("consul", json.dumps(job))

    def test_proxy_without_resolved_url_injects_nothing(self):
        # No resolvable gateway -> inject no proxy env (better than a dead name)
        service = self.load(
            """
name: app
image: ghcr.io/acme/app:latest
region: home
exposure: tailscale-relay
domain: app.example.com
port: 8080
proxy: true
"""
        )
        job = render_nomad_job(self.config(), service, as_json=False)["Job"]
        env = job["TaskGroups"][0]["Tasks"][0].get("Env") or {}
        self.assertNotIn("HTTP_PROXY", env)
        self.assertNotIn("HTTPS_PROXY", env)

    def test_cn_edge_emits_traefik_nomad_tags_and_dynamic_port(self):
        job = self.render(
            """
name: app
image: ghcr.io/acme/app:latest
region: cn
exposure: cn-edge
domain: app.example.com
port: 3000
replicas: 2
"""
        )
        self.assertEqual(job["ID"], "app")
        group = job["TaskGroups"][0]
        self.assertEqual(group["Count"], 2)
        # region constraint
        self.assertIn(
            {"LTarget": "${meta.region}", "RTarget": "cn", "Operand": "="},
            job["Constraints"],
        )
        # dynamic port for edge
        self.assertEqual(group["Networks"][0]["Mode"], "bridge")
        self.assertEqual(group["Networks"][0]["DynamicPorts"][0]["To"], 3000)
        self.assertEqual(group["Tasks"][0]["Config"]["ports"], ["http"])
        self.assertNotIn("network_mode", group["Tasks"][0]["Config"])
        # traefik nomad-provider service
        svc = group["Services"][0]
        self.assertEqual(svc["Provider"], "nomad")
        self.assertEqual(svc["Address"], "${meta.luma_tailscale_ip}")
        self.assertNotIn("AddressMode", svc)
        self.assertIn(
            {"LTarget": "${meta.luma_tailscale_ip}", "Operand": "is_set"},
            job["Constraints"],
        )
        self.assertIn("traefik.enable=true", svc["Tags"])
        self.assertIn(
            "traefik.http.routers.app.rule=Host(`app.example.com`)", svc["Tags"]
        )

    def test_cn_edge_binds_matching_router_to_reusable_wildcard_certificate(self):
        service = self.load(
            """
name: app
image: ghcr.io/acme/app:latest
region: cn
exposure: cn-edge
domain: random.example.net
port: 3000
"""
        )
        config = LumaConfig(
            {
                "defaults": {
                    "entrypoint": "websecure",
                    "certResolver": "letsencrypt",
                    "acmeDnsProvider": "cloudflare",
                    "acmeDomains": ["example.net"],
                }
            },
            None,
        )
        job = render_nomad_job(config, service, as_json=False)["Job"]
        tags = job["TaskGroups"][0]["Services"][0]["Tags"]
        self.assertIn(
            "traefik.http.routers.app.tls.domains[0].main=*.example.net", tags
        )
        self.assertIn(
            "traefik.http.routers.app.tls.domains[0].sans=example.net", tags
        )

    def test_cn_edge_with_pinned_node_advertises_tailscale_address(self):
        service = self.load(
            """
name: app
image: ghcr.io/acme/app:latest
region: cn
node: cn-2
exposure: cn-edge
domain: app.example.com
port: 3000
"""
        )
        config = LumaConfig(
            {
                "defaults": {
                    "entrypoint": "websecure",
                    "certResolver": "letsencrypt",
                },
                "nodes": {
                    "cn-2": {
                        "host": "cn-2",
                        "tailscaleIP": "100.64.0.13",
                    }
                },
            },
            None,
        )
        job = render_nomad_job(config, service, as_json=False)["Job"]
        svc = job["TaskGroups"][0]["Services"][0]
        self.assertEqual(svc["Address"], "100.64.0.13")
        self.assertNotIn("AddressMode", svc)
        # auto_revert is on (the new capability)
        self.assertTrue(job["Update"]["AutoRevert"])
        self.assertEqual(job["Update"]["MaxParallel"], 1)
        self.assertEqual(job["Update"]["HealthyDeadline"], 1_800_000_000_000)
        self.assertEqual(job["Update"]["ProgressDeadline"], 2_400_000_000_000)

    def test_cn_edge_pinned_to_local_ingress_manager_advertises_host_address(self):
        service = self.load(
            """
name: registry
image: registry:2
region: cn
node: manager
exposure: cn-edge
domain: registry.example.com
port: 5000
"""
        )
        config = LumaConfig(
            {
                "nodes": {
                    "manager": {
                        "host": "manager",
                        "region": "cn",
                        "tailscaleIP": "100.64.0.11",
                        "lumaLocalIngress": True,
                    }
                }
            },
            None,
        )

        job = render_nomad_job(config, service, as_json=False)["Job"]
        svc = job["TaskGroups"][0]["Services"][0]

        self.assertNotIn("Address", svc)
        self.assertEqual(svc["AddressMode"], "host")
        self.assertNotIn(
            {"LTarget": "${meta.luma_tailscale_ip}", "Operand": "is_set"},
            job["Constraints"],
        )

    def test_single_replica_dynamic_edge_uses_canary_before_promoting(self):
        job = self.render(
            """
name: app
image: ghcr.io/acme/app:latest
region: cn
exposure: cn-edge
domain: app.example.com
port: 3000
healthcheck:
  test: ["CMD-SHELL", "curl -fsS http://127.0.0.1:3000/healthz || exit 1"]
  interval: 10s
  timeout: 2s
"""
        )

        self.assertEqual(job["TaskGroups"][0]["Count"], 1)
        update = job["Update"]
        self.assertEqual(update["Canary"], 1)
        self.assertEqual(update["MaxParallel"], 1)
        self.assertTrue(update["AutoPromote"])
        self.assertTrue(update["AutoRevert"])
        self.assertEqual(update["HealthCheck"], "checks")

    def test_single_replica_fixed_port_skips_canary_to_avoid_port_conflict(self):
        job = self.render(
            """
name: gateway
image: ghcr.io/acme/gateway:latest
region: cn
exposure: cn-edge
domain: gateway.example.com
port: 8787
publishPort: 8787
"""
        )

        update = job["Update"]
        self.assertNotIn("Canary", update)
        self.assertNotIn("AutoPromote", update)
        self.assertEqual(update["MaxParallel"], 1)

    def test_cn_edge_publish_port_uses_static_reserved_port(self):
        job = self.render(
            """
name: gateway
image: ghcr.io/acme/gateway:latest
region: cn
exposure: cn-edge
domain: gateway.example.com
port: 8787
publishPort: 8787
"""
        )
        group = job["TaskGroups"][0]
        net = group["Networks"][0]
        self.assertEqual(net["Mode"], "bridge")
        self.assertNotIn("DynamicPorts", net)
        self.assertEqual(net["ReservedPorts"][0]["Value"], 8787)
        self.assertEqual(net["ReservedPorts"][0]["To"], 8787)
        self.assertEqual(group["Tasks"][0]["Config"]["ports"], ["http"])

    def test_secret_placeholder_can_be_kept_for_validation(self):
        service = self.load(
            """
name: app
image: ghcr.io/acme/app:latest
region: cn
exposure: none
env:
  API_TOKEN: ${API_TOKEN}
"""
        )
        job = render_nomad_job(self.config(), service, as_json=False, resolve_secrets=False)["Job"]
        task = job["TaskGroups"][0]["Tasks"][0]
        self.assertEqual(task["Env"]["API_TOKEN"], "${API_TOKEN}")

    def test_tailscale_relay_uses_docker_host_mode(self):
        job = self.render(
            """
name: home-panel
image: ghcr.io/acme/panel:latest
region: home
exposure: tailscale-relay
domain: panel.example.com
port: 8080
replicas: 1
relay:
  host: home-1.ts.net
"""
        )
        group = job["TaskGroups"][0]
        task = group["Tasks"][0]
        # docker host networking: required on macOS/OrbStack, exposes the
        # container's real port. No Nomad port block, no Services.
        self.assertEqual(task["Config"]["network_mode"], "host")
        self.assertNotIn("Networks", group)
        self.assertNotIn("Services", group)
        self.assertNotIn("ports", task["Config"])

    def test_tailscale_relay_publish_port_uses_bridge_mapping(self):
        job = self.render(
            """
name: lab-panel
image: ghcr.io/acme/panel:latest
region: home
node: lab
exposure: tailscale-relay
domain: panel.example.com
port: 8080
publishPort: 18080
replicas: 1
relay:
  host: 100.64.0.10
"""
        )
        group = job["TaskGroups"][0]
        task = group["Tasks"][0]
        port = group["Networks"][0]["ReservedPorts"][0]
        self.assertEqual(group["Networks"][0]["Mode"], "bridge")
        self.assertEqual(port["Value"], 18080)
        self.assertEqual(port["To"], 8080)
        self.assertEqual(task["Config"]["ports"], ["http"])
        self.assertNotIn("network_mode", task["Config"])

    def test_node_pin_uses_stable_meta_not_swarm_id(self):
        job = self.render(
            """
name: kato
image: ghcr.io/acme/kato:latest
region: home
node: lab
exposure: none
"""
        )
        self.assertIn(
            {"LTarget": "${meta.luma_node_name}", "RTarget": "lab", "Operand": "="},
            job["Constraints"],
        )

    def test_volumes_use_mount_blocks_not_relative_path(self):
        # CRITICAL regression guard: named volumes MUST render as mount blocks
        # (type=volume), never the docker `volumes` shorthand — that shorthand
        # makes Nomad bind an empty alloc dir, silently running on empty data.
        job = self.render(
            """
name: gitea
image: gitea/gitea:latest
region: home
node: home-mac-mini
exposure: none
volumes:
  - gitea_data:/data
  - gitea_cache:/cache
  - /opt/host/cfg:/etc/cfg:ro
"""
        )
        cfg = job["TaskGroups"][0]["Tasks"][0]["Config"]
        self.assertNotIn("volumes", cfg)  # never the dangerous shorthand
        mounts = cfg["mount"]
        named = [m for m in mounts if m["type"] == "volume"]
        binds = [m for m in mounts if m["type"] == "bind"]
        self.assertEqual({m["source"] for m in named}, {"gitea_data", "gitea_cache"})
        self.assertEqual(named[0]["target"], "/data")
        self.assertEqual(binds[0]["source"], "/opt/host/cfg")
        self.assertTrue(binds[0]["readonly"])

    def test_resources_convert_cpus_to_mhz_and_memory_to_mb(self):
        job = self.render(
            """
name: app
image: ghcr.io/acme/app:latest
region: cn
exposure: none
resources:
  limits:
    cpus: "0.5"
    memory: 256M
  reservations:
    cpus: "0.25"
    memory: 128M
"""
        )
        res = job["TaskGroups"][0]["Tasks"][0]["Resources"]
        # reservation cpus 0.25 -> 250 MHz; legacy CPU limit is not a reservation
        self.assertEqual(res["CPU"], 250)
        # reservation memory 128M -> MemoryMB, limit 256M -> MemoryMaxMB
        self.assertEqual(res["MemoryMB"], 128)
        self.assertEqual(res["MemoryMaxMB"], 256)

    def test_non_numeric_cpus_raises_named_error(self):
        with self.assertRaises(LumaError) as ctx:
            self.render(
                """
name: app
image: ghcr.io/acme/app:latest
region: cn
exposure: none
resources:
  limits:
    cpus: "half"
"""
            )
        # The error must name the offending field rather than surfacing a raw
        # ValueError from float("half").
        self.assertIn("cpus", str(ctx.exception))

    def test_cloudflare_tunnel_adds_sidecar_task(self):
        job = self.render(
            """
name: home-tool
image: ghcr.io/acme/tool:latest
region: home
exposure: cloudflare-tunnel
domain: tool.example.com
port: 8080
tunnel:
  tokenEnv: CLOUDFLARE_TUNNEL_TOKEN
""",
            secrets={"CLOUDFLARE_TUNNEL_TOKEN": "tunnel-secret"},
        )
        tasks = job["TaskGroups"][0]["Tasks"]
        names = {t["Name"] for t in tasks}
        self.assertEqual(names, {"home-tool", "cloudflared"})
        cf = next(t for t in tasks if t["Name"] == "cloudflared")
        self.assertEqual(cf["Env"]["TUNNEL_TOKEN"], "tunnel-secret")

    def test_worker_none_exposure_has_no_service_or_port(self):
        job = self.render(
            """
name: worker
image: ghcr.io/acme/worker:latest
region: global
exposure: none
"""
        )
        group = job["TaskGroups"][0]
        self.assertNotIn("Services", group)
        self.assertNotIn("Networks", group)

    def test_command_string_wrapped_in_shell(self):
        job = self.render(
            """
name: worker
image: alpine:3.20
region: global
exposure: none
command: "while true; do date; sleep 300; done"
"""
        )
        args = job["TaskGroups"][0]["Tasks"][0]["Config"]["args"]
        self.assertEqual(args[0], "sh")
        self.assertEqual(args[1], "-c")

    def test_registry_auth_injected_into_docker_config(self):
        service = self.load(
            """
name: priv
image: gcode.example.com:3000/team/app:latest
region: home
node: lab
exposure: none
"""
        )
        auth = {"username": "u", "password": "p", "serveraddress": "https://gcode.example.com:3000"}
        job = render_nomad_job(self.config(), service, as_json=False, registry_auth=auth)["Job"]
        cfg = job["TaskGroups"][0]["Tasks"][0]["Config"]
        self.assertEqual(cfg["auth"]["username"], "u")
        self.assertEqual(cfg["auth"]["password"], "p")
        self.assertEqual(cfg["auth"]["server_address"], "https://gcode.example.com:3000")

    def test_registry_auth_accepts_camelcase_server_address(self):
        service = self.load(
            """
name: priv
image: gcode.example.com:3000/team/app:latest
region: home
node: lab
exposure: none
"""
        )
        auth = {"username": "u", "password": "p", "serverAddress": "https://gcode.example.com:3000"}
        job = render_nomad_job(self.config(), service, as_json=False, registry_auth=auth)["Job"]
        cfg = job["TaskGroups"][0]["Tasks"][0]["Config"]
        self.assertEqual(cfg["auth"]["server_address"], "https://gcode.example.com:3000")

    def test_no_auth_block_when_no_credentials(self):
        service = self.load(
            """
name: pub
image: nginx:latest
region: cn
exposure: none
"""
        )
        job = render_nomad_job(self.config(), service, as_json=False)["Job"]
        self.assertNotIn("auth", job["TaskGroups"][0]["Tasks"][0]["Config"])

    def test_healthcheck_url_preserves_path_containing_letter_s(self):
        self.assertEqual(
            _healthcheck_url(["CMD-SHELL", "curl -fsS http://localhost:8080/status || exit 1"]),
            "http://localhost:8080/status",
        )

    def test_output_is_valid_json(self):
        service = self.load(
            """
name: app
image: ghcr.io/acme/app:latest
region: cn
exposure: cn-edge
domain: app.example.com
port: 3000
"""
        )
        text = render_nomad_job(self.config(), service)
        parsed = json.loads(text)
        self.assertIn("Job", parsed)

    def test_control_job_pins_manager_and_binds_state(self):
        job = render_control_job(
            image="ghcr.io/acme/luma-control:v1",
            node_name="manager-1",
            as_json=False,
        )["Job"]
        self.assertEqual(job["ID"], "luma-control")
        # pinned to the manager node
        self.assertIn(
            {"LTarget": "${meta.luma_node_name}", "RTarget": "manager-1", "Operand": "="},
            job["Constraints"],
        )
        task = job["TaskGroups"][0]["Tasks"][0]
        self.assertEqual(
            task["Resources"],
            {"CPU": 500, "MemoryMB": 4096, "MemoryMaxMB": 0},
        )
        # host network + port 8080 (reachable by Traefik; observe is loopback)
        self.assertEqual(job["TaskGroups"][0]["Networks"][0]["Mode"], "host")
        self.assertEqual(job["TaskGroups"][0]["Networks"][0]["ReservedPorts"][0]["Value"], 8080)
        self.assertEqual(task["Config"].get("network_mode"), "host")
        self.assertEqual(task["Env"].get("LUMA_OBSERVE_URL"), "http://127.0.0.1:8428")
        self.assertEqual(job["Update"]["HealthCheck"], "checks")
        service = job["TaskGroups"][0]["Services"][0]
        self.assertEqual(service["Provider"], "nomad")
        self.assertEqual(service["PortLabel"], "http")
        self.assertEqual(service["AddressMode"], "auto")
        self.assertEqual(service["Address"], "127.0.0.1")
        self.assertEqual(
            service["Checks"],
            [{
                "Name": "luma-control-health",
                "Type": "http",
                "PortLabel": "http",
                "Path": "/v1/health",
                "Interval": 10_000_000_000,
                "Timeout": 2_000_000_000,
            }],
        )
        # host binds via mount blocks, never the dangerous volumes shorthand
        self.assertNotIn("volumes", task["Config"])
        sources = {m["source"] for m in task["Config"]["mount"]}
        self.assertIn("/var/run/docker.sock", sources)
        self.assertIn("/opt/luma", sources)
        self.assertNotIn("/opt/luma/control", sources)
        self.assertNotIn("extra_hosts", task["Config"])
        self.assertNotIn("host-gateway", str(task["Config"]))
        self.assertNotIn("/opt/luma/routes", sources)

    def test_control_job_observe_url_is_loopback(self):
        from luma.nomad_render import render_control_job
        job = render_control_job(image="ghcr.io/example/luma-control:test", node_name="manager", as_json=False)["Job"]
        env = job["TaskGroups"][0]["Tasks"][0]["Env"]
        config = job["TaskGroups"][0]["Tasks"][0]["Config"]
        self.assertEqual(env.get("LUMA_OBSERVE_URL"), "http://127.0.0.1:8428")
        self.assertEqual(config.get("network_mode"), "host")
        self.assertNotIn("extra_hosts", config)
        self.assertNotIn("host-gateway", str(config))



    def test_traefik_job_persists_certs_via_named_volume_mount(self):
        job = render_traefik_job(
            image="traefik:v3.6",
            acme_email="ops@example.com",
            tcp_entrypoints=[3306],
            as_json=False,
        )["Job"]
        task = job["TaskGroups"][0]["Tasks"][0]
        self.assertEqual(task["Config"]["network_mode"], "host")
        # CRITICAL: letsencrypt must be a named-volume mount, never the volumes
        # shorthand (which would re-request certs every restart -> ACME limit).
        self.assertNotIn("volumes", task["Config"])
        le = [m for m in task["Config"]["mount"] if m["target"] == "/letsencrypt"][0]
        self.assertEqual(le["type"], "volume")
        self.assertEqual(le["source"], "traefik_traefik_letsencrypt")
        # tcp entrypoint + acme + nomad provider present
        args = task["Config"]["args"]
        self.assertIn("--entrypoints.tcp-3306.address=:3306", args)
        self.assertTrue(any("acme.email=ops@example.com" in a for a in args))
        self.assertTrue(any("providers.nomad=true" in a for a in args))
        self.assertIn("--providers.nomad.watch=false", args)
        self.assertIn("--providers.nomad.refreshinterval=5s", args)
        self.assertIn("--accesslog=true", args)
        self.assertIn("--accesslog.format=json", args)
        self.assertIn(
            "--entrypoints.websecure.transport.respondingTimeouts.readTimeout=300s",
            args,
        )
        self.assertFalse(any("accesslog.filepath" in a for a in args))
        self.assertFalse(any("providers.swarm" in a for a in args))

    def test_traefik_job_uses_cloudflare_dns01_and_wildcard_without_exposing_token(self):
        job = render_traefik_job(
            image="traefik:v3.6",
            acme_email="ops@example.com",
            acme_dns_provider="cloudflare",
            acme_dns_token_file="/opt/luma/traefik/cloudflare-dns-token",
            acme_domains=["example.net"],
            as_json=False,
        )["Job"]
        task = job["TaskGroups"][0]["Tasks"][0]
        args = task["Config"]["args"]
        self.assertIn(
            "--certificatesresolvers.letsencrypt.acme.dnschallenge.provider=cloudflare",
            args,
        )
        self.assertIn(
            "--entrypoints.websecure.http.tls.certresolver=letsencrypt",
            args,
        )
        self.assertFalse(any("httpchallenge" in value for value in args))
        self.assertIn("--entrypoints.websecure.http.tls.domains[0].main=*.example.net", args)
        self.assertIn("--entrypoints.websecure.http.tls.domains[0].sans=example.net", args)
        self.assertEqual(
            task["Env"]["CF_DNS_API_TOKEN_FILE"],
            "/run/secrets/cloudflare-dns-token",
        )
        self.assertEqual(task["Env"]["GOMEMLIMIT"], "384MiB")
        secret_mount = next(
            mount for mount in task["Config"]["mount"]
            if mount["target"] == "/run/secrets/cloudflare-dns-token"
        )
        self.assertEqual(secret_mount["source"], "/opt/luma/traefik/cloudflare-dns-token")
        self.assertTrue(secret_mount["readonly"])
        self.assertNotIn("CF_DNS_API_TOKEN", task["Env"])

    def test_egress_job_static_proxy_port_and_config_bind(self):
        job = render_egress_job(image="metacubex/mihomo:latest", as_json=False)["Job"]
        net = job["TaskGroups"][0]["Networks"][0]
        self.assertEqual(net["ReservedPorts"][0]["Value"], 7890)
        task = job["TaskGroups"][0]["Tasks"][0]
        self.assertEqual(task["Config"]["mount"][0]["source"], "/opt/luma/egress-gateway")
        self.assertEqual(task["Config"]["args"], ["-d", "/root/.config/mihomo"])

    def test_traefik_job_pins_to_ingress_meta(self):
        job = render_traefik_job(image="traefik:v3.6", as_json=False)["Job"]
        self.assertIn(
            {"LTarget": "${meta.ingress}", "RTarget": "true", "Operand": "="},
            job["Constraints"],
        )

    def test_traefik_read_timeout_env_override_and_validation(self):
        import os
        from unittest.mock import patch
        from luma.nomad_render import render_node_traefik_job

        with patch.dict(os.environ, {"LUMA_TRAEFIK_READ_TIMEOUT": "10m"}):
            edge_job = render_traefik_job(image="traefik:v3.6", as_json=False)["Job"]
            node_job = render_node_traefik_job(
                node="home-1",
                image="traefik:v3.6",
                acme_email="ops@example.com",
                cert_resolver="letsencrypt",
                as_json=False,
            )["Job"]
        self.assertIn(
            "--entrypoints.websecure.transport.respondingTimeouts.readTimeout=10m",
            edge_job["TaskGroups"][0]["Tasks"][0]["Config"]["args"],
        )
        self.assertIn(
            "--entrypoints.websecure.transport.respondingTimeouts.readTimeout=10m",
            node_job["TaskGroups"][0]["Tasks"][0]["Config"]["args"],
        )

        for bad in ("0s", "-5s", "abc", "5x", "300s;rm"):
            with self.subTest(bad=bad), patch.dict(os.environ, {"LUMA_TRAEFIK_READ_TIMEOUT": bad}):
                with self.assertRaises(LumaError):
                    render_traefik_job(image="traefik:v3.6", as_json=False)

    def test_cloudflared_sidecar_uses_pinned_image(self):
        from luma.nomad_render import CLOUDFLARED_IMAGE

        self.assertEqual(CLOUDFLARED_IMAGE, "cloudflare/cloudflared:2026.12.1")
        service = self.load(
            """
name: cf-app
image: nginx:alpine
region: cn
exposure: cloudflare-tunnel
domain: cf.example.com
port: 80
tunnel:
  tokenEnv: CF_TUNNEL_TOKEN
"""
        )
        job = render_nomad_job(
            self.config(),
            service,
            as_json=False,
            secrets={"CF_TUNNEL_TOKEN": "tok-123"},
        )["Job"]
        cf_task = next(t for t in job["TaskGroups"][0]["Tasks"] if t["Name"] == "cloudflared")
        self.assertEqual(cf_task["Config"]["image"], "cloudflare/cloudflared:2026.12.1")

    def test_traefik_recovers_from_a_stalled_local_metrics_endpoint(self):
        task = render_traefik_job(image="traefik:v3.6", as_json=False)["Job"]["TaskGroups"][0]["Tasks"][0]
        service = task["Services"][0]
        check = service["Checks"][0]
        self.assertEqual(service["Provider"], "nomad")
        self.assertEqual(service["Address"], "127.0.0.1")
        self.assertEqual(service["PortLabel"], "metrics")
        self.assertEqual(check["Path"], "/metrics")
        self.assertGreaterEqual(check["CheckRestart"]["Grace"], check["Interval"] * check["CheckRestart"]["Limit"])
        self.assertLess(int(task["Env"]["GOMEMLIMIT"].removesuffix("MiB")), task["Resources"]["MemoryMB"])

    def test_traefik_dashboard_disabled_by_default_and_opt_in(self):
        default_args = render_traefik_job(image="traefik:v3.6", as_json=False)["Job"]["TaskGroups"][0]["Tasks"][0]["Config"]["args"]
        self.assertNotIn("--api.dashboard=true", default_args)
        enabled_args = render_traefik_job(image="traefik:v3.6", enable_dashboard=True, as_json=False)["Job"]["TaskGroups"][0]["Tasks"][0]["Config"]["args"]
        self.assertIn("--api.dashboard=true", enabled_args)

    def test_service_labels_allow_own_router_middlewares_and_block_hijacking(self):
        # Legitimate managed registry basicauth and custom middlewares succeed.
        job = self.render(
            """
name: luma-registry
image: registry:2
region: cn
exposure: cn-edge
domain: registry.example.com
port: 5000
labels:
  - traefik.http.middlewares.luma-registry-auth.basicauth.users=builder:{SHA}abc123
  - traefik.http.routers.luma-registry.middlewares=luma-registry-auth
  - traefik.http.middlewares.luma-registry-buf.buffering.maxRequestBodyBytes=0
  - com.example.team=platform
"""
        )
        tags = job["TaskGroups"][0]["Services"][0]["Tags"]
        self.assertIn("traefik.http.routers.luma-registry.middlewares=luma-registry-auth", tags)
        self.assertIn("com.example.team=platform", tags)

        dangerous_labels = [
            "traefik.http.routers.app.service=api@internal",
            "traefik.http.routers.app.service=dashboard@internal",
            "traefik.http.routers.app.service=traefik@internal",
            "traefik.http.routers.luma-control.rule=Host(`control.example.com`)",
            "traefik.http.routers.other-app.middlewares=evil",
            "traefik.tcp.routers.other-db.rule=HostSNI(`*`)",
            "lumaedge.http.routers.other-app.middlewares=evil",
            "traefik.http.routers.app.rule=Host(`control.example.com`)",
            "traefik.http.routers.app.priority=99999",
            "traefik.http.routers.app.entrypoints=metrics",
            "traefik.http.services.other.loadbalancer.passhostheader=false",
            "traefik.http.services.app.loadbalancer.servers[0].url=http://127.0.0.1:8080",
            "luma.edge=other-node",
            "traefik.http.routers.app.middlewares=ok\ntraefik.http.routers.evil.service=api@internal",
            "bad\x00label",
        ]
        for bad in dangerous_labels:
            with self.subTest(label=bad):
                with self.assertRaises(LumaError):
                    self.load(
                        f"name: app\nimage: nginx:latest\nregion: cn\nexposure: cn-edge\ndomain: app.example.com\nport: 80\nlabels:\n  - {json.dumps(bad)}\n"
                    )


class InternalFixedPortTests(unittest.TestCase):
    def config(self):
        return LumaConfig(
            {
                "defaults": {
                    "stackRoot": "stacks",
                    "routesRoot": "routes",
                    "entrypoint": "websecure",
                    "certResolver": "letsencrypt",
                }
            },
            None,
        )

    def load(self, content: str):
        tmp = tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False)
        try:
            tmp.write(content)
            tmp.close()
            return load_service(Path(tmp.name))
        finally:
            Path(tmp.name).unlink(missing_ok=True)

    def test_internal_service_with_publish_port_uses_static_reserved_port(self):
        service = self.load(
            """
name: luma-registry
image: registry:2
region: cn
exposure: none
node: build-1
port: 5000
publishPort: 5000
volumes:
  - luma-registry-data:/var/lib/registry
"""
        )
        job = render_nomad_job(self.config(), service, as_json=False)["Job"]
        net = job["TaskGroups"][0]["Networks"][0]
        self.assertEqual(net["Mode"], "bridge")
        reserved = net["ReservedPorts"][0]
        self.assertEqual(reserved["Value"], 5000)
        self.assertEqual(reserved["To"], 5000)
        # named volume bind for registry data
        mounts = job["TaskGroups"][0]["Tasks"][0]["Config"]["mount"]
        self.assertTrue(any(m["target"] == "/var/lib/registry" and m["type"] == "volume" for m in mounts))

    def test_internal_service_without_publish_port_stays_dynamic(self):
        service = self.load(
            """
name: worker
image: ghcr.io/acme/worker:latest
region: global
exposure: none
port: 8080
"""
        )
        job = render_nomad_job(self.config(), service, as_json=False)["Job"]
        net = job["TaskGroups"][0]["Networks"][0]
        self.assertEqual(net["Mode"], "host")
        self.assertEqual(net["DynamicPorts"][0]["To"], 8080)


if __name__ == "__main__":
    unittest.main()
