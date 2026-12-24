from __future__ import annotations

import importlib.util
import io
import json
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from scripts import check_remote_runner_appliance as local_proof

SCRIPT_PATH = (
    Path(__file__).resolve().parent.parent
    / "scripts"
    / "check_live_remote_appliance_ssh.py"
)


def load_proof_module():
    spec = importlib.util.spec_from_file_location(
        "check_live_remote_appliance_ssh", SCRIPT_PATH
    )
    if spec is None or spec.loader is None:
        raise RuntimeError("M19B forced-SSH proof module could not be loaded")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class M19BForcedSSHProofTests(unittest.TestCase):
    def test_ssh_proof_defaults_to_python_313_and_honors_an_explicit_image(
        self,
    ) -> None:
        proof = load_proof_module()
        required = [
            "--proof-root",
            "/private/proof",
            "--proof-id",
            "proof-12345678",
            "--confirmation",
            proof.CONFIRMATION,
        ]
        expected = "magic-glass-box/remote-runner:py313"
        for options, image in (
            ([], expected),
            (["--image", "proof:custom"], "proof:custom"),
        ):
            with self.subTest(image=image):
                parsed = proof.build_parser().parse_args(required + options)
                self.assertEqual(parsed.image, image)

    def test_local_proof_invokes_the_selected_controller(self) -> None:
        for options, image in (
            ([], "magic-glass-box/remote-runner:py313"),
            (["--image", "proof:custom"], "proof:custom"),
        ):
            with (
                self.subTest(image=image),
                mock.patch.object(local_proof, "prove", return_value={}) as prove,
                mock.patch("builtins.print"),
            ):
                self.assertEqual(local_proof.main(options), 0)
                prove.assert_called_once_with(image)

    def exercise_local_controller(
        self,
        *,
        group=988,
        inspection_failure=False,
        cleanup_failure=None,
        destination_mismatch=False,
        incomplete=False,
        leftover=False,
    ):
        self.commands = []
        self.teardown = []
        image_id = "sha256:" + "a" * 64
        controller_id = "c" * 64
        metadata = {
            "User": "65532:65532",
            "Entrypoint": ["/usr/local/bin/magic-glass-box-remote-runner"],
            "Cmd": [
                "controller",
                "--config",
                "/etc/magic-glass-box/remote-runner.json",
            ],
        }
        config = {}

        def run(command, **kwargs):
            args = command[1:]
            reply = None
            if kwargs["timeout"] == 30:
                self.assertIs(kwargs["check"], True)
                self.teardown.append(args)
                if cleanup_failure and len(self.teardown) == 1:
                    raise cleanup_failure
            elif args[:2] == ["image", "inspect"]:
                reply = [{"Config": metadata}]
            elif args[:2] == ["container", "inspect"]:
                if inspection_failure:
                    raise local_proof.ProofError("original inspection error")
                reply = [
                    {
                        "Id": controller_id,
                        "Image": image_id,
                        "HostConfig": {
                            "ReadonlyRootfs": True,
                            "NetworkMode": "none",
                            "PidsLimit": 128,
                            "Memory": 536870912,
                        },
                    }
                ]
            elif args[0] == "run" and kwargs.get("input"):
                config.update(json.loads(kwargs["input"]))
            elif args[0] == "exec":
                self.assertIn(controller_id, args)
                if "/usr/bin/docker" in args:
                    reply = {"ID": "proof-engine"}
                elif "/usr/local/bin/magic-glass-box-remote-runner" in args:
                    reply = {"status": "configured"}
                else:
                    reply = {
                        "state_identity": "wrong"
                        if destination_mismatch
                        else config["deployment"]["state_identity"],
                        "deployment_sha256": "d" * 64,
                        "inspection_sha256": "e" * 64,
                        "engine_mode": "host_authority",
                    }
                    if incomplete:
                        del reply["inspection_sha256"]
                    if leftover:
                        (Path(config["state_directory"]) / "unexpected").touch()
            self.commands.append(args)
            return subprocess.CompletedProcess(
                command, 0, json.dumps(reply).encode(), b""
            )

        with (
            tempfile.TemporaryDirectory() as root,
            mock.patch.object(local_proof.tempfile, "tempdir", root),
            mock.patch.object(local_proof, "DOCKER_SOCKET") as sock,
            mock.patch.object(local_proof, "docker_executable", return_value="docker"),
            mock.patch.object(local_proof.subprocess, "run", side_effect=run),
            mock.patch.object(
                Path, "mkdir", autospec=True, side_effect=Path.mkdir
            ) as mkdir,
        ):
            sock.__str__.return_value = "/var/run/docker.sock"
            sock.stat.return_value = mock.Mock(st_mode=stat.S_IFSOCK, st_gid=group)
            try:
                result = local_proof.prove("custom:proof")
                state = Path(config["state_directory"])
                mkdir.assert_any_call(state, mode=0o700)
                self.assertEqual(result["controller_image_id"], image_id)
                return result
            finally:
                self.leftovers = list(Path(root).iterdir())

    def test_local_controller_verifies_the_exact_deployment_and_removes_its_resources(
        self,
    ):
        for group in (0, 2**31 - 1):
            with self.subTest(group=group):
                result = self.exercise_local_controller(group=group)
                self.assertEqual(result["status"], "passed")
                self.assertEqual(result["deployment_sha256"], "d" * 64)
                self.assertEqual(result["inspection_sha256"], "e" * 64)
                create = next(cmd for cmd in self.commands if cmd[0] == "create")
                self.assertEqual(create[create.index("--group-add") + 1], str(group))
                volume = next(
                    cmd[2] for cmd in self.commands if cmd[:2] == ["volume", "create"]
                )
                self.assertEqual(
                    self.teardown[0],
                    ["rm", "--force", create[create.index("--name") + 1]],
                )
                self.assertEqual(self.teardown[1], ["volume", "rm", volume])
                self.assertEqual(self.teardown[2][:2], ["run", "--rm"])
                self.assertIn("os.unlink('/state/.initialized')", self.teardown[2][-1])
                self.assertEqual(self.leftovers, [])

    def test_local_controller_rejects_mismatched_state_and_still_cleans_up(self):
        with self.assertRaisesRegex(local_proof.ProofError, "state identity"):
            self.exercise_local_controller(destination_mismatch=True)
        self.assertEqual(len(self.teardown), 3)
        self.assertEqual(self.leftovers, [])

    def test_local_cleanup_failure_preserves_proof_error_and_attempts_every_step(self):
        for failure in (
            subprocess.TimeoutExpired("docker", 30),
            OSError("unavailable"),
        ):
            with (
                self.subTest(failure=type(failure)),
                mock.patch("sys.stderr", new_callable=io.StringIO) as errors,
                self.assertRaisesRegex(
                    local_proof.ProofError, "original inspection error"
                ),
            ):
                self.exercise_local_controller(
                    inspection_failure=True, cleanup_failure=failure
                )
            self.assertIn("cleanup", errors.getvalue())
            self.assertEqual(
                [args[0] for args in self.teardown], ["rm", "volume", "run"]
            )
            self.assertEqual(self.leftovers, [])

    def test_local_proof_incomplete_receipt_is_not_success(self):
        with self.assertRaisesRegex(local_proof.ProofError, "deployment inspection"):
            self.exercise_local_controller(incomplete=True)
        self.assertEqual(self.leftovers, [])

    def test_local_proof_retains_unexpected_files_and_reports_the_directory(self):
        with self.assertRaisesRegex(
            local_proof.ProofError, "cleanup failed.*mgb-appliance-state-"
        ):
            self.exercise_local_controller(leftover=True)
        self.assertEqual(len(self.leftovers), 1)

    def test_failed_cleanup_prevents_successful_proof(self):
        with self.assertRaisesRegex(local_proof.ProofError, "cleanup"):
            self.exercise_local_controller(
                cleanup_failure=subprocess.CalledProcessError(1, "docker")
            )
        self.assertEqual(len(self.teardown), 3)
        self.assertEqual(self.leftovers, [])

    def test_local_proof_matches_the_socket_group_and_cleans_up_after_failure(
        self,
    ) -> None:
        image = "proof:custom"
        metadata = {
            "User": "65532:65532",
            "Entrypoint": ["/usr/local/bin/magic-glass-box-remote-runner"],
            "Cmd": [
                "controller",
                "--config",
                "/etc/magic-glass-box/remote-runner.json",
            ],
        }
        created = []
        states = []

        def fake_docker(command):
            if command[:2] == ["image", "inspect"]:
                return json.dumps([{"Config": metadata}]).encode()
            if command[0] == "create":
                created.append(command)
                raise local_proof.ProofError("interrupted controller creation")
            self.assertEqual(command[:2], ["volume", "create"])
            return b""

        with (
            tempfile.TemporaryDirectory() as root,
            mock.patch.object(local_proof, "docker", side_effect=fake_docker),
            mock.patch.object(
                local_proof,
                "initialize_state_directory",
                side_effect=lambda _, path: states.append(path),
            ),
            mock.patch.object(local_proof.subprocess, "run"),
            mock.patch.object(local_proof, "docker_executable", return_value="docker"),
            mock.patch.object(local_proof.tempfile, "tempdir", root),
            mock.patch.object(local_proof, "DOCKER_SOCKET") as sock,
        ):
            sock.__str__.return_value = "/var/run/docker.sock"
            sock.stat.return_value = mock.Mock(st_mode=stat.S_IFSOCK, st_gid=988)
            with self.assertRaisesRegex(local_proof.ProofError, "interrupted"):
                local_proof.prove(image)
            self.assertEqual(list(Path(root).iterdir()), [])
            self.assertEqual(len(created), 1)
            args = created[0]
            self.assertEqual(args.count("--group-add"), 1)
            self.assertEqual(args[args.index("--group-add") + 1], "988")
            self.assertIn(
                "type=bind,src=/var/run/docker.sock,dst=/var/run/docker.sock", args
            )
            self.assertEqual(states[0].parent.parent, Path(root).resolve())

    def test_local_proof_refuses_invalid_or_unavailable_engine_socket(self) -> None:
        for mode, gid in (
            (stat.S_IFREG, 988),
            (stat.S_IFSOCK, -1),
            (stat.S_IFSOCK, 2**31),
            (None, None),
        ):
            with (
                self.subTest(mode=mode, gid=gid),
                mock.patch.object(local_proof, "DOCKER_SOCKET") as sock,
                mock.patch.object(local_proof, "docker") as docker,
                self.assertRaisesRegex(local_proof.ProofError, "socket"),
            ):
                if mode is None:
                    sock.stat.side_effect = FileNotFoundError
                else:
                    sock.stat.return_value = mock.Mock(st_mode=mode, st_gid=gid)
                local_proof.prove("proof:custom")
            docker.assert_not_called()

    def test_dedicated_runner_account_is_non_privileged_and_exact(self) -> None:
        proof = load_proof_module()
        account = proof.parse_runner_account(
            b"mgb-runner:x:1002:1002::/home/mgb-runner:/bin/bash\n",
            expected_handle="mgb-runner",
        )

        self.assertEqual(
            account,
            proof.RunnerAccount(
                handle="mgb-runner",
                uid=1002,
                gid=1002,
                home="/home/mgb-runner",
            ),
        )
        proof.assert_runner_groups(b"1002\n", account=account)
        for invalid in (
            b"mgb-runner:x:0:0::/root:/bin/bash\n",
            b"other:x:1002:1002::/home/other:/bin/bash\n",
            b"mgb-runner:x:1002:1002::/:/bin/bash\n",
            b"mgb-runner:x:1002:1002::/home/mgb-runner:/usr/sbin/nologin\n",
            b"mgb-runner:x:1002:1002::/home/mgb-runner:/bin/bash\nextra\n",
        ):
            with self.subTest(invalid=invalid), self.assertRaises(proof.ProofError):
                proof.parse_runner_account(invalid, expected_handle="mgb-runner")
        for invalid_groups in (b"1002 27\n", b"27\n", b"group\n", b""):
            with (
                self.subTest(invalid_groups=invalid_groups),
                self.assertRaises(proof.ProofError),
            ):
                proof.assert_runner_groups(invalid_groups, account=account)

    def test_rootless_context_is_exact_and_never_falls_back(self) -> None:
        proof = load_proof_module()
        context = [
            {
                "Endpoints": {
                    "docker": {
                        "Host": "unix:///run/user/1001/docker.sock",
                        "SkipTLSVerify": False,
                    }
                },
                "Name": "rootless",
            }
        ]

        self.assertEqual(
            proof.rootless_socket_from_context(context, remote_uid="1001"),
            "/run/user/1001/docker.sock",
        )
        proof.assert_rootless_security_options(
            ["name=seccomp,profile=builtin", "name=rootless", "name=cgroupns"]
        )
        for invalid in (
            [],
            [{**context[0], "Name": "default"}],
            [
                {
                    **context[0],
                    "Endpoints": {
                        "docker": {
                            "Host": "unix:///var/run/docker.sock",
                            "SkipTLSVerify": False,
                        }
                    },
                }
            ],
            [
                {
                    **context[0],
                    "Endpoints": {
                        "docker": {
                            "Host": "unix:///run/user/1002/docker.sock",
                            "SkipTLSVerify": False,
                        }
                    },
                }
            ],
        ):
            with self.subTest(invalid=invalid), self.assertRaises(proof.ProofError):
                proof.rootless_socket_from_context(invalid, remote_uid="1001")
        for invalid_options in (
            [],
            ["name=seccomp"],
            ["name=rootless", False],
            "name=rootless",
        ):
            with (
                self.subTest(invalid_options=invalid_options),
                self.assertRaises(proof.ProofError),
            ):
                proof.assert_rootless_security_options(invalid_options)

    def test_rootless_socket_group_is_read_inside_the_engine_namespace(self) -> None:
        proof = load_proof_module()

        class RecordingAdmin:
            def __init__(self, stdout: bytes) -> None:
                self.stdout = stdout
                self.calls: list[list[str]] = []

            def run(self, arguments):
                self.calls.append(list(arguments))
                return proof.BoundedCommandResult(0, self.stdout, b"")

        admin = RecordingAdmin(b"988\n")
        observed = proof.rootless_socket_group(
            admin,
            image="magic-glass-box/remote-runner:m19b-rootless",
            socket_source="/run/user/1003/docker.sock",
        )

        self.assertEqual(observed, 988)
        self.assertEqual(
            admin.calls,
            [
                [
                    "/usr/bin/docker",
                    "run",
                    "--rm",
                    "--user",
                    "0:0",
                    "--network",
                    "none",
                    "--read-only",
                    "--cap-drop",
                    "ALL",
                    "--security-opt",
                    "no-new-privileges",
                    "--pids-limit",
                    "16",
                    "--memory",
                    "67108864",
                    "--entrypoint",
                    "/usr/bin/stat",
                    "--mount",
                    "type=bind,src=/run/user/1003/docker.sock,"
                    "dst=/var/run/docker.sock,readonly",
                    "magic-glass-box/remote-runner:m19b-rootless",
                    "--format=%g",
                    "/var/run/docker.sock",
                ]
            ],
        )
        for invalid in (b"-1\n", b"group\n", b"2147483648\n", b"0\nextra\n"):
            with self.subTest(invalid=invalid), self.assertRaises(proof.ProofError):
                proof.rootless_socket_group(
                    RecordingAdmin(invalid),
                    image="magic-glass-box/remote-runner:m19b-rootless",
                    socket_source="/run/user/1003/docker.sock",
                )

    def test_remote_admin_can_pin_only_the_rootless_docker_context(self) -> None:
        proof = load_proof_module()
        admin = proof.RemoteAdmin(
            ssh_binary=Path("/usr/bin/ssh"),
            alias="forge",
            runner=proof.BoundedCommandRunner(),
            home=Path("/private/home"),
            docker_context="rootless",
        )

        self.assertEqual(
            admin.command(["/usr/bin/docker", "image", "inspect", "exact"])[-1],
            "/usr/bin/docker --context rootless image inspect exact",
        )
        self.assertEqual(admin.command(["/usr/bin/id", "-u"])[-1], "/usr/bin/id -u")
        rootful = proof.RemoteAdmin(
            ssh_binary=Path("/usr/bin/ssh"),
            alias="forge",
            runner=proof.BoundedCommandRunner(),
            home=Path("/private/home"),
            docker_context="default",
        )
        self.assertEqual(
            rootful.command(["/usr/bin/docker", "info"])[-1],
            "/usr/bin/docker --context default info",
        )
        isolated = proof.RemoteAdmin(
            ssh_binary=Path("/usr/bin/ssh"),
            alias="forge",
            runner=proof.BoundedCommandRunner(),
            home=Path("/private/home"),
            docker_context="rootless",
            remote_account=proof.RunnerAccount(
                handle="mgb-runner",
                uid=1002,
                gid=1002,
                home="/home/mgb-runner",
            ),
        )
        self.assertEqual(
            isolated.command(["/usr/bin/docker", "info"])[-1],
            "/usr/bin/sudo -n -u mgb-runner -H -- /usr/bin/env "
            "XDG_RUNTIME_DIR=/run/user/1002 "
            "/usr/bin/docker --context rootless info",
        )
        with self.assertRaises(proof.ProofError):
            proof.RemoteAdmin(
                ssh_binary=Path("/usr/bin/ssh"),
                alias="forge",
                runner=proof.BoundedCommandRunner(),
                home=Path("/private/home"),
                docker_context="default;touch",
            )

    def test_resolved_ssh_target_is_exact_and_discards_admin_proxy(self) -> None:
        proof = load_proof_module()
        raw = b"user mike\nhostname 192.0.2.10\nport 2222\ncanonicalizehostname false\n"

        self.assertEqual(
            proof.parse_ssh_configuration(raw),
            proof.SSHTarget(hostname="192.0.2.10", user="mike", port=2222),
        )
        self.assertEqual(
            proof.parse_ssh_configuration(
                raw + b"proxycommand /trusted/forge-wake %h %p\n"
            ),
            proof.SSHTarget(hostname="192.0.2.10", user="mike", port=2222),
        )

        for invalid in (
            raw + b"hostname 192.0.2.11\n",
            b"user mike\nhostname host\nport 0\n",
            b"user root\nhostname host\nport 22\n",
            b"user root\nhostname host;touch /tmp/x\nport 22\n",
        ):
            with self.subTest(invalid=invalid), self.assertRaises(proof.ProofError):
                proof.parse_ssh_configuration(invalid)

    def test_forced_key_entry_is_restricted_expiring_and_literal(self) -> None:
        proof = load_proof_module()
        public_key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITest proof@example"
        command = (
            "/usr/bin/docker --context default exec -i --user 65532:65532 "
            + "9" * 64
            + " /usr/local/bin/magic-glass-box-remote-runner invoke "
            "--config /etc/magic-glass-box/remote-runner.json"
        )

        self.assertEqual(
            proof.forced_key_entry(
                public_key,
                forced_command=command,
                marker="mgb-m19b3-proof-12345678",
                expiry="20261115060000Z",
            ),
            'restrict,expiry-time="20261115060000Z",command="'
            + command
            + '" ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITest '
            "mgb-m19b3-proof-12345678\n",
        )
        rootless_command = (
            "/usr/bin/docker --context rootless exec -i --user 65532:65532 "
            + "9" * 64
            + " /usr/local/bin/magic-glass-box-remote-runner invoke "
            "--config /etc/magic-glass-box/remote-runner.json"
        )
        self.assertIn(
            f'command="{rootless_command}"',
            proof.forced_key_entry(
                public_key,
                forced_command=rootless_command,
                marker="mgb-m19b3-proof-12345678",
                expiry="20261115060000Z",
            ),
        )

        for invalid_command in (command + '"', command + "\n/bin/sh"):
            with (
                self.subTest(command=invalid_command),
                self.assertRaises(proof.ProofError),
            ):
                proof.forced_key_entry(
                    public_key,
                    forced_command=invalid_command,
                    marker="mgb-m19b3-proof-12345678",
                    expiry="20261115060000Z",
                )

    def test_dedicated_client_uses_only_the_ephemeral_identity_and_known_host(
        self,
    ) -> None:
        proof = load_proof_module()

        observed = proof.dedicated_ssh_command(
            ssh_binary=Path("/usr/bin/ssh"),
            target=proof.SSHTarget(hostname="192.0.2.10", user="mike", port=2222),
            identity_file=Path("/private/proof/id_ed25519"),
            known_hosts_file=Path("/private/proof/known_hosts"),
            caller_command="touch /tmp/mgb-original-command-must-not-run",
        )

        self.assertEqual(
            observed,
            [
                "/usr/bin/ssh",
                "-F",
                "/dev/null",
                "-T",
                "-o",
                "BatchMode=yes",
                "-o",
                "IdentitiesOnly=yes",
                "-o",
                "StrictHostKeyChecking=yes",
                "-o",
                "PasswordAuthentication=no",
                "-o",
                "KbdInteractiveAuthentication=no",
                "-o",
                "ClearAllForwardings=yes",
                "-o",
                "ForwardAgent=no",
                "-o",
                "RequestTTY=no",
                "-o",
                "PermitLocalCommand=no",
                "-o",
                "LogLevel=ERROR",
                "-o",
                "ConnectionAttempts=1",
                "-o",
                "ConnectTimeout=30",
                "-o",
                "ServerAliveInterval=15",
                "-o",
                "ServerAliveCountMax=2",
                "-o",
                "HostKeyAlgorithms=ssh-ed25519",
                "-o",
                'UserKnownHostsFile="/private/proof/known_hosts"',
                "-o",
                'GlobalKnownHostsFile="/dev/null"',
                "-i",
                "/private/proof/id_ed25519",
                "-p",
                "2222",
                "mike@192.0.2.10",
                "touch /tmp/mgb-original-command-must-not-run",
            ],
        )

    def test_appliance_config_and_probe_are_bounded_declared_authority(self) -> None:
        proof = load_proof_module()
        image_id = "sha256:" + "6" * 64
        state_identity = "7" * 64

        config = json.loads(
            proof.appliance_config(
                controller_image_id=image_id,
                state_identity=state_identity,
                socket_group=992,
                state_directory="/srv/mgb/proof-12345678",
            )
        )

        self.assertEqual(config["schema_version"], 2)
        self.assertEqual(
            config["deployment"],
            {
                "accept_host_authority": True,
                "controller_cpu_millis": 2000,
                "controller_image_id": image_id,
                "controller_memory_bytes": 536870912,
                "controller_pids_limit": 128,
                "engine_mode": "host_authority",
                "protocol_version": 1,
                "state_identity": state_identity,
            },
        )
        self.assertEqual(config["repositories"], ["proof/appliance"])
        self.assertEqual(config["state_directory"], "/srv/mgb/proof-12345678")
        self.assertNotIn("socket_group", config)

        rootless_config = json.loads(
            proof.appliance_config(
                controller_image_id=image_id,
                state_identity=state_identity,
                socket_group=0,
                state_directory="/srv/mgb/proof-12345678",
                engine_mode="rootless",
            )
        )
        self.assertEqual(rootless_config["deployment"]["engine_mode"], "rootless")
        self.assertIs(rootless_config["deployment"]["accept_host_authority"], False)

        runner_identity = {
            "recipes": [
                {
                    "image_id": "sha256:" + "5" * 64,
                    "recipe_id": "quality",
                    "recipe_sha256": "4" * 64,
                }
            ],
            "repositories": ["proof/appliance"],
        }
        request = json.loads(
            proof.forced_probe_request(
                runner_identity,
                deadline="2026-11-15T06:00:00.000000+00:00",
            )
        )

        self.assertEqual(request["action"], "inspect")
        self.assertIsNone(request["candidate_archive"])
        self.assertEqual(request["deadline"], "2026-11-15T06:00:00.000000+00:00")
        self.assertEqual(request["execution_id"], "rex_" + "9" * 32)
        self.assertEqual(request["job"]["repository"], "proof/appliance")
        self.assertEqual(request["job"]["recipe_sha256"], "4" * 64)
        self.assertEqual(request["job"]["image_id"], "sha256:" + "5" * 64)

        for invalid in (
            {},
            {**runner_identity, "recipes": []},
            {
                **runner_identity,
                "recipes": [
                    {
                        **runner_identity["recipes"][0],
                        "recipe_sha256": "bad",
                    }
                ],
            },
        ):
            with self.subTest(invalid=invalid), self.assertRaises(proof.ProofError):
                proof.forced_probe_request(
                    invalid,
                    deadline="2026-11-15T06:00:00.000000+00:00",
                )

    def test_remote_names_commands_and_key_cleanup_are_exactly_scoped(self) -> None:
        proof = load_proof_module()
        names = proof.remote_names("proof-12345678")
        self.assertEqual(names.container, "mgb-m19b3-proof-12345678")
        self.assertEqual(names.config_volume, names.container + "-config")
        self.assertEqual(names.state_directory_leaf, names.container + "-state")
        with self.assertRaises(proof.ProofError):
            proof.remote_names("../../escape")

        command = proof._create_controller_arguments(
            names=names,
            image="magic-glass-box/remote-runner:m19b-dev",
            socket_group=992,
            state_directory="/srv/mgb/proof-12345678",
        )
        self.assertEqual(
            command[:4], ["/usr/bin/docker", "create", "--name", names.container]
        )
        self.assertEqual(command[command.index("--group-add") + 1], "992")
        self.assertIn(
            "type=bind,src=/var/run/docker.sock,dst=/var/run/docker.sock",
            command,
        )
        self.assertIn(
            "type=bind,src=/srv/mgb/proof-12345678,dst=/srv/mgb/proof-12345678",
            command,
        )
        self.assertNotIn("exec", command)

        rootless = proof._create_controller_arguments(
            names=names,
            image="magic-glass-box/remote-runner:m19b-dev",
            socket_group=0,
            socket_source="/run/user/1001/docker.sock",
            state_directory="/srv/mgb/proof-12345678",
        )
        self.assertEqual(rootless[rootless.index("--group-add") + 1], "0")
        self.assertIn(
            "type=bind,src=/run/user/1001/docker.sock,dst=/var/run/docker.sock",
            rootless,
        )

        class RecordingAdmin:
            def __init__(self) -> None:
                self.calls: list[tuple[list[str], dict[str, object]]] = []

            def run(self, arguments, **kwargs):
                self.calls.append((list(arguments), kwargs))
                return None

        admin = RecordingAdmin()
        proof._install_key(admin, names, b"restricted key\n")
        proof._remove_key(admin, names)
        self.assertEqual(len(admin.calls), 2)
        install_script = admin.calls[0][0][-1]
        remove_script = admin.calls[1][0][-1]
        self.assertIn(names.backup, install_script)
        self.assertIn("test ! -e", install_script)
        self.assertEqual(admin.calls[0][1]["input_bytes"], b"restricted key\n")
        self.assertIn(names.marker, remove_script)
        self.assertIn("count", remove_script)
        self.assertIn("cmp -s", remove_script)


if __name__ == "__main__":
    unittest.main()
