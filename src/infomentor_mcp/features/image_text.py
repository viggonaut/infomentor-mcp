"""Run local OCR in a bounded subprocess."""

import os
import resource
import shutil
import sys
from collections.abc import Callable
from io import BytesIO
from pathlib import Path
from subprocess import DEVNULL, PIPE, SubprocessError, run

import imagesize

IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".tif", ".tiff"}
ImageOCR = Callable[[bytes], str | None]
MAX_IMAGE_BYTES = 10 * 1024 * 1024
MAX_IMAGE_PIXELS = 16_000_000


def raster_image(data: bytes) -> bool:
    return (
        data.startswith((b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", b"GIF87a", b"GIF89a",
                         b"II*\x00", b"MM\x00*"))
        or data.startswith(b"RIFF") and data[8:12] == b"WEBP"
    )


def image_text(data: bytes) -> str | None:
    tesseract = shutil.which("tesseract")
    if not tesseract or len(data) > MAX_IMAGE_BYTES or not raster_image(data):
        return None
    try:
        width, height = imagesize.get(BytesIO(data), exif_rotation=False)
        if width <= 0 or height <= 0 or width * height > MAX_IMAGE_PIXELS:
            return None
        process = run(
            [sys.executable, "-I", "-B", str(Path(__file__).resolve()), tesseract],
            input=data,
            stdout=PIPE,
            stderr=DEVNULL,
            timeout=15,
            check=True,
        )
    except (OSError, ValueError, SubprocessError):
        return None
    return process.stdout.decode("utf-8", errors="replace").strip() or None


if __name__ == "__main__":
    # Apply limits in the worker before loading a native image parser. Tesseract receives
    # only bytes via stdin and no upstream filename, path or command-line argument.
    binary = sys.argv[1]
    resource.setrlimit(resource.RLIMIT_CPU, (10, 10))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    if sys.platform == "linux":
        resource.setrlimit(resource.RLIMIT_AS, (768 * 1024 * 1024, 768 * 1024 * 1024))
    environment = {"OMP_THREAD_LIMIT": "1"}
    if tessdata := os.environ.get("TESSDATA_PREFIX"):
        environment["TESSDATA_PREFIX"] = tessdata
    command = [binary, "stdin", "stdout", "-l", "swe+eng"]
    if sys.platform == "darwin":
        sandbox = "/usr/bin/sandbox-exec"
        home = Path.home().resolve()
        state = Path(os.environ.get("XDG_STATE_HOME", home / ".local/state")).resolve()
        profile = """(version 1) (allow default) (deny network*) (deny file-write*)
            (deny file-read-data (subpath (param "HOME")) (subpath (param "STATE")))
            (deny mach-lookup (global-name "com.apple.securityd")
                              (global-name "com.apple.securityd.xpc"))"""
        command = [sandbox, "-D", f"HOME={home}", "-D", f"STATE={state}", "-p", profile, *command]
    os.execve(command[0], command, environment)
