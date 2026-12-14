"""Start the API using HOST and PORT loaded from the project environment."""

import os
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE_DIR / "src"))
os.chdir(BASE_DIR)


def main() -> None:
    import uvicorn

    from estimation_bot.config import settings

    uvicorn.run("estimation_bot.main:app", app_dir="src", host=settings.host, port=settings.port)


if __name__ == "__main__":
    main()
