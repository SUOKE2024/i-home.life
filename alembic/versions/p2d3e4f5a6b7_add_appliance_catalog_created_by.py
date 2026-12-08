"""appliance_categories / appliances 增 created_by — 全局电器目录写入归属

Revision ID: p2d3e4f5a6b7
Revises: o1c2d3e4f5a6
Create Date: 2026-12-08

全局目录写入仅限 admin / supplier；供应商只能修改/删除自己创建的条目，
历史行 created_by 为空，仅 admin 可改。

幂等：列已存在则跳过。
回滚：drop column（SQLite 走 batch）。
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "p2d3e4f5a6b7"
down_revision: Union[str, None] = "o1c2d3e4f5a6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_TABLES = ("appliance_categories", "appliances")
_COLUMN = "created_by"


def _has_column(table: str) -> bool:
    inspector = sa.inspect(op.get_bind())
    try:
        return _COLUMN in {c["name"] for c in inspector.get_columns(table)}
    except Exception:
        return False


def upgrade() -> None:
    for table in _TABLES:
        if _has_column(table):
            print(f"  skip: {table}.{_COLUMN} already exists")
            continue
        op.add_column(table, sa.Column(_COLUMN, sa.String(36), nullable=True))
        print(f"  added: {table}.{_COLUMN}")


def downgrade() -> None:
    for table in _TABLES:
        if not _has_column(table):
            print(f"  skip: {table}.{_COLUMN} not exists")
            continue
        with op.batch_alter_table(table) as batch_op:
            batch_op.drop_column(_COLUMN)
        print(f"  dropped: {table}.{_COLUMN}")
