"""index the few uploaded items for the catalog's upload filter

Revision ID: 0029_upload_list_index
Revises: 0028_latest_scan_tie_break
Create Date: 2026-12-23

`GET /items?artifact_source=upload` had no index to find uploads, so it walked nearly
the whole catalog for a handful of rows (22-26 s on staging). This one holds only the
uploads, so it stays tiny and adds nothing to writes of ingested items.

Built CONCURRENTLY and dropped first, like 0027: an interrupted build leaves an INVALID
index that a re-run must replace.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0029_upload_list_index"
down_revision: str | None = "0028_latest_scan_tie_break"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_DROP = "DROP INDEX CONCURRENTLY IF EXISTS idx_catalog_items_list_uploads"
_CREATE = """
    CREATE INDEX CONCURRENTLY idx_catalog_items_list_uploads
        ON catalog_items (popularity_score DESC, slug)
        WHERE archived = false AND visibility = 'public' AND source_kind = 'upload'
"""


def upgrade() -> None:
    with op.get_context().autocommit_block():
        conn = op.get_bind()
        conn.execute(sa.text(_DROP))
        conn.execute(sa.text(_CREATE))


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.get_bind().execute(sa.text(_DROP))
