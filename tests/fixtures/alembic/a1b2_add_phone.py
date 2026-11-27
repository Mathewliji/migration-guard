"""add phone

Revision ID: a1b2
"""
from alembic import op
import sqlalchemy as sa


def upgrade():
    op.add_column("users", sa.Column("phone", sa.String(), nullable=False, default=""))
    op.create_index("ix_orders_status", "orders", ["status"])
    op.alter_column("users", "full_name", new_column_name="display_name")
    op.execute("UPDATE orders SET status = 'open'")


def downgrade():
    pass
