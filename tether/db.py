"""
Connections come from a pool (settings.DATABASES). A request's connection goes back to it when
the request ends; code that waits for a long time, or runs outside a request, has to give it back
itself, or the pool runs out.
"""

from asgiref.sync import sync_to_async
from django.db import connection


def _release() -> None:
    if not connection.in_atomic_block:  # (Tests run in a transaction that must stay open.)
        connection.close()


async def release_db() -> None:
    """Give this context's database connection back. The next query takes one again."""
    await sync_to_async(_release)()
