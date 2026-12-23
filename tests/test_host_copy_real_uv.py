"""``install_script`` against the real ``uv``, offline, with hand-made dependency wheels.

The stub ``uv`` of ``test_host_copy_script.py`` cannot show that the real one
honours ``--constraints`` or what it puts in the launcher directory.
"""

from __future__ import annotations

import base64
import hashlib
import io
import os
import shutil
import signal
import subprocess
import sys
import zipfile
from dataclasses import dataclass
from pathlib import Path

import pytest

import bakar
from bakar.self_package import SelfPackage
from bakar.steps.host_copy_script import COPY_MARKER, EXIT_COPY_GONE, HostBakar, install_script

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(shutil.which("uv") is None or shutil.which("flock") is None, reason="needs uv and flock"),
]

_PYTHON = f"{sys.version_info.major}.{sys.version_info.minor}"

_CLI = b"""\
def main():
    import fakedep

    print(fakedep.VERSION)
"""


def _fakedep_wheel(version: str) -> bytes:
    info = f"fakedep-{version}.dist-info"
    members = {
        "fakedep.py": f"VERSION = {version!r}\n\n\ndef main():\n    pass\n",
        f"{info}/METADATA": f"Metadata-Version: 2.1\nName: fakedep\nVersion: {version}\n",
        f"{info}/WHEEL": "Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        # A script of a dependency, which must not reach the launcher directory.
        f"{info}/entry_points.txt": "[console_scripts]\nfakedep-tool = fakedep:main\n",
    }
    buffer = io.BytesIO()
    record = []
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, text in members.items():
            content = text.encode()
            archive.writestr(name, content)
            digest = base64.urlsafe_b64encode(hashlib.sha256(content).digest()).rstrip(b"=").decode()
            record.append(f"{name},sha256={digest},{len(content)}\n")
        archive.writestr(f"{info}/RECORD", "".join(record) + f"{info}/RECORD,,\n")
    return buffer.getvalue()


def _package(pin: str) -> SelfPackage:
    files = [("__init__.py", Path(bakar.__file__).read_bytes()), ("cli.py", _CLI)]
    identity = bakar.identity_of(files)
    return SelfPackage(
        label=f"bakar 9.9 ({identity})",
        identity=identity,
        python=_PYTHON,
        pins=(pin,),
        dist_version="9.9",
        files=tuple(files),
        metadata=b"Metadata-Version: 2.1\nName: bakar\nVersion: 9.9\nRequires-Dist: fakedep>=1\n",
        entry_points=b"[console_scripts]\nbakar = bakar.cli:main\n",
    )


@dataclass(frozen=True)
class _Host:
    """An empty HOME and an index made of the two ``fakedep`` wheels."""

    root: Path

    def bash(self, script: str) -> tuple[int, str, str]:
        """Run ``script`` through ``bash -s``; return the status, stdout and stderr."""
        uv = shutil.which("uv")
        assert uv is not None
        # The interpreter behind the test's venv, which uv can find on a PATH without that venv.
        python = Path(sys._base_executable)  # ty: ignore[missing-attribute]
        env = {
            "HOME": str(self.root / "home"),
            "PATH": os.pathsep.join([str(python.parent), str(Path(uv).parent), "/usr/bin", "/bin"]),
            "UV_OFFLINE": "1",
            "UV_NO_INDEX": "1",
            "UV_FIND_LINKS": str(self.root / "links"),
        }
        script_file, out, err = (self.root / name for name in ("script.sh", "stdout", "stderr"))
        script_file.write_text(script)
        with script_file.open("rb") as stdin, out.open("wb") as stdout, err.open("wb") as stderr:
            process = subprocess.Popen(
                ["bash", "-s"],
                stdin=stdin,
                stdout=stdout,
                stderr=stderr,
                env=env,
                cwd=self.root,
                start_new_session=True,
            )
            try:
                status = process.wait(timeout=25)
            finally:
                if process.poll() is None:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.wait()
        return status, out.read_text(), err.read_text()

    def copy_dir(self, package: SelfPackage) -> Path:
        return self.root / "home/.local/share/bakar/dispatch" / package.key


@pytest.fixture
def host(tmp_path: Path) -> _Host:
    (tmp_path / "home").mkdir()
    links = tmp_path / "links"
    links.mkdir()
    for version in ("1.0", "2.0"):
        (links / f"fakedep-{version}-py3-none-any.whl").write_bytes(_fakedep_wheel(version))
    return _Host(tmp_path)


# 2.0 shows that both versions can be installed, so 1.0 is the pin's doing.
@pytest.mark.parametrize("version", ["1.0", "2.0"])
def test_the_copy_runs_the_pinned_dependency(host: _Host, version: str) -> None:
    package = _package(f"fakedep=={version}")
    copy = host.copy_dir(package)

    status, _, stderr = host.bash(install_script(str(copy), package, "marker"))

    assert status == 0, stderr
    assert (copy / COPY_MARKER).is_file()
    assert [entry.name for entry in (copy / "bin").iterdir()] == ["bakar"]
    status, stdout, stderr = host.bash(HostBakar(str(copy)).script("bakar"))
    assert (status, stdout) == (0, f"{version}\n"), stderr


def test_a_pin_that_does_not_exist_leaves_no_ready_copy(host: _Host) -> None:
    package = _package("fakedep==3.0")
    copy = host.copy_dir(package)

    status, _, stderr = host.bash(install_script(str(copy), package, "marker"))

    assert status != 0
    assert "fakedep==3.0" in stderr
    assert not (copy / COPY_MARKER).exists()
    status, _, _ = host.bash(HostBakar(str(copy)).script("bakar"))
    assert status == EXIT_COPY_GONE
