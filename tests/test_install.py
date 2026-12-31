"""Test the installer with a local payload and an isolated destination."""

import hashlib
import os
from pathlib import Path
import shlex
import shutil
import stat
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ("install.sh", "oyasumi.sh")


def digest(name):
    return hashlib.sha256((ROOT / name).read_bytes()).hexdigest()


FLOCK_STUB = r"""#!/bin/bash
set -eu
base=$(dirname "$0")
[[ $# == 2 && $1 == -n && $2 == 8 ]] || exit 2
: <&8
echo lock >> "$base/locks"
[[ ! -f $base/busy ]]
"""

SETUP_STUB = r"""#!/bin/bash
set -eu
base=$(dirname "$0")
[[ $# == 2 && $1 == "$base/sbin/oyasumi.sh" && $2 == setup ]] || exit 2
[[ -f $1 && -x $1 && ! -L $1 ]] || exit 2
cmp -s "$base/oyasumi.sh" "$1" || exit 2
echo setup >> "$base/setups"
[[ ! -f $base/fail-setup ]]
"""


def assert_offline(test, source):
    # Reject known network tools before launching even a private installer copy.
    code = "\n".join(line for line in source.splitlines() if not line.lstrip().startswith("#"))
    test.assertNotRegex(code, r"(?i)https?://|/dev/(?:tcp|udp)/|\b(?:curl|wget|fetch|scp|sftp|ftp|rsync|nc|socket|urllib|requests)\b")


class InstallTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=ROOT / "tests")
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name).resolve()
        self.installer = self.work / "install.sh"
        self.dest = self.work / "sbin"
        self.target = self.dest / "oyasumi.sh"
        self.payload = self.work / "oyasumi.sh"
        # Never put executable DSM code in the sandbox, even if a future installer
        # bypasses the setup stub. The production digest is verified separately.
        self.payload.write_bytes(b"#!/bin/bash\nexit 126\n")
        self.setups = self.work / "setups"

        def stub(name, script):
            path = self.work / name
            path.write_text(script)
            path.chmod(0o700)
            return path

        flock = stub("lock-stub", FLOCK_STUB)
        setup = stub("setup-stub", SETUP_STUB)
        checksum = self.work / "checksum-stub"
        shasum = shutil.which("shasum")
        if shasum:
            command = shlex.quote(shasum) + " -a 256"
        else:
            sha256sum = shutil.which("sha256sum")
            self.assertIsNotNone(sha256sum, "shasum or sha256sum is required")
            command = shlex.quote(sha256sum)
        checksum.write_text(
            '#!/bin/bash\necho verify >> "$(dirname "$0")/checks"\n'
            f'exec {command} "$@"\n'
        )
        checksum.chmod(0o700)

        # Fail before execution if the production installer changes its interface.
        lines = (ROOT / "install.sh").read_text().splitlines()
        for key, original, replacement in (
            ("DEST_DIR", "/usr/local/sbin", self.dest),
            ("OWNER_UID", "0", os.getuid()),
            ("SHA256SUM", "/usr/bin/sha256sum", checksum),
            ("FLOCK", "/usr/bin/flock", flock),
            ("BASH_BIN", "/bin/bash", setup),
            ("SHA256", digest("oyasumi.sh"), hashlib.sha256(self.payload.read_bytes()).hexdigest()),
        ):
            assignment = f"{key}={original}"
            self.assertEqual(lines.count(assignment), 1, key)
            lines[lines.index(assignment)] = f"{key}={shlex.quote(str(replacement))}"
        code = "\n".join(lines) + "\n"
        self.assertNotIn("/usr/local/sbin", code)
        assert_offline(self, code)
        self.assertNotRegex(code, r"(?m)(?:^|[\s;|&(])(?:/[^\s]+/)?sudo(?:\s|$)")
        self.assertIn('"$BASH_BIN" "$dest" setup', code)
        self.assertIn('"$FLOCK" -n 8', code)
        self.installer.write_text(code)

    def install(self, success=True, installed=True, cwd=None):
        result = subprocess.run(
            ["/bin/bash", str(self.installer)],
            cwd=cwd or self.work,
            env={"PATH": "/usr/bin:/bin", "LC_ALL": "C", "TMPDIR": str(self.work)},
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=15,
        )
        self.assertEqual(result.returncode == 0, success, result.stdout)
        remaining = set(self.dest.iterdir()) if self.dest.exists() else set()
        self.assertEqual(remaining, {self.target} if installed else set(), "Unexpected staged files")

    def test_install_and_reinstall(self):
        for _ in range(2):
            self.install()
            self.assertEqual(self.target.read_bytes(), self.payload.read_bytes())
            self.assertEqual(stat.S_IMODE(self.target.stat().st_mode), 0o700)
        self.assertEqual((self.work / "checks").read_text().splitlines(), ["verify"] * 2)
        self.assertEqual(self.setups.read_text().splitlines(), ["setup"] * 2)

    def test_resolves_source_next_to_installer(self):
        elsewhere = self.work / "elsewhere"
        elsewhere.mkdir()
        (elsewhere / "oyasumi.sh").write_bytes(b"wrong file\n")
        self.install(cwd=elsewhere)
        self.assertEqual(self.target.read_bytes(), self.payload.read_bytes())

    def test_repairs_permissions_on_identical_file(self):
        self.dest.mkdir()
        shutil.copyfile(self.payload, self.target)
        self.target.chmod(0o755)
        self.install()
        self.assertEqual(self.target.read_bytes(), self.payload.read_bytes())
        self.assertEqual(stat.S_IMODE(self.target.stat().st_mode), 0o700)

    def expect_failed_update(self):
        self.dest.mkdir()
        self.target.write_bytes(b"previous version\n")
        self.target.chmod(0o700)
        self.install(success=False)
        self.assertEqual(self.target.read_bytes(), b"previous version\n")
        self.assertEqual(stat.S_IMODE(self.target.stat().st_mode), 0o700)

    def test_missing_source_preserves_existing_installation(self):
        self.payload.unlink()
        self.expect_failed_update()
        self.assertFalse(self.setups.exists())

    def test_rejects_symlink_source_even_if_checksum_matches(self):
        original = self.payload.rename(self.work / "other.sh")
        self.payload.symlink_to(original)
        self.expect_failed_update()
        self.assertTrue(self.payload.is_symlink())
        self.assertFalse(self.setups.exists())

    def test_checksum_mismatch_preserves_existing_installation(self):
        # A syntax check alone cannot detect this change.
        with self.payload.open("ab") as f:
            f.write(b"# modified locally\n")
        self.expect_failed_update()
        self.assertTrue((self.work / "checks").exists())
        self.assertFalse(self.setups.exists())

    def test_setup_failure_restores_previous_version(self):
        (self.work / "fail-setup").touch()
        self.expect_failed_update()
        self.assertEqual(self.setups.read_text().splitlines(), ["setup"])

    def test_setup_failure_removes_fresh_installation(self):
        (self.work / "fail-setup").touch()
        self.install(success=False, installed=False)
        self.assertEqual(self.setups.read_text().splitlines(), ["setup"])

    def test_setup_failure_on_identical_file_keeps_it_installed(self):
        self.install()
        (self.work / "fail-setup").touch()
        self.install(success=False)
        self.assertEqual(self.setups.read_text().splitlines(), ["setup"] * 2)
        self.assertEqual(self.target.read_bytes(), self.payload.read_bytes())
        self.assertEqual(stat.S_IMODE(self.target.stat().st_mode), 0o700)

    def test_busy_installer_lock_preserves_existing_installation(self):
        self.dest.mkdir()
        self.target.write_bytes(b"previous version\n")
        self.target.chmod(0o700)
        original = self.target.stat()
        (self.work / "busy").touch()
        self.install(success=False)
        self.assertEqual((self.work / "locks").read_text().splitlines(), ["lock"])
        self.assertFalse(self.setups.exists())
        self.assertEqual(self.target.read_bytes(), b"previous version\n")
        self.assertEqual(self.target.stat().st_ino, original.st_ino)
        self.assertEqual(self.target.stat().st_mode, original.st_mode)

    def test_rejects_symlink_destination(self):
        self.dest.mkdir()
        original = self.work / "unrelated"
        original.write_bytes(b"untouched\n")
        self.target.symlink_to(original)
        self.install(success=False)
        self.assertTrue(self.target.is_symlink())
        self.assertEqual(original.read_bytes(), b"untouched\n")
        self.assertFalse(self.setups.exists())

    def test_rejects_directory_writable_by_group_or_others(self):
        self.dest.mkdir()
        self.target.write_bytes(b"previous version\n")
        for mode in (0o775, 0o757):
            with self.subTest(mode=oct(mode)):
                self.dest.chmod(mode)
                self.install(success=False)
                self.assertEqual(self.target.read_bytes(), b"previous version\n")
                self.assertFalse(self.setups.exists())


class InstallDocumentationTests(unittest.TestCase):
    def test_no_network_tools_in_either_script(self):
        for name in SCRIPTS:
            with self.subTest(script=name):
                assert_offline(self, (ROOT / name).read_text())

    def test_checksum_manifest_covers_both_scripts(self):
        expected = "".join(f"{digest(name)}  {name}\n" for name in SCRIPTS)
        self.assertEqual((ROOT / "SHA256SUMS").read_bytes(), expected.encode("ascii"))

    def test_installer_pins_current_script(self):
        expected = "SHA256=" + digest("oyasumi.sh")
        self.assertIn(expected, (ROOT / "install.sh").read_text().splitlines())

    def test_both_readmes_verify_both_downloads_before_sudo(self):
        commands = []
        for readme in ("README.md", "README.ru.md"):
            command = (ROOT / readme).read_text().split("```bash\n", 1)[1].split("\n```", 1)[0]
            self.assertNotIn("\n", command)
            commands.append(command)
        self.assertEqual(*commands)
        bash, option, body = shlex.split(commands[0])
        self.assertEqual((bash, option), ("/bin/bash", "-c"))
        self.assertTrue(body.startswith("set -e;"))
        self.assertIn("for f in install.sh oyasumi.sh; do curl ", body)
        self.assertRegex(body, (
            r'"https://raw\.githubusercontent\.com/snnrman/oyasumi-synology/'
            r'v\d+\.\d+\.\d+/\$f" -o "\$f"; done;'
        ))
        self.assertEqual(body.count("sudo"), 1)
        checks = " ".join(f'"{digest(name)}  {name}"' for name in SCRIPTS)
        self.assertTrue(body.endswith(
            r'printf "%s\n" ' + checks + ' | sha256sum -c -; sudo /bin/bash ./install.sh'
        ))
        # Parse only. No command from either README is executed.
        subprocess.run(["/bin/bash", "-n"], input=body, text=True, check=True, env={"LC_ALL": "C"})


if __name__ == "__main__":
    unittest.main()
