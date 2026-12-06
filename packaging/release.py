"""Stage exactly the reviewed public files into an empty directory."""
from pathlib import Path
import shutil
import sys

ROOT = Path(__file__).resolve().parents[1]


def stage(destination):
    destination.mkdir(parents=True, exist_ok=True)
    if any(destination.iterdir()):
        raise SystemExit("Choose an empty staging directory")
    for name in (ROOT / "packaging/public-files.txt").read_text().splitlines():
        source = ROOT / name
        target = destination / name
        if Path(name).is_absolute() or source.resolve() != source or not source.is_relative_to(ROOT):
            raise ValueError(f"Invalid public file: {name}")
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)


if __name__ == "__main__":
    stage(Path(sys.argv[1]))
