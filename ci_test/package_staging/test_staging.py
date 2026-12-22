"""Run only in a disposable Linux container: installs synthetic packages."""

import functools
import hashlib
import http.server
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock


SOURCE = Path(__file__).resolve().parents[2]
STAGING = Path("/tmp/uams")
SAFE_MARKER = Path("/root/uams-safe-package")
ATTACKER_MARKER = Path("/root/uams-attacker-package")


def run(*args, **kwargs):
    return subprocess.run(args, text=True, capture_output=True, **kwargs)


class PackageStagingTests(unittest.TestCase):
    kind = "rpm" if shutil.which("rpmbuild") else "deb"

    @classmethod
    def build_package(cls, version, marker):
        package = cls.root / version
        package.mkdir(exist_ok=True)
        service = cls.root / "uams-test-init"
        service.write_text(
            "#!/bin/sh\n### BEGIN INIT INFO\n# Provides: uamsclient\n"
            "# Required-Start:\n# Required-Stop:\n# Default-Start: 2 3 4 5\n"
            "# Default-Stop: 0 1 6\n# Short-Description: inert test fixture\n"
            "### END INIT INFO\nexit 0\n"
        )
        service.chmod(0o755)
        output = cls.root / f"{version}.{cls.kind}"
        if cls.kind == "deb":
            control = package / "DEBIAN"
            control.mkdir(exist_ok=True)
            (control / "control").write_text(
                f"Package: uamsclient\nVersion: {version}\nArchitecture: all\n"
                "Maintainer: Test <test@example.invalid>\nDescription: inert staging fixture\n"
            )
            (control / "postinst").write_text(f"#!/bin/sh\ntouch {marker}\n")
            (control / "postinst").chmod(0o755)
            destination = package / "etc/init.d/uamsclient"
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(service, destination)
            result = run("dpkg-deb", "--build", str(package), str(output))
        else:
            spec = package / "uamsclient.spec"
            spec.write_text(
                f"Name: uamsclient\nVersion: {version}\nRelease: 1\n"
                "Summary: inert staging fixture\nLicense: MIT\nBuildArch: noarch\n"
                "%description\nInert staging fixture\n%install\n"
                f"mkdir -p %{{buildroot}}/etc/init.d\ncp {service} %{{buildroot}}/etc/init.d/uamsclient\n"
                "%files\n/etc/init.d/uamsclient\n%post\n"
                f"touch {marker}\n"
            )
            result = run(
                "rpmbuild", "-bb", "--define", f"_topdir {package}/build", str(spec)
            )
            if result.returncode == 0:
                shutil.copy(next((package / "build/RPMS/noarch").glob("*.rpm")), output)
        assert result.returncode == 0, result.stderr
        return output

    @classmethod
    def setUpClass(cls):
        if os.getuid() != 0 or not Path("/.dockerenv").exists():
            raise RuntimeError("Use the disposable test container, not a real host")
        cls.root = Path(tempfile.mkdtemp(prefix="uams-staging-tests-"))
        cls.root.chmod(0o755)
        shutil.copy(
            Path(__file__).with_name("watch_staging.py"), cls.root / "watch_staging.py"
        )
        cls.web = cls.root / "web"
        cls.web.mkdir()
        for version, marker in [("999.1", SAFE_MARKER), ("999.2", ATTACKER_MARKER)]:
            cls.build_package(version, marker)
        cls.safe = (cls.root / f"999.1.{cls.kind}").read_bytes()
        cls.digest = hashlib.sha256(cls.safe).hexdigest()
        (cls.web / f"uamsclient.{cls.kind}").write_bytes(cls.safe)
        (cls.web / f"uamsclient.{cls.kind}.sha256").write_text(cls.digest)
        (cls.web / "metadata.yml").write_text("version: 999.1\n")
        handler = functools.partial(
            http.server.SimpleHTTPRequestHandler, directory=str(cls.web)
        )
        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.url = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()
        shutil.rmtree(cls.root)

    def setUp(self):
        if self.kind == "deb":
            run("dpkg", "--purge", "uamsclient")
        else:
            run("rpm", "-e", "uamsclient")
        self.remove_staging()
        SAFE_MARKER.unlink(missing_ok=True)
        ATTACKER_MARKER.unlink(missing_ok=True)
        (self.web / f"uamsclient.{self.kind}").write_bytes(self.safe)
        (self.web / f"uamsclient.{self.kind}.sha256").write_text(self.digest)

    def tearDown(self):
        self.remove_staging()

    @staticmethod
    def remove_staging():
        if STAGING.is_symlink():
            STAGING.unlink()
        elif STAGING.exists():
            shutil.rmtree(STAGING)

    def plant(self, parent_owner=1002, child_owner=1002):
        STAGING.mkdir(mode=0o755)
        child = STAGING / f"uamsclient.{self.kind}"
        shutil.copy(self.root / f"999.2.{self.kind}", child)
        os.chown(STAGING, parent_owner, parent_owner)
        os.chown(child, child_owner, child_owner)
        # Use a distinct UID to advance the planted file's timestamp.
        if child_owner == 1002:
            result = run(
                sys.executable,
                "-c",
                f"import os; os.utime('/tmp/uams/uamsclient.{self.kind}', (4102444800, 4102444800))",
                user=1002,
                group=1002,
            )
            self.assertEqual(result.returncode, 0, result.stderr)

    def apply(self, env=None, pre_tasks=None, **variables):
        playbook = self.root / "playbook.json"
        playbook.write_text(
            json.dumps(
                [
                    {
                        "name": "Exercise the full role with inert packages",
                        "hosts": "localhost",
                        "connection": "local",
                        "environment": {
                            "UAMS_ACCESS_TOKEN": "synthetic-only",
                            "SWO_URL": "example.invalid",
                            "UAMS_METADATA": "",
                        },
                        "vars": {
                            "ansible_python_interpreter": "/usr/bin/python3",
                            "install_pkg_url": self.url,
                            **variables,
                        },
                        # The fixture uses SysV even when the container's PID 1 is not an init system.
                        "module_defaults": {"ansible.builtin.service": {"use": "sysvinit"}},
                        "pre_tasks": pre_tasks or [],
                        "roles": [str(SOURCE)],
                    }
                ]
            )
        )
        result = run("ansible-playbook", "-i", "localhost,", str(playbook), env=env)
        self.assertFalse(ATTACKER_MARKER.exists(), result.stdout + result.stderr)
        return result

    def assert_success(self, result):
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(SAFE_MARKER.exists(), result.stdout)

    def assert_rejected(self, result):
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertFalse(SAFE_MARKER.exists(), result.stdout)

    def test_future_mtime_package_in_attacker_owned_directory_is_not_installed(self):
        self.plant()
        self.assert_rejected(self.apply())
        self.assertEqual(STAGING.stat().st_uid, 1002)

    def test_root_owned_parent_does_not_trust_attacker_owned_child(self):
        self.plant(parent_owner=0)
        self.assert_success(self.apply())

    def test_root_owned_child_does_not_make_attacker_owned_parent_safe(self):
        self.plant(child_owner=0)
        self.assert_rejected(self.apply())
        self.assertEqual(STAGING.stat().st_uid, 1002)

    def test_parent_symlink_does_not_change_root_permissions(self):
        mode = Path("/root").stat().st_mode
        STAGING.symlink_to("/root")
        self.assert_rejected(self.apply())
        self.assertEqual(Path("/root").stat().st_mode, mode)

    def test_child_symlink_is_not_consumed_or_modified(self):
        STAGING.mkdir()
        target = self.root / f"999.2.{self.kind}"
        before = target.read_bytes()
        (STAGING / f"uamsclient.{self.kind}").symlink_to(target)
        self.assert_success(self.apply())
        self.assertEqual(target.read_bytes(), before)

    def test_custom_staging_location(self):
        custom = self.root / "custom"
        self.assert_success(self.apply(uams_local_pkg_path=str(custom)))
        self.assertEqual(list(custom.iterdir()), [])

    def test_missing_staging_ancestor_reports_path(self):
        missing = self.root / "missing"
        result = self.apply(uams_local_pkg_path=str(missing / "staging"))
        self.assert_rejected(result)
        self.assertIn(f"Unsafe staging path {missing}.", result.stdout)
        self.assertFalse(missing.exists())

    def test_root_owned_directory_under_attacker_owned_ancestor_is_rejected(self):
        parent = self.root / "attacker-parent"
        parent.mkdir()
        os.chown(parent, 1002, 1002)
        custom = parent / "root-owned"
        custom.mkdir()
        self.assert_rejected(self.apply(uams_local_pkg_path=str(custom)))

    def test_world_writable_nonsticky_staging_is_rejected(self):
        STAGING.mkdir()
        STAGING.chmod(0o777)
        self.assert_rejected(self.apply())
        self.assertEqual(STAGING.stat().st_mode & 0o7777, 0o777)

    def test_installation_failure_cleans_private_staging(self):
        invalid_package = b"not a Debian package"
        (self.web / f"uamsclient.{self.kind}").write_bytes(invalid_package)
        (self.web / f"uamsclient.{self.kind}.sha256").write_text(
            hashlib.sha256(invalid_package).hexdigest()
        )
        result = self.apply()
        self.assert_rejected(result)
        self.assertIn(
            f"Install UAMS Client package (with {'APT' if self.kind == 'deb' else 'DNF'})",
            result.stdout,
        )
        self.assertEqual(list(STAGING.iterdir()), [])

    def test_newer_published_version_triggers_a_real_upgrade(self):
        self.assert_success(self.apply())
        SAFE_MARKER.unlink()
        package = self.build_package("999.3", SAFE_MARKER)
        shutil.copy(package, self.web / f"uamsclient.{self.kind}")
        (self.web / f"uamsclient.{self.kind}.sha256").write_text(
            hashlib.sha256(package.read_bytes()).hexdigest()
        )
        (self.web / "metadata.yml").write_text("version: 999.3\n")
        try:
            self.assert_success(self.apply())
            if self.kind == "deb":
                version = run("dpkg-query", "-W", "-f=${Version}", "uamsclient").stdout
            else:
                version = run(
                    "rpm", "-q", "--queryformat", "%{VERSION}", "uamsclient"
                ).stdout
            self.assertEqual(version, "999.3")
            self.assertEqual(list(STAGING.iterdir()), [])
        finally:
            (self.web / "metadata.yml").write_text("version: 999.1\n")

    def test_digest_only_checksum_installs_package(self):
        self.assert_success(self.apply())

    def test_container_pause_service_manager_uses_fixture(self):
        self.assert_success(
            self.apply(
                pre_tasks=[
                    {
                        "ansible.builtin.set_fact": {
                            "ansible_facts": "{{ ansible_facts | combine({'service_mgr': 'pause'}) }}"
                        }
                    }
                ]
            )
        )

    def test_checksum_mismatch_prevents_installation(self):
        (self.web / f"uamsclient.{self.kind}.sha256").write_text("0" * 64)
        result = self.apply()
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertFalse(SAFE_MARKER.exists())
        self.assertEqual(list(STAGING.iterdir()), [])

    def test_checksum_file_with_package_name(self):
        (self.web / f"uamsclient.{self.kind}.sha256").write_text(
            f"{self.digest}  uamsclient.{self.kind}\n"
        )
        self.assert_success(self.apply())

    def test_missing_checksum_prevents_installation(self):
        (self.web / f"uamsclient.{self.kind}.sha256").unlink()
        result = self.apply()
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertFalse(SAFE_MARKER.exists())
        self.assertEqual(list(STAGING.iterdir()), [])

    def test_first_install_repeat_and_upgrade_clean_staging(self):
        self.assert_success(self.apply())
        self.assertEqual(list(STAGING.iterdir()), [])
        self.assert_success(self.apply())
        self.assertEqual(list(STAGING.iterdir()), [])
        self.assert_success(self.apply(install_new_version=True))
        self.assertEqual(list(STAGING.iterdir()), [])

    def test_retained_package_is_private_and_cannot_be_replaced_by_another_uid(self):
        self.assert_success(self.apply(uams_remove_installer=False))
        packages = list(STAGING.glob(f"*/uamsclient.{self.kind}"))
        self.assertEqual(len(packages), 1)
        package = packages[0]
        self.assertEqual(package.parent.stat().st_uid, 0)
        self.assertEqual(package.parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual(package.stat().st_uid, 0)
        self.assertEqual(hashlib.sha256(package.read_bytes()).hexdigest(), self.digest)
        attacker_files = self.root / "attacker-files"
        attacker_files.mkdir(mode=0o700)
        os.chown(attacker_files, 1002, 1002)
        replacement = attacker_files / f"replacement.{self.kind}"
        shutil.copy(self.root / f"999.2.{self.kind}", replacement)
        os.chown(replacement, 1002, 1002)
        renamed = attacker_files / f"renamed.{self.kind}"
        control = run(
            sys.executable,
            "-c",
            "import os,sys; os.replace(sys.argv[1], sys.argv[2])",
            str(replacement),
            str(renamed),
            user=1002,
            group=1002,
        )
        self.assertEqual(control.returncode, 0, control.stderr)
        result = run(
            sys.executable,
            "-c",
            "import os,sys; os.replace(sys.argv[1], sys.argv[2])",
            str(renamed),
            str(package),
            user=1002,
            group=1002,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(hashlib.sha256(package.read_bytes()).hexdigest(), self.digest)

    def test_unpaused_attacker_cannot_replace_download_before_install(self):
        STAGING.mkdir(mode=0o755)
        STAGING.chmod(0o755)
        attacker_files = self.root / "watcher"
        attacker_files.mkdir(mode=0o700)
        os.chown(attacker_files, 1002, 1002)
        source = attacker_files / f"uamsclient.{self.kind}"
        shutil.copy(self.root / f"999.2.{self.kind}", source)
        os.chown(source, 1002, 1002)
        output = attacker_files / "attempt.json"
        watcher = subprocess.Popen(
            [
                sys.executable,
                str(self.root / "watch_staging.py"),
                str(self.root),
                str(source),
                str(output),
                source.name,
            ],
            user=1002,
            group=1002,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            deadline = time.monotonic() + 10
            while not output.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(output.exists(), "attacker watcher did not start")
            control = run(
                "python3",
                "-c",
                "import os,sys; os.replace(sys.argv[1], sys.argv[2])",
                str(source),
                str(attacker_files / "control"),
                user=1002,
                group=1002,
            )
            self.assertEqual(control.returncode, 0, control.stderr)
            os.rename(attacker_files / "control", source)
            env = os.environ.copy()
            env.update(
                {
                    "ANSIBLE_CALLBACK_PLUGINS": str(
                        Path(__file__).parent / "callback_plugins"
                    ),
                    "ANSIBLE_CALLBACKS_ENABLED": "staging_trace",
                    "UAMS_TEST_TRACE_DIR": str(self.root),
                    "UAMS_TEST_INSTALL_TASK": f"Install UAMS Client package (with {'APT' if self.kind == 'deb' else 'DNF'})",
                }
            )
            self.assert_success(self.apply(env=env))
            stdout, stderr = watcher.communicate(timeout=10)
            self.assertEqual(watcher.returncode, 0, stdout + stderr)
            attempt = json.loads(output.read_text())
            self.assertIn(attempt.get("errno"), (1, 13))
            self.assertLess(
                int((self.root / "download_complete").read_text()), attempt["time"]
            )
            self.assertLess(
                attempt["time"], int((self.root / "install_started").read_text())
            )
            self.assertEqual(list(STAGING.iterdir()), [])
        finally:
            if watcher.poll() is None:
                watcher.terminate()
                watcher.communicate()

    def test_trace_keeps_the_first_install_task_start(self):
        trace = Path(tempfile.mkdtemp(dir=self.root))
        spec = importlib.util.spec_from_file_location(
            "staging_trace", Path(__file__).parent / "callback_plugins/staging_trace.py"
        )
        plugin = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(plugin)

        class Task:
            def get_name(self):
                return "Install UAMS Client package (with APT)"

        with mock.patch.dict(
            os.environ,
            {
                "UAMS_TEST_TRACE_DIR": str(trace),
                "UAMS_TEST_INSTALL_TASK": "Install UAMS Client package (with APT)",
            },
        ):
            callback = plugin.CallbackModule()
            callback.v2_playbook_on_task_start(Task(), False)
            first = (trace / "install_started").read_text()
            time.sleep(0.001)
            callback.v2_playbook_on_task_start(Task(), False)
            self.assertEqual((trace / "install_started").read_text(), first)


if __name__ == "__main__":
    unittest.main(verbosity=2)
