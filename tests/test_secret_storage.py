"""Persistent encryption, private input and task-bound secret regressions."""
import base64
import copy
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.parse
from pathlib import Path
from unittest import mock

from luma import bootstrap, nomad_secrets, nomad_security, secret_storage
from luma.control import database, state
from luma.errors import LumaError
from luma.local import LocalExecutor, LocalResult
from luma.secret_redaction import redact_document, restore_configuration

CANARY = 'nonproduction-key-雪-"quoted"\n${secret.luma.literal}\n$(never-execute)'


class VariableStore:
    """An API-shaped store for renderer tests; protocol tests use real Nomad."""
    def __init__(self):
        self.variables = {}
        self.index = 0
        self.writes = 0

    def error(self, code):
        cause = urllib.error.HTTPError("http://fixture", code, "fixture", {}, io.BytesIO())
        raise LumaError(f"Nomad API error {code}: fixture") from cause

    def request(self, method, route, body=None, **kwargs):
        if route == "/v1/acl/policies":
            return []
        parsed = urllib.parse.urlsplit(route)
        query = urllib.parse.parse_qs(parsed.query)
        namespace = query.get("namespace", ["default"])[0]
        if parsed.path.startswith("/v1/var/"):
            path = urllib.parse.unquote(parsed.path.removeprefix("/v1/var/"))
            key = namespace, path
            previous = self.variables.get(key)
            if method == "GET":
                if previous is None:
                    self.error(404)
                return copy.deepcopy(previous)
            if int(query.get("cas", ["0"])[0]) != int((previous or {}).get("ModifyIndex") or 0):
                self.error(409)
            self.index += 1
            self.writes += 1
            self.variables[key] = {"Namespace": namespace, "Path": path, "Items": copy.deepcopy(body["Items"]),
                                   "ModifyIndex": self.index, "ModifyTime": time.time_ns()}
            return copy.deepcopy(self.variables[key])
        raise AssertionError("unexpected fixture request: " + route)


class KeyFixture(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="luma-secrets-unit-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.runtime = self.root / "runtime"
        self.fake = VariableStore()
        self.key = {"schema": 1, "id": "fixture-key", "key": base64.b64encode(bytes(range(32))).decode()}
        patches = [
            mock.patch.dict(os.environ, {"LUMA_CONTROL_STATE_DIR": str(self.root / "control"), "LUMA_NOMAD_SECURITY_DIR": str(self.runtime), "LUMA_SECURITY_AUDIT_FILE": ""}),
            mock.patch.object(secret_storage, "KEY_ROOT", self.root / "keys"),
            mock.patch.object(secret_storage, "KEY_FILE", self.root / "keys" / "control-data.key"),
            mock.patch.object(secret_storage, "_client", return_value=self.fake),
        ]
        secret_storage._keys.clear()
        self.addCleanup(secret_storage._keys.clear)
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def enable(self):
        nomad_security.private_write(secret_storage.KEY_FILE, json.dumps(self.key))
        self.fake.variables["default", secret_storage.KEY_VARIABLE] = {
            "Namespace": "default", "Path": secret_storage.KEY_VARIABLE,
            "Items": {"id": self.key["id"], "key": self.key["key"]}, "ModifyIndex": 1,
        }
        nomad_security.private_write(secret_storage.profile_path(), json.dumps({
            "schema": 1, "format": secret_storage.FORMAT, "keyId": self.key["id"], "keyVariable": secret_storage.KEY_VARIABLE,
        }))


class EncryptedPersistence(KeyFixture):
    def data(self):
        return {"clusterId": "fixture", "deployToken": "nonproduction-admin", "secrets": {"API_KEY": CANARY},
                "scopedSecrets": {"app-a": {"API_KEY": CANARY + "-a"}},
                "buildRuns": {"run-a": {"id": "run-a", "status": "queued", "request": {"envSecrets": {"API_KEY": CANARY}},
                                             "events": [{"message": CANARY}]}}, "nodes": {}}

    def test_fresh_database_and_backup_contain_no_plaintext_or_recovery_key(self):
        self.enable()
        data = self.data()
        state.save_state(data)
        self.assertEqual(state.load_state(), data)
        backup = self.root / "backup.sqlite3"
        self.assertTrue(database.backup_database(backup)["encrypted"])
        for path in (database.database_path(), backup):
            raw = path.read_bytes()
            self.assertNotIn(b"nonproduction-key", raw)
            self.assertNotIn(self.key["key"].encode(), raw)
            self.assertNotIn(b"nonproduction-admin", raw)
        with database.transaction(immediate=False) as conn:
            self.assertEqual(database.read_entity(conn, "buildRuns", "run-a")["request"]["envSecrets"]["API_KEY"], CANARY)
        with sqlite3.connect(database.database_path()) as conn:
            self.assertEqual(conn.execute("SELECT value FROM database_meta WHERE key='payload_cipher'").fetchone()[0], "aes256gcm-v1")

    def test_fresh_installer_encrypts_state_without_running_the_security_migration(self):
        self.enable()
        original = self.data()
        with mock.patch.object(database, "migrate_encryption", side_effect=AssertionError("installer must not run the security migration")):
            self.assertFalse(bootstrap._install_control_state_request({"state": original, "secretNames": []}, overwrite=False))
        self.assertEqual(state.load_state(), original)
        self.assertTrue(database.check_database()["encrypted"])
        for path in (self.root / "control").glob("control.sqlite3*"):
            self.assertNotIn(b"nonproduction-key", path.read_bytes())
            self.assertNotIn(b"nonproduction-admin", path.read_bytes())

    def test_encrypted_installer_preserves_live_readers_and_runtime_history(self):
        self.enable()
        original = {**self.data(), "domain": "before.example"}
        state.save_state(original)
        database.migrate_encryption()
        incoming = {**original, "domain": "after.example", "buildRuns": {}}
        # A concurrent Control reader must not make an ordinary update wait
        # for the exclusive checkpoint/VACUUM required by security migration.
        reader = sqlite3.connect(database.database_path(), isolation_level=None)
        try:
            reader.execute("BEGIN")
            previous = reader.execute("SELECT payload FROM control_config WHERE key='domain'").fetchone()[0]
            history = reader.execute("SELECT payload FROM control_events").fetchall()
            with mock.patch.object(database, "migrate_encryption", side_effect=AssertionError("installer must not repeat migration")):
                self.assertFalse(bootstrap._install_control_state_request({"state": incoming, "secretNames": []}, overwrite=False))
            self.assertEqual(reader.execute("SELECT payload FROM control_config WHERE key='domain'").fetchone()[0], previous)
            with sqlite3.connect(database.database_path()) as current:
                self.assertNotEqual(current.execute("SELECT payload FROM control_config WHERE key='domain'").fetchone()[0], previous)
                self.assertEqual(current.execute("SELECT payload FROM control_events").fetchall(), history)
            self.assertEqual(state.load_state(), {**original, "domain": "after.example"})
        finally:
            reader.close()

    def test_legacy_migration_survives_interruption_after_ciphertext_commit(self):
        original = self.data()
        state.save_state(original)
        self.assertIn(b"nonproduction-key", database.database_path().read_bytes())
        self.enable()
        connect = database.connect

        class Interrupted:
            def __init__(self, connection):
                self.connection = connection

            def __getattr__(self, name):
                return getattr(self.connection, name)

            def execute(self, sql, *args):
                if sql == "VACUUM":
                    raise RuntimeError("simulated host interruption")
                return self.connection.execute(sql, *args)

        with mock.patch.object(database, "connect", side_effect=lambda *args, **kwargs: Interrupted(connect(*args, **kwargs))):
            with self.assertRaisesRegex(RuntimeError, "interruption"):
                database.migrate_encryption()
        self.assertEqual(state.load_state(), original)
        # An installer retry must leave interrupted cleanup to its original
        # owner instead of repeating it under the short installer deadline.
        with mock.patch.object(database, "migrate_encryption", side_effect=AssertionError("installer must not take over cleanup")):
            self.assertFalse(bootstrap._install_control_state_request({"state": original, "secretNames": []}, overwrite=False))
        self.assertTrue(database.migrate_encryption()["encrypted"])
        self.assertEqual(state.load_state(), original)
        for path in (self.root / "control").glob("control.sqlite3*"):
            self.assertNotIn(b"nonproduction-key", path.read_bytes())

    def test_encryption_cleanup_keeps_late_writers_out_until_journals_are_cleared(self):
        original = self.data()
        state.save_state(original)
        self.enable()
        connect = database.connect
        probes = []
        class ConcurrentWriter:
            def __init__(self, connection):
                self.connection = connection
            def __getattr__(self, name):
                return getattr(self.connection, name)
            def execute(self, sql, *args):
                if sql == "VACUUM":
                    script = ("import sqlite3,sys; c=sqlite3.connect(sys.argv[1],timeout=0); "
                              "c.execute(\"INSERT INTO database_meta VALUES('late-writer','unexpected')\"); c.commit()")
                    probes.append(subprocess.run([sys.executable, "-c", script, str(database.database_path())], capture_output=True, text=True, timeout=10))
                return self.connection.execute(sql, *args)
        with mock.patch.object(database, "connect", side_effect=lambda *args, **kwargs: ConcurrentWriter(connect(*args, **kwargs))):
            self.assertTrue(database.migrate_encryption()["encrypted"])
        self.assertEqual(len(probes), 1)
        self.assertNotEqual(probes[0].returncode, 0)
        self.assertIn("locked", probes[0].stderr)
        self.assertEqual(state.load_state(), original)

    def test_old_reader_keeps_cleanup_pending_without_undoing_encryption(self):
        original = self.data()
        state.save_state(original)
        reader = sqlite3.connect(database.database_path(), isolation_level=None)
        reader.execute("BEGIN")
        reader.execute("SELECT payload FROM control_config").fetchall()
        self.enable()
        connect = database.connect
        try:
            with mock.patch.object(database, "connect", side_effect=lambda *args, **kwargs: connect(*args, **{**kwargs, "timeout": 0})):
                with self.assertRaises(database.EncryptionCleanupPending):
                    database.migrate_encryption()
            self.assertEqual(state.load_state(), original)
        finally:
            reader.close()
        self.assertTrue(database.migrate_encryption()["encrypted"])
        for path in (self.root / "control").glob("control.sqlite3*"):
            self.assertNotIn(b"nonproduction-key", path.read_bytes())

    def test_tampering_record_swaps_and_missing_keys_fail_closed(self):
        self.enable()
        purpose = secret_storage.context("control_config", "secrets")
        first = secret_storage.dumps({"KEY": CANARY}, purpose)
        second = secret_storage.dumps({"KEY": CANARY}, purpose)
        self.assertNotEqual(first, second)
        self.assertEqual(secret_storage.dumps({"KEY": CANARY}, purpose, previous=first), first)
        with self.assertRaises(LumaError):
            secret_storage.loads(first, secret_storage.context("control_config", "other"))
        corrupt = json.loads(first)
        raw = bytearray(base64.b64decode(corrupt["ciphertext"]))
        raw[0] ^= 1
        corrupt["ciphertext"] = base64.b64encode(raw).decode()
        with self.assertRaisesRegex(LumaError, "authentication"):
            secret_storage.loads(json.dumps(corrupt), purpose)
        state.save_state(self.data())
        secret_storage.profile_path().unlink()
        with self.assertRaises(LumaError):
            state.load_state()
        with self.assertRaises(LumaError):
            state.save_state({"secrets": {"KEY": "must-not-be-written"}})
        self.assertNotIn(b"must-not-be-written", database.database_path().read_bytes())

    def test_archives_restore_only_after_authentication_and_keep_the_original(self):
        self.enable()
        original = self.root / "old-job.json"
        original.write_text(CANARY)
        archive = secret_storage.encrypt_file(original)
        self.assertTrue(original.exists())
        self.assertNotIn(b"nonproduction-key", archive.read_bytes())
        restored = self.root / "restored.json"
        secret_storage.decrypt_file(archive, restored)
        self.assertEqual(restored.read_text(), CANARY)
        raw = bytearray(archive.read_bytes())
        raw[-1] ^= 1
        archive.write_bytes(raw)
        rejected = self.root / "rejected.json"
        with self.assertRaises(LumaError):
            secret_storage.decrypt_file(archive, rejected)
        self.assertFalse(rejected.exists())
        self.assertFalse(list(self.root.glob(".luma-decrypt-*")))

    def test_alert_credentials_and_callbacks_join_the_same_migration(self):
        state.save_state(self.data())
        from luma.control import alerting
        with database.transaction() as conn:
            alerting._schema(conn)
            conn.execute("INSERT INTO alert_channels(id,name,type,app_id,app_secret,chat_id,enabled,created_at,updated_at) VALUES('one','one','feishu','app',?,'chat',1,1,1)", (CANARY,))
            conn.execute("INSERT INTO alert_feishu_callbacks VALUES('app',?,?)", (CANARY, CANARY))
        self.enable()
        database.migrate_encryption()
        with database.transaction(immediate=False) as conn:
            raw = conn.execute("SELECT app_secret FROM alert_channels WHERE id='one'").fetchone()[0]
            self.assertEqual(database.decode_secret(conn, raw, "alert_channels", "one", "app_secret"), CANARY)
            self.assertNotIn("nonproduction-key", raw)
            values = conn.execute("SELECT verification_token,encrypt_key FROM alert_feishu_callbacks WHERE app_id='app'").fetchone()
            for field, value in zip(("verification_token", "encrypt_key"), values):
                self.assertEqual(database.decode_secret(conn, value, "alert_feishu_callbacks", "app", field), CANARY)

    def test_keyring_rotation_decrypts_retired_keys_and_encrypts_with_active_key(self):
        self.enable()
        original = self.data()
        state.save_state(original)

        # Also encrypt an archive file with the initial key.
        archive_src = self.root / "pre-rotation.json"
        archive_src.write_text(CANARY, encoding="utf-8")
        archive = secret_storage.encrypt_file(archive_src)

        # Non-root caller must be refused.
        with mock.patch.object(secret_storage, "_is_host_administrator", return_value=False):
            with self.assertRaisesRegex(LumaError, "administrator"):
                secret_storage.rotate_key()

        # First rotation: fixture-key -> new active key, fixture-key retired.
        with mock.patch.object(secret_storage, "_is_host_administrator", return_value=True):
            first_rot = secret_storage.rotate_key()
        self.assertEqual(first_rot["previousKeyId"], "fixture-key")
        self.assertNotEqual(first_rot["activeKeyId"], "fixture-key")
        self.assertEqual(first_rot["retiredCount"], 1)

        # Verify persisted key file, Nomad Variable (stringified retiredKeys), and secrets.json.
        disk_key = json.loads(secret_storage.KEY_FILE.read_text(encoding="utf-8"))
        self.assertEqual(disk_key["id"], first_rot["activeKeyId"])
        self.assertIn("fixture-key", disk_key["retiredKeys"])

        nomad_var = self.fake.variables["default", secret_storage.KEY_VARIABLE]["Items"]
        self.assertEqual(nomad_var["id"], first_rot["activeKeyId"])
        self.assertIsInstance(nomad_var["retiredKeys"], str)
        self.assertIn("fixture-key", json.loads(nomad_var["retiredKeys"]))

        profile = json.loads(secret_storage.profile_path().read_text(encoding="utf-8"))
        self.assertEqual(profile["keyId"], first_rot["activeKeyId"])
        self.assertEqual(profile["retiredKeyIds"], ["fixture-key"])

        # Historical DB rows and archive encrypted under fixture-key still decrypt cleanly.
        self.assertEqual(state.load_state(), original)
        restored = self.root / "post-rotation-restored.json"
        secret_storage.decrypt_file(archive, restored)
        self.assertEqual(restored.read_text(encoding="utf-8"), CANARY)

        # New ciphertexts are encrypted with the new active key.
        purpose = secret_storage.context("control_config", "fresh")
        sealed_fresh = secret_storage.dumps({"v": 1}, purpose)
        self.assertEqual(json.loads(sealed_fresh)["keyId"], first_rot["activeKeyId"])

        # Second rotation preserves both prior keys in retiredKeys.
        with mock.patch.object(secret_storage, "_is_host_administrator", return_value=True):
            second_rot = secret_storage.rotate_key()
        self.assertEqual(second_rot["previousKeyId"], first_rot["activeKeyId"])
        self.assertEqual(second_rot["retiredCount"], 2)
        # Rows from generation 0 and generation 1 both remain readable.
        self.assertEqual(state.load_state(), original)
        self.assertEqual(secret_storage.loads(sealed_fresh, purpose), {"v": 1})

        # Unrelated unknown keyId still fails closed.
        bogus = json.loads(sealed_fresh)
        bogus["keyId"] = "never-existed"
        with self.assertRaisesRegex(LumaError, "different recovery key"):
            secret_storage.loads(json.dumps(bogus), purpose)

        # migrate_encryption also encrypts webhook_secret and alert_outbox.action_token.
        from luma.control import alerting
        with database.transaction() as conn:
            alerting._schema(conn)
            conn.execute(
                "INSERT INTO alert_channels(id,name,type,app_id,app_secret,chat_id,webhook_url,webhook_secret,enabled,created_at,updated_at) "
                "VALUES('wh1','wh','webhook','','','','https://hooks.example.com/x',?,1,1,1)",
                (CANARY,),
            )
            conn.execute(
                "INSERT INTO alert_outbox(id,incident_id,channel_id,kind,text,action_token,status,attempts,next_attempt_at,created_at) "
                "VALUES(99,1,'wh1','firing','{}',?,'sent',1,0,1)",
                (CANARY,),
            )
        database.migrate_encryption()
        with database.transaction(immediate=False) as conn:
            wh_raw = conn.execute("SELECT webhook_secret FROM alert_channels WHERE id='wh1'").fetchone()[0]
            self.assertNotIn("nonproduction-key", wh_raw)
            self.assertEqual(database.decode_secret(conn, wh_raw, "alert_channels", "wh1", "webhook_secret"), CANARY)
            tok_raw = conn.execute("SELECT action_token FROM alert_outbox WHERE id=99").fetchone()[0]
            self.assertNotIn("nonproduction-key", tok_raw)
            self.assertEqual(database.decode_secret(conn, tok_raw, "alert_outbox", 99, "action_token"), CANARY)

    def test_rotate_key_rolls_back_key_file_and_nomad_variable_on_partial_failure(self):
        self.enable()
        original = self.data()
        state.save_state(original)
        initial_key_text = secret_storage.KEY_FILE.read_text(encoding="utf-8")
        initial_var_items = copy.deepcopy(self.fake.variables["default", secret_storage.KEY_VARIABLE]["Items"])
        initial_profile = json.loads(secret_storage.profile_path().read_text(encoding="utf-8"))

        real_private_write = nomad_security.private_write

        # Simulate disk failure on secrets.json (after Nomad Variable AND KEY_FILE were written).
        def fail_on_profile(path: Path, content: str, *, mode: int = 0o600):
            if Path(path) == secret_storage.profile_path():
                raise OSError("simulated ENOSPC writing secrets.json")
            return real_private_write(path, content, mode=mode)

        with mock.patch.object(secret_storage, "_is_host_administrator", return_value=True), \
             mock.patch.object(nomad_security, "private_write", side_effect=fail_on_profile):
            with self.assertRaisesRegex(OSError, "ENOSPC"):
                secret_storage.rotate_key()

        # Both KEY_FILE and Nomad Variable must be rolled back to their pre-rotation state.
        self.assertEqual(secret_storage.KEY_FILE.read_text(encoding="utf-8"), initial_key_text)
        self.assertEqual(
            self.fake.variables["default", secret_storage.KEY_VARIABLE]["Items"],
            initial_var_items,
        )
        self.assertEqual(
            json.loads(secret_storage.profile_path().read_text(encoding="utf-8")),
            initial_profile,
        )
        # Existing encrypted data remains readable and a subsequent rotation succeeds cleanly.
        self.assertEqual(state.load_state(), original)
        with mock.patch.object(secret_storage, "_is_host_administrator", return_value=True):
            rot = secret_storage.rotate_key()
        self.assertEqual(rot["previousKeyId"], initial_profile["keyId"])
        self.assertEqual(state.load_state(), original)

        # Also verify rollback when KEY_FILE write itself fails (before secrets.json).
        pre_second_key = secret_storage.KEY_FILE.read_text(encoding="utf-8")
        pre_second_var = copy.deepcopy(self.fake.variables["default", secret_storage.KEY_VARIABLE]["Items"])

        def fail_on_key_file(path: Path, content: str, *, mode: int = 0o600):
            if Path(path) == secret_storage.KEY_FILE:
                raise OSError("simulated read-only key dir")
            return real_private_write(path, content, mode=mode)

        with mock.patch.object(secret_storage, "_is_host_administrator", return_value=True), \
             mock.patch.object(nomad_security, "private_write", side_effect=fail_on_key_file):
            with self.assertRaisesRegex(OSError, "read-only key dir"):
                secret_storage.rotate_key()

        self.assertEqual(secret_storage.KEY_FILE.read_text(encoding="utf-8"), pre_second_key)
        self.assertEqual(
            self.fake.variables["default", secret_storage.KEY_VARIABLE]["Items"],
            pre_second_var,
        )


class SecretRendering(KeyFixture):
    def setUp(self):
        super().setUp()
        self.enable()

    def job(self, name="app-a"):
        return {"ID": name, "Type": "service", "TaskGroups": [{"Name": "group", "Count": 1, "Tasks": [{
            "Name": "web", "Driver": "docker", "Env": {"API_KEY": CANARY, "LITERAL": "${secret.luma.not-an-expression}"},
            "Config": {"image": "example:fixture", "command": "/bin/sh", "args": ["-c", "printf '%s' $${API_KEY}", "${NOMAD_ALLOC_ID}"],
                       "auth": {"username": "fixture", "password": CANARY, "server_address": "registry.fixture"}},
        }]}]}

    def test_env_arguments_and_registry_auth_are_task_bound_references(self):
        job = nomad_secrets.protect_job(self.job(), self.fake)
        nomad_secrets.assert_protected_job(job)
        nomad_secrets.verify_bindings(self.fake, job)
        serialized = json.dumps(job)
        self.assertNotIn("nonproduction-key", serialized)
        self.assertNotIn("registry.fixture", serialized)
        group, task = job["TaskGroups"][0], job["TaskGroups"][0]["Tasks"][0]
        values = nomad_secrets.task_environment(self.fake, job, group, task)
        self.assertEqual(values["API_KEY"], CANARY)
        self.assertEqual(values["LITERAL"], "${secret.luma.not-an-expression}")
        self.assertEqual(task["Secrets"][0]["Path"], "nomad/jobs/app-a/group/web")
        self.assertFalse(task["Identity"]["Env"])
        self.assertFalse(task["Identity"]["File"])
        written = self.fake.writes
        self.assertEqual(nomad_secrets.protect_job(copy.deepcopy(job), self.fake), job)
        self.assertEqual(self.fake.writes, written)

    def test_cross_application_binding_and_missing_generation_are_rejected(self):
        job = nomad_secrets.protect_job(self.job(), self.fake)
        other = copy.deepcopy(job)
        other["ID"] = "app-b"
        with self.assertRaisesRegex(LumaError, "application identity"):
            nomad_secrets.assert_protected_job(other)
        self.fake.variables.pop(("default", "nomad/jobs/app-a/group/web"))
        with self.assertRaisesRegex(LumaError, "generation"):
            nomad_secrets.verify_bindings(self.fake, job)
        inline = self.job()
        with self.assertRaises(LumaError):
            nomad_secrets.assert_protected_job(inline)

    def test_render_context_and_control_subprocesses_exclude_other_application_keys(self):
        from luma.control import secrets as control_secrets
        data = {"secrets": {"APP_ONLY": CANARY, "UNRELATED": "other-app", "CUSTOM_DNS_TOKEN": "dns-token"},
                "scopedSecrets": {"app-a": {"APP_ONLY": "scoped-a"}}}
        config = self.root / "luma.yaml"
        config.write_text("providers:\n  dns:\n    provider: cloudflare\n    apiTokenEnv: CUSTOM_DNS_TOKEN\n")
        with mock.patch.dict(os.environ, {"LUMA_CONTROL_CONFIG": str(config), "APP_ONLY": "stale-before-rotation"}):
            control_secrets._apply_state_secrets(data)
            self.assertNotIn("APP_ONLY", os.environ)
            self.assertNotIn("UNRELATED", os.environ)
            self.assertEqual(os.environ["CUSTOM_DNS_TOKEN"], "dns-token")
            values, _ = control_secrets._render_secrets(data, scope="app-a", body={}, texts=["env: ${APP_ONLY}"])
            self.assertEqual(values, {"APP_ONLY": "scoped-a"})
            with self.assertRaisesRegex(LumaError, "missing scoped"):
                control_secrets._render_secrets(data, scope="app-a", body={}, texts=["env: ${UNRELATED}"])


class PrivateInterfaces(unittest.TestCase):
    def test_installer_input_uses_stdin_and_redacts_error_values(self):
        executor = LocalExecutor()
        document = json.dumps({"secrets": {"API_KEY": CANARY}})
        with mock.patch("luma.local.os.geteuid", return_value=0), mock.patch.object(executor, "run_result", return_value=LocalResult(0, "ok")) as run:
            self.assertEqual(executor.sudo_input("trusted-installer", document), "ok")
        self.assertEqual(run.call_args.args, ("trusted-installer",))
        self.assertEqual(run.call_args.kwargs["input_data"], document)
        with mock.patch("luma.local.os.geteuid", return_value=0), mock.patch.object(executor, "run_result", return_value=LocalResult(1, "unsupported tmpfs noswap: " + CANARY)):
            with self.assertRaisesRegex(LumaError, "noswap") as caught:
                executor.sudo_input("trusted-installer", document)
        self.assertNotIn("nonproduction-key", str(caught.exception))

    def test_read_only_history_and_config_views_never_return_secret_values(self):
        raw = {"request": {"envSecrets": {"API_KEY": CANARY}, "registryAuth": {"password": CANARY}},
               "queuePayload": {"body": {"token": CANARY}},
               "manifest": "name: app\nenv:\n  API_KEY: nonproduction-key\ncommand: [run, --password=nonproduction-key]\n"}
        result = redact_document(raw)
        self.assertNotIn("nonproduction-key", json.dumps(result))
        self.assertNotIn("queuePayload", result)
        self.assertEqual(result["request"]["envSecretNames"], ["API_KEY"])
        self.assertIn("name: app", result["manifest"])
        self.assertIn("queuePayload", raw)
        import yaml
        self.assertEqual(yaml.safe_load(restore_configuration(result["manifest"], raw["manifest"])), yaml.safe_load(raw["manifest"]))
        with self.assertRaises(LumaError):
            restore_configuration(result["manifest"], "name: a-different-app")


if __name__ == "__main__":
    unittest.main()
