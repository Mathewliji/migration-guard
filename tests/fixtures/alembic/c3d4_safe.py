from alembic import op
import sqlalchemy as sa


def upgrade():
    op.execute("SET lock_timeout = '5s'")
    op.add_column("users", sa.Column("plan", sa.String(), nullable=False, server_default="free"))
    with op.get_context().autocommit_block():
        op.create_index("ix_orders_status", "orders", ["status"], postgresql_concurrently=True)


def downgrade():
    op.drop_index("ix_orders_status", table_name="orders")
    op.drop_column("users", "plan")
