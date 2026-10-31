"""Build the standalone executable for the current OS and package it into dist/.

    python scripts/build_executable.py            # build + smoke test + archive
    python scripts/build_executable.py --no-test

Output: dist/convertwiki-<version>-<os>-<arch>.zip (Windows/macOS) or .tar.gz (Linux).
"""

from __future__ import annotations

import argparse
import platform
import shutil
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from convertwiki import __version__  # noqa: E402


def platform_tag() -> str:
    os_name = {"win32": "windows", "darwin": "macos"}.get(sys.platform, "linux")
    arch = platform.machine().lower()
    arch = {"amd64": "x86_64", "x64": "x86_64", "aarch64": "arm64"}.get(arch, arch)
    return f"{os_name}-{arch}"


def build() -> Path:
    subprocess.run([sys.executable, "-m", "PyInstaller", str(ROOT / "packaging" / "convertwiki.spec"), "--noconfirm",
                    "--clean", "--distpath", str(ROOT / "dist" / "pyinstaller"), "--workpath", str(ROOT / "build")],
                   check=True, cwd=ROOT)
    exe = ROOT / "dist" / "pyinstaller" / ("convertwiki.exe" if sys.platform == "win32" else "convertwiki")
    if not exe.exists():
        raise SystemExit(f"build failed: {exe} not found")
    return exe


def smoke_test(exe: Path) -> None:
    run = dict(capture_output=True, text=True, encoding="utf-8", timeout=300, check=True)
    out = subprocess.run([str(exe), "formats"], **run).stdout
    missing = [line for line in out.splitlines() if "✗" in line and not line.startswith("outlook-msg")]
    if missing:
        raise SystemExit("converters missing in the frozen build:\n" + "\n".join(missing))
    import json
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        sample = Path(tmp) / "sample.html"
        sample.write_text("<h1>Hello</h1><p><b>bold</b></p><table><tr><th>a</th></tr><tr><td>1</td></tr></table>",
                          encoding="utf-8")
        md = subprocess.run([str(exe), "convert", str(sample)], **run).stdout
        assert "# Hello" in md and "**bold**" in md and "| a |" in md, md
        vault = Path(tmp) / "vault"
        req = '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}\n{"jsonrpc":"2.0","id":2,"method":"tools/list"}\n'
        res = subprocess.run([str(exe), "--vault", str(vault), "mcp"], input=req, **run).stdout.splitlines()
        assert json.loads(res[0])["result"]["serverInfo"]["name"] == "convertwiki"
        assert len(json.loads(res[1])["result"]["tools"]) >= 15
    print("smoke test passed")


def archive(exe: Path) -> Path:
    name = f"convertwiki-{__version__}-{platform_tag()}"
    dist = ROOT / "dist"
    extras = [ROOT / "README.md", ROOT / "config.example.yaml"]
    app_bundle = exe.parent / "ConvertWiki.app"
    if sys.platform == "linux":
        target = dist / f"{name}.tar.gz"
        with tarfile.open(target, "w:gz") as tar:
            tar.add(exe, arcname=f"{name}/convertwiki")
            for e in extras:
                tar.add(e, arcname=f"{name}/{e.name}")
        return target
    target = dist / f"{name}.zip"
    if sys.platform == "darwin" and app_bundle.exists():
        # ditto preserves the bundle's symlinks, permissions and extended attributes
        staging = dist / name
        shutil.rmtree(staging, ignore_errors=True)
        staging.mkdir(parents=True)
        shutil.copy2(exe, staging / "convertwiki")
        subprocess.run(["ditto", str(app_bundle), str(staging / "ConvertWiki.app")], check=True)
        for e in extras:
            shutil.copy2(e, staging / e.name)
        subprocess.run(["ditto", "-c", "-k", "--keepParent", str(staging), str(target)], check=True)
        return target
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as z:
        z.write(exe, f"{name}/{exe.name}")
        for e in extras:
            z.write(e, f"{name}/{e.name}")
    return target


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-test", action="store_true")
    args = ap.parse_args()
    exe = build()
    if not args.no_test:
        smoke_test(exe)
    print(f"archive: {archive(exe)}")


if __name__ == "__main__":
    main()
