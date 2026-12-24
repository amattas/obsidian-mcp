"""Build a deterministic Hermes plugin archive from an explicit file list."""

from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parents[1]
NAME = "obsidian-shared"
PLUGIN = ROOT / "integrations" / "hermes" / NAME


def package(destination: Path) -> None:
    files = {
        filename: PLUGIN / filename
        for filename in (
            "__init__.py",
            "plugin.yaml",
            "operations.py",
            "recall.py",
            "transport.py",
        )
    }
    files["README.md"] = ROOT / "docs" / "hermes.md"
    files["LICENSE"] = ROOT / "LICENSE"
    for test in ("test_provider.py", "test_transport.py"):
        files[f"tests/{test}"] = ROOT / "tests" / "hermes" / test
    destination.parent.mkdir(parents=True, exist_ok=True)
    with ZipFile(destination, "w") as archive:
        for filename, source in sorted(files.items()):
            if source.is_symlink() or not source.resolve().is_relative_to(ROOT):
                raise ValueError("Package inputs must live in this checkout")
            info = ZipInfo(f"{NAME}/{filename}")
            info.external_attr = 0o100644 << 16
            archive.writestr(info, source.read_bytes(), compress_type=ZIP_DEFLATED)


if __name__ == "__main__":
    target = ROOT / "dist" / "hermes-obsidian-shared.zip"
    package(target)
    print(target)
