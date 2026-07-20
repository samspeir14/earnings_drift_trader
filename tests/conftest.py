from __future__ import annotations

from collections.abc import Iterator

import pytest
from sqlalchemy.orm import Session

from drifttrader.data.db import init_db, make_engine, make_session_factory, session_scope


@pytest.fixture
def session() -> Iterator[Session]:
    engine = make_engine("sqlite:///:memory:")
    init_db(engine)
    factory = make_session_factory(engine)
    with session_scope(factory) as s:
        yield s
