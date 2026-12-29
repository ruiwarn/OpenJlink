import os
from pathlib import Path
import subprocess
import sys


def _fallback_venv():
    base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / ".cache"))
    return (base / "openjlink" / ".venv").resolve()


def _venv_python(venv_dir):
    return venv_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


root = Path(__file__).resolve().parents[1]
venv_dir = root / ".venv"
python = _venv_python(venv_dir)
if not python.is_file():
    try:
        subprocess.run([sys.executable, "-m", "venv", str(venv_dir)], check=True)
    except (OSError, subprocess.CalledProcessError):
        venv_dir = _fallback_venv()
        venv_dir.parent.mkdir(parents=True, exist_ok=True)
        python = _venv_python(venv_dir)
        if not python.is_file():
            subprocess.run([sys.executable, "-m", "venv", str(venv_dir)], check=True)
subprocess.run([str(python), "-m", "pip", "install", str(root) + "[modbus]"], check=True)
print(str(python))
