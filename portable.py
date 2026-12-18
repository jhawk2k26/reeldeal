"""Build the source portable ZIP from an explicit runtime manifest."""
from pathlib import Path
from zipfile import ZipFile, ZIP_DEFLATED
from reeldeal import __version__

ROOT = Path(__file__).resolve().parent
FILES = """LICENSE README.md CHANGELOG.md requirements.txt ReelDeal.cmd Startup.ps1 run.ps1
tools/setup/setup-venv.ps1 tools/setup/packages.py tools/setup/media.py tools/setup/get-ffmpeg.ps1
reeldeal/glossary.json""".split()
FILES += ["reeldeal/" + name + ".py" for name in """
__init__ __main__ actions calibrate chunked cleanup config db encoders footage jobs naming plex probe
safety sample scanner sources streams swap tools update analysis/__init__ analysis/devices
analysis/estimate analysis/health analysis/summary web/__init__ web/cleanup_api web/encode_api
web/reports web/server""".split()]
FILES += ["reeldeal/web/static/" + name for name in "app.css app.js cleanup.js index.html nav.js".split()]


def build(dest):
    name = f"ReelDeal-{__version__}"
    dest.mkdir(exist_ok=True)
    archive = dest / (name + ".zip")
    with ZipFile(archive, "w", ZIP_DEFLATED) as z:
        for item in FILES:
            path = ROOT / item
            if path.resolve() != path:
                raise ValueError(item)
            z.write(path, name + "/" + item)
    return archive


if __name__ == "__main__":
    print(build(ROOT / "dist"))
