"""Cross-platform filesystem, path, and OS runtime helpers for Antigravity Suite."""
import os
import sys

IS_WINDOWS = sys.platform == 'win32'
IS_POSIX = os.name == 'posix'
