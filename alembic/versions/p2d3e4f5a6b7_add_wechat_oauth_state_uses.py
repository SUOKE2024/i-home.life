"""新增 wechat_oauth_state_uses 表 — 微信扫码登录 state 一次性核销

Revision ID: p2d3e4f5a6b7
Revises: o1c2d3e4f5a6
Create Date: 2026-12-06

state 签名只证明「由本服务签发」，不证明「由当前浏览器发起」且可重复使用。
/wechat/login 在去微信换 code 之前以 nonce 主键 INSERT 核销，唯一约束裁决并发重放。

幂等：表已存在（create_all 建表场景）则跳过。
回滚：downgrade 直接 drop_table（核销记录仅在 state 有效期内有意义）。
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "p2d3e4f5a6b7"
down_revision: Union[str, None] = "o1c2d3e4f5a6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_TABLE = "wechat_oauth_state_uses"


def _has_table(table_name: str) -> bool:
    inspector = sa.inspect(op.get_bind())
    try:
        return table_name in inspector.get_table_names()
    except Exception:
        return False


def upgrade() -> None:
    if _has_table(_TABLE):
        print(f"  skip: {_TABLE} already exists")
        return

    op.create_table(
        _TABLE,
        sa.Column("nonce", sa.String(32), primary_key=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("consumed_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )
    op.create_index(f"ix_{_TABLE}_expires_at", _TABLE, ["expires_at"])
    print(f"  created: {_TABLE} (微信 state 核销)")


def downgrade() -> None:
    if not _has_table(_TABLE):
        print(f"  skip: {_TABLE} not exists")
        return
    op.drop_table(_TABLE)
    print(f"  dropped: {_TABLE}")
