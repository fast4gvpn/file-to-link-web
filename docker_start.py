"""Prepare data/upload directories and start Uvicorn."""

import os
import sys
from pathlib import Path


def ensure_dir(path_str: str, is_root: bool):
    p = Path(path_str)
    p.mkdir(parents=True, exist_ok=True)
    if is_root:
        fd = os.open(str(p), os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fchown(fd, 10001, 10001)
            os.fchmod(fd, (os.fstat(fd).st_mode & 0o777) | 0o700)
        finally:
            os.close(fd)


def main():
    is_root = hasattr(os, "geteuid") and os.geteuid() == 0
    ensure_dir("/app/uploads", is_root)
    ensure_dir("/app/data", is_root)

    if is_root:
        os.setgroups([])
        os.setgid(10001)
        os.setuid(10001)
        os.environ["HOME"] = "/home/bot"

    os.execv(
        sys.executable,
        [
            sys.executable,
            "-m",
            "uvicorn",
            "app.main:app",
            "--host",
            "0.0.0.0",
            "--port",
            os.getenv("PORT") or "8000",
            "--workers",
            "1",
            "--proxy-headers",
            "--forwarded-allow-ips",
            "*",
            "--log-level",
            "info",
        ],
    )


if __name__ == "__main__":
    main()
