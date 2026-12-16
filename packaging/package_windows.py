"""Make a portable Windows ZIP, keeping both executables next to _internal."""
from pathlib import Path
from importlib.metadata import distributions
import hashlib
import shutil
import sys
import zipfile

app = Path(sys.argv[1]).resolve()
source = Path(sys.argv[2]).resolve()
outdir = Path(sys.argv[3]).resolve()
version = sys.argv[4]
for name in ("BridgeTool.exe", "BridgeTool_worker.exe", "_internal"):
    if not (app / name).exists():
        raise SystemExit(f"Missing build component: {name}")
# Do not ship smoke-test logs or per-machine queues.
for name in ("temp", "output_analysis"):
    if (app / name).exists():
        shutil.rmtree(app / name)
for name in ("icons", "examples"):
    shutil.copytree(source / name, app / name, dirs_exist_ok=True)
for path in source.glob("Testbruecke_*.apdl"):
    shutil.copy2(path, app / path.name)
(app / "README_Windows.txt").write_text(
    f"BridgeTool {version} – Windows x64\n\n"
    "1. Vollständiges ZIP in einen beschreibbaren Ordner entpacken.\n"
    "2. BridgeTool.exe starten. BridgeTool_worker.exe und _internal nicht verschieben.\n"
    "3. ANSYS MAPDL und kompatiblen DPF-Server separat installieren bzw. bereitstellen.\n"
    "   Für MAPDL ist ggf. MAPDL_EXECUTABLE zu setzen.\n"
    "4. Ein Beispielmodell öffnen und die Gleise prüfen.\n\n"
    "Python ist im Paket enthalten. Der Ansys-Solver, Server und Lizenz sind nicht enthalten.\n"
    "Der Windows-GUI-Start und beide Worker-Einstiegspunkte wurden ohne Solver getestet.\n"
    "Keine MAPDL-Numerikprüfung erfolgt. Testmodelle dienen nur zur Funktionsprüfung.\n"
    "Kein signierter Windows-Installer.\n", encoding="utf-8")
shutil.copy2(source / "README.md", app / "README.md")
# Include distributable dependency notices supplied by installed packages.
licenses = app / "THIRD_PARTY_LICENSES"
licenses.mkdir(exist_ok=True)
versions = []
for dist in distributions():
    name = dist.metadata.get("Name") or "unknown"
    versions.append(f"{name}=={dist.version}")
    for item in dist.files or []:
        parts = item.parts
        leaf = item.name.lower()
        if not any(".dist-info" in part for part in parts):
            continue
        if not (any(part.lower() == "licenses" for part in parts) or
                leaf.startswith(("license", "copying", "notice", "copyright"))):
            continue
        orig = Path(dist.locate_file(item))
        if orig.is_file():
            d = licenses / name / Path(*parts[1:])
            d.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(orig, d)
(licenses / "python-packages.txt").write_text("\n".join(sorted(set(versions)))+"\n",encoding="utf-8")
(app / "BUILD_STATUS.txt").write_text(f"BridgeTool {version}\nWindows x64\nGUI startup and worker smoke tests: PASS\nMAPDL solver verification: not run\n",encoding="utf-8")
outdir.mkdir(parents=True, exist_ok=True)
archive = outdir / f"BridgeTool_{version}_Windows_x64.zip"
with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED, compresslevel=5, allowZip64=True) as z:
    for f in sorted(app.rglob("*")):
        if f.is_file():
            z.write(f, (Path("BridgeTool")/f.relative_to(app)).as_posix())
with zipfile.ZipFile(archive) as z:
    bad = z.testzip()
    if bad:
        raise RuntimeError(f"Bad ZIP member {bad}")
    names = set(z.namelist())
    assert {"BridgeTool/BridgeTool.exe", "BridgeTool/BridgeTool_worker.exe", "BridgeTool/BUILD_STATUS.txt"} <= names
sha = hashlib.file_digest(archive.open("rb"), "sha256").hexdigest()
(outdir / (archive.name+".sha256")).write_text(f"{sha}  {archive.name}\n",encoding="ascii")
print(f"{archive.name}: {archive.stat().st_size} bytes, SHA256 {sha}")
