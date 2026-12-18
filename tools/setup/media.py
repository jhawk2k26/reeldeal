"""Validate local tools or stage a digest-verified Gyan build before installation."""
import hashlib
import json
import os
import ssl
import uuid
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
EXES = ("ffprobe.exe", "ffmpeg.exe")


def validate(folder):
    def output(name, option):
        return subprocess.check_output([folder / name, "-hide_banner", option], timeout=20,
                                       stderr=subprocess.STDOUT).decode(errors="replace")

    for name in EXES:
        if not output(name, "-version").startswith(name[:-4] + " version "):
            raise ValueError(f"Invalid {name}")
    for option, required in [("-encoders", {"libx265", "libsvtav1", "libx264", "ac3", "aac"}),
                             ("-filters", {"libvmaf", "zscale", "tonemap"})]:
        found = {parts[1] for line in output("ffmpeg.exe", option).splitlines()
                 if len(parts := line.split()) >= 2}
        if missing := required - found:
            raise ValueError(f"FFmpeg missing {sorted(missing)}")


def open_release(url, timeout):
    try:
        return urllib.request.urlopen(url, timeout=timeout)
    except urllib.error.URLError as error:
        reason = error.reason
        if (sys.platform != "win32" or not isinstance(reason, ssl.SSLCertVerificationError)
                or getattr(reason, "verify_code", None) != 20
                or urllib.parse.urlsplit(url).netloc not in {"api.github.com", "github.com"}
                or not url.startswith("https://")):
            raise
        # On fresh Windows installs Schannel can fetch a missing issuer. Follow
        # the asset redirect too, then require a new verified Python connection.
        print("Checking the GitHub certificate chain with Windows...", flush=True)
        curl = Path(os.environ["SystemRoot"]) / "System32" / "curl.exe"
        try:
            subprocess.run([curl, "-q", "--head", "--location", "--proto", "=https",
                            "--fail", "--silent", "--max-time", "25", url],
                           check=True, timeout=30, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError) as exc:
            raise RuntimeError("Windows could not verify GitHub. Check your clock, network and "
                               "Windows root certificates, then retry setup.") from exc
    # urllib's cached opener can still hold the trust store from before curl ran.
    return urllib.request.urlopen(url, timeout=timeout, context=ssl.create_default_context())


def verified_zip(cache, asset):
    digest = asset.get("digest") or ""
    if not re.fullmatch(r"sha256:[a-fA-F0-9]{64}", digest):
        raise ValueError("Release has no valid SHA-256 digest. Retry when GitHub publishes one.")
    expected = digest[7:].lower()
    target = cache / (expected + ".zip")

    def matches(path):
        with path.open("rb") as stream:
            return path.stat().st_size == asset["size"] and hashlib.file_digest(stream, "sha256").hexdigest() == expected

    if target.is_file() and matches(target):
        return target
    print("Downloading FFmpeg (about 250 MB)...", flush=True)
    with tempfile.TemporaryDirectory(dir=cache) as work:
        part = Path(work) / "download.part"
        with open_release(asset["browser_download_url"], timeout=120) as src, part.open("wb") as dst:
            shutil.copyfileobj(src, dst)
        if not matches(part):
            raise ValueError("Incomplete download or SHA-256 mismatch. Nothing installed.")
        part.replace(target)
    return target


def promote(stage, folder):
    """Keep custom tools intact, even if interrupted between directory renames."""
    backup = folder.with_name("bin.backup-" + uuid.uuid4().hex)
    if folder.exists():
        folder.rename(backup)
        print(f"Previous tools saved in tools/ffmpeg/{backup.name}")
    try:
        stage.rename(folder)
    except OSError:
        if backup.exists() and not folder.exists():
            backup.rename(folder)
        raise


def install(root, version="9.1"):
    dest = root / "tools" / "ffmpeg"
    folder = dest / "bin"
    try:
        validate(folder)
        return
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        print(f"Checking for a replacement FFmpeg build ({error})", flush=True)
    name = f"ffmpeg-{version}-full_build.zip"
    url = f"https://api.github.com/repos/GyanD/codexffmpeg/releases/tags/{version}"
    with open_release(url, timeout=30) as response:
        assets = json.load(response)["assets"]
    asset = next((a for a in assets if a["name"] == name), None)
    if not asset:
        raise ValueError(f"Release is missing {name}")
    cache = root / ".cache" / "downloads"
    cache.mkdir(parents=True, exist_ok=True)
    archive = verified_zip(cache, asset)
    dest.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest) as work, zipfile.ZipFile(archive) as z:
        stage = Path(work) / "bin"
        stage.mkdir()
        for exe in EXES:
            member, = [p for p in z.namelist() if p.endswith("/bin/" + exe)]
            with z.open(member) as src, (stage / exe).open("wb") as dst:
                shutil.copyfileobj(src, dst)
        validate(stage)
        promote(stage, folder)
        for member in z.namelist():
            if Path(member).name.startswith("LICENSE") and not member.endswith("/"):
                (dest / "LICENSE.txt").write_bytes(z.read(member))
                break
        (dest / "VERSION.txt").write_text(f"{name} {asset['digest']}")
    validate(folder)


if __name__ == "__main__":
    try:
        install(Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT, *sys.argv[2:])
    except Exception as error:
        sys.exit(f"FFmpeg setup failed: {error}")
