"""Build and verify the Windows portable package and publishable source tree."""

import io
import os
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[1]
EXE = "提示词胶囊.exe"
RULES = "prompt_capsule/prompt_rules.md"
PORTABLE_FILES = (
    (RULES, "prompt_rules.md"),
    ("首次一键准备环境.bat", "首次一键准备环境.bat"),
    ("一键卸载清理.bat", "一键卸载清理.bat"),
    ("使用说明.txt", "使用说明.txt"),
)
SOURCE_FILES = (
    ".gitignore",
    "LICENSE",
    "README.md",
    "requirements.txt",
    "run_capsule.py",
    "启动提示词胶囊.bat",
    "assets/icon.ico",
    "assets/preview.png",
    "prompt_capsule/__init__.py",
    "prompt_capsule/app.py",
    "prompt_capsule/autostart.py",
    "prompt_capsule/backend.py",
    "prompt_capsule/bookmarks.py",
    "prompt_capsule/glass_ui.py",
    "prompt_capsule/win_bridge.py",
    "scripts/build_release.py",
    "scripts/generate_assets.py",
    "tests/test_prompt_capsule.py",
    *(source for source, _ in PORTABLE_FILES),
)
FORBIDDEN_NAMES = {".codex-runs", "config.json", "secret.dpapi"}


def build_executable(work: Path) -> Path:
    env = os.environ.copy()
    env["PYINSTALLER_CONFIG_DIR"] = str(work / "pyinstaller-cache")
    subprocess.run(
        [
            sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--onefile",
            "--noconsole", "--name", Path(EXE).stem, "--icon", str(ROOT / "assets/icon.ico"),
            "--add-data", f"{ROOT / RULES};prompt_capsule",
            "--add-data", f"{ROOT / 'assets/icon.ico'};assets",
            "--exclude-module", "numpy",
            "--distpath", str(work / "dist"), "--workpath", str(work / "work"),
            "--specpath", str(work), str(ROOT / "run_capsule.py"),
        ],
        cwd=ROOT, env=env, check=True,
    )
    return work / "dist" / EXE


def verify_privacy(folder: Path) -> None:
    from PyInstaller.archive.readers import CArchiveReader

    profiles = {Path.home(), Path(os.environ.get("USERPROFILE") or Path.home())}
    for location in (ROOT, Path(sys.executable).resolve()):
        profiles.update(parent for parent in location.parents if parent.parent.name.casefold() == "users")
    log_markers = {b".codex-runs", ".codex-runs".encode("utf-16-le")}
    profile_markers = set()
    for profile in profiles:
        for separator in ("/", "\\", "\\\\"):
            text = profile.as_posix().replace("/", separator) + separator
            profile_markers.update((text.casefold().encode("utf-8"), text.casefold().encode("utf-16-le")))

    def check_name(name):
        parts = PurePosixPath(name.replace("\\", "/").casefold()).parts
        if FORBIDDEN_NAMES.intersection(parts):
            raise RuntimeError(f"Private file in release: {name}")

    def scan(data, label):
        # The release builder and .gitignore intentionally name directories to exclude.
        allowed_references = {".gitignore", "scripts/build_release.py"}
        lowered = data.lower()
        if any(marker in lowered for marker in profile_markers):
            raise RuntimeError(f"Build-machine profile path in release member: {label}")
        if label not in allowed_references and any(marker in lowered for marker in log_markers):
            raise RuntimeError(f"Execution log reference in release member: {label}")
        if data.startswith(b"PK\x03\x04") or data.startswith(b"PK\x05\x06"):
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                for member in archive.infolist():
                    check_name(member.filename)
                    if not member.is_dir():
                        scan(archive.read(member), f"{label}/{member.filename}")

    for path in sorted(folder.rglob("*")):
        relative = path.relative_to(folder).as_posix()
        check_name(relative)
        if not path.is_file():
            continue
        # Use a relative source label so the two intentional exclusion lists can be scanned.
        _, _, label = relative.partition("/")
        scan(path.read_bytes(), label or relative)
        if path.suffix.casefold() == ".exe":
            archive = CArchiveReader(str(path))
            for name, (_, _, _, _, kind) in archive.toc.items():
                check_name(name)
                if kind == "z":
                    embedded = archive.open_embedded_archive(name)
                    for module, (module_kind, _, _) in embedded.toc.items():
                        check_name(module)
                        if module_kind != 3:  # Namespace packages have no bytecode.
                            scan(embedded.extract(module, raw=True), module)
                else:
                    scan(archive.extract(name), name)
    print("Privacy scan passed for release files, ZIP members and embedded EXE content.", flush=True)


def copy_artifact(source: Path, destination: Path) -> None:
    if source.is_dir():
        # Create a new NTFS directory so it inherits the release parent's ACL.
        destination.mkdir()
        shutil.copytree(source, destination, dirs_exist_ok=True)
    else:
        shutil.copy2(source, destination)


def publish(staged: Path, release: Path, backup: Path) -> None:
    """Replace generated outputs only after validation, rolling back on errors."""
    previous = []
    installed = []
    try:
        for item in staged.iterdir():
            destination = release / item.name
            if destination.resolve() != destination:
                raise RuntimeError(f"Unexpected release destination: {destination}")
            if destination.exists():
                saved = backup / item.name
                destination.rename(saved)
                previous.append((saved, destination))
            installed.append(destination)
            copy_artifact(item, destination)
    except Exception:
        for destination in reversed(installed):
            if destination.is_dir():
                shutil.rmtree(destination)
            else:
                destination.unlink(missing_ok=True)
        for saved, destination in reversed(previous):
            copy_artifact(saved, destination)
        raise


def main() -> None:
    if os.name != "nt":
        raise SystemExit("Build the Windows release on Windows.")
    subprocess.run([sys.executable, "scripts/generate_assets.py"], cwd=ROOT, check=True)
    build = ROOT / "build"
    release = ROOT / "release"
    for folder in (build, release):
        if folder.resolve() != folder:
            raise RuntimeError(f"Unexpected build or release directory: {folder}")
        folder.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="prompt-capsule-", dir=build) as directory:
        work = Path(directory)
        executable = build_executable(work)
        staged = work / "release"
        portable = staged / "PromptCapsule-Portable"
        portable.mkdir(parents=True)
        shutil.copyfile(executable, portable / EXE)
        for source, name in PORTABLE_FILES:
            shutil.copyfile(ROOT / source, portable / name)
        with (portable / "使用说明.txt").open("a", encoding="utf-8") as readme:
            readme.write("\n\n" + (ROOT / "LICENSE").read_text(encoding="utf-8"))
        zip_path = staged / "PromptCapsule-Windows-Portable.zip"
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as archive:
            for path in sorted(portable.iterdir()):
                archive.write(path, arcname=path.name)
        github = staged / "PromptCapsule-GitHub"
        for name in SOURCE_FILES:
            destination = github / name
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / name, destination)
        verify_privacy(staged)
        backup = work / "previous-release"
        backup.mkdir()
        publish(staged, release, backup)
    print(f"Release ready: {release / zip_path.name}")
    print(f"GitHub source tree: {release / github.name}")


if __name__ == "__main__":
    main()
