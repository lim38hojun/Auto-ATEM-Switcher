"""
Lean Standalone Windows GUI Executable Builder (`scripts/build_standalone_exe.py`).

Packages `run_local_director.py` into a single-file `ATEM_AI_Director_Standalone.exe`
with ZERO mock MP4 videos bundled (starts in clean pure black standby mode until hardware
cameras/ATEM Multiview/user MP4 files are connected), keeping the executable lean.

Includes:
  - Python runtime + PyQt5 + OpenCV + NumPy + PyATEMMax + requests (+ sounddevice/obsws-python if installed)
  - Tiny YuNet ONNX face detector (`data/models/face_detection_yunet_2023mar.onnx`, ~230 KB)
Excludes:
  - Mock MP4 concert videos (`data/real_concert/*.mp4`, `data/synthetic/*.mp4`)
  - Heavy unused scientific packages (`matplotlib`, `pandas`, `torch`, `scipy`, `tkinter`, `IPython`, `notebook`)
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path


def build_standalone_exe() -> Path:
    root = Path(__file__).resolve().parents[1]
    entry = root / "run_local_director.py"
    onnx_model = root / "data" / "models" / "face_detection_yunet_2023mar.onnx"
    dist_dir = root / "dist"
    build_dir = root / "build"

    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--onefile",
        "--windowed",
        "--name",
        "ATEM_AI_Director_Standalone",
        "--paths",
        str(root),
        # Bundle ONLY the tiny 230KB YuNet ONNX model — NO mock MP4 videos!
        "--add-data",
        f"{onnx_model};data/models",
        # Hidden imports for dynamic/optional broadcast modules
        "--hidden-import",
        "PyATEMMax",
        "--hidden-import",
        "requests",
        "--hidden-import",
        "sounddevice",
        "--collect-all",
        "_sounddevice_data",
        "--hidden-import",
        "obsws_python",
        # Exclude bloated unused Anaconda/science libraries to minimize .exe size
        "--exclude-module",
        "matplotlib",
        "--exclude-module",
        "pandas",
        "--exclude-module",
        "scipy",
        "--exclude-module",
        "torch",
        "--exclude-module",
        "tensorflow",
        "--exclude-module",
        "sklearn",
        "--exclude-module",
        "IPython",
        "--exclude-module",
        "jupyter",
        "--exclude-module",
        "notebook",
        "--exclude-module",
        "tkinter",
        "--exclude-module",
        "pytest",
        str(entry),
    ]

    print("Building lean standalone executable (NO mock videos bundled)...")
    subprocess.run(cmd, cwd=str(root), check=True)

    built_exe = dist_dir / "ATEM_AI_Director_Standalone.exe"
    target_exe = root / "ATEM_AI_Director_Standalone.exe"
    if built_exe.exists():
        shutil.copy2(built_exe, target_exe)
        size_mb = target_exe.stat().st_size / (1024 * 1024)
        print(f"SUCCESS: {target_exe} ({size_mb:.1f} MB)")
        return target_exe

    raise FileNotFoundError(f"Expected built executable not found: {built_exe}")


if __name__ == "__main__":
    build_standalone_exe()
