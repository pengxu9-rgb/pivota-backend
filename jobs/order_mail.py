"""One bounded private queue tick. Keep process output free of provider payloads."""
import asyncio
import os
import logging


async def run():
    if os.getenv("ORDER_MAIL_WORKER_ENABLED") != "1":
        return {"worker": "disabled"}
    for name in ("botocore", "boto3", "urllib3", "databases"):
        logging.getLogger(name).setLevel(logging.WARNING)
    from db.database import database
    from services.order_mail.ses import tick
    await database.connect()
    try:
        return await tick()
    finally:
        await database.disconnect()


if __name__ == "__main__":
    try:
        print(asyncio.run(run()))
    except Exception:
        raise SystemExit("mail_worker_unavailable") from None
