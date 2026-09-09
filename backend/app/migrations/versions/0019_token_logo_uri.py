"""A column for the token's ICON, distinct from its metadata document.

Revision ID: 0019_token_logo_uri
Revises: 0018_widen_mark_quality
Create Date: 2026-09-09

WHY A NEW COLUMN RATHER THAN `metadata_uri`

`tokens.metadata_uri` already exists and is the obvious place to put an
image URL, which is exactly why it must not be used for one. It means
the Metaplex metadata DOCUMENT — a JSON file describing the token, of
which the image is one field. Storing an image URL there would make the
column mean "a JSON document" or "a PNG" depending on which writer got
there first, and every future reader would have to guess.

The token resolver deliberately dropped the icon rather than borrow that
column. This is the migration that was owed.

WHAT GOES IN IT

An absolute http(s) URL to an image, as reported by the token metadata
provider. In practice these are IPFS gateway links
(`https://ipfs.io/ipfs/Qm…`), which means:

  * the host is chosen by whoever minted the token, not by us;
  * the URL is attacker-controlled text, like the symbol beside it;
  * it may be dead, enormous, or a tracking pixel.

None of that is the database's problem — it stores a string — but it is
why `String(512)` is bounded, why the resolver validates the scheme
before writing, and why the browser is told not to send a referrer when
it loads one. A row here is a claim by a third party, not a fact.

STRICTLY ADDITIVE. One nullable column on a table holding 106 rows.
Existing rows get NULL, which correctly means "no icon known".

ROLLBACK: safe and lossless in the sense that matters — the values are a
cache of someone else's data and are re-fetchable from the provider.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0019_token_logo_uri"
down_revision = "0018_widen_mark_quality"
branch_labels = None
depends_on = None

TABLE = "tokens"
COLUMN = "logo_uri"


def _has_column(bind, table: str, column: str) -> bool:
    return bool(bind.execute(
        sa.text(
            "SELECT 1 FROM information_schema.columns "
            "WHERE table_name = :t AND column_name = :c"
        ),
        {"t": table, "c": column},
    ).scalar())


def upgrade() -> None:
    bind = op.get_bind()
    if not _has_column(bind, TABLE, "address"):
        # Table absent on this database; nothing to widen.
        return
    if _has_column(bind, TABLE, COLUMN):
        return

    op.add_column(
        TABLE,
        # 512 matches `metadata_uri`. IPFS gateway URLs are ~70
        # characters; the headroom is for data URIs and long query
        # strings, and the bound is what stops a provider handing us an
        # unbounded string to store forever.
        sa.Column(COLUMN, sa.String(512), nullable=True),
    )


def downgrade() -> None:
    bind = op.get_bind()
    if _has_column(bind, TABLE, COLUMN):
        op.drop_column(TABLE, COLUMN)
