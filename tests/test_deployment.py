"""Deployment storage-path regression tests using disposable command shims."""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
BASH = shutil.which("bash")


class DeployStorageTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="subs-deploy-test-")
        self.root = Path(self.tmp.name)
        self.install = self.root / "install"
        self.install.mkdir()
        (self.install / ".git").mkdir()
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.calls = self.root / "calls.log"
        self.paths = self.root / "read-write-paths.log"
        self.unit = self.root / "service.unit"
        self._shim("git", "exit 0\n")
        self._shim("python3", """if [ \"$1\" = -m ] && [ \"$2\" = venv ]; then
    mkdir -p \"$3/bin\"
    printf '#!/bin/sh\\nexit 0\\n' > \"$3/bin/pip\"
    chmod +x \"$3/bin/pip\"
fi
exit 0
""")
        self._shim("id", "exit 0\n")
        self._shim("useradd", "exit 0\n")
        self._shim("chmod", "exit 0\n")
        self._shim("chown", "printf '%s\\n' \"$*\" >> \"$DEPLOY_TEST_CALLS\"\nexit 0\n")
        self._shim("runuser", "for arg do last=\"$arg\"; done; test -w \"$last\"\n")
        self._shim("install", """if [ \"$1\" = -d ]; then
    for arg do dest=\"$arg\"; done
    mkdir -p \"$dest\"
    exit 0
fi
cp \"$3\" \"$DEPLOY_TEST_UNIT\"
printf 'service-install %s\\n' \"$*\" >> \"$DEPLOY_TEST_CALLS\"
""")
        self._shim("sed", """for arg do
    case \"$arg\" in *ReadWritePaths=*) printf '%s\\n' \"$arg\" >> \"$DEPLOY_TEST_PATHS\";; esac
done
exit 0
""")
        self._shim("systemctl", "printf 'systemctl %s\\n' \"$*\" >> \"$DEPLOY_TEST_CALLS\"\nexit 0\n")
        self._shim("curl", "exit 0\n")
        self._shim("sleep", "exit 0\n")
        self._env(
            f"BOT_TOKEN=test\nDATA_DIR={self.install}/data\nDB_PATH={self.install}/data/subs.db\n"
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _shim(self, name: str, body: str) -> None:
        path = self.bin / name
        path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
        path.chmod(0o755)

    def _env(self, contents: str) -> None:
        (self.install / ".env").write_text(contents, encoding="utf-8")

    def _deploy(self) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env.update(
            INSTALL_DIR=str(self.install),
            PATH=str(self.bin) + os.pathsep + env.get("PATH", ""),
            DEPLOY_TEST_CALLS=str(self.calls),
            DEPLOY_TEST_PATHS=str(self.paths),
            DEPLOY_TEST_UNIT=str(self.unit),
        )
        return subprocess.run(
            [BASH, str(ROOT / "deploy.sh")],
            cwd=ROOT,
            env=env,
            text=True,
            capture_output=True,
            timeout=20,
            check=False,
        )

    def test_deploy_script_has_db_parent_and_read_write_path_logic(self) -> None:
        script = (ROOT / "deploy.sh").read_text(encoding="utf-8")
        self.assertIn('DB_PATH_VALUE=', script)
        self.assertIn('DB_PARENT_VALUE=', script)
        self.assertIn('ReadWritePaths=${DATA_DIR_VALUE} ${DB_PARENT_VALUE}', script)
        self.assertIn('external DB_PATH parent must exist and be writable', script)
        self.assertNotIn('chown -R', script)

    def test_external_db_parent_is_documented_for_systemd(self) -> None:
        service = (ROOT / "subs-bot.service").read_text(encoding="utf-8")
        self.assertIn('ReadWritePaths=/opt/subs-bot/data', service)
        self.assertIn('deploy.sh appends the external DB directory', service)

    def test_unsafe_data_dir_is_rejected_before_ownership_changes(self) -> None:
        script = (ROOT / "deploy.sh").read_text(encoding="utf-8")
        self.assertIn('DATA_DIR must be the dedicated', script)
        self.assertIn('case "${DATA_DIR_VALUE}" in', script)
        self.assertIn('"${INSTALL_DIR}/data"|"${INSTALL_DIR}/data/"*)', script)
        self.assertIn('case "${DB_PATH_VALUE}" in', script)
        self.assertIn('Never recursively chown configurable paths', script)

    def test_data_dir_guard_precedes_install_and_no_recursive_chown(self) -> None:
        script = (ROOT / "deploy.sh").read_text(encoding="utf-8")
        self.assertNotIn("chown -R", script)
        guard = script.index('case "${DATA_DIR_VALUE}" in')
        install = script.index('install -d -m 700 -o subs-bot -g subs-bot "${DATA_DIR_VALUE}"')
        self.assertLess(guard, install)
        self.assertIn('chown root:subs-bot "${INSTALL_DIR}/.env"', script)
        self.assertIn('chown subs-bot:subs-bot "${DB_PATH_VALUE}"', script)


if __name__ == "__main__":
    unittest.main()
