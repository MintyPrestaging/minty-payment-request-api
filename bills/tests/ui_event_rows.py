"""Reading ``ui_event`` rows in tests without the ``UiEvent`` model: this service pins minty-db
v0.28, whose models and packaged schema predate the table (v0.39). Rows are read with SQL; where
the test database has no ``ui_event`` table (CI builds it from the pinned schema) the row checks
skip, and run again once the pin moves to v0.39."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from django.db import connection
from minty_shared.django import ui_events


def ui_event_rows(**where) -> list[SimpleNamespace]:
    schema = ui_events._schema()
    with connection.cursor() as cursor:
        cursor.execute("select to_regclass(%s)", [f"{schema}.ui_event"])
        if cursor.fetchone()[0] is None:
            pytest.skip("the test database has no ui_event (minty-db v0.39; this service pins v0.28)")
        clause = " and ".join(f"{column} = %s" for column in where) or "true"
        cursor.execute(
            f"select * from {schema}.ui_event where {clause} order by occurred_at", list(where.values())
        )
        names = [d[0] for d in cursor.description]
        return [SimpleNamespace(**dict(zip(names, row))) for row in cursor.fetchall()]
