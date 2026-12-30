"""Check DBO permissions and cleanup in a disposable Linux container."""

import json
import os
import subprocess
import tempfile
import unittest
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from zipfile import ZipFile

ROLE = Path(__file__).resolve().parents[1]
INSTALLER = """\
#!/usr/bin/env python3
import os
from pathlib import Path
import stat
import sys

params, inputs, output = [Path(arg.split('=', 1)[1]) for arg in sys.argv[1:]]
assert params.parent == inputs.parent == output.parent
assert stat.S_IMODE(inputs.parent.stat().st_mode) == 0o700
assert all(stat.S_IMODE(path.stat().st_mode) == 0o600 for path in (params, inputs))
with open(os.environ['DBO_TEST_RUNS'], 'a') as runs:
    print(inputs.parent, file=runs)
if os.environ['DBO_TEST_FAIL'] == '1':
    sys.exit('fixture installer failure')
output.write_text('{"e-test-instance": {}}')
"""


class FixtureHandler(SimpleHTTPRequestHandler):
    def guess_type(self, path):
        if Path(path).name == "plugins":
            return "application/json"
        return super().guess_type(path)


class DboStagingTest(unittest.TestCase):
    def test_private_staging_is_removed_after_success_and_failure(self):
        if os.getuid() != 0 or not Path("/.dockerenv").exists():
            self.fail("Run in a disposable Linux container as root")

        with tempfile.TemporaryDirectory(prefix="uams-dbo-test-") as directory:
            root = Path(directory)
            staging = root / "custom staging"
            runs = root / "runs"
            installer = root / "dbo-headless-installer"
            installer.write_text(INSTALLER)
            installer.chmod(0o755)
            with ZipFile(root / "installer.zip", "w") as archive:
                archive.write(installer, "bin/linux-amd64/dbo-headless-installer")

            plugins = {"test-instance": {"status_code": "STATUS_CODE_OK"}}
            (root / "info").mkdir()
            (root / "info" / "plugins").write_text(
                json.dumps({"dbo-pgsql-metrics": plugins})
            )

            agent_id = Path("/opt/solarwinds/uamsclient/var/uamsclientid")
            agent_id.parent.mkdir(parents=True, exist_ok=True)
            with agent_id.open("x") as fixture:
                fixture.write("test-agent-id")
            self.addCleanup(agent_id.unlink)

            database = {
                "databaseType": "pgsql",
                "name": "Test database",
                "host": "localhost",
                "port": "5432",
                "user": "test-user",
                "password": "test-password",
            }
            play = {
                "hosts": "localhost",
                "connection": "local",
                "roles": [str(ROLE)],
                "vars": {
                    "uams_local_pkg_path": str(staging),
                    "uams_remove_installer": False,
                    "dbo_headless_installer_url": "http://127.0.0.1:2113/installer.zip",
                    "api_access_token": "test-api-token",
                    "dbo_plugins": [database],
                },
            }
            playbook = root / "test-dbo.json"
            playbook.write_text(json.dumps([play]))
            command = ["ansible-playbook", "-i", "localhost,", str(playbook)]
            command += ["--tags", "dbo", "--diff"]
            env = {
                **os.environ,
                "UAMS_ACCESS_TOKEN": "test-agent-token",
                "SWO_URL": "example.invalid",
                "DBO_TEST_RUNS": str(runs),
            }

            handler = partial(FixtureHandler, directory=root)
            with ThreadingHTTPServer(("127.0.0.1", 2113), handler) as server:
                thread = Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    for scenario in ("check", "success", "failure"):
                        with self.subTest(scenario=scenario):
                            extra_args = ["--check"] if scenario == "check" else []
                            result = subprocess.run(
                                command + extra_args,
                                env={
                                    **env,
                                    "DBO_TEST_FAIL": str(int(scenario == "failure")),
                                },
                                check=False,
                                capture_output=True,
                                text=True,
                                timeout=90,
                            )
                            log = result.stdout + result.stderr
                            if scenario == "failure":
                                self.assertNotEqual(result.returncode, 0, log)
                                self.assertIn("fixture installer failure", log)
                            else:
                                self.assertEqual(result.returncode, 0, log)
                            if scenario == "check":
                                self.assertFalse(staging.exists())
                                self.assertFalse(runs.exists())
                            else:
                                self.assertEqual(list(staging.iterdir()), [])
                            self.assertNotIn("test-api-token", log)
                            self.assertNotIn("test-password", log)
                finally:
                    server.shutdown()
                    thread.join()

            paths = runs.read_text().splitlines()
            self.assertEqual(len(paths), 2)
            self.assertNotEqual(*paths)
            self.assertTrue(all(Path(path).parent == staging for path in paths))


if __name__ == "__main__":
    unittest.main()
