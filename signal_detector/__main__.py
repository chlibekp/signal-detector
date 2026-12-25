import logging
import os

import uvicorn

from .app import create_app
from .config import AppConfig

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)  # would log the Discord webhook URL
cfg, host = AppConfig(), os.environ.get("HOST", "127.0.0.1")
if host not in ("127.0.0.1", "::1", "localhost") and not cfg.api_token:
    logging.getLogger(__name__).warning("Listening on %s without API_TOKEN: anyone who can reach it can create events and change settings", host)
uvicorn.run(create_app(cfg), host=host, port=int(os.environ.get("PORT", "8000")))
