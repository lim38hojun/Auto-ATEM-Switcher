"""
Quick Launcher for the Native Local ATEM AI Broadcast Director Desktop Application.

Usage:
  python run_local_director.py
"""

import os

os.environ.setdefault("OPENCV_LOG_LEVEL", "ERROR")

from src.desktop_app import main


if __name__ == "__main__":
    main()
