#!/usr/bin/env python3
"""`agent-memory setup` (server_setup.py), with no Docker and no server.

Standard library only. A fake runner plays Docker: it records each argv and
answers with scripted results, so the tests check the exact compose calls.
Health and the port probe are fakes too, except in the tests of the real
probes, which use a stub server on a free port. Every test has a temporary
HOME, XDG_DATA_HOME and XDG_CONFIG_HOME, so nothing touches the real
~/.config, the editors' files, or a server on 8765.
"""

import argparse
import contextlib
import hashlib
import io
import json
import os
import socket
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import agent_memory
import agent_memory_assets
import server_client
import server_setup
from server_setup import Ran, SetupFailed
from stub_server import StubServer

PACKAGED = agent_memory_assets.compose_bytes()
PINNED = agent_memory_assets.pins(PACKAGED.decode("utf-8"))[0]
IMAGE = f"{agent_memory_assets.IMAGE}:{PINNED}"
NOW = datetime(2026, 11, 24, 15, 30, 0)


def with_pin(version):
    """The packaged compose.yaml, pinned at another version."""
    return PACKAGED.replace(f"{agent_memory_assets.IMAGE}:{PINNED}".encode(), f"{agent_memory_assets.IMAGE}:{version}".encode())


def kind(argv):
    """What a docker argv does, for the fake's scripted answers."""
    if argv[:3] == ["docker", "compose", "version"]:
        return "version"
    if argv[:2] == ["docker", "info"]:
        return "info"
    if argv[:3] == ["docker", "compose", "ls"]:
        return "ls"
    if argv[:3] == ["docker", "image", "inspect"]:
        return "inspect"
    if argv[:2] == ["docker", "ps"]:
        return "ps"
    if argv[:2] == ["docker", "compose"] and "--project-directory" in argv:
        return argv[argv.index("--project-directory") + 2]
    return "other"


class FakeDocker:
    """Records every call. Each kind answers 0 with no output unless a test says otherwise."""

    def __init__(self):
        self.calls = []
        self.envs = []
        self.answers = {"ls": Ran(0, "[]\n", "")}

    def __call__(self, argv, env=None):
        self.calls.append(list(argv))
        self.envs.append(env)
        return self.answers.get(kind(argv), Ran(0, "", ""))

    def kinds(self):
        return [kind(argv) for argv in self.calls]


def snapshot(root):
    """Every path under root with its type, mode and bytes, for 'nothing changed'."""
    found = {}
    root = Path(root)
    if not root.exists():
        return found
    for dirpath, dirnames, filenames in os.walk(root):
        for name in dirnames + filenames:
            path = Path(dirpath) / name
            info = path.lstat()
            relative = str(path.relative_to(root))
            if stat.S_ISLNK(info.st_mode):
                found[relative] = ("link", os.readlink(path))
            elif stat.S_ISDIR(info.st_mode):
                found[relative] = ("dir", stat.S_IMODE(info.st_mode))
            else:
                found[relative] = ("file", stat.S_IMODE(info.st_mode), path.read_bytes())
    return found


def mode(path):
    return stat.S_IMODE(Path(path).stat().st_mode)


class SetupCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        # resolve(): macOS's /var is a link to /private/var, and compose ls reports real paths.
        self.base = Path(self.tmp.name).resolve()
        self.home = self.base / "home"
        self.home.mkdir()
        self.xdg = self.base / "xdg-data"
        env = {"HOME": str(self.home), "XDG_DATA_HOME": str(self.xdg), "XDG_CONFIG_HOME": str(self.base / "xdg-config")}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        for name in ("AGENT_MEMORY_DIR", "AGENT_MEMORY_IMAGE"):
            os.environ.pop(name, None)
        self.folder = self.xdg / "agent-memory" / "server"
        self.config = self.home / ".config" / "agent-memory"
        self.docker = FakeDocker()
        self.answers = []
        self.asked = []
        self.connected = []
        self.probed = []
        self.time = [0.0]
        self.deps = server_setup.Deps(
            version=PINNED,
            run=self.docker,
            which=lambda name: f"/usr/local/bin/{name}",
            health=lambda url: True,
            health_answer=lambda url: self.answer,
            port_holder=self.probe,
            sleep=lambda seconds: self.time.__setitem__(0, self.time[0] + seconds),
            clock=lambda: self.time[0],
            now=lambda: NOW,
            interactive=lambda: False,
            ask=self.ask,
            present_tools=lambda: [],
            connect_editors=self.connect,
        )
        self.holder = None
        # What /v1/health says after the wait: this CLI's own version, so no warning.
        self.answer = {"status": "ok", "version": PINNED}

    def probe(self, url):
        self.probed.append(url)
        return self.holder

    def ask(self, prompt):
        self.asked.append(prompt)
        if not self.answers:
            raise EOFError
        return self.answers.pop(0)

    def connect(self, tools):
        self.connected.append(list(tools))
        return 0

    def options(self, **values):
        given = {"dir": "", "force": False, "no_input": False, "print_dir": False, "name": "", "port": None, "list_instances": False}
        given.update(values)
        return argparse.Namespace(**given)

    def setup(self, **values):
        """(exit code or the SetupFailed text, stdout, stderr)."""
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                result = server_setup.setup(self.options(**values), self.deps)
            except SetupFailed as error:
                result = str(error)
        return result, out.getvalue(), err.getvalue()

    def succeed(self, **values):
        result, out, err = self.setup(**values)
        self.assertEqual(result, 0, f"{result}\n{out}\n{err}")
        return out

    def refuse(self, **values):
        result, out, err = self.setup(**values)
        self.assertIsInstance(result, str, f"setup went ahead:\n{out}\n{err}")
        return result

    def compose(self, folder=None, *command):
        folder = folder or self.folder
        return ["docker", "compose", "-p", "agent-memory-server", "-f", str(folder / "compose.yaml"), "--project-directory", str(folder), *command]

    def first_run(self):
        self.succeed()
        self.docker.calls.clear()
        self.probed.clear()


class FirstRunTest(SetupCase):
    def test_it_creates_the_folder_compose_sidecar_data_and_env(self):
        self.succeed()
        self.assertEqual(mode(self.folder), 0o700)
        self.assertEqual((self.folder / "compose.yaml").read_bytes(), PACKAGED)
        sidecar = json.loads((self.folder / ".setup.json").read_text())
        self.assertEqual(sidecar, {"version": PINNED, "compose_sha256": hashlib.sha256(PACKAGED).hexdigest()})
        self.assertTrue((self.folder / "data" / "server").is_dir())
        self.assertTrue((self.folder / "data" / "qdrant").is_dir())
        env = self.folder / ".env"
        self.assertEqual(mode(env), 0o600)
        self.assertEqual(env.read_text(), f"AGENT_MEMORY_UID={os.getuid()}\nAGENT_MEMORY_GID={os.getgid()}\n")
        self.assertEqual(sorted(path.name for path in self.folder.iterdir()), [".env", ".setup.json", "compose.yaml", "data"])

    def test_it_runs_the_compose_calls_in_order_with_the_project_file_and_folder(self):
        self.succeed()
        self.assertEqual(
            self.docker.calls,
            [
                ["docker", "compose", "version"],
                ["docker", "info", "--format", "{{.ServerVersion}}"],
                ["docker", "compose", "ls", "-a", "--format", "json"],
                self.compose(None, "pull"),
                ["docker", "image", "inspect", "--format", "{{.Id}}", IMAGE],
                self.compose(None, "up", "-d", "--no-build"),
            ],
        )
        self.assertEqual(self.probed, ["http://127.0.0.1:8765"])

    def test_it_writes_the_cli_config_when_it_has_none(self):
        out = self.succeed()
        routing = server_setup.server_client.read_routing()
        self.assertEqual(routing.servers, {"default": "http://127.0.0.1:8765"})
        self.assertEqual([(route.repo, route.home) for route in routing.routes], [("*", "default")])
        self.assertEqual(mode(self.config / "servers.toml"), 0o600)
        self.assertFalse((self.config / "server").exists(), "the old server file isn't written any more")
        self.assertIn(f"Wrote {self.config / 'servers.toml'}", out)

    def test_a_legacy_mode_no_longer_matters(self):
        self.config.mkdir(parents=True)
        (self.config / "database").write_text("mode = per-repo\n")
        self.succeed()
        self.assertEqual(server_setup.server_client.target("github.com/any/repo"), ("http://127.0.0.1:8765", None))

    def test_an_existing_server_config_for_another_url_is_left_alone_and_printed(self):
        self.config.mkdir(parents=True)
        (self.config / "server").write_text("url = https://memory.example.com\ntoken = am_secret\n")
        before = (self.config / "server").read_bytes()
        out = self.succeed()
        self.assertEqual((self.config / "server").read_bytes(), before)
        self.assertIn("https://memory.example.com", out)
        self.assertIn("agent-memory connect --url http://127.0.0.1:8765", out)

    def test_an_existing_server_config_for_this_server_is_left_alone(self):
        self.config.mkdir(parents=True)
        (self.config / "server").write_text("url = http://127.0.0.1:8765\nmode = per-repo\n")
        before = (self.config / "server").read_bytes()
        out = self.succeed()
        self.assertEqual((self.config / "server").read_bytes(), before)
        self.assertIn("Left", out)
        self.assertNotIn("connect --url", out)

    def test_the_final_message_names_the_logs_and_stop_commands(self):
        out = self.succeed()
        self.assertIn("agent-memory setup --status", out)
        self.assertIn("agent-memory setup --logs", out)
        self.assertIn("agent-memory setup --stop", out)
        self.assertIn("agent-memory doctor", out)
        self.assertIn("agent-memory install", out)
        self.assertNotIn("down -v", out)

    def test_lifecycle_status_stop_and_logs(self):
        # Set up first so compose.yaml and data/ exist.
        self.succeed()
        (self.folder / "data" / "server" / "memories.sqlite").write_text("keep", encoding="utf-8")
        # --status while running and healthy -> exit 0.
        self.docker.answers["ls"] = Ran(
            0,
            json.dumps([{"Name": "agent-memory-server", "Status": "running(2)", "ConfigFiles": str(self.folder / "compose.yaml")}]),
            "",
        )
        code, out, _ = self.setup(status=True)
        self.assertEqual(code, 0)
        self.assertIn("state:   running", out)
        self.assertIn("health:  ok", out)
        # --logs calls docker compose logs --tail N [-f].
        self.docker.answers["logs"] = Ran(0, "server | ready\n", "")
        code, out, _ = self.setup(logs=True, tail=25, follow=True)
        self.assertEqual(code, 0)
        self.assertIn("server | ready", out)
        self.assertEqual(self.docker.calls[-1][-4:], ["logs", "--tail", "25", "-f"])
        # --stop runs `docker compose down` without -v and preserves data/.
        code, out, _ = self.setup(stop=True)
        self.assertEqual(code, 0)
        self.assertEqual(self.docker.calls[-1][-1], "down")
        self.assertNotIn("-v", self.docker.calls[-1])
        self.assertEqual((self.folder / "data" / "server" / "memories.sqlite").read_text(encoding="utf-8"), "keep")
        # --status when stopped -> exit 1; if another server answers on the port, say so.
        self.docker.answers["ls"] = Ran(0, "[]", "")
        self.answer = {"status": "ok", "version": PINNED}
        code, out, _ = self.setup(status=True)
        self.assertEqual(code, 1)
        self.assertIn("another server answers", out)
        # --tail 0 is preserved, negative --tail is rejected, and --follow/--tail without --logs are rejected.
        code, _out, _ = self.setup(logs=True, tail=0)
        self.assertEqual(code, 0)
        self.assertEqual(self.docker.calls[-1][-2:], ["--tail", "0"])
        self.assertIn("0 or greater", self.refuse(logs=True, tail=-1))
        self.assertIn("only go with --logs", self.refuse(follow=True))
        self.assertIn("only go with --logs", self.refuse(tail=10))
        self.assertIn("doesn't go with", self.refuse(status=True, port=8766))
        # Unrecorded --name with --status reports not set up cleanly (no "--port required" error).
        code, out, _ = self.setup(status=True, name="ghost")
        self.assertEqual(code, 1)
        self.assertIn("not set up", out)

    def test_an_empty_compose_ls_means_no_project_runs(self):
        self.docker.answers["ls"] = Ran(0, "", "")
        self.succeed()
        self.assertIn("up", self.docker.kinds())

    def test_agent_memory_dir_does_not_move_the_folder(self):
        os.environ["AGENT_MEMORY_DIR"] = str(self.base / "state")
        self.succeed()
        self.assertTrue((self.folder / "compose.yaml").is_file())
        self.assertFalse((self.base / "state").exists())

    def test_agent_memory_image_in_env_is_the_image_it_checks(self):
        self.folder.mkdir(parents=True)
        (self.folder / ".env").write_text("AGENT_MEMORY_IMAGE=ghcr.io/me/custom:dev\n")
        self.succeed()
        self.assertIn(["docker", "image", "inspect", "--format", "{{.Id}}", "ghcr.io/me/custom:dev"], self.docker.calls)


class RerunTest(SetupCase):
    def test_it_keeps_the_env_lines_and_data(self):
        self.first_run()
        env = self.folder / ".env"
        env.write_text(env.read_text() + "AGENT_MEMORY_EMBEDDER=fastembed\n# mine\n")
        kept = env.read_bytes()
        (self.folder / "data" / "server" / "memories.sqlite").write_bytes(b"rows")
        (self.folder / "data" / "qdrant" / "segment").write_bytes(b"vectors")
        self.succeed()
        self.assertEqual(env.read_bytes(), kept)
        self.assertEqual((self.folder / "data" / "server" / "memories.sqlite").read_bytes(), b"rows")
        self.assertEqual((self.folder / "data" / "qdrant" / "segment").read_bytes(), b"vectors")
        self.assertEqual(self.docker.kinds()[-1], "up")

    def test_it_adds_only_the_missing_ids_and_tightens_the_mode(self):
        self.folder.mkdir(parents=True)
        env = self.folder / ".env"
        env.write_text("AGENT_MEMORY_UID=1234\nAGENT_MEMORY_EMBEDDER=fastembed")
        env.chmod(0o644)
        self.succeed()
        self.assertEqual(env.read_text(), f"AGENT_MEMORY_UID=1234\nAGENT_MEMORY_EMBEDDER=fastembed\nAGENT_MEMORY_GID={os.getgid()}\n")
        self.assertEqual(mode(env), 0o600)

    def test_it_replaces_a_compose_file_whose_hash_matches_the_sidecar(self):
        self.first_run()
        older = with_pin("0.0.9")
        (self.folder / "compose.yaml").write_bytes(older)
        (self.folder / ".setup.json").write_text(json.dumps({"version": "0.0.9", "compose_sha256": hashlib.sha256(older).hexdigest()}))
        self.succeed()
        self.assertEqual((self.folder / "compose.yaml").read_bytes(), PACKAGED)
        self.assertEqual(list(self.folder.glob("*.bak")), [])
        self.assertEqual(json.loads((self.folder / ".setup.json").read_text())["version"], PINNED)

    def test_it_backs_up_a_hand_edited_compose_file(self):
        self.first_run()
        edited = PACKAGED + b"# my edit\n"
        (self.folder / "compose.yaml").write_bytes(edited)
        out = self.succeed()
        backup = self.folder / "compose.yaml.20261124-153000.bak"
        self.assertEqual(backup.read_bytes(), edited)
        self.assertEqual((self.folder / "compose.yaml").read_bytes(), PACKAGED)
        self.assertIn(str(backup), out)
        self.assertIn(".env", out)

    def test_it_backs_up_an_identical_downloaded_file_without_a_sidecar(self):
        # The manual steps in deploy.md download the same bytes, but setup didn't write them.
        self.folder.mkdir(parents=True)
        (self.folder / "compose.yaml").write_bytes(PACKAGED)
        self.succeed()
        self.assertEqual((self.folder / "compose.yaml.20261124-153000.bak").read_bytes(), PACKAGED)
        self.assertEqual((self.folder / "compose.yaml").read_bytes(), PACKAGED)
        self.assertTrue((self.folder / ".setup.json").is_file())

    def test_a_second_backup_in_the_same_second_gets_its_own_name(self):
        self.folder.mkdir(parents=True)
        (self.folder / "compose.yaml.20261124-153000.bak").write_bytes(b"earlier")
        (self.folder / "compose.yaml").write_bytes(b"mine\n")
        self.succeed()
        self.assertEqual((self.folder / "compose.yaml.20261124-153000.bak").read_bytes(), b"earlier")
        self.assertEqual((self.folder / "compose.yaml.20261124-153000-1.bak").read_bytes(), b"mine\n")

    def test_its_own_project_running_from_this_folder_is_restarted(self):
        self.first_run()
        # A link to the folder: compose may report the path another way.
        link = self.base / "link"
        link.symlink_to(self.folder)
        listed = [{"Name": "agent-memory-server", "Status": "running(2)", "ConfigFiles": str(link / "compose.yaml")}]
        self.docker.answers["ls"] = Ran(0, json.dumps(listed), "")
        self.holder = "agent-memory"
        self.succeed()
        self.assertEqual(self.probed, [])
        self.assertEqual(self.docker.kinds()[-1], "up")


    def test_its_own_project_stopped_in_this_folder_is_started_again(self):
        self.first_run()
        listed = [{"Name": "agent-memory-server", "Status": "exited(2)", "ConfigFiles": str(self.folder / "compose.yaml")}]
        self.docker.answers["ls"] = Ran(0, json.dumps(listed), "")
        self.succeed()
        self.assertEqual(self.docker.kinds()[-1], "up")


class DowngradeTest(SetupCase):
    def newer_folder(self):
        self.first_run()
        newer = with_pin("99.0.0")
        (self.folder / "compose.yaml").write_bytes(newer)
        (self.folder / ".setup.json").write_text(json.dumps({"version": "99.0.0", "compose_sha256": hashlib.sha256(newer).hexdigest()}))

    def test_a_downgrade_is_refused(self):
        self.newer_folder()
        before = snapshot(self.base)
        message = self.refuse()
        self.assertIn("99.0.0", message)
        self.assertIn("Upgrade the CLI", message)
        self.assertIn("--force", message)
        self.assertEqual(snapshot(self.base), before)
        self.assertEqual(self.docker.kinds(), ["version", "info"])

    def test_force_goes_ahead(self):
        self.newer_folder()
        out = self.succeed(force=True)
        self.assertIn("--force", out)
        self.assertEqual((self.folder / "compose.yaml").read_bytes(), PACKAGED)
        self.assertEqual(self.docker.kinds()[-1], "up")

    def test_an_unparseable_pin_is_reported_and_setup_goes_on(self):
        self.folder.mkdir(parents=True)
        (self.folder / "compose.yaml").write_bytes(with_pin("dev"))
        out = self.succeed()
        self.assertIn("pins the server at dev", out)
        self.assertIn("Going on", out)
        self.assertEqual((self.folder / "compose.yaml").read_bytes(), PACKAGED)

    def test_a_compose_file_with_no_pin_is_unknown_and_setup_goes_on(self):
        self.folder.mkdir(parents=True)
        (self.folder / "compose.yaml").write_bytes(b"services:\n  server:\n    image: ghcr.io/me/mine:latest\n")
        out = self.succeed()
        self.assertIn("version is unknown", out)

    def test_an_older_pin_is_an_upgrade(self):
        self.folder.mkdir(parents=True)
        (self.folder / "compose.yaml").write_bytes(with_pin("0.0.1"))
        out = self.succeed()
        self.assertNotIn("Going", out)

    def test_versions_compare_as_ints(self):
        self.assertGreater(server_setup.version_tuple("0.10.0"), server_setup.version_tuple("0.9.0"))
        self.assertIsNone(server_setup.version_tuple("0.2.0rc1"))
        self.assertIsNone(server_setup.version_tuple(""))


class DirTest(SetupCase):
    def test_dir_is_remembered_and_a_rerun_uses_it(self):
        mine = self.base / "mine"
        self.succeed(dir=str(mine))
        self.assertIn(f"dir = {mine}\n", (self.config / "setup").read_text())
        self.assertTrue((mine / "compose.yaml").is_file())
        self.assertFalse(self.folder.exists())
        self.docker.calls.clear()
        self.succeed()
        self.assertIn(self.compose(mine, "up", "-d", "--no-build"), self.docker.calls)
        self.assertFalse(self.folder.exists())

    def test_print_dir_prints_the_folder_and_does_nothing_else(self):
        before = snapshot(self.base)
        result, out, _ = self.setup(print_dir=True)
        self.assertEqual((result, out), (0, f"{self.folder}\n"))
        mine = self.base / "mine"
        self.config.mkdir(parents=True)
        (self.config / "setup").write_text(f"dir = {mine}\n")
        result, out, _ = self.setup(print_dir=True)
        self.assertEqual((result, out), (0, f"{mine}\n"))
        (self.config / "setup").unlink()
        self.config.rmdir()
        self.config.parent.rmdir()
        self.assertEqual(snapshot(self.base), before)
        self.assertEqual(self.docker.calls, [])

    def test_a_dir_with_a_hash_in_its_name_is_remembered_whole(self):
        mine = self.base / "team #2"
        self.succeed(dir=str(mine))
        result, out, _ = self.setup(print_dir=True)
        self.assertEqual(out, f"{mine}\n")

    def test_a_relative_dir_is_made_absolute(self):
        with contextlib.chdir(self.base):
            self.succeed(dir="relative")
        self.assertIn(f"dir = {self.base / 'relative'}\n", (self.config / "setup").read_text())

    def test_an_existing_folder_keeps_its_mode(self):
        mine = self.base / "mine"
        mine.mkdir(mode=0o755)
        mine.chmod(0o755)
        self.succeed(dir=str(mine))
        self.assertEqual(mode(mine), 0o755)


class RefusalTest(SetupCase):
    """Each refusal leaves the tree byte-identical and runs no compose call after its check."""

    def setUp(self):
        super().setUp()
        self.first_run()
        (self.folder / ".env").write_text((self.folder / ".env").read_text() + "AGENT_MEMORY_EMBEDDER=fastembed\n")
        (self.folder / "data" / "server" / "memories.sqlite").write_bytes(b"rows")
        (self.config / "servers.toml").unlink()
        self.before = snapshot(self.base)

    def assertUnchanged(self, kinds):
        self.assertEqual(snapshot(self.base), self.before)
        self.assertEqual(self.docker.kinds(), kinds)

    def test_its_project_running_from_another_folder(self):
        listed = [{"Name": "agent-memory-server", "Status": "running(2)", "ConfigFiles": "/srv/agent-memory-server/compose.yaml"}]
        self.docker.answers["ls"] = Ran(0, json.dumps(listed), "")
        message = self.refuse()
        self.assertIn("/srv/agent-memory-server", message)
        self.assertIn("--dir /srv/agent-memory-server", message)
        self.assertUnchanged(["version", "info", "ls"])
        self.assertEqual(self.probed, [])

    def test_its_project_stopped_in_another_folder(self):
        # deploy.md's manual steps, then docker compose stop: ls -a still lists it.
        listed = [{"Name": "agent-memory-server", "Status": "exited(2)", "ConfigFiles": "/srv/agent-memory-server/compose.yaml"}]
        self.docker.answers["ls"] = Ran(0, json.dumps(listed), "")
        message = self.refuse()
        self.assertIn("exists, stopped, in /srv/agent-memory-server", message)
        self.assertIn("--dir /srv/agent-memory-server", message)
        self.assertUnchanged(["version", "info", "ls"])
        self.assertEqual(self.probed, [])

    def test_its_project_with_two_config_files_in_another_folder(self):
        other = self.base / "other"
        files = f"{other / 'compose.yaml'},{other / 'compose.override.yaml'}"
        self.docker.answers["ls"] = Ran(0, json.dumps([{"Name": "agent-memory-server", "Status": "running(2)", "ConfigFiles": files}]), "")
        message = self.refuse()
        self.assertIn(f"--dir {other}", message)
        self.assertIn(f"-f {other / 'compose.yaml'} -f {other / 'compose.override.yaml'} down", message)
        self.assertUnchanged(["version", "info", "ls"])
        # The hint works: from that folder, setup goes ahead.
        self.succeed(dir=str(other))
        self.assertEqual(self.docker.kinds()[-1], "up")

    def test_its_project_through_another_file_in_this_folder_gives_no_looping_hint(self):
        team = self.folder / "compose.team.yaml"
        self.docker.answers["ls"] = Ran(0, json.dumps([{"Name": "agent-memory-server", "Status": "running(2)", "ConfigFiles": str(team)}]), "")
        message = self.refuse()
        self.assertNotIn("--dir", message)
        self.assertIn(f"from {team}, which setup doesn't manage", message)
        self.assertIn(f"-f {team} down", message)
        self.assertUnchanged(["version", "info", "ls"])

    def test_its_project_through_a_team_file_elsewhere_gives_no_dir_hint(self):
        team = "/srv/team/compose.team.yaml"
        self.docker.answers["ls"] = Ran(0, json.dumps([{"Name": "agent-memory-server", "Status": "running(2)", "ConfigFiles": team}]), "")
        message = self.refuse()
        self.assertNotIn("--dir", message)
        self.assertIn(f"-f {team} down", message)
        self.assertUnchanged(["version", "info", "ls"])

    def test_an_env_that_cannot_be_read_refuses_before_any_write(self):
        (self.folder / "compose.yaml").write_bytes(PACKAGED + b"# hand edit\n")
        (self.folder / ".env").unlink()
        (self.folder / ".env").mkdir()
        self.before = snapshot(self.base)
        self.assertIn(".env", self.refuse())
        self.assertUnchanged(["version", "info"])
        self.assertEqual(list(self.folder.glob("*.bak")), [])

    def test_its_project_from_an_unknown_folder(self):
        self.docker.answers["ls"] = Ran(0, json.dumps([{"Name": "agent-memory-server", "Status": "running(2)", "ConfigFiles": ""}]), "")
        self.assertIn("docker compose -p agent-memory-server down", self.refuse())
        self.assertUnchanged(["version", "info", "ls"])

    def test_its_project_from_another_folder_also_refuses_a_new_dir(self):
        listed = [{"Name": "agent-memory-server", "Status": "running(2)", "ConfigFiles": str(self.folder / "compose.yaml")}]
        self.docker.answers["ls"] = Ran(0, json.dumps(listed), "")
        self.refuse(dir=str(self.base / "elsewhere"))
        self.assertUnchanged(["version", "info", "ls"])

    def test_port_8765_answers_for_another_project(self):
        listed = [{"Name": "agent-memory", "Status": "running(2)", "ConfigFiles": "/code/agent-memory/compose.yaml"}]
        self.docker.answers["ls"] = Ran(0, json.dumps(listed), "")
        self.holder = "agent-memory"
        message = self.refuse()
        self.assertIn("docker compose down", message)
        self.assertIn("agent-memory in /code/agent-memory", message)
        # docker ps didn't name the project that holds the port, so the message guesses a clone.
        self.assertUnchanged(["version", "info", "ls", "ps"])

    def test_another_program_on_the_port(self):
        self.holder = "other"
        message = self.refuse()
        self.assertIn("8765", message)
        self.assertUnchanged(["version", "info", "ls"])

    def test_a_downgrade(self):
        newer = with_pin("99.0.0")
        (self.folder / "compose.yaml").write_bytes(newer)
        (self.folder / ".setup.json").write_text(json.dumps({"version": "99.0.0", "compose_sha256": hashlib.sha256(newer).hexdigest()}))
        self.before = snapshot(self.base)
        self.refuse()
        self.assertUnchanged(["version", "info"])

    def test_docker_missing(self):
        self.deps.which = lambda name: None
        self.assertIn("Docker is not installed", self.refuse())
        self.assertUnchanged([])

    def test_docker_compose_failing(self):
        self.docker.answers["version"] = Ran(1, "", "docker: 'compose' is not a docker command.")
        self.assertIn("Docker Compose plugin", self.refuse())
        self.assertUnchanged(["version"])

    def test_the_daemon_not_running(self):
        self.docker.answers["info"] = Ran(1, "", "Cannot connect to the Docker daemon")
        self.assertIn("daemon isn't running", self.refuse())
        self.assertUnchanged(["version", "info"])

    def test_compose_ls_failing(self):
        self.docker.answers["ls"] = Ran(1, "", "boom")
        self.assertIn("docker compose ls failed", self.refuse())
        self.assertUnchanged(["version", "info", "ls"])

    def test_compose_ls_unreadable(self):
        for answer in ("not json", '{"Name": "x"}', '["x"]'):
            self.docker.calls.clear()
            self.docker.answers["ls"] = Ran(0, answer, "")
            self.assertIn("can't read", self.refuse())
            self.assertUnchanged(["version", "info", "ls"])

    def test_a_refusal_on_a_first_run_creates_nothing(self):
        fresh = self.base / "fresh"
        self.holder = "other"
        self.refuse(dir=str(fresh))
        self.assertFalse(fresh.exists())
        self.assertUnchanged(["version", "info", "ls"])


class StartFailureTest(SetupCase):
    def test_a_failed_pull_exits_with_the_image_name_and_up_is_not_run(self):
        self.docker.answers["pull"] = Ran(1, "", "error from registry: denied")
        result, _, err = self.setup()
        self.assertIn(IMAGE, result)
        self.assertIn("denied", err)
        self.assertEqual(self.docker.kinds()[-1], "pull")
        self.assertFalse((self.config / "server").exists())

    def test_a_missing_image_after_pull_exits_with_its_name_and_up_is_not_run(self):
        self.docker.answers["inspect"] = Ran(1, "", "No such image")
        result, _, _ = self.setup()
        self.assertIn(f"{IMAGE} isn't on this machine", result)
        self.assertEqual(self.docker.kinds()[-2:], ["pull", "inspect"])

    def test_a_failed_bind_mount_suggests_another_dir(self):
        self.docker.answers["up"] = Ran(1, "", "Error response from daemon: Mounts denied: The path /x is not shared from the host")
        result, _, _ = self.setup()
        self.assertIn("--dir", result)
        self.assertIn("couldn't mount", result)

    def test_another_up_failure_says_so(self):
        self.docker.answers["up"] = Ran(1, "", "something else")
        result, _, err = self.setup()
        self.assertIn("docker compose up failed", result)
        self.assertIn("something else", err)

    def test_a_health_timeout_exits_and_shows_the_logs(self):
        self.deps.health = lambda url: False
        self.docker.answers["logs"] = Ran(0, "server | boom\n", "")
        result, _, err = self.setup()
        self.assertIn("120 seconds", result)
        self.assertEqual(self.docker.calls[-1], self.compose(None, "logs", "--tail", "40", "server", "qdrant"))
        self.assertIn("server | boom", err)
        self.assertGreaterEqual(self.time[0], 120)
        self.assertFalse((self.config / "server").exists())

    def test_it_waits_until_health_answers(self):
        answers = [False, False, True]
        self.deps.health = lambda url: answers.pop(0)
        self.succeed()
        self.assertEqual(self.time[0], 2)


class EditorOfferTest(SetupCase):
    def setUp(self):
        super().setUp()
        self.deps.present_tools = lambda: ["cursor", "claude-code", "pi"]

    def test_without_a_terminal_it_only_prints(self):
        out = self.succeed()
        self.assertEqual(self.asked, [])
        self.assertEqual(self.connected, [])
        self.assertIn("agent-memory connect --editor cursor,claude-code", out)
        self.assertNotIn("pi", out.split("connect --editor", 1)[1].splitlines()[0])

    def test_in_a_terminal_delegates_directly_to_connect_for_one_prompt(self):
        self.deps.interactive = lambda: True
        out = self.succeed()
        # No double prompt: setup doesn't pre-ask before connect --editor shows its diff and asks once.
        self.assertEqual(self.asked, [])
        self.assertEqual(self.connected, [["cursor", "claude-code"]])
        # Since connect wrote the entries, next steps doesn't repeat the connect --editor command.
        self.assertNotIn("agent-memory connect --editor", out)

    def test_declining_inside_connect_keeps_connect_command_in_next_steps(self):
        self.deps.interactive = lambda: True
        self.deps.connect_editors = lambda tools: (self.connected.append(list(tools)), {"code": 0, "written": False})[1]
        out = self.succeed()
        self.assertEqual(self.connected, [["cursor", "claude-code"]])
        self.assertIn("agent-memory connect --editor cursor,claude-code", out)

    def test_ephemeral_uvx_run_skips_mcp_offer_without_failing_setup(self):
        self.deps.interactive = lambda: True
        self.deps.is_lasting = lambda: False
        out = self.succeed()
        self.assertEqual(self.connected, [])
        self.assertIn("Skipped MCP setup", out)
        self.assertIn("agent-memory connect --editor cursor,claude-code", out)

    def test_already_connected_editors_are_not_reprompted_on_upgrade_rerun(self):
        self.deps.interactive = lambda: True
        self.deps.editor_connected = lambda tool: tool in {"cursor", "claude-code"}
        out = self.succeed()
        self.assertEqual(self.connected, [])
        self.assertIn("already connected", out)
        self.assertNotIn("agent-memory connect --editor", out)

    def test_interactive_pull_streams_when_stream_runner_is_provided(self):
        streamed = []

        def fake_stream(argv, env=None):
            streamed.append(list(argv))
            return Ran(0, "", "")

        self.deps.interactive = lambda: True
        self.deps.stream = fake_stream
        self.succeed(no_input=True)
        self.assertEqual(len(streamed), 1)
        self.assertEqual(streamed[0][-1], "pull")
        self.assertNotIn("pull", self.docker.kinds())

    def test_non_interactive_pull_uses_captured_runner(self):
        streamed = []
        self.deps.interactive = lambda: False
        self.deps.stream = lambda argv, env=None: (streamed.append(list(argv)), Ran(0, "", ""))[1]
        self.succeed()
        self.assertEqual(streamed, [])
        self.assertIn("pull", self.docker.kinds())

    def test_no_input_never_asks(self):
        self.deps.interactive = lambda: True
        self.answers = ["y"]
        self.succeed(no_input=True)
        self.assertEqual((self.asked, self.connected), ([], []))

    def test_a_config_for_another_server_means_no_question(self):
        self.deps.interactive = lambda: True
        self.answers = ["y"]
        self.config.mkdir(parents=True)
        (self.config / "server").write_text("url = https://memory.example.com\n")
        out = self.succeed()
        self.assertEqual((self.asked, self.connected), ([], []))
        self.assertIn("another server", out)

    def test_an_unreadable_config_gives_that_reason_not_another_server(self):
        self.deps.interactive = lambda: True
        self.answers = ["y"]
        self.config.mkdir(parents=True)
        (self.config / "server").write_text("url = ftp://nowhere\n")
        out = self.succeed()
        self.assertEqual((self.asked, self.connected), ([], []))
        self.assertIn("because the CLI's server config can't be read", out)
        self.assertNotIn("another server", out)

    def test_a_config_write_that_fails_is_one_line_not_a_traceback(self):
        self.deps.interactive = lambda: True
        self.answers = ["y"]
        # A file where the config folder should be: write_config's mkdir fails.
        (self.home / ".config").mkdir()
        (self.home / ".config" / "agent-memory").write_text("not a folder\n")
        result, out, err = self.setup()
        self.assertIn("couldn't write", result)
        self.assertIn("agent-memory connect --url http://127.0.0.1:8765", result)
        self.assertNotIn("Traceback", err)
        self.assertEqual((self.asked, self.connected), ([], []))
        self.assertIn("because setup couldn't write", out)
        self.assertNotIn("another server", out)
        self.assertIn("Next steps", out)

    def test_nothing_found_means_no_question(self):
        self.deps.interactive = lambda: True
        self.deps.present_tools = lambda: ["pi"]
        self.answers = ["y"]
        self.succeed()
        self.assertEqual((self.asked, self.connected), ([], []))

    def test_a_failed_connect_fails_setup_with_the_next_step(self):
        self.deps.interactive = lambda: True
        self.answers = ["y"]

        def broken(tools):
            raise SystemExit("no server is configured")

        self.deps.connect_editors = broken
        result, out, err = self.setup()
        self.assertIn("agent-memory connect --editor cursor,claude-code", result)
        self.assertIn("no server is configured", err)
        self.assertIn("Next steps", out)


class VersionWarningTest(SetupCase):
    def test_a_matching_version_says_nothing(self):
        result, out, err = self.setup()
        self.assertEqual(result, 0)
        self.assertNotIn("this CLI is", out + err)

    def test_a_different_version_gives_the_one_line(self):
        self.answer = {"status": "ok", "version": "0.0.9"}
        result, out, err = self.setup()
        self.assertEqual(result, 0)
        self.assertIn(
            f"the server runs 0.0.9 and this CLI is {PINNED}: run `agent-memory setup` to upgrade the server",
            err,
        )

    def test_a_newer_server_says_to_upgrade_the_cli(self):
        self.answer = {"status": "ok", "version": "9.0.0"}
        _, _, err = self.setup()
        self.assertIn(f"the server runs 9.0.0 and this CLI is {PINNED}: upgrade this CLI", err)

    def test_a_missing_version_says_older_than_0_2_0(self):
        self.answer = {"status": "ok"}
        _, _, err = self.setup()
        self.assertIn(f"the server runs a version older than 0.2.0 and this CLI is {PINNED}: run `agent-memory setup` to upgrade the server", err)

    def test_an_unreadable_answer_says_nothing(self):
        self.answer = None
        result, out, err = self.setup()
        self.assertEqual(result, 0)
        self.assertNotIn("this CLI is", out + err)

    def test_the_real_reader_sees_the_stub_servers_version(self):
        stub = StubServer()
        self.addCleanup(stub.close)
        stub.version = "9.9.9"
        self.assertEqual(server_setup.fetch_health(stub.url)["version"], "9.9.9")
        self.assertIsNone(server_setup.fetch_health("http://127.0.0.1:1"))


class EditorFilesTest(SetupCase):
    """Whatever the answers, setup itself writes nothing under the editors' folders."""

    def test_editor_files_stay_untouched(self):
        for name in (".claude", ".cursor", ".codex", ".pi/agent"):
            (self.home / name).mkdir(parents=True)
        (self.home / ".claude" / "settings.json").write_text("{}\n")
        (self.home / ".claude.json").write_text('{"mcpServers": {}}\n')
        (self.home / ".cursor" / "mcp.json").write_text("{}\n")
        watched = [self.home / name for name in (".claude", ".claude.json", ".cursor", ".codex", ".pi")]

        def state():
            return {str(path): snapshot(path) if path.is_dir() else path.read_bytes() for path in watched}

        before = state()
        self.deps.interactive = lambda: True
        with mock.patch.object(agent_memory.runtime, "HOME", self.home):
            self.deps.present_tools = agent_memory.present_tools
            self.succeed()
        self.assertEqual(state(), before)
        self.assertEqual(self.connected, [["cursor", "claude-code", "codex"]])
        self.assertFalse((self.home / ".codex" / "config.toml").exists())


class WiringTest(SetupCase):
    """The thin subcommand in agent_memory.py."""

    def test_connect_found_editors_runs_connect_editor_for_those_tools_with_prompt(self):
        seen = []

        def fake_connect(args):
            seen.append(args)
            args._written = True
            return 0

        with mock.patch.object(agent_memory.commands.routing, "connect_editors", fake_connect):
            self.assertEqual(
                agent_memory.connect_found_editors(["claude-code", "cursor"]),
                {"code": 0, "written": True},
            )
        (args,) = seen
        self.assertEqual(args.editor, "claude-code,cursor")
        self.assertFalse(args.yes)
        self.assertFalse(args.print)
        self.assertFalse(args.url)

    def test_a_failure_exits_1_with_its_line(self):
        with mock.patch.object(server_setup, "setup", side_effect=SetupFailed("Start Docker, then run agent-memory setup again.")):
            with self.assertRaises(SystemExit) as raised:
                agent_memory.setup_cmd(self.options())
        self.assertEqual(raised.exception.code, "Start Docker, then run agent-memory setup again.")

    def test_the_flags_parse(self):
        args = agent_memory.build_parser().parse_args(["setup", "--dir", "/x", "--force", "--no-input", "--print-dir"])
        self.assertEqual((args.dir, args.force, args.no_input, args.print_dir), ("/x", True, True, True))
        self.assertEqual((args.name, args.port, args.list_instances), ("", None, False))
        self.assertIs(args.func, agent_memory.setup_cmd)
        args = agent_memory.build_parser().parse_args(["setup", "--name", "globex", "--port", "8766", "--list"])
        self.assertEqual((args.name, args.port, args.list_instances), ("globex", 8766, True))

    def test_print_dir_from_the_command_line(self):
        # AGENT_MEMORY_DIR keeps main()'s one-time state move away from this checkout; it doesn't move the folder.
        env = dict(os.environ, PATH="/usr/bin:/bin", AGENT_MEMORY_DIR=str(self.base / "state"))
        done = subprocess.run(
            [sys.executable, str(SCRIPTS / "agent_memory"), "setup", "--print-dir"], env=env, text=True, capture_output=True
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stdout, f"{self.folder}\n")

    def test_help_names_the_flags(self):
        done = subprocess.run([sys.executable, str(SCRIPTS / "agent_memory"), "setup", "--help"], text=True, capture_output=True)
        for flag in ("--dir", "--force", "--no-input", "--print-dir", "--name", "--port", "--list"):
            self.assertIn(flag, done.stdout)


class NamedServerTest(SetupCase):
    """--name and --port: another server beside the default one."""

    def setUp(self):
        super().setUp()
        self.named = self.xdg / "agent-memory" / "server-globex"

    def named_compose(self, *command, folder=None):
        folder = folder or self.named
        return ["docker", "compose", "-p", "agent-memory-server-globex", "-f", str(folder / "compose.yaml"), "--project-directory", str(folder), *command]

    def record(self):
        return server_setup.server_client.setup_record()

    def test_a_first_run_uses_its_own_folder_project_port_and_record(self):
        healths = []
        self.deps.health = lambda url: healths.append(url) or True
        out = self.succeed(name="globex", port=8766)
        self.assertEqual((self.named / "compose.yaml").read_bytes(), PACKAGED)
        env = (self.named / ".env").read_text()
        self.assertIn("AGENT_MEMORY_PORT=8766\n", env)
        self.assertEqual(mode(self.named / ".env"), 0o600)
        self.assertFalse(self.folder.exists(), "the default server's folder is left alone")
        compose_calls = [call for call in self.docker.calls if call[:2] == ["docker", "compose"] and "--project-directory" in call]
        self.assertEqual(compose_calls, [self.named_compose("pull"), self.named_compose("up", "-d", "--no-build")])
        ports = {env["AGENT_MEMORY_PORT"] for call, env in zip(self.docker.calls, self.docker.envs) if env is not None}
        self.assertEqual(ports, {"8766"})
        self.assertEqual(self.probed, ["http://127.0.0.1:8766"])
        self.assertEqual(healths, ["http://127.0.0.1:8766"])
        self.assertEqual(self.record(), {"dir.globex": str(self.named), "port.globex": "8766"})
        self.assertIn("The agent-memory server globex is ready at http://127.0.0.1:8766", out)
        self.assertIn("agent-memory setup --name globex again", out)
        self.assertIn("agent-memory setup --name globex --logs", out)
        self.assertIn("agent-memory setup --name globex --stop", out)

    def routing(self):
        return server_setup.server_client.read_routing()

    def test_it_joins_the_cli_config_by_name_and_leaves_the_routes_alone(self):
        server_setup.server_client.write_config("http://127.0.0.1:8765")
        out = self.succeed(name="globex", port=8766)
        routing = self.routing()
        self.assertEqual(routing.servers, {"default": "http://127.0.0.1:8765", "globex": "http://127.0.0.1:8766"})
        self.assertEqual([(route.repo, route.home) for route in routing.routes], [("*", "default")])
        self.assertIn("moved the CLI's config into", out)
        self.assertIn(f"Added the server globex (http://127.0.0.1:8766) to {self.config / 'servers.toml'}.", out)
        self.assertIn("No route uses it yet. To send repos to it: agent-memory route set '<repo pattern>' globex", out)

    def test_the_old_files_token_moves_into_tokens_and_isnt_printed(self):
        server_setup.server_client.write_config("https://memory.acme.internal", "am_secret")
        out = self.succeed(name="globex", port=8766)
        self.assertEqual(server_setup.server_client.read_tokens(), {"https://memory.acme.internal": "am_secret"})
        self.assertNotIn("am_secret", out)

    def test_with_no_cli_config_it_adds_only_this_server(self):
        out = self.succeed(name="globex", port=8766)
        routing = self.routing()
        self.assertEqual((routing.servers, routing.routes), ({"globex": "http://127.0.0.1:8766"}, []))
        self.assertIn("No route uses it yet", out)

    def test_a_moved_port_repoints_the_server_that_named_it(self):
        self.succeed(name="globex", port=8766)
        out = self.succeed(name="globex", port=8770)
        self.assertIn("The server globex moved from http://127.0.0.1:8766 to http://127.0.0.1:8770.", out)
        self.assertIn("The CLI's server globex now points at http://127.0.0.1:8770.", out)
        self.assertEqual(self.routing().servers, {"globex": "http://127.0.0.1:8770"})

    def test_a_moved_port_repoints_an_old_per_repo_line(self):
        self.succeed(name="globex", port=8766)
        (self.config / "servers.toml").unlink()
        server_setup.server_client.write_config("http://127.0.0.1:8765", None, "per-repo")
        server_setup.server_client.map_repo("github.com/globex/app", "http://localhost:8766")
        out = self.succeed(name="globex", port=8770)
        self.assertIn("The CLI's server localhost now points at http://127.0.0.1:8770.", out)
        self.assertEqual(server_setup.server_client.target("github.com/globex/app"), ("http://127.0.0.1:8770", None))
        self.assertNotIn("globex", self.routing().servers, "the URL is known by another name, so no second one is added")

    def test_a_server_the_cli_already_knows_is_named_once(self):
        server_setup.server_client.write_config("http://127.0.0.1:8765", None, "per-repo")
        server_setup.server_client.map_repo("github.com/globex/app", "http://127.0.0.1:8766")
        out = self.succeed(name="globex", port=8766)
        self.assertIn("The CLI already has this server, as 127-0-0-1.", out)
        self.assertNotIn("No route uses it", out)
        self.assertFalse((self.config / "servers.toml").exists(), "nothing changed, so nothing is written")

    def test_the_default_server_the_cli_already_has_under_another_name_is_named(self):
        # deploy.md's team server and local one: default is the team server, personal is this one.
        self.config.mkdir(parents=True, exist_ok=True)
        (self.config / "servers.toml").write_text(
            "[servers.default]\nurl = 'https://memory.acme.internal'\n[servers.personal]\nurl = 'http://127.0.0.1:8765'\n"
            "[[routes]]\nrepo = '*'\nhome = 'default'\n[[routes]]\nrepo = 'github.com/me/*'\nhome = 'personal'\n"
        )
        before = (self.config / "servers.toml").read_bytes()
        out = self.succeed()
        self.assertIn("The CLI already has this server, as personal.", out)
        self.assertNotIn("agent-memory connect --url", out)
        self.assertNotIn("doesn't offer", out)
        self.assertEqual((self.config / "servers.toml").read_bytes(), before)

    def test_routes_that_dont_use_this_server_get_both_ways_to_add_it(self):
        self.config.mkdir(parents=True, exist_ok=True)
        (self.config / "servers.toml").write_text(
            "[servers.default]\nurl = 'https://memory.acme.internal'\n[[routes]]\nrepo = '*'\nhome = 'default'\n"
        )
        before = (self.config / "servers.toml").read_bytes()
        out = self.succeed()
        self.assertIn("agent-memory server add local --url http://127.0.0.1:8765, then agent-memory route set '<repo pattern>' local", out)
        self.assertIn("To send every repo here instead: agent-memory connect --url http://127.0.0.1:8765", out)
        self.assertEqual((self.config / "servers.toml").read_bytes(), before)

    def test_a_named_server_first_then_the_default_one_routes_everything_to_the_default(self):
        self.succeed(name="globex", port=8766)
        out = self.succeed()
        self.assertIn("Added the server default (http://127.0.0.1:8765)", out)
        self.assertEqual(server_setup.server_client.target("github.com/any/repo"), ("http://127.0.0.1:8765", None))
        self.assertEqual(self.routing().servers, {"default": "http://127.0.0.1:8765", "globex": "http://127.0.0.1:8766"})

    def test_a_name_the_cli_gives_another_url_is_left_alone(self):
        self.config.mkdir(parents=True, exist_ok=True)
        (self.config / "servers.toml").write_text("[servers.globex]\nurl = 'https://memory.globex.example'\n")
        before = (self.config / "servers.toml").read_bytes()
        out = self.succeed(name="globex", port=8766)
        self.assertIn("The CLI already has a server named globex, at https://memory.globex.example", out)
        self.assertIn("agent-memory server add globex --url http://127.0.0.1:8766", out)
        self.assertEqual((self.config / "servers.toml").read_bytes(), before)

    def test_a_rerun_needs_only_the_name(self):
        self.succeed(name="globex", port=8766)
        self.docker.calls.clear()
        self.probed.clear()
        listed = [{"Name": "agent-memory-server-globex", "Status": "running(2)", "ConfigFiles": str(self.named / "compose.yaml")}]
        self.docker.answers["ls"] = Ran(0, json.dumps(listed), "")
        self.succeed(name="globex")
        self.assertIn(self.named_compose("up", "-d", "--no-build"), self.docker.calls)
        # Its own project holds the port, so there is nothing to probe.
        self.assertEqual(self.probed, [])

    def test_a_new_port_rewrites_env_and_the_record_and_probes_the_new_port(self):
        self.succeed(name="globex", port=8766)
        self.probed.clear()
        listed = [{"Name": "agent-memory-server-globex", "Status": "running(2)", "ConfigFiles": str(self.named / "compose.yaml")}]
        self.docker.answers["ls"] = Ran(0, json.dumps(listed), "")
        self.succeed(name="globex", port=8770)
        env = (self.named / ".env").read_text()
        self.assertIn("AGENT_MEMORY_PORT=8770\n", env)
        self.assertNotIn("8766", env)
        self.assertEqual(self.record()["port.globex"], "8770")
        self.assertEqual(self.probed, ["http://127.0.0.1:8770"])

    def test_a_new_port_that_is_taken_refuses(self):
        self.succeed(name="globex", port=8766)
        listed = [{"Name": "agent-memory-server-globex", "Status": "running(2)", "ConfigFiles": str(self.named / "compose.yaml")}]
        self.docker.answers["ls"] = Ran(0, json.dumps(listed), "")
        self.holder = "other"
        self.assertIn("127.0.0.1:8770", self.refuse(name="globex", port=8770))
        self.assertEqual(self.record()["port.globex"], "8766")

    def test_the_default_server_gets_8765_whatever_the_shell_exports(self):
        with mock.patch.dict(os.environ, {"AGENT_MEMORY_PORT": "9999"}):
            self.succeed()
        ports = {env["AGENT_MEMORY_PORT"] for env in self.docker.envs if env is not None}
        self.assertEqual(ports, {"8765"})
        self.assertNotIn("AGENT_MEMORY_PORT", (self.folder / ".env").read_text())

    def test_the_options_that_refuse(self):
        cases = [
            ({"port": 8766}, "--port goes with --name"),
            ({"name": "globex"}, "needs a port"),
            ({"name": "default"}, "Leave --name out"),
            ({"name": "Globex"}, "can't name a server"),
            ({"name": "-globex", "port": 8766}, "can't name a server"),
            ({"name": "g" * 33, "port": 8766}, "can't name a server"),
            ({"name": "globex", "port": 8765}, "default server's port"),
            ({"name": "globex", "port": 80}, "1024 to 65535"),
            ({"name": "globex", "port": 70000}, "1024 to 65535"),
        ]
        for values, said in cases:
            with self.subTest(values=values):
                self.assertIn(said, self.refuse(**values))
        self.assertEqual(self.docker.calls, [])
        self.assertFalse((self.config / "setup").exists())

    def test_another_servers_port_or_folder_refuses(self):
        self.succeed(name="globex", port=8766)
        self.assertIn("recorded for the server globex", self.refuse(name="initech", port=8766))
        self.assertIn("the server globex's folder", self.refuse(name="initech", port=8767, dir=str(self.named)))
        self.assertIn("the default server's folder", self.refuse(name="initech", port=8767, dir=str(self.folder)))

    def test_the_default_server_cant_take_a_named_servers_folder(self):
        self.succeed(name="globex", port=8766)
        self.docker.calls.clear()
        self.assertIn("the server globex's folder", self.refuse(dir=str(self.named)))
        self.assertEqual(self.docker.calls, [])
        self.assertNotIn("dir", self.record())

    def test_a_folder_in_another_case_is_the_same_folder_where_the_disk_ignores_case(self):
        self.succeed(name="globex", port=8766)
        upper = self.named.with_name(self.named.name.upper())
        if not upper.exists():
            self.skipTest("this file system tells case apart")
        self.assertIn("the server globex's folder", self.refuse(name="initech", port=8767, dir=str(upper)))
        self.assertIn("the server globex's folder", self.refuse(dir=str(upper)))

    def test_another_project_running_from_this_folder_refuses(self):
        listed = [{"Name": "agent-memory-server-globex", "Status": "running(2)", "ConfigFiles": str(self.folder / "compose.yaml")}]
        self.docker.answers["ls"] = Ran(0, json.dumps(listed), "")
        message = self.refuse()
        self.assertIn("agent-memory-server-globex compose project runs from", message)
        self.assertIn("docker compose -p agent-memory-server-globex down", message)

    def test_a_deleted_folder_frees_its_name_and_port(self):
        self.succeed(name="typo", port=8766)
        shutil.rmtree(self.xdg / "agent-memory" / "server-typo")
        result, out, err = self.setup(list_instances=True)
        self.assertIn("typo  http://127.0.0.1:8766  folder missing; its name and port are free", out)
        self.succeed(name="globex", port=8766)
        self.assertEqual(self.record()["port.globex"], "8766")

    def test_a_port_held_by_another_compose_project_names_it(self):
        self.holder = "agent-memory"
        self.docker.answers["ps"] = Ran(0, "agent-memory\n", "")
        message = self.refuse(name="globex", port=8766)
        self.assertIn("the agent-memory compose project", message)
        self.assertIn("docker compose -p agent-memory down", message)
        self.assertIn("pick another --port", message)

    def test_a_port_held_by_another_setup_server_says_so(self):
        self.holder = "agent-memory"
        self.docker.answers["ps"] = Ran(0, "agent-memory-server-initech\n", "")
        self.assertIn("setup's agent-memory-server-initech compose project", self.refuse(name="globex", port=8766))

    def test_its_project_from_another_folder_refuses_with_its_name(self):
        listed = [{"Name": "agent-memory-server-globex", "Status": "running(2)", "ConfigFiles": "/elsewhere/compose.yaml"}]
        self.docker.answers["ls"] = Ran(0, json.dumps(listed), "")
        message = self.refuse(name="globex", port=8766)
        self.assertIn("agent-memory-server-globex compose project", message)
        self.assertIn("agent-memory setup --name globex", message)

    def test_print_dir_needs_no_port(self):
        result, out, err = self.setup(name="globex", print_dir=True)
        self.assertEqual((result, out), (0, f"{self.named}\n"))
        self.assertEqual(self.docker.calls, [])

    def test_dir_is_recorded_per_name(self):
        elsewhere = self.base / "globex-server"
        self.succeed(name="globex", port=8766, dir=str(elsewhere))
        self.assertEqual(self.record()["dir.globex"], str(elsewhere))
        result, out, err = self.setup(name="globex", print_dir=True)
        self.assertEqual(out, f"{elsewhere}\n")

    def test_the_record_keeps_the_default_dir_line(self):
        elsewhere = self.base / "main-server"
        self.succeed(dir=str(elsewhere))
        self.succeed(name="globex", port=8766)
        record = self.record()
        self.assertEqual(record["dir"], str(elsewhere))
        self.assertEqual(record["port.globex"], "8766")
        self.assertEqual(server_setup.pick_dir("")[0], elsewhere)

    def test_list_names_each_server_and_its_state(self):
        self.succeed()
        self.succeed(name="globex", port=8766)
        listed = [
            {"Name": "agent-memory-server", "Status": "running(2)", "ConfigFiles": str(self.folder / "compose.yaml")},
            {"Name": "agent-memory-server-globex", "Status": "exited(2)", "ConfigFiles": str(self.named / "compose.yaml")},
        ]
        self.docker.answers["ls"] = Ran(0, json.dumps(listed), "")
        result, out, err = self.setup(list_instances=True)
        self.assertEqual(result, 0)
        self.assertEqual(
            out.splitlines(),
            [
                f"default  http://127.0.0.1:8765  running  {self.folder}",
                f"globex  http://127.0.0.1:8766  stopped  {self.named}",
            ],
        )

    def test_an_old_compose_without_config_files_reads_them_from_the_labels(self):
        # Compose before 2.4 (2.2.3 here) lists only Name and Status.
        self.succeed(name="globex", port=8766)
        self.probed.clear()
        self.docker.answers["ls"] = Ran(0, json.dumps([{"Name": "agent-memory-server-globex", "Status": "running(2)"}]), "")
        self.docker.answers["ps"] = Ran(0, f"agent-memory-server-globex\t{self.named / 'compose.yaml'}\nagent-memory\t/code/agent-memory/compose.yaml\n", "")
        self.succeed(name="globex")
        self.assertEqual(self.probed, [])
        result, out, err = self.setup(list_instances=True)
        self.assertIn(f"globex  http://127.0.0.1:8766  running  {self.named}", out)

    def test_an_old_compose_from_another_folder_still_refuses(self):
        self.docker.answers["ls"] = Ran(0, json.dumps([{"Name": "agent-memory-server-globex", "Status": "running(2)"}]), "")
        self.docker.answers["ps"] = Ran(0, "agent-memory-server-globex\t/elsewhere/compose.yaml\n", "")
        self.assertIn("/elsewhere", self.refuse(name="globex", port=8766))

    def test_list_with_nothing_set_up(self):
        result, out, err = self.setup(list_instances=True)
        self.assertEqual((result, out), (0, "setup runs no server yet. Run agent-memory setup.\n"))

    def test_list_without_docker_still_lists(self):
        self.succeed(name="globex", port=8766)
        self.deps.which = lambda name: None
        result, out, err = self.setup(list_instances=True)
        self.assertEqual(result, 0)
        self.assertIn(f"globex  http://127.0.0.1:8766  unknown  {self.named}", out)
        self.assertIn("Docker is not installed", err)


class ProbeTest(unittest.TestCase):
    """The real health check, port probe and runner, against a stub server on a free port."""

    def test_health_and_the_port_probe_see_an_agent_memory_server(self):
        stub = StubServer()
        self.addCleanup(stub.close)
        self.assertTrue(server_setup.health_ok(stub.url))
        self.assertEqual(server_setup.probe_port(stub.url), "agent-memory")

    def test_the_port_probe_sees_another_program(self):
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        self.addCleanup(listener.close)

        def hang_up():
            with contextlib.suppress(OSError):
                while True:
                    connection, _ = listener.accept()
                    connection.close()

        threading.Thread(target=hang_up, daemon=True).start()
        url = f"http://127.0.0.1:{listener.getsockname()[1]}"
        self.assertFalse(server_setup.health_ok(url))
        self.assertEqual(server_setup.probe_port(url), "other")

    def test_the_port_probe_sees_a_free_port(self):
        with socket.socket() as free:
            free.bind(("127.0.0.1", 0))
            port = free.getsockname()[1]
        self.assertIsNone(server_setup.probe_port(f"http://127.0.0.1:{port}"))

    def test_the_runner_returns_code_and_output(self):
        ran = server_setup.run_docker([sys.executable, "-c", "import sys; print('out'); print('err', file=sys.stderr); sys.exit(3)"])
        self.assertEqual((ran.returncode, ran.stdout, ran.stderr), (3, "out\n", "err\n"))
        self.assertEqual(server_setup.run_docker(["/nonexistent/docker", "info"]).returncode, 127)

    def test_the_runner_passes_the_environment(self):
        ran = server_setup.run_docker(
            [sys.executable, "-c", "import os; print(os.environ['AGENT_MEMORY_PORT'])"], env={**os.environ, "AGENT_MEMORY_PORT": "8766"}
        )
        self.assertEqual(ran.stdout, "8766\n")


if __name__ == "__main__":
    unittest.main()
