from datetime import datetime

from sqlalchemy import DateTime, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class WeChatOAuthStateUse(Base):
    """微信扫码登录 state 核销记录（nonce 主键 = 一次性）。

    主键唯一约束是并发核销的唯一裁决点：多 worker 同时提交同一 state 时只有一个 INSERT 能提交，
    其余在去微信换 code 之前即被拒绝。expires_at 之后的行可清理（state 签名届时已过期）。
    """

    __tablename__ = "wechat_oauth_state_uses"

    nonce: Mapped[str] = mapped_column(String(32), primary_key=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    consumed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
