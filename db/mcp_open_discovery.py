"""Shared self-service registration limits and a separate, revocable client registry."""
import json

from services import mcp_open_discovery as discovery


class RegistrationLimited(Exception):
    pass


async def register(record, origin):
    from db.database import database

    # Always lock in the same order. One transaction reserves all quota slots and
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
                {"bucket": discovery.quota_key(name, origin), "window_id": window, "maximum": maximum},
            )
            if row is None:
                raise RegistrationLimited(name)
            if name == "minute" and row["hits"] == 1:
                await database.execute(
                    """DELETE FROM public.mcp_open_discovery_quotas
                       WHERE (length(bucket) = 64 AND window_id < :window_id)
                          OR (bucket LIKE 'day:%' AND window_id < :day_id)""",
                    {"window_id": window, "day_id": now // 86400},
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
           FROM public.mcp_open_discovery_clients WHERE client_id = :client_id AND disabled_at IS NULL AND jsonb_array_length(redirect_uris) > 0""",
        {"client_id": client_id},
    )
    if not row:
        return None
    client = dict(row)
    if isinstance(client["redirect_uris"], str):
        client["redirect_uris"] = json.loads(client["redirect_uris"])
    return client


async def discovery_grant(client_id, account):
    from db.database import database

    # A fresh authorization after revoke must never reactivate an old code or
    # refresh token. The account ID never goes into either token ledger.
    return await database.fetch_val(
        """INSERT INTO public.mcp_open_discovery_grants (grant_id, client_id, account_ref)
           SELECT :grant_id, :client_id, u.id FROM public.shop_users u
           WHERE u.id = :account AND u.is_guest IS FALSE AND u.primary_role = 'customer'
           ON CONFLICT (account_ref, client_id) DO UPDATE SET client_id = excluded.client_id
           RETURNING grant_id""",
        {"account": account, "client_id": client_id, "grant_id": discovery.new_grant_id()},
    )


async def discovery_account(client_id, grant_id):
    from db.database import database

    return await database.fetch_val(
        """SELECT u.id FROM public.mcp_open_discovery_grants g
           JOIN public.shop_users u ON u.id = g.account_ref
           JOIN public.mcp_open_discovery_clients c USING (client_id)
           WHERE g.grant_id = :grant_id AND g.client_id = :client_id AND c.disabled_at IS NULL
             AND u.is_guest IS FALSE AND u.primary_role = 'customer'""",
        {"client_id": client_id, "grant_id": grant_id},
    )


async def discovery_apps(account):
    from db.database import database

    return await database.fetch_all(
        """SELECT c.client_id, c.client_name, g.grant_id
           FROM public.mcp_open_discovery_grants g JOIN public.mcp_open_discovery_clients c USING (client_id)
           WHERE g.account_ref = :account ORDER BY c.client_id""", {"account": account},
    )


async def revoke_discovery(account, client_id, grant_id):
    from db.database import database

    await database.execute(
        """DELETE FROM public.mcp_open_discovery_grants
           WHERE account_ref = :account AND client_id = :client_id AND grant_id = :grant_id""",
        {"account": account, "client_id": client_id, "grant_id": grant_id},
    )


async def ready():
    from db.database import database

    return await database.fetch_val(
        """SELECT to_regclass('public.mcp_open_discovery_clients') IS NOT NULL
              AND to_regclass('public.mcp_open_discovery_quotas') IS NOT NULL
              AND to_regclass('public.mcp_open_discovery_grants') IS NOT NULL
              AND to_regclass('public.shop_users') IS NOT NULL
              AND to_regclass('public.mcp_oauth_clients') IS NOT NULL"""
    )
