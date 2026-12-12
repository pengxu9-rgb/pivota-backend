"""The sandbox's ``provision`` service: its own small FastAPI app, run as ``uvicorn provision_app:app``.

Design: the sandbox portal provisioning design, rev 2.3, section 4.1 "Entry point [C3]".

It shares the backend image with ``web`` but none of ``main``'s start-up: ``main.app_lifespan`` runs DDL under
an advisory lock and starts workers, schedulers and loops, none of which belong in a public service with a
narrow database role. This app's lifespan does exactly these things:

  1. ``require_platform_env()``, then refuse to start unless the environment is ``sandbox``;
  2. ``enforce_sandbox_guard()`` (config/sandbox_guard.py: no real money, no store fetch, no prod reference);
  3. ``sandbox_provision.check_start_settings()``: refuse to start with an empty reserved-issuer set, and, when
     the service is enabled, without its pinned keys, its owner secret or its refused load-balancer digests;
  4. connect the database pool with ``connect_database_with_timeout``;
  5. on shutdown, disconnect it.

It does not import ``main``, mounts one router (routes/sandbox_provision.py), and never calls an ``ensure_*``
DDL helper: its tables come from migrations (312 and the sandbox's schema). tests/test_sandbox_provision_app.py
pins all of that, the route set included.
"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI

from config.platform import SANDBOX, require_platform_env
from config.sandbox_guard import enforce_sandbox_guard
from routes import sandbox_provision
from utils.database_readiness import connect_database_with_timeout

logger = logging.getLogger("provision_app")
# `databases` logs every statement WITH its arguments at DEBUG (key hashes and prefixes included). This service
# never lets that through, whatever level the root logger is given.
logging.getLogger("databases").setLevel(logging.INFO)

DB_CONNECT_TIMEOUT_SECONDS = 15


@asynccontextmanager
async def lifespan(_app: FastAPI):
    resolved = require_platform_env()
    if resolved != SANDBOX:
        raise RuntimeError("provision_app serves only the sandbox (PIVOTA_ENV=sandbox); refusing to start")
    enforce_sandbox_guard()
    sandbox_provision.check_start_settings()
    db = sandbox_provision.database
    await connect_database_with_timeout(DB_CONNECT_TIMEOUT_SECONDS, db=db)
    logger.info("provision_app started enabled=%s", sandbox_provision.enabled())
    try:
        yield
    finally:
        await db.disconnect()


app = FastAPI(title="Pivota sandbox provision", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
app.include_router(sandbox_provision.router)
