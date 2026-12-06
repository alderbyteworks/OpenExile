"""Build preview packages and a source archive; requires nFPM on PATH."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile

from release import stage

PACKAGES = {
    "debian": ("deb", "python3 python3-gi python3-gi-cairo gir1.2-gtk-4.0 python3-cairo python3-numpy python3-pil python3-xlib"),
    "fedora": ("rpm", "python3 python3-gobject gtk4 python3-cairo python3-numpy python3-pillow python3-xlib"),
    "opensuse": ("rpm", "python3 python3-gobject python3-gobject-cairo typelib-1_0-Gtk-4_0 python3-cairo python3-numpy python3-Pillow python3-python-xlib"),
    "arch": ("archlinux", "python python-gobject gtk4 python-cairo python-numpy python-pillow python-xlib"),
}


def build(output):
    output.mkdir(parents=True, exist_ok=True)
    if any(output.iterdir()):
        raise SystemExit("Choose an empty output directory")
    with tempfile.TemporaryDirectory() as temp:
        work = Path(temp)
        app = work / "OpenExile"
        stage(app)
        with tarfile.open(output / "OpenExile-preview.tar.gz", "w:gz") as archive:
            archive.add(app, "OpenExile")
        dest = "/usr/lib/openexile"
        contents = [{"src": str(app), "dst": dest, "type": "tree"}]
        for name, path in [("local.poe2.Multitool.desktop", "/usr/share/applications"),
                           ("poe2-multitool.service", "/usr/lib/systemd/user"),
                           ("local.poe2.Multitool.svg", "/usr/share/icons/hicolor/scalable/apps")]:
            source = work / name
            template = (app / "packaging" / name).read_text()
            source.write_text(template.replace("@INSTALL_DIR@", dest).replace("@PYTHON@", "/usr/bin/python3"))
            contents.append({"src": str(source), "dst": f"{path}/{name}"})
        launcher = work / "openexile"
        launcher.write_text(f'#!/bin/sh\nexec /usr/bin/python3 {dest}/multitool.py "$@"\n')
        launcher.chmod(0o755)
        contents.append({"src": str(launcher), "dst": "/usr/bin/poe2-multitool"})
        for family, (fmt, deps) in PACKAGES.items():
            dependencies = deps.split()
            if family == "debian":
                dependencies = ["python3 (>= 3.10)", *dependencies[1:]]
            suffix = "pkg.tar.zst" if fmt == "archlinux" else fmt
            config = {"name": "openexile", "version": "0.9.0", "release": "1", "arch": "all",
                      "maintainer": "OpenExile contributors", "description": "OpenExile companion preview",
                      "license": "MIT", "contents": contents, "depends": dependencies}
            spec = work / "nfpm.yaml"
            spec.write_text(json.dumps(config))
            subprocess.run(["nfpm", "package", "-f", str(spec), "-p", fmt, "-t",
                            str(output / f"openexile-preview-{family}.{suffix}")], check=True)
    sums = [f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {p.name}" for p in sorted(output.iterdir())]
    (output / "SHA256SUMS").write_text("\n".join(sums) + "\n")


if __name__ == "__main__":
    build(Path(sys.argv[1]).resolve())
