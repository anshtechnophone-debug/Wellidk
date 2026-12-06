"""Add QuotLy renderer appearance preferences."""

from alembic import op
import sqlalchemy as sa

revision = "0012_quotly_appearance"
down_revision = "0011_quote_group_settings"
branch_labels = None
depends_on = None


def upgrade() -> None:
    columns = {column["name"] for column in sa.inspect(op.get_bind()).get_columns("quote_group_settings")}
    additions = (
        ("quote_style", sa.String(16), "glass"),
        ("quote_backdrop", sa.String(16), "doodle"),
        ("emoji_brand", sa.String(16), "apple"),
    )
    for name, column_type, default in additions:
        if name not in columns:
            op.add_column(
                "quote_group_settings",
                sa.Column(name, column_type, nullable=False, server_default=default),
            )


def downgrade() -> None:
    columns = {column["name"] for column in sa.inspect(op.get_bind()).get_columns("quote_group_settings")}
    for name in ("emoji_brand", "quote_backdrop", "quote_style"):
        if name in columns:
            op.drop_column("quote_group_settings", name)
