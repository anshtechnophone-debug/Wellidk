"""Add persistent per-group quote settings."""

from alembic import op
import sqlalchemy as sa

revision = "0011_quote_group_settings"
down_revision = "9a72d8c4f310"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if not sa.inspect(op.get_bind()).has_table("quote_group_settings"):
        op.create_table(
            "quote_group_settings",
            sa.Column("chat_id", sa.BigInteger(), primary_key=True),
            sa.Column("background_color", sa.String(32), nullable=False, server_default="#34233f"),
            sa.Column("media_default", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("show_reply", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column("image_format", sa.String(8), nullable=False, server_default="sticker"),
            sa.Column("ratings_enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column("privacy_enabled", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("partial_mode", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("emoji_style", sa.String(16), nullable=False, server_default="classic"),
        )


def downgrade() -> None:
    if sa.inspect(op.get_bind()).has_table("quote_group_settings"):
        op.drop_table("quote_group_settings")
