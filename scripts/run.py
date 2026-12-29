import os
from pathlib import Path
import sys


def _venv_python(venv_dir):
    return venv_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


root = Path(__file__).resolve().parents[1]
venv_dir = root / ".venv"
python = _venv_python(venv_dir)
if not python.is_file():
    fallback = (Path(os.environ.get("LOCALAPPDATA") or (Path.home() / ".cache")) / "openjlink" / ".venv").resolve()
    if _venv_python(fallback).is_file():
        venv_dir = fallback
        python = _venv_python(fallback)
    else:
        raise SystemExit("Run python scripts/setup_runtime.py in this Skill directory first")
if Path(sys.prefix).resolve() == venv_dir.resolve():
    from openjlink.cli import main
    raise SystemExit(main())
os.execv(str(python), [str(python), str(root / "scripts/openjlink.py"), *sys.argv[1:]])
