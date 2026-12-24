"""The program: python -m approval."""

import logging
import sys

import uvicorn

from approval.app import create_app
from approval.config import Settings


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    try:
        settings = Settings.from_env()
    except ValueError as error:
        sys.exit(f"The approval page can't start: {error}")
    # One process: the sessions and the count of wrong passwords are held in memory.
    uvicorn.run(create_app(settings), host="0.0.0.0", port=8080, workers=1, server_header=False)


if __name__ == "__main__":
    main()
