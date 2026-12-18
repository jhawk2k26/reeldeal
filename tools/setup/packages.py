"""Check the active locks on every launch, including after a pull or interrupted install."""
import subprocess
import sys
from importlib import metadata
from pathlib import Path


def ready(files):
    try:
        for file in files:
            for line in Path(file).read_text(encoding="utf-8-sig").splitlines():
                name, pin = line.strip().split("==")
                if metadata.version(name) != pin:
                    return False
        imports = "import fastapi, uvicorn, guessit, pip"
        if len(files) > 1:
            imports += ", pytest, httpx, playwright"
        subprocess.run([sys.executable, "-I", "-c", imports], check=True)
        subprocess.run([sys.executable, "-I", "-m", "pip", "check"], check=True, stdout=subprocess.DEVNULL)
        return True
    except (metadata.PackageNotFoundError, subprocess.CalledProcessError):
        return False


def require_local(root):
    expected = root.resolve() / ".venv"
    if (sys.prefix == sys.base_prefix or Path(sys.prefix).resolve() != expected
            or Path(sys.executable).resolve() != expected / "Scripts" / "python.exe"
            or (expected / "Lib" / "site-packages").resolve() != expected / "Lib" / "site-packages"):
        sys.exit("Refusing to change packages outside the project .venv. Rename .venv and retry.")


if __name__ == "__main__":
    require_local(Path(sys.argv[1]).absolute().parent)
    files = sys.argv[1:]
    if not ready(files):
        print("Installing or repairing ReelDeal packages...", flush=True)
        python = [sys.executable, "-I", "-m"]
        subprocess.run([*python, "ensurepip", "--upgrade"], check=True)
        args = [arg for file in files for arg in ("-r", file)]
        subprocess.run([*python, "pip", "install", "--force-reinstall", "--disable-pip-version-check", *args], check=True)
        sys.exit(0 if ready(files) else 1)
