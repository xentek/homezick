"""Exercise Taskfile routing and package fallback in isolated checkouts."""
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
TASK = shutil.which("task")


class TaskTests(unittest.TestCase):
    def setUp(self):
        fixture = tempfile.TemporaryDirectory()
        self.addCleanup(fixture.cleanup)
        self.repo = Path(fixture.name).resolve()
        shutil.copy(ROOT / "Taskfile.yml", self.repo)
        (self.repo / "scripts").mkdir()
        shutil.copy(ROOT / "scripts/package.sh", self.repo / "scripts")
        self.bin = self.repo / "tools"
        self.bin.mkdir()
        (self.bin / "task").symlink_to(TASK)
        for name in ("sh bash rm mkdir mktemp cmp cp grep ls chmod ln readlink cat find mv wc touch dirname rmdir id stat awk tar gzip").split():
            (self.bin / name).symlink_to(shutil.which(name))
        self.checksum_tool = "sha256sum" if shutil.which("sha256sum") else "shasum"
        (self.bin / self.checksum_tool).symlink_to(shutil.which(self.checksum_tool))
        for name in ("git", "kcov", "gh", "cosign", "jq", "curl"):
            self.tool(name, r'''
#!/bin/sh
set -eu
filter=""
i=2
while [ $i -le $# ]; do
    eval "arg=\${$i}"
    if [ "$arg" = "--jq" ]; then
        i=$((i + 1))
        eval "filter=\${$i}"
        break
    fi
    i=$((i + 1))
done
if [ -n "$filter" ] && echo "$filter" | grep -q "tagName"; then
    echo "v0.20.0"
else
    echo '{"tagName":"v0.20.0"}'
fi
'''.strip())
        self.tool("uname", 'case "$1" in -s) echo Linux ;; -m) echo x86_64 ;; esac\n')
        self.tool("python3", 'printf "%s\\n" "$*" >> calls\n')
        self.tool("zig", r'''
printf '%s\n' "$*" >> calls
if [ "$1" != build ]; then exit 0; fi
shift
prefix=zig-out
target=native
tag=v0.0.0
while [ "$#" -gt 0 ]; do
    case "$1" in
        --prefix) shift; prefix="$1" ;;
        -Dtarget=*) target="${1#*=}" ;;
        -Dtag=*) tag="${1#*=}" ;;
        test|--fetch) exit 0 ;;
    esac
    shift
done
[ "${FAIL_ZIG:-}" != "$target" ] || exit 9
mkdir -p "$prefix/bin"
printf '%s %s\n' "$target" "$tag" > "$prefix/bin/homezick"
''')
        self.env = {"PATH": str(self.bin)}
        self.executable = self.repo / "zig-out/bin/homezick"

    def tool(self, name, script):
        path = self.bin / name
        path.write_text("#!/bin/sh\nset -eu\n" + script)
        path.chmod(0o700)

    def run_task(self, *args, ok=True, **env):
        proc = subprocess.run([TASK, "--offline", *args], cwd=self.repo,
                              env={**self.env, **env}, capture_output=True,
                              text=True, timeout=20)
        self.assertEqual(proc.returncode == 0, ok, proc.stdout + proc.stderr)
        return proc.stdout + proc.stderr

    def test_info_and_safe_values(self):
        self.assertEqual(self.run_task("info"), "TAG=v0.0.0\nDIST_DIR=zig-out/dist\nPACKAGE_TARGETS=auto\n")
        out = self.run_task("info", "TAG=v1.2.3", TAG="v9.8.7", DIST_DIR="my dir",
                            PACKAGE_TARGETS="native", UNRELATED_SECRET="do-not-print")
        self.assertIn("TAG=v1.2.3\nDIST_DIR=my dir\nPACKAGE_TARGETS=native", out)
        self.assertNotIn("do-not-print", out)
        self.assertIn("DIST_DIR=$(touch unexpected)", self.run_task("info", "DIST_DIR=$(touch unexpected)"))
        self.assertFalse((self.repo / "unexpected").exists())

    def test_build_release_clean_and_failures(self):
        self.run_task("build", "TAG=v1.2.3")
        self.assertEqual(self.executable.read_text(), "native v1.2.3\n")
        self.run_task("release", "TAG=v2.0.0")
        self.assertEqual(self.executable.read_text(), "native v2.0.0\n")
        self.run_task("build", ok=False, FAIL_ZIG="native")
        self.assertFalse(self.executable.exists())
        self.run_task("build")
        self.run_task("release", ok=False, FAIL_ZIG="native")
        self.assertFalse(self.executable.exists())
        self.run_task("build")
        (self.bin / "zig").unlink()
        self.assertIn("zig not installed.", self.run_task("build", ok=False))
        self.assertFalse(self.executable.exists())
        self.run_task("clean")

    def test_clean_refuses_symlinked_directory(self):
        outside = self.repo / "outside"
        outside.mkdir()
        (outside / "homezick").write_text("keep")
        (self.repo / "zig-out").mkdir()
        (self.repo / "zig-out/bin").symlink_to(outside)
        self.run_task("clean", ok=False)
        self.assertEqual((outside / "homezick").read_text(), "keep")

    def test_test_coverage_lint_init(self):
        self.run_task("test", "TAG=v1.2.3")
        self.run_task("coverage")
        self.run_task("lint")
        self.assertIn("No external Zig", self.run_task("init"))
        (self.repo / "build.zig.zon").touch()
        self.run_task("init")
        calls = (self.repo / "calls").read_text()
        for command in ("build test -Dtag=v1.2.3", "-B tests/release.py",
                        "-B tests/installer.py", "-B tests/taskfile.py", "build test -Dcoverage=true",
                        "fmt --check build.zig src", "build --fetch"):
            self.assertIn(command, calls)
        (self.bin / "kcov").unlink()
        self.assertIn("kcov not installed.", self.run_task("coverage", ok=False))
        self.run_task("lint")
        (self.bin / "git").unlink()
        self.assertIn("git not installed.", self.run_task("test", ok=False))

    def verify_packages(self, directory, targets):
        names = {f"homezick-v1.2.3-{target}.tar.gz" for target in targets}
        self.assertEqual({p.name for p in directory.iterdir()}, names | {"SHA256SUMS"})
        checksums = dict(line.split()[::-1] for line in (directory / "SHA256SUMS").read_text().splitlines())
        self.assertEqual(set(checksums), names)
        for name in names:
            self.assertEqual(hashlib.sha256((directory / name).read_bytes()).hexdigest(), checksums[name])
            with tarfile.open(directory / name, "r:gz") as archive:
                self.assertEqual(archive.getnames(), ["homezick"])
                target = name.removeprefix("homezick-v1.2.3-").removesuffix(".tar.gz")
                os_name, arch = target.split("-")
                zig_arch = "aarch64" if arch == "arm64" else arch
                self.assertEqual(archive.extractfile("homezick").read(), f"{zig_arch}-{os_name} v1.2.3\n".encode())

    def test_package_modes(self):
        self.run_task("package", "TAG=v1.2.3", "DIST_DIR=all packages")
        self.verify_packages(self.repo / "all packages", ["linux-x86_64", "linux-arm64", "macos-x86_64", "macos-arm64"])
        self.run_task("package", "TAG=v1.2.3", "DIST_DIR=native", "PACKAGE_TARGETS=native")
        self.verify_packages(self.repo / "native", ["linux-x86_64"])
        self.run_task("package", "TAG=v1.2.3", "DIST_DIR=one", "PACKAGE_TARGETS=macos-arm64")
        self.verify_packages(self.repo / "one", ["macos-arm64"])
        self.run_task("package", "DIST_DIR=strict", "PACKAGE_TARGETS=all", ok=False, FAIL_ZIG="aarch64-macos")
        self.assertFalse((self.repo / "strict").exists())
        out = self.run_task("package", "TAG=v1.2.3", "DIST_DIR=fallback", FAIL_ZIG="aarch64-macos")
        self.assertIn("Native-only package created", out)
        self.verify_packages(self.repo / "fallback", ["linux-x86_64"])
        self.run_task("package", "DIST_DIR=one", ok=False)
        self.verify_packages(self.repo / "one", ["macos-arm64"])

    def test_package_missing_tool(self):
        (self.bin / "tar").unlink()
        self.assertIn("tar not installed.", self.run_task("package", ok=False))

    def test_latest_default_platform(self):
        self.tool("uname", 'case "$1" in -s) echo Linux ;; -m) echo x86_64 ;; esac\n')
        self.tool("gh", r'''
#!/bin/sh
set -eu
filter=""
i=2
while [ $i -le $# ]; do
    eval "arg=\${$i}"
    if [ "$arg" = "--jq" ]; then
        i=$((i + 1))
        eval "filter=\${$i}"
        break
    fi
    i=$((i + 1))
done
if [ -n "$filter" ] && echo "$filter" | grep -q "tagName"; then
    echo "v0.20.0"
else
    case "$2" in download)
        mkdir -p dist-latest
        touch dist-latest/homezick-v0.20.0-linux-x86_64.tar.gz
        ;;
    esac
    echo '{"tagName":"v0.20.0"}'
fi
''')
        self.assertIn("Latest release: v0.20.0", self.run_task("latest"))
        self.assertTrue((self.repo / "dist-latest" / "homezick-v0.20.0-linux-x86_64.tar.gz").exists())

    def test_latest_specific_artifact(self):
        self.tool("gh", r'''
#!/bin/sh
set -eu
filter=""
i=2
while [ $i -le $# ]; do
    eval "arg=\${$i}"
    if [ "$arg" = "--jq" ]; then
        i=$((i + 1))
        eval "filter=\${$i}"
        break
    fi
    i=$((i + 1))
done
if [ -n "$filter" ] && echo "$filter" | grep -q "tagName"; then
    echo "v0.20.0"
else
    case "$2" in download)
        mkdir -p dist-latest
        touch "dist-latest/homezick-v0.20.0-linux-arm64.tar.gz"
        ;;
    esac
    echo '{"tagName":"v0.20.0"}'
fi
''')
        self.assertIn("Downloaded homezick-v0.20.0-linux-arm64.tar.gz",
                      self.run_task("latest", ARTIFACT="homezick-v0.20.0-linux-arm64.tar.gz"))
        self.assertTrue((self.repo / "dist-latest" / "homezick-v0.20.0-linux-arm64.tar.gz").exists())

    def test_latest_all_artifacts(self):
        self.tool("gh", r'''
#!/bin/sh
set -eu
filter=""
i=2
while [ $i -le $# ]; do
    eval "arg=\${$i}"
    if [ "$arg" = "--jq" ]; then
        i=$((i + 1))
        eval "filter=\${$i}"
        break
    fi
    i=$((i + 1))
done
if [ -n "$filter" ] && echo "$filter" | grep -q "tagName"; then
    echo "v0.20.0"
else
    case "$2" in download)
        mkdir -p dist-latest
        touch dist-latest/homezick-v0.20.0-linux-x86_64.tar.gz
        touch dist-latest/homezick-v0.20.0-linux-arm64.tar.gz
        ;;
    esac
    echo '{"tagName":"v0.20.0"}'
fi
''')
        self.assertIn("Downloaded all artifacts", self.run_task("latest", ARTIFACT="all"))

    def test_latest_missing_gh(self):
        (self.bin / "gh").unlink()
        self.assertIn("gh", self.run_task("latest", ok=False))

    def test_latest_missing_jq(self):
        (self.bin / "jq").unlink()
        self.assertIn("jq not installed.", self.run_task("latest", ok=False))

    def test_verify_missing_cosign(self):
        (self.bin / "cosign").unlink()
        self.assertIn("cosign not installed.", self.run_task("verify", ok=False))

    def test_report_missing_jq(self):
        (self.bin / "jq").unlink()
        self.assertIn("jq not installed.", self.run_task("report", ok=False))



if __name__ == "__main__":
    if TASK is None:
        raise SystemExit("task not installed.")
    unittest.main()
