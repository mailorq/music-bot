import shutil
import sys


def python_child(module: str) -> list[str]:
    return [shutil.which("python-guard") or sys.executable, "-m", module]
