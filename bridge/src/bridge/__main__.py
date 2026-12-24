"""The program: python -m bridge."""

import logging
import sys
from datetime import datetime

import uvicorn

from bridge.app import create_app
from bridge.config import Settings
from bridge.erp import ErpClient
from bridge.store import Store, erp_audit
from bridge.tools import build_tools
from bridge.worker import Worker


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    # One line per ERP call says nothing: the audit log has them all.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    try:
        settings = Settings.from_env()
    except ValueError as error:
        sys.exit(f"The bridge can't start: {error}")

    def clock() -> datetime:
        return datetime.now(settings.timezone)

    store = Store.from_settings(settings)
    erp = ErpClient(settings, on_call=erp_audit(store))
    tools = build_tools(erp, store, settings, clock)
    worker = Worker(store, erp, settings.limits, clock)
    app = create_app(settings, tools, worker)
    # One process, because there must be only one worker.
    uvicorn.run(app, host="0.0.0.0", port=8080, workers=1, timeout_graceful_shutdown=5)


if __name__ == "__main__":
    main()
