"""Private operator only. Read a verified pilot record from protected stdin, never argv."""
import asyncio
import json
import os
import sys


async def run():
    if os.getenv("ORDER_MAIL_ENROLL_ENABLED") != "1":
        return "disabled"
    from db.database import database
    from services.order_mail.checkout import Enrollment, enroll

    record = Enrollment(**json.loads(sys.stdin.buffer.read(8193)))
    await database.connect()
    try:
        await enroll(record)
        return "enrolled"
    finally:
        await database.disconnect()


if __name__ == "__main__":
    try:
        print(asyncio.run(run()))
    except Exception:
        raise SystemExit("enrollment_refused") from None
