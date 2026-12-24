"""point the Terms of service destination at the official page

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-19

The `terms` destination (the Guide's Terms of service CTA on legal answers) was seeded as
/trust, which is the security Trust Center and holds no terms. The official Terms of Service
is https://zoikostream.com/terms-of-service (approved 2026-12-19), so the row becomes an
`external_allowlisted` destination; registry.EXTERNAL_HOSTS and the client's matching list
both admit zoikostream.com. Only this one row changes.
"""
import sqlalchemy as sa
from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None

TERMS_URL = "https://zoikostream.com/terms-of-service"

_dest = sa.table("guide_destination_registry",
                 sa.column("destination_id", sa.String), sa.column("href_kind", sa.String),
                 sa.column("href_value", sa.String),
                 sa.column("updated_at", sa.DateTime(timezone=True)))


def _point_terms_at(kind: str, href: str) -> None:
    op.execute(_dest.update().where(_dest.c.destination_id == "terms")
               .values(href_kind=kind, href_value=href, updated_at=sa.func.now()))


def upgrade() -> None:
    _point_terms_at("external_allowlisted", TERMS_URL)


def downgrade() -> None:
    _point_terms_at("relative", "/trust")
