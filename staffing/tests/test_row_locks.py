"""
Tests that the row locks of the staffing changes really keep a second connection out.

The other tests use one connection, in which a lock has no effect, so they pass without it too.
"""

from typing import TYPE_CHECKING

import pytest
from django.db import OperationalError, connection, connections, transaction
from model_bakery import baker

from events.models import Event
from staffing.services import lock_staffing, lock_users
from users.models import CustomUser


if TYPE_CHECKING:
    from collections.abc import Callable

    from django.db.models import Model


@pytest.mark.skipif(connection.vendor != "postgresql", reason="SQLite has no row locks")
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("model", "lock"),
    [(Event, lock_staffing), (CustomUser, lambda pk: lock_users([pk]))],
    ids=["event", "user"],
)
def test_a_lock_blocks_a_second_connection(model: type[Model], lock: Callable[[int], None]) -> None:
    """While one transaction holds the lock, another one cannot take it."""
    row = baker.make(model)
    other = connections.create_connection("default")
    # The table name comes from the model, not from input.
    query = f"SELECT 1 FROM {model._meta.db_table} WHERE id = %s FOR UPDATE NOWAIT"  # noqa: S608
    try:
        with transaction.atomic():
            lock(row.pk)
            with other.cursor() as cursor, pytest.raises(OperationalError):
                cursor.execute(query, [row.pk])
        with other.cursor() as cursor:
            cursor.execute(query, [row.pk])
            assert cursor.fetchone() == (1,)
    finally:
        other.close()
