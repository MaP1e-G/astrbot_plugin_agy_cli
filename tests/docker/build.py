"""Package a single Git revision for the opt-in Docker smoke test."""

import hashlib
import io
import subprocess
import tarfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PLUGIN = "astrbot_plugin_agy_cli"
TESTS = (
    "conftest",
    "l4_file_watch",
    "test_linux_l4_probe",
    "test_live_agy_agent",
    "test_live_agy_policy_turn",
    "test_live_agy_security",
    "test_live_agy_permissions",
    "test_permission_turn",
    "test_permissions",
    "test_provider",
    "test_runner",
)


def git(*args: str) -> bytes:
    return subprocess.check_output(["git", "-c", "core.autocrlf=false", *args], cwd=ROOT)


def build(revision: str) -> Path:
    # Use export-ignore for plugin files and copy only the required test modules.
    archive = git("archive", "--format=zip", revision)
    with zipfile.ZipFile(io.BytesIO(archive)) as package:
        entries = {
            f"src/{PLUGIN}/{name}": package.read(name)
            for name in package.namelist()
            if not name.endswith("/")
        }
    for path in ["pyproject.toml", *(f"tests/{test}.py" for test in TESTS)]:
        entries[f"src/{path}"] = git("show", f"{revision}:{path}")
    entries["src/tests/__init__.py"] = b""
    entries["src/l4_outcomes.py"] = git("show", f"{revision}:tests/docker/l4_outcomes.py")
    for name in ("linux_l4.sh", "README.md"):
        entries[name] = git("show", f"{revision}:tests/docker/{name}")
    entries["REVISION"] = f"{revision}\n".encode()
    # linux_l4.sh streams the manifest paths through GNU tar.
    if any(any(c.isspace() or c == "\\" for c in name) for name in entries):
        raise ValueError("The Docker kit requires paths without whitespace or backslashes")
    entries["SHA256SUMS"] = "".join(
        f"{hashlib.sha256(data).hexdigest()}  {name}\n" for name, data in sorted(entries.items())
    ).encode()
    directory = f"agy-linux-l4-{revision[:12]}"
    target = ROOT / "dist" / f"{directory}.tar.gz"
    target.parent.mkdir(exist_ok=True)
    with tarfile.open(target, "w:gz") as output:
        for name, data in sorted(entries.items()):
            info = tarfile.TarInfo(f"{directory}/{name}")
            info.mode = 0o755 if name == "linux_l4.sh" else 0o644
            info.size = len(data)
            output.addfile(info, io.BytesIO(data))
    return target


if __name__ == "__main__":
    kit = build(git("rev-parse", "HEAD").decode().strip())
    print(kit, hashlib.sha256(kit.read_bytes()).hexdigest())
