"""service_workers 增 owner_id / review_status — 自助档案审核闸门

Revision ID: p2d3e4f5a6b7
Revises: o1c2d3e4f5a6
Create Date: 2026-12-07

自助创建的服务者档案绑定提交人（owner_id），以 pending 入库，
管理员 POST /api/workers/{id}/review 通过后才对其他用户可见并参与匹配。
存量行无法区分自报与核验数据，统一回填 pending，须管理员复核后恢复匹配。
列定义与 app/models/service_worker.py::ServiceWorker 一致。

幂等：表不存在（create_all 建表）或列已存在则跳过。
回滚：drop index + drop column（SQLite 走 batch）。
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "p2d3e4f5a6b7"
down_revision: Union[str, None] = "o1c2d3e4f5a6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_TABLE = "service_workers"


def _columns() -> set[str] | None:
    inspector = sa.inspect(op.get_bind())
    try:
        if _TABLE not in inspector.get_table_names():
            return None
        return {c["name"] for c in inspector.get_columns(_TABLE)}
    except Exception:
        return None


def upgrade() -> None:
    cols = _columns()
    if cols is None:
        print(f"  skip: {_TABLE} not exists (create_all 建表)")
        return
    new_cols = []
    if "owner_id" not in cols:
        new_cols.append(sa.Column(
            "owner_id",
            sa.String(36),
            sa.ForeignKey("users.id", name="fk_service_workers_owner_id"),
            nullable=True,
        ))
    if "review_status" not in cols:
        new_cols.append(sa.Column("review_status", sa.String(20), nullable=False, server_default="pending"))
    if not new_cols:
        print(f"  skip: {_TABLE}.owner_id/review_status already exist")
        return
    if op.get_bind().dialect.name == "sqlite":
        with op.batch_alter_table(_TABLE) as batch_op:
            for col in new_cols:
                batch_op.add_column(col)
    else:
        for col in new_cols:
            op.add_column(_TABLE, col)
    for col in new_cols:
        op.create_index(f"ix_{_TABLE}_{col.name}", _TABLE, [col.name])
        print(f"  added: {_TABLE}.{col.name}")


def downgrade() -> None:
    cols = _columns()
    if cols is None:
        print(f"  skip: {_TABLE} not exists")
        return
    drop = [c for c in ("review_status", "owner_id") if c in cols]
    for name in drop:
        op.drop_index(f"ix_{_TABLE}_{name}", table_name=_TABLE)
    if drop:
        with op.batch_alter_table(_TABLE) as batch_op:
            for name in drop:
                batch_op.drop_column(name)
        print(f"  dropped: {_TABLE}.{', '.join(drop)}")
