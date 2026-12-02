"""Safety and restart contracts of the public single-host entry."""
import base64
import io
import json
import subprocess
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from tools.dev import deploy

class DeployTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="soduwork-deploy-test-")
        self.addCleanup(self.temp.cleanup)
        self.state = Path(self.temp.name) / "private"

    def test_first_install_private_random_secrets_and_stable_project(self):
        first = deploy.initialize(self.state, create=True, port=18991, origin=None)
        again = deploy.initialize(self.state, create=True, port=None, origin=None)
        self.assertEqual(first, again)
        self.assertEqual(first["publicUrl"], "http://127.0.0.1:18991")
        self.assertEqual(len(base64.urlsafe_b64decode(first["oauthKey"])), 32)
        other = deploy.initialize(Path(self.temp.name) / "other", create=True, port=None, origin=None)
        for key in (*deploy.SECRET_KEYS, "project"):
            self.assertNotEqual(first[key], other[key])
        self.assertNotIn(first["adminPassword"], str(deploy.compose_command("docker", self.state / "empty.env", first)))

    def test_unrelated_data_and_corrupt_settings_not_overwritten(self):
        self.state.mkdir()
        file = self.state / "business.txt"
        file.write_text("preserve", encoding="utf-8")
        with self.assertRaisesRegex(deploy.StartupError, "not empty"):
            deploy.initialize(self.state, create=True, port=None, origin=None)
        self.assertEqual(file.read_text(), "preserve")
        (self.state / "deployment.json").write_text("{}", encoding="utf-8")
        with self.assertRaisesRegex(deploy.StartupError, "restore"):
            deploy.initialize(self.state, create=True, port=None, origin=None)
        self.assertEqual((self.state / "deployment.json").read_text(), "{}")

    def test_remote_chat_is_opt_in_per_instance_and_reaches_compose(self):
        config = deploy.initialize(self.state, create=True, port=None, origin="https://hub.example")
        config.pop("imEnabled", None)
        file = self.state / "deployment.json"
        for value in (None, True, False):
            if value is not None:
                config["imEnabled"] = value
            file.write_text(json.dumps(config), encoding="utf8")
            saved = deploy.initialize(self.state, create=False, port=None, origin=None)
            with patch.dict(os.environ, {"SODUWORK_IM_ENABLED": "true"}):
                self.assertEqual(deploy.environment(saved)["SODUWORK_IM_ENABLED"], "true" if value else "false")
        self.assertIn("IM_ENABLED: \"${SODUWORK_IM_ENABLED:-false}\"", deploy.COMPOSE.read_text(encoding="utf8"))
        config["imEnabled"] = "false"
        file.write_text(json.dumps(config), encoding="utf8")
        with self.assertRaises(deploy.StartupError):
            deploy.initialize(self.state, create=False, port=None, origin=None)

    def test_existing_settings_cannot_silently_switch_endpoint(self):
        deploy.initialize(self.state, create=True, port=None, origin=None)
        with self.assertRaisesRegex(deploy.StartupError, "already exists"):
            deploy.initialize(self.state, create=True, port=19000, origin=None)
        with self.assertRaisesRegex(deploy.StartupError, "already exists"):
            deploy.initialize(self.state, create=True, port=None, origin="https://other.example")

    def test_public_endpoint_only_origin_and_https_except_loopback(self):
        for value in ("http://remote.example", "https://user:secret@example.com", "https://example.com/api",
                      "https://example.com?token=secret", "https://example.com#x", "https://example.com:bad"):
            with self.subTest(value=value), self.assertRaises(deploy.StartupError):
                deploy.public_url(value, 18989)
        self.assertEqual(deploy.public_url("https://team.example/", 18989), "https://team.example")
        self.assertEqual(deploy.public_url("http://localhost:18989", 18989), "http://localhost:18989")

    def test_env_cannot_redirect_project_or_database(self):
        config = deploy.initialize(self.state, create=True, port=None, origin=None)
        with patch.dict(os.environ, {
            "COMPOSE_FILE": "another-project.yaml", "COMPOSE_ENV_FILES": "another-deployment.env",
            "DATABASE_URL": "other-db", "JIYONG_DATABASE_URL": "other-db", "AUTH_SECRET": "other-secret",
            "ARTIFACT_STAGING_DIR": "other-directory", "SODUWORK_DB_PASSWORD": "wrong",
            "https_proxy": "permitted-proxy", "DOCKER_CONTEXT": "desktop-linux",
            "DOCKER_CONFIG": "docker-config", "SYSTEMROOT": "system", "USERPROFILE": "profile",
        }, clear=True):
            env = deploy.environment(config)
        for key in ("COMPOSE_FILE", "COMPOSE_ENV_FILES", "DATABASE_URL", "JIYONG_DATABASE_URL",
                    "AUTH_SECRET", "ARTIFACT_STAGING_DIR"):
            self.assertNotIn(key, env)
        self.assertEqual(env["SODUWORK_DB_PASSWORD"], config["databasePassword"])
        proxy_key = "HTTPS_PROXY" if os.name == "nt" else "https_proxy"
        self.assertEqual(env[proxy_key], "permitted-proxy")
        self.assertEqual(env["DOCKER_CONTEXT"], "desktop-linux")
        self.assertEqual(env["DOCKER_CONFIG"], "docker-config")
        self.assertEqual(env["SYSTEMROOT"], "system")
        self.assertEqual(env["USERPROFILE"], "profile")
        args = deploy.compose_command("docker", self.state / "empty.env", config)
        self.assertIn("--env-file", args)
        self.assertEqual(args[-1], "-")
        self.assertIn(str(deploy.COMPOSE.parent), args)

    def test_up_supplies_fresh_empty_env_and_preserves_existing_private_settings(self):
        deploy.initialize(self.state, create=True, port=None, origin=None)
        stored = self.state / "deployment.json"
        old_env = self.state / "compose.empty.env"
        old_env.write_text("JIYONG_DATABASE_URL=other-db\n", encoding="utf-8")
        unchanged_settings = stored.read_bytes()
        observed = []

        def compose(command, *, env, input, **_):
            env_file = Path(command[command.index("--env-file") + 1])
            observed.append(env_file)
            self.assertEqual(env_file.read_bytes(), b"")
            self.assertNotEqual(env_file, old_env)
            self.assertNotIn("JIYONG_DATABASE_URL", env)
            self.assertIn('JIYONG_DATABASE_URL: ""', input)

        with patch.dict(os.environ, {"JIYONG_DATABASE_URL": "other-db"}), \
                patch.object(deploy.shutil, "which", return_value="docker"), \
                patch.object(deploy, "docker_ready"), patch.object(deploy.subprocess, "run", side_effect=compose), \
                patch("sys.stdout", io.StringIO()):
            self.assertEqual(deploy.main(["up", "--no-build", "--data-dir", str(self.state)]), 0)

        self.assertEqual(len(observed), 1)
        self.assertFalse(observed[0].exists())
        self.assertEqual(stored.read_bytes(), unchanged_settings)
        self.assertEqual(old_env.read_text(encoding="utf-8"), "JIYONG_DATABASE_URL=other-db\n")

    def test_remote_docker_is_rejected_before_mutation(self):
        with patch.dict(os.environ, {"DOCKER_HOST": "tcp://production.example:2376"}), patch.object(deploy.subprocess, "run") as run:
            with self.assertRaisesRegex(deploy.StartupError, "local Docker"):
                deploy.docker_ready("docker")
            run.assert_not_called()

    def test_repository_or_home_cannot_be_instance(self):
        for state in (deploy.ROOT, deploy.ROOT / "runtime", Path.home()):
            with self.assertRaisesRegex(deploy.StartupError, "outside"):
                deploy.state_path(state)

    def test_stop_targets_only_own_project_and_preserves_configuration(self):
        config = deploy.initialize(self.state, create=True, port=None, origin=None)
        before = (self.state / "deployment.json").read_bytes()
        with patch.object(deploy.shutil, "which", return_value="docker"), patch.object(deploy, "docker_ready"), \
                patch.object(deploy.subprocess, "run") as run, patch("sys.stdout", io.StringIO()):
            self.assertEqual(deploy.main(["stop", "--data-dir", str(self.state)]), 0)
        command = run.call_args.args[0]
        self.assertIn(config["project"], command)
        self.assertEqual(command[-3:], ["stop", "--timeout", "45"])
        self.assertNotIn("down", command)
        self.assertEqual((self.state / "deployment.json").read_bytes(), before)

    def test_failed_health_check_reports_failure_and_no_build_does_not_rebuild(self):
        deploy.initialize(self.state, create=True, port=None, origin=None)
        with patch.object(deploy.shutil, "which", return_value="docker"), patch.object(deploy, "docker_ready"), \
                patch.object(deploy.subprocess, "run", side_effect=subprocess.CalledProcessError(1, ["docker", "compose"])) as run, \
                patch("sys.stdout", io.StringIO()) as output, patch("sys.stderr", io.StringIO()):
            self.assertEqual(deploy.main(["up", "--no-build", "--data-dir", str(self.state)]), 1)
        self.assertNotIn("is ready", output.getvalue())
        self.assertIn("--no-build", run.call_args.args[0])
        self.assertIn("--wait", run.call_args.args[0])
        self.assertTrue((self.state / "deployment.json").is_file())

    def test_no_existing_instance_created_by_status_or_stop(self):
        with self.assertRaisesRegex(deploy.StartupError, "No self-host"):
            deploy.initialize(self.state, create=False, port=None, origin=None)
        self.assertFalse(self.state.exists())

if __name__ == "__main__":
    unittest.main()
