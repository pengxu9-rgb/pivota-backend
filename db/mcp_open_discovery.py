"""Shared self-service registration limits and a separate, revocable client registry."""
import json

from services import mcp_open_discovery as discovery


class RegistrationLimited(Exception):
    pass


async def register(record, origin):
    from db.database import database

    # Always lock in the same order. One transaction reserves all three slots and
    # inserts the client, or none. Hot, invalid or saturated storage fails closed.
    async with database.transaction():
        await database.execute("SET LOCAL lock_timeout = '500ms'")
        await database.execute("SET LOCAL statement_timeout = '1s'")
        now = int(await database.fetch_val("SELECT EXTRACT(epoch FROM clock_timestamp())"))
        for name, (seconds, maximum) in discovery.LIMITS.items():
            window = now // seconds
            row = await database.fetch_one(
                """
                INSERT INTO public.mcp_open_discovery_quotas AS q (bucket, window_id, hits)
                VALUES (:bucket, :window_id, 1)
                ON CONFLICT (bucket) DO UPDATE SET
                    window_id = excluded.window_id,
                    hits = CASE WHEN q.window_id = excluded.window_id THEN q.hits + 1 ELSE 1 END
                WHERE q.window_id < excluded.window_id
                   OR (q.window_id = excluded.window_id AND q.hits < :maximum)
                RETURNING hits
                """,
                {"bucket": origin if name == "origin" else name, "window_id": window, "maximum": maximum},
            )
            if row is None:
                raise RegistrationLimited(name)
            if name == "minute" and row["hits"] == 1:
                await database.execute(
                    """DELETE FROM public.mcp_open_discovery_quotas
                       WHERE bucket NOT IN ('minute', 'day') AND window_id < :window_id""",
                    {"window_id": window},
                )
        await database.execute(
            """INSERT INTO public.mcp_open_discovery_clients
               (client_id, client_secret_hash, redirect_uris, token_endpoint_auth_method, client_name, created_at)
               VALUES (:client_id, :secret, :redirect_uris, :method, :name, :created_at)""",
            {"client_id": record["client_id"], "secret": record["client_secret_hash"],
             "redirect_uris": json.dumps(record["redirect_uris"]), "method": record["token_endpoint_auth_method"],
             "name": record["client_name"], "created_at": now},
        )


async def get_client(client_id):
    from db.database import database

    row = await database.fetch_one(
        """SELECT client_id, client_secret_hash, redirect_uris, token_endpoint_auth_method, client_name, created_at
           FROM public.mcp_open_discovery_clients WHERE client_id = :client_id AND disabled_at IS NULL""",
        {"client_id": client_id},
    )
    if not row:
        return None
    client = dict(row)
    if isinstance(client["redirect_uris"], str):
        client["redirect_uris"] = json.loads(client["redirect_uris"])
    return client
