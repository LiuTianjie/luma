import tempfile
import unittest
from pathlib import Path

from luma.config import LumaConfig
from luma.errors import LumaError
from luma.compose import load_compose_deployment
from luma.nomad_render import render_compose_job, _resolve_env_value


def cfg(raw=None):
    data = {"defaults": {"engine": "nomad", "entrypoint": "websecure", "certResolver": "letsencrypt"}}
    if raw:
        data.update(raw)
    return LumaConfig(data, None)


def write_deployment(sidecar: str, compose: str):
    d = tempfile.mkdtemp()
    (Path(d) / "docker-compose.yml").write_text(compose)
    sc = Path(d) / "luma.compose.yml"
    sc.write_text(sidecar)
    return load_compose_deployment(sc)


def write_deployment_import_mode(sidecar: str, compose: str):
    d = tempfile.mkdtemp()
    (Path(d) / "docker-compose.yml").write_text(compose)
    sc = Path(d) / "luma.compose.yml"
    sc.write_text(sidecar)
    return load_compose_deployment(sc, allow_build_services=True)


LEDGER_COMPOSE = """
services:
  mysql:
    image: mysql:8.4.9
    environment:
      MYSQL_ROOT_PASSWORD: ${DB_PW}
      MYSQL_DATABASE: ledger
    volumes:
      - mysql_data:/var/lib/mysql
    deploy:
      resources:
        limits: { cpus: "0.50", memory: 512M }
        reservations: { cpus: "0.10", memory: 256M }
  app:
    image: registry.example.com/app:latest
    environment:
      DSN: root:${DB_PW}@tcp(mysql:3306)/ledger
volumes:
  mysql_data:
"""

LEDGER_SIDECAR = """
name: ledger
compose: docker-compose.yml
region: home
services:
  mysql:
    node: lab
    exposure: tcp-relay
    domain: ledger-db.example.com
    port: 3306
    publishPort: 3306
  app:
    node: lab
    exposure: tailscale-relay
    domain: api.example.com
    port: 8888
    publishPort: 8888
"""

REAL_LEDGER_COMPOSE = """
services:
  mysql:
    image: mysql:8.4.9@sha256:c36050afdca850f23cef85703f84c7531a5ae155a11b5ee1c60acb09937c4084
    environment:
      MYSQL_DATABASE: ledger
      MYSQL_ROOT_PASSWORD: ${LEDGER_MYSQL_ROOT_PASSWORD}
      TZ: Asia/Shanghai
    volumes:
      - ledger_mysql_data:/var/lib/mysql
    deploy:
      resources:
        limits: { cpus: "0.50", memory: 512M }
        reservations: { cpus: "0.10", memory: 256M }
  ledger:
    image: git.example.com:3000/acme/ledger:latest
    environment:
      LEDGER_ADMIN_EMAIL: admin@example.com
      LEDGER_ADMIN_PASSWORD: ${LEDGER_ADMIN_PASSWORD}
      LEDGER_JWT_SECRET: ${LEDGER_JWT_SECRET}
      LEDGER_MYSQL_DSN: root:${LEDGER_MYSQL_ROOT_PASSWORD}@tcp(mysql:3306)/ledger?charset=utf8mb4&parseTime=true&loc=Local
      TZ: Asia/Shanghai
  ledger-frontend:
    image: git.example.com:3000/acme/ledger-frontend:latest
  adminer:
    image: adminer:4.8.1
    environment:
      ADMINER_DEFAULT_SERVER: mysql
volumes:
  ledger_mysql_data:
"""

REAL_LEDGER_SIDECAR = """
name: ledger
compose: docker-compose.yml
region: home
services:
  mysql:
    node: lab
    exposure: tcp-relay
    domain: ledger-db.example.net
    port: 3306
    publishPort: 3306
  ledger:
    node: lab
    exposure: tailscale-relay
    domain: api-ledger.example.net
    port: 8888
    publishPort: 8888
  ledger-frontend:
    node: lab
    exposure: tailscale-relay
    domain: ledger.example.net
    port: 80
    publishPort: 8081
  adminer:
    node: lab
    exposure: tailscale-relay
    domain: ledger-db.example.net
    port: 8080
    publishPort: 8080
"""


class ComposeRenderTests(unittest.TestCase):
    def render(self, secrets=None):
        dep = write_deployment(LEDGER_SIDECAR, LEDGER_COMPOSE)
        if secrets is None:
            secrets = {"DB_PW": "s3cr3t"}
        return render_compose_job(cfg(), dep, as_json=False, secrets=secrets)["Job"]

    def test_compose_validate_rejects_build_only_services_by_default(self):
        compose = """
services:
  web:
    build:
      context: .
"""
        sidecar = """
name: tool
compose: docker-compose.yml
region: cn
services:
  web:
    exposure: none
"""
        with self.assertRaisesRegex(LumaError, "Use luma compose validate --import-mode"):
            write_deployment(sidecar, compose)

    def test_compose_import_mode_allows_build_only_services_with_warning(self):
        compose = """
services:
  web:
    build:
      context: .
"""
        sidecar = """
name: tool
compose: docker-compose.yml
region: cn
services:
  web:
    exposure: none
"""
        dep = write_deployment_import_mode(sidecar, compose)
        self.assertIn("compose service web uses build; luma import will build it", dep.warnings[0])

    def test_multi_service_single_group(self):
        job = self.render()
        self.assertEqual(job["ID"], "ledger")
        groups = job["TaskGroups"]
        self.assertEqual(len(groups), 1)  # one group so tasks share netns
        names = {t["Name"] for t in groups[0]["Tasks"]}
        self.assertEqual(names, {"mysql", "app"})

    def test_public_healthcheck_gates_rollout_and_stop_grace_is_preserved(self):
        compose = """
services:
  api:
    image: example.test/api:1
    healthcheck:
      test: [CMD, python, -c, "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/health/ready')"]
      interval: 10s
      timeout: 3s
    stop_grace_period: 60s
"""
        sidecar = """
name: checked-api
compose: docker-compose.yml
region: cn
services:
  api:
    exposure: cn-edge
    domain: api.example.test
    port: 8080
"""
        job = render_compose_job(
            cfg(), write_deployment(sidecar, compose), as_json=False
        )["Job"]

        task = job["TaskGroups"][0]["Tasks"][0]
        self.assertEqual(task["KillTimeout"], 60_000_000_000)
        service = job["TaskGroups"][0]["Services"][0]
        self.assertEqual(
            service["Checks"],
            [
                {
                    "Name": "checked-api-api-health",
                    "PortLabel": "api",
                    "Interval": 10_000_000_000,
                    "Timeout": 3_000_000_000,
                    "Type": "http",
                    "Path": "/health/ready",
                }
            ],
        )
        self.assertEqual(job["Update"]["HealthCheck"], "checks")

    def test_compose_without_public_healthcheck_uses_task_state_gate(self):
        job = self.render()
        self.assertEqual(job["Update"]["HealthCheck"], "task_states")

    def test_storage_class_sidecar_is_rejected(self):
        compose = """
services:
  db:
    image: postgres:17
    volumes:
      - data:/var/lib/postgresql/data
volumes:
  data:
"""
        sidecar = """
name: tenant-db
compose: docker-compose.yml
region: cn
volumes:
  data:
    storageClass: shared
    path: tenants/acme/postgres
services:
  db:
    exposure: none
"""
        with self.assertRaisesRegex(LumaError, "storageClasses are not supported"):
            write_deployment(sidecar, compose)

    def test_all_internal_multi_service_gets_shared_netns_bridge(self):
        # All services exposure:none (the `compose init` default). The group
        # MUST still get a bridge Networks block so the tasks share one netns —
        # otherwise extra_hosts "mysql:127.0.0.1" resolves to the app's OWN
        # loopback and sibling DSNs silently fail while the deploy reports OK.
        compose = """
services:
  app:
    image: registry.example.com/app:latest
    environment:
      DSN: root:pw@tcp(mysql:3306)/db
  mysql:
    image: mysql:8.4.9
    environment:
      MYSQL_ROOT_PASSWORD: pw
"""
        sidecar = """
name: tool
compose: docker-compose.yml
region: home
services:
  app:
    node: lab
    exposure: none
  mysql:
    node: lab
    exposure: none
"""
        dep = write_deployment(sidecar, compose)
        group = render_compose_job(cfg(), dep, as_json=False)["Job"]["TaskGroups"][0]
        self.assertEqual(len(group["Tasks"]), 2)
        networks = group["Networks"]
        self.assertEqual(networks[0]["Mode"], "bridge")
        # no exposed port -> no ReservedPorts, but the bridge block still exists
        self.assertNotIn("ReservedPorts", networks[0])
        app = next(t for t in group["Tasks"] if t["Name"] == "app")
        self.assertIn("mysql:127.0.0.1", app["Config"]["extra_hosts"])

    def test_single_service_internal_needs_no_network_block(self):
        # A lone service has no sibling to reach, so no shared-netns bridge is
        # required (and none should be emitted when there's no published port).
        compose = """
services:
  app:
    image: registry.example.com/app:latest
"""
        sidecar = """
name: tool
compose: docker-compose.yml
region: home
services:
  app:
    node: lab
    exposure: none
"""
        dep = write_deployment(sidecar, compose)
        group = render_compose_job(cfg(), dep, as_json=False)["Job"]["TaskGroups"][0]
        self.assertEqual(len(group["Tasks"]), 1)
        self.assertNotIn("Networks", group)

    def test_secret_resolved_from_env(self):
        job = self.render()
        mysql = next(t for t in job["TaskGroups"][0]["Tasks"] if t["Name"] == "mysql")
        self.assertEqual(mysql["Env"]["MYSQL_ROOT_PASSWORD"], "s3cr3t")
        app = next(t for t in job["TaskGroups"][0]["Tasks"] if t["Name"] == "app")
        # ${DB_PW} substituted, no leftover placeholder
        self.assertIn("s3cr3t", app["Env"]["DSN"])
        self.assertNotIn("${", app["Env"]["DSN"])

    def test_extra_hosts_preserve_service_name_dsn(self):
        job = self.render()
        app = next(t for t in job["TaskGroups"][0]["Tasks"] if t["Name"] == "app")
        # the compose DSN references `mysql:3306` by service name — must survive
        self.assertIn("tcp(mysql:3306)", app["Env"]["DSN"])
        # and extra_hosts maps that name to loopback in the shared netns
        self.assertIn("mysql:127.0.0.1", app["Config"]["extra_hosts"])

    def test_named_volume_uses_mount_block(self):
        job = self.render()
        mysql = next(t for t in job["TaskGroups"][0]["Tasks"] if t["Name"] == "mysql")
        self.assertNotIn("volumes", mysql["Config"])
        mnt = mysql["Config"]["mount"][0]
        self.assertEqual(mnt["type"], "volume")
        self.assertEqual(mnt["source"], "mysql_data")
        self.assertEqual(mnt["target"], "/var/lib/mysql")

    def test_reserved_ports_and_resources(self):
        job = self.render()
        ports = {p["Label"]: (p["Value"], p["To"]) for p in job["TaskGroups"][0]["Networks"][0]["ReservedPorts"]}
        self.assertEqual(ports["mysql"], (3306, 3306))
        self.assertEqual(ports["app"], (8888, 8888))
        mysql = next(t for t in job["TaskGroups"][0]["Tasks"] if t["Name"] == "mysql")
        self.assertEqual(mysql["Resources"]["CPU"], 100)            # reservation 0.10 -> 100 MHz
        self.assertEqual(mysql["Resources"]["MemoryMB"], 256)        # reservation
        self.assertEqual(mysql["Resources"]["MemoryMaxMB"], 512)     # limit

    def test_dynamic_edge_compose_uses_canary_before_promoting(self):
        compose = """
services:
  web:
    image: registry.example.com/web:latest
"""
        sidecar = """
name: web-stack
compose: docker-compose.yml
region: cn
services:
  web:
    node: cn-2
    exposure: cn-edge
    domain: web.example.com
    port: 3000
"""
        dep = write_deployment(sidecar, compose)
        job = render_compose_job(
            cfg({"nodes": {"cn-2": {"host": "cn-2", "tailscaleIP": "100.64.0.13"}}}),
            dep,
            as_json=False,
        )["Job"]

        update = job["Update"]
        self.assertEqual(update["Canary"], 1)
        self.assertTrue(update["AutoPromote"])
        self.assertTrue(update["AutoRevert"])
        self.assertEqual(update["MaxParallel"], 1)
        self.assertEqual(update["HealthyDeadline"], 1_800_000_000_000)
        self.assertEqual(update["ProgressDeadline"], 2_400_000_000_000)
        network = job["TaskGroups"][0]["Networks"][0]
        self.assertEqual(network["DynamicPorts"][0]["Label"], "web")
        self.assertEqual(network["DynamicPorts"][0]["To"], 3000)
        self.assertNotIn("ReservedPorts", network)
        svc = job["TaskGroups"][0]["Services"][0]
        self.assertEqual(svc["Name"], "web-stack-web")
        self.assertEqual(svc["Address"], "100.64.0.13")
        self.assertNotIn("AddressMode", svc)
        self.assertIn(
            "traefik.http.routers.web-stack-web.rule=Host(`web.example.com`)",
            svc["Tags"],
        )
        self.assertIn(
            "traefik.http.routers.web-stack-web.service=web-stack-web",
            svc["Tags"],
        )

    def test_local_volume_pins_group_and_disables_canary(self):
        compose = """
services:
  web:
    image: registry.example.com/web:latest
    volumes:
      - app-data:/var/lib/app
volumes:
  app-data:
"""
        sidecar = """
name: web-stack
compose: docker-compose.yml
region: cn
volumes:
  app-data:
    local:
      node: manager
      path: /srv/luma/web-stack/app-data
services:
  web:
    exposure: cn-edge
    domain: web.example.com
    port: 3000
"""
        dep = write_deployment(sidecar, compose)
        job = render_compose_job(cfg(), dep, as_json=False)["Job"]

        constraints = {
            (item.get("LTarget"), item.get("RTarget"))
            for item in job["Constraints"]
        }
        self.assertIn(("${meta.luma_node_name}", "manager"), constraints)
        mount = job["TaskGroups"][0]["Tasks"][0]["Config"]["mount"][0]
        self.assertEqual(mount["type"], "bind")
        self.assertEqual(mount["source"], "/srv/luma/web-stack/app-data")
        self.assertNotIn("Canary", job["Update"])
        self.assertNotIn("AutoPromote", job["Update"])

    def test_local_volume_rejects_relative_host_path(self):
        compose = """
services:
  app:
    image: nginx:alpine
    volumes:
      - app-data:/data
volumes:
  app-data:
"""
        sidecar = """
name: app-stack
compose: docker-compose.yml
region: cn
volumes:
  app-data:
    local:
      node: manager
      path: srv/luma/app-data
"""
        with self.assertRaisesRegex(LumaError, "absolute path"):
            write_deployment(sidecar, compose)

    def test_compose_edge_service_and_router_names_are_isolated_per_stack(self):
        compose = """
services:
  web:
    image: registry.example.com/web:latest
"""

        def render(stack_name: str, domain: str):
            dep = write_deployment(
                f"""
name: {stack_name}
compose: docker-compose.yml
region: cn
services:
  web:
    exposure: cn-edge
    domain: {domain}
    port: 3000
""",
                compose,
            )
            return render_compose_job(cfg(), dep, as_json=False)["Job"]["TaskGroups"][0]

        tenant_a = render("tenant-a", "a.example.com")
        tenant_b = render("tenant-b", "b.example.com")
        service_a = tenant_a["Services"][0]
        service_b = tenant_b["Services"][0]

        self.assertEqual(service_a["Name"], "tenant-a-web")
        self.assertEqual(service_b["Name"], "tenant-b-web")
        self.assertNotEqual(service_a["Name"], service_b["Name"])
        self.assertEqual(service_a["Address"], "${meta.luma_tailscale_ip}")
        self.assertNotIn("AddressMode", service_a)
        self.assertIn(
            "traefik.http.routers.tenant-a-web.rule=Host(`a.example.com`)",
            service_a["Tags"],
        )
        self.assertIn(
            "traefik.http.routers.tenant-b-web.rule=Host(`b.example.com`)",
            service_b["Tags"],
        )
        # User-facing Compose/task semantics remain unchanged.
        self.assertEqual(tenant_a["Tasks"][0]["Name"], "web")
        self.assertEqual(tenant_a["Networks"][0]["DynamicPorts"][0]["Label"], "web")

    def test_compose_publish_port_skips_canary_to_avoid_port_conflict(self):
        compose = """
services:
  web:
    image: registry.example.com/web:latest
"""
        sidecar = """
name: web-stack
compose: docker-compose.yml
region: cn
services:
  web:
    exposure: cn-edge
    domain: web.example.com
    port: 3000
    publishPort: 18080
"""
        dep = write_deployment(sidecar, compose)
        job = render_compose_job(cfg(), dep, as_json=False)["Job"]

        update = job["Update"]
        self.assertNotIn("Canary", update)
        self.assertNotIn("AutoPromote", update)
        network = job["TaskGroups"][0]["Networks"][0]
        self.assertEqual(network["ReservedPorts"][0]["Label"], "web")
        self.assertEqual(network["ReservedPorts"][0]["Value"], 18080)
        self.assertEqual(network["ReservedPorts"][0]["To"], 3000)
        self.assertNotIn("DynamicPorts", network)

    def test_node_pin_and_region_constraints(self):
        job = self.render()
        cons = {(c["LTarget"], c["RTarget"]) for c in job["Constraints"]}
        self.assertIn(("${meta.region}", "home"), cons)
        self.assertIn(("${meta.luma_node_name}", "lab"), cons)

    def test_missing_secret_raises(self):
        with self.assertRaises(LumaError):
            self.render(secrets={})

    def test_cloudflare_tunnel_exposure_rejected_at_load(self):
        # compose has no cloudflared sidecar path; a tunnel service would deploy
        # "successfully" yet render unreachable. Must fail fast at load time.
        compose = """
services:
  app:
    image: registry.example.com/app:latest
"""
        sidecar = """
name: tool
compose: docker-compose.yml
region: home
services:
  app:
    exposure: cloudflare-tunnel
    domain: tool.example.com
    port: 8080
"""
        with self.assertRaises(LumaError) as ctx:
            write_deployment(sidecar, compose)
        self.assertIn("cloudflare-tunnel", str(ctx.exception))

    def test_conflicting_service_regions_raise(self):
        compose = """
services:
  mysql:
    image: mysql:8.4.9
    environment:
      MYSQL_ROOT_PASSWORD: ${DB_PW}
  app:
    image: registry.example.com/app:latest
"""
        sidecar = """
name: ledger
compose: docker-compose.yml
region: home
services:
  mysql:
    region: home
    exposure: none
  app:
    region: cn
    exposure: none
"""
        dep = write_deployment(sidecar, compose)
        with self.assertRaises(LumaError):
            render_compose_job(cfg(), dep, as_json=False)

    def test_invalid_volume_spec_raises(self):
        compose = """
services:
  mysql:
    image: mysql:8.4.9
    environment:
      MYSQL_ROOT_PASSWORD: ${DB_PW}
    volumes:
      - "/var/lib/mysql:"
"""
        sidecar = """
name: ledger
compose: docker-compose.yml
region: home
services:
  mysql:
    node: lab
    exposure: none
"""
        dep = write_deployment(sidecar, compose)
        with self.assertRaises(LumaError):
            render_compose_job(cfg(), dep, as_json=False)

    def test_anonymous_volume_is_dropped_not_rejected(self):
        # docker-compose short syntax: a bare container path declares an
        # anonymous volume. It has no host source, so it cannot become a Nomad
        # mount, but it must NOT abort the deploy (regression guard).
        compose = """
services:
  mysql:
    image: mysql:8.4.9
    environment:
      MYSQL_ROOT_PASSWORD: ${DB_PW}
    volumes:
      - /var/lib/mysql
"""
        sidecar = """
name: ledger
compose: docker-compose.yml
region: home
services:
  mysql:
    node: lab
    exposure: none
"""
        dep = write_deployment(sidecar, compose)
        job = render_compose_job(cfg(), dep, as_json=False, secrets={"DB_PW": "x"})["Job"]
        mysql = next(t for t in job["TaskGroups"][0]["Tasks"] if t["Name"] == "mysql")
        # anonymous volume dropped: no mount block referencing it
        self.assertNotIn("mount", mysql["Config"])

    def test_long_form_dict_volume_renders_correct_mount(self):
        # docker-compose long/expanded syntax (what `docker compose config`
        # emits). render must honor the dict form, not stringify+split it.
        compose = """
services:
  mysql:
    image: mysql:8.4.9
    environment:
      MYSQL_ROOT_PASSWORD: ${DB_PW}
    volumes:
      - type: volume
        source: mysql_data
        target: /var/lib/mysql
      - type: bind
        source: /srv/conf
        target: /etc/mysql/conf.d
        read_only: true
"""
        sidecar = """
name: ledger
compose: docker-compose.yml
region: home
services:
  mysql:
    node: lab
    exposure: none
"""
        dep = write_deployment(sidecar, compose)
        job = render_compose_job(cfg(), dep, as_json=False, secrets={"DB_PW": "x"})["Job"]
        mysql = next(t for t in job["TaskGroups"][0]["Tasks"] if t["Name"] == "mysql")
        mounts = mysql["Config"]["mount"]
        named = next(m for m in mounts if m["type"] == "volume")
        self.assertEqual(named["source"], "mysql_data")
        self.assertEqual(named["target"], "/var/lib/mysql")
        self.assertFalse(named["readonly"])
        bind = next(m for m in mounts if m["type"] == "bind")
        self.assertEqual(bind["source"], "/srv/conf")
        self.assertEqual(bind["target"], "/etc/mysql/conf.d")
        self.assertTrue(bind["readonly"])

    def test_long_form_anonymous_volume_dropped(self):
        # dict form with no source (anonymous/tmpfs) must drop, not crash
        compose = """
services:
  mysql:
    image: mysql:8.4.9
    environment:
      MYSQL_ROOT_PASSWORD: ${DB_PW}
    volumes:
      - type: volume
        target: /var/lib/mysql
"""
        sidecar = """
name: ledger
compose: docker-compose.yml
region: home
services:
  mysql:
    node: lab
    exposure: none
"""
        dep = write_deployment(sidecar, compose)
        job = render_compose_job(cfg(), dep, as_json=False, secrets={"DB_PW": "x"})["Job"]
        mysql = next(t for t in job["TaskGroups"][0]["Tasks"] if t["Name"] == "mysql")
        self.assertNotIn("mount", mysql["Config"])


    def test_secret_placeholder_can_be_kept_for_validation(self):
        dep = write_deployment(LEDGER_SIDECAR, LEDGER_COMPOSE)
        job = render_compose_job(cfg(), dep, as_json=False, resolve_secrets=False)["Job"]
        mysql = next(t for t in job["TaskGroups"][0]["Tasks"] if t["Name"] == "mysql")
        app = next(t for t in job["TaskGroups"][0]["Tasks"] if t["Name"] == "app")
        self.assertEqual(mysql["Env"]["MYSQL_ROOT_PASSWORD"], "${DB_PW}")
        self.assertIn("${DB_PW}", app["Env"]["DSN"])

    def test_resolve_env_passthrough_non_secret(self):
        self.assertEqual(_resolve_env_value("plain-value"), "plain-value")

    def test_real_ledger_shape_renders_ports_volume_and_private_auth(self):
        dep = write_deployment(REAL_LEDGER_SIDECAR, REAL_LEDGER_COMPOSE)
        auth = {"username": "deploy", "password": "token", "serveraddress": "git.example.com:3000"}
        job = render_compose_job(
            cfg(),
            dep,
            as_json=False,
            registry_auth_resolver=lambda image: auth if image.startswith("git.example.com:3000/") else None,
            secrets={
                "LEDGER_MYSQL_ROOT_PASSWORD": "mysql-secret",
                "LEDGER_ADMIN_PASSWORD": "admin-secret",
                "LEDGER_JWT_SECRET": "jwt-secret",
            },
        )["Job"]

        group = job["TaskGroups"][0]
        self.assertEqual({task["Name"] for task in group["Tasks"]}, {"mysql", "ledger", "ledger-frontend", "adminer"})
        constraints = {(c["LTarget"], c["RTarget"]) for c in job["Constraints"]}
        self.assertIn(("${meta.region}", "home"), constraints)
        self.assertIn(("${meta.luma_node_name}", "lab"), constraints)
        ports = {p["Label"]: (p["Value"], p["To"]) for p in group["Networks"][0]["ReservedPorts"]}
        self.assertEqual(ports["mysql"], (3306, 3306))
        self.assertEqual(ports["ledger"], (8888, 8888))
        self.assertEqual(ports["ledger_frontend"], (8081, 80))
        self.assertEqual(ports["adminer"], (8080, 8080))

        mysql = next(t for t in group["Tasks"] if t["Name"] == "mysql")
        self.assertEqual(mysql["Config"]["mount"][0]["source"], "ledger_mysql_data")
        self.assertEqual(mysql["Config"]["mount"][0]["type"], "volume")
        self.assertEqual(mysql["Env"]["MYSQL_ROOT_PASSWORD"], "mysql-secret")
        app = next(t for t in group["Tasks"] if t["Name"] == "ledger")
        self.assertEqual(app["Config"]["auth"]["server_address"], "git.example.com:3000")
        self.assertIn("root:mysql-secret@tcp(mysql:3306)", app["Env"]["LEDGER_MYSQL_DSN"])
        frontend = next(t for t in group["Tasks"] if t["Name"] == "ledger-frontend")
        self.assertEqual(frontend["Config"]["auth"]["username"], "deploy")

    def test_compose_extra_hosts_list_mapping_gateway_and_secret_substitution(self):
        compose = """
services:
  api:
    image: registry.example.com/api:1
    extra_hosts:
      - "luma.example.com:100.64.0.10"
      - "host.docker.internal=host-gateway"
      - "v6.example.com:[2001:db8::1]"
      - "dyn.example.com:${CONTROL_INTERNAL_IP}"
  worker:
    image: registry.example.com/worker:1
    extra_hosts:
      luma.example.com: "100.64.0.10"
      host.docker.internal: host-gateway
"""
        sidecar = """
name: extra-hosts-demo
compose: docker-compose.yml
region: cn
services:
  api:
    exposure: cn-edge
    domain: api.example.com
    port: 8080
  worker:
    exposure: none
"""
        dep = write_deployment(sidecar, compose)
        job = render_compose_job(
            cfg(),
            dep,
            as_json=False,
            secrets={"CONTROL_INTERNAL_IP": "10.10.0.5"},
        )["Job"]
        tasks = {t["Name"]: t for t in job["TaskGroups"][0]["Tasks"]}
        self.assertEqual(
            tasks["api"]["Config"]["extra_hosts"],
            [
                "api:127.0.0.1",
                "worker:127.0.0.1",
                "luma.example.com:100.64.0.10",
                "host.docker.internal:host-gateway",
                "v6.example.com:2001:db8::1",
                "dyn.example.com:10.10.0.5",
            ],
        )
        self.assertEqual(
            tasks["worker"]["Config"]["extra_hosts"],
            [
                "api:127.0.0.1",
                "worker:127.0.0.1",
                "luma.example.com:100.64.0.10",
                "host.docker.internal:host-gateway",
            ],
        )

    def test_compose_extra_hosts_rejects_invalid_target_and_sibling_collision(self):
        bad_ip = """
services:
  api:
    image: registry.example.com/api:1
    extra_hosts:
      - "luma.example.com:not-an-ip"
"""
        sidecar = """
name: bad-extra
compose: docker-compose.yml
region: cn
services:
  api:
    exposure: none
"""
        with self.assertRaisesRegex(LumaError, "extra_hosts"):
            write_deployment(sidecar, bad_ip)

        collision_compose = """
services:
  api:
    image: registry.example.com/api:1
    extra_hosts:
      - "db:10.0.0.9"
  db:
    image: postgres:16
"""
        collision_sidecar = """
name: collision-extra
compose: docker-compose.yml
region: cn
services:
  api:
    exposure: none
  db:
    exposure: none
"""
        dep = write_deployment(collision_sidecar, collision_compose)
        with self.assertRaisesRegex(LumaError, "cannot override sibling service name: db"):
            render_compose_job(cfg(), dep, as_json=False)

    def test_duplicate_sibling_container_and_published_ports_rejected(self):
        compose = """
services:
  web:
    image: nginx:alpine
  api:
    image: ghcr.io/acme/api:1
"""
        dup_container = """
name: dup-container
compose: docker-compose.yml
region: cn
services:
  web:
    exposure: cn-edge
    domain: web.example.com
    port: 8080
  api:
    exposure: cn-edge
    domain: api.example.com
    port: 8080
"""
        with self.assertRaisesRegex(LumaError, "container port 8080"):
            write_deployment(dup_container, compose)

        dup_published = """
name: dup-published
compose: docker-compose.yml
region: home
services:
  web:
    node: lab
    exposure: tailscale-relay
    domain: web.example.com
    port: 3000
    publishPort: 18080
  api:
    node: lab
    exposure: tailscale-relay
    domain: api.example.com
    port: 4000
    publishPort: 18080
"""
        with self.assertRaisesRegex(LumaError, "publish host port 18080"):
            write_deployment(dup_published, compose)

    def test_compose_translates_entrypoint_working_dir_user_and_shm_size(self):
        compose = """
services:
  worker:
    image: ghcr.io/acme/worker:1
    entrypoint: ["/usr/bin/tini", "--"]
    command: ["python", "run.py"]
    working_dir: /srv/app
    user: "1000:1000"
    shm_size: 256m
  helper:
    image: ghcr.io/acme/helper:1
    entrypoint: "/bin/sh -c"
    user: 1001
    shm_size: 67108864
"""
        sidecar = """
name: runtime-opts
compose: docker-compose.yml
region: cn
services:
  worker:
    exposure: none
  helper:
    exposure: none
"""
        dep = write_deployment(sidecar, compose)
        job = render_compose_job(cfg(), dep, as_json=False)["Job"]
        tasks = {t["Name"]: t for t in job["TaskGroups"][0]["Tasks"]}

        worker = tasks["worker"]
        self.assertEqual(worker["Config"]["entrypoint"], ["/usr/bin/tini", "--"])
        self.assertEqual(worker["Config"]["args"], ["python", "run.py"])
        self.assertEqual(worker["Config"]["work_dir"], "/srv/app")
        self.assertEqual(worker["User"], "1000:1000")
        self.assertEqual(worker["Config"]["shm_size"], 256 * 1024 * 1024)

        helper = tasks["helper"]
        self.assertEqual(helper["Config"]["entrypoint"], ["/bin/sh", "-c"])
        self.assertEqual(helper["User"], "1001")
        self.assertEqual(helper["Config"]["shm_size"], 67108864)

    def test_internal_compose_service_healthcheck_emits_tagless_alloc_check(self):
        compose = """
services:
  db:
    image: clickhouse/clickhouse-server:24
    expose:
      - "8123"
    healthcheck:
      test: ["CMD-SHELL", "wget -qO- http://127.0.0.1:8123/ping || exit 1"]
      interval: 15s
      timeout: 5s
"""
        sidecar = """
name: internal-db
compose: docker-compose.yml
region: cn
services:
  db:
    exposure: none
"""
        dep = write_deployment(sidecar, compose)
        job = render_compose_job(cfg(), dep, as_json=False)["Job"]
        group = job["TaskGroups"][0]

        # Needs bridge network so AddressMode="alloc" is valid Nomad 2.1.1 JSON.
        self.assertEqual(group["Networks"][0]["Mode"], "bridge")
        self.assertEqual(len(group["Services"]), 1)
        svc = group["Services"][0]
        self.assertEqual(svc["Name"], "internal-db-db-health")
        self.assertEqual(svc["AddressMode"], "alloc")
        self.assertEqual(svc["PortLabel"], "8123")
        self.assertNotIn("Tags", svc)
        self.assertEqual(
            svc["Checks"],
            [
                {
                    "Name": "internal-db-db-health",
                    "PortLabel": "8123",
                    "AddressMode": "alloc",
                    "Interval": 15_000_000_000,
                    "Timeout": 5_000_000_000,
                    "Type": "http",
                    "Path": "/ping",
                }
            ],
        )
        self.assertEqual(job["Update"]["HealthCheck"], "checks")
        # Tagless internal check must NOT add a spurious Tailscale service-address constraint.
        constraints = job.get("Constraints") or []
        self.assertFalse(
            any("luma_tailscale_ip" in str(c.get("LTarget", "")) for c in constraints)
        )

    def test_internal_healthcheck_port_falls_back_to_override_and_ports_and_string_test(self):
        compose = """
services:
  worker:
    image: ghcr.io/acme/worker:1
    ports:
      - "19000:9000"
    healthcheck:
      test: "curl -fsS http://localhost:9000/readyz"
      interval: 10s
      timeout: 2s
"""
        sidecar = """
name: internal-worker
compose: docker-compose.yml
region: cn
services:
  worker:
    exposure: none
"""
        dep = write_deployment(sidecar, compose)
        job = render_compose_job(cfg(), dep, as_json=False)["Job"]
        svc = job["TaskGroups"][0]["Services"][0]
        self.assertEqual(svc["PortLabel"], "9000")
        self.assertEqual(svc["Checks"][0]["Type"], "http")
        self.assertEqual(svc["Checks"][0]["Path"], "/readyz")

        # override.port takes precedence even for TCP healthchecks without URL port.
        compose_tcp = """
services:
  cache:
    image: redis:7
    healthcheck:
      test: ["CMD", "redis-cli", "ping"]
      interval: 10s
      timeout: 2s
"""
        sidecar_tcp = """
name: internal-cache
compose: docker-compose.yml
region: cn
services:
  cache:
    exposure: none
    port: 6379
"""
        dep_tcp = write_deployment(sidecar_tcp, compose_tcp)
        job_tcp = render_compose_job(cfg(), dep_tcp, as_json=False)["Job"]
        svc_tcp = job_tcp["TaskGroups"][0]["Services"][0]
        self.assertEqual(svc_tcp["AddressMode"], "alloc")
        self.assertEqual(svc_tcp["PortLabel"], "6379")
        self.assertEqual(svc_tcp["Checks"][0]["Type"], "tcp")

    def test_internal_healthcheck_skips_macos_and_single_loopback_worker_but_keeps_multiservice(self):
        from luma.compose_network import region_has_mac_node

        mac_nodes = {
            "mac-mini": {"name": "mac-mini", "region": "home", "platform": "darwin/arm64"},
            "linux-home": {"name": "linux-home", "region": "home", "platform": "linux/amd64"},
        }
        compose_with_expose = """
services:
  db:
    image: clickhouse/clickhouse-server:24
    expose:
      - "8123"
    healthcheck:
      test: ["CMD-SHELL", "wget -qO- http://127.0.0.1:8123/ping || exit 1"]
      interval: 15s
      timeout: 5s
"""
        # 1. Single-service exposure:none pinned to a Mac node -> NO bridge network, NO alloc check.
        dep_mac_pin = write_deployment(
            "name: mac-db\ncompose: docker-compose.yml\nregion: home\nservices:\n  db:\n    node: mac-mini\n    exposure: none\n",
            compose_with_expose,
        )
        self.assertTrue(region_has_mac_node(dep_mac_pin, mac_nodes))
        job_mac_pin = render_compose_job(cfg(), dep_mac_pin, as_json=False, node_records=mac_nodes)["Job"]
        self.assertNotIn("Networks", job_mac_pin["TaskGroups"][0])
        self.assertNotIn("Services", job_mac_pin["TaskGroups"][0])
        self.assertEqual(job_mac_pin["Update"]["HealthCheck"], "task_states")

        # 2. Single-service exposure:none unpinned in a region containing a Mac node -> NO bridge/alloc check.
        dep_mac_region = write_deployment(
            "name: home-db\ncompose: docker-compose.yml\nregion: home\nservices:\n  db:\n    exposure: none\n",
            compose_with_expose,
        )
        self.assertTrue(region_has_mac_node(dep_mac_region, mac_nodes))
        job_mac_region = render_compose_job(cfg(), dep_mac_region, as_json=False, node_records=mac_nodes)["Job"]
        self.assertNotIn("Networks", job_mac_region["TaskGroups"][0])
        self.assertNotIn("Services", job_mac_region["TaskGroups"][0])
        self.assertEqual(job_mac_region["Update"]["HealthCheck"], "task_states")

        # 3. Explicitly pinned to a Linux node in a mixed region -> Linux alloc check STILL emitted.
        dep_linux_pin = write_deployment(
            "name: linux-db\ncompose: docker-compose.yml\nregion: home\nservices:\n  db:\n    node: linux-home\n    exposure: none\n",
            compose_with_expose,
        )
        self.assertFalse(region_has_mac_node(dep_linux_pin, mac_nodes))
        job_linux_pin = render_compose_job(cfg(), dep_linux_pin, as_json=False, node_records=mac_nodes)["Job"]
        self.assertEqual(job_linux_pin["TaskGroups"][0]["Networks"][0]["Mode"], "bridge")
        self.assertEqual(job_linux_pin["TaskGroups"][0]["Services"][0]["AddressMode"], "alloc")
        self.assertEqual(job_linux_pin["Update"]["HealthCheck"], "checks")

        # 4. Single-service loopback-only Linux worker (no override.port, no expose, no ports) -> task_states.
        loopback_worker = """
services:
  worker:
    image: ghcr.io/acme/worker:1
    healthcheck:
      test: ["CMD-SHELL", "curl -fsS http://127.0.0.1:9000/healthz || exit 1"]
      interval: 10s
      timeout: 2s
"""
        dep_loopback = write_deployment(
            "name: loopback-worker\ncompose: docker-compose.yml\nregion: cn\nservices:\n  worker:\n    exposure: none\n",
            loopback_worker,
        )
        job_loopback = render_compose_job(cfg(), dep_loopback, as_json=False)["Job"]
        self.assertNotIn("Networks", job_loopback["TaskGroups"][0])
        self.assertNotIn("Services", job_loopback["TaskGroups"][0])
        self.assertEqual(job_loopback["Update"]["HealthCheck"], "task_states")

        # 5. Multi-service Linux stack where internal DB has healthcheck without expose/ports -> alloc check emitted!
        multiservice_compose = """
services:
  app:
    image: ghcr.io/acme/app:1
  db:
    image: clickhouse/clickhouse-server:24
    healthcheck:
      test: ["CMD-SHELL", "wget -qO- http://127.0.0.1:8123/ping || exit 1"]
      interval: 15s
      timeout: 5s
"""
        dep_multi = write_deployment(
            "name: multi-stack\ncompose: docker-compose.yml\nregion: cn\nservices:\n  app:\n    exposure: none\n  db:\n    exposure: none\n",
            multiservice_compose,
        )
        job_multi = render_compose_job(cfg(), dep_multi, as_json=False)["Job"]
        self.assertEqual(job_multi["TaskGroups"][0]["Networks"][0]["Mode"], "bridge")
        svc_multi = job_multi["TaskGroups"][0]["Services"][0]
        self.assertEqual(svc_multi["Name"], "multi-stack-db-health")
        self.assertEqual(svc_multi["AddressMode"], "alloc")
        self.assertEqual(svc_multi["PortLabel"], "8123")
        self.assertEqual(job_multi["Update"]["HealthCheck"], "checks")

    def test_unimplemented_compose_directives_emit_non_fatal_warnings(self):
        compose = """
services:
  app:
    image: ghcr.io/acme/app:1
    depends_on:
      - db
    tmpfs:
      - /tmp
    cap_add:
      - NET_ADMIN
    devices:
      - /dev/null:/dev/null
    ulimits:
      nofile: 65535
    logging:
      driver: json-file
    env_file:
      - .env
    networks:
      - internal
    labels:
      com.example.team: infra
  db:
    image: postgres:16
"""
        sidecar = """
name: warn-stack
compose: docker-compose.yml
region: cn
services:
  app:
    exposure: none
  db:
    exposure: none
"""
        dep = write_deployment(sidecar, compose)
        joined = "\n".join(dep.warnings)
        for directive in (
            "depends_on",
            "tmpfs",
            "cap_add",
            "devices",
            "ulimits",
            "logging",
            "env_file",
            "networks",
            "labels",
        ):
            with self.subTest(directive=directive):
                self.assertIn(directive, joined)
                self.assertIn("compose service app", joined)


if __name__ == "__main__":
    unittest.main()
