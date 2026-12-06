"""测试辅助：直接落库创建平台管理员并签发 token（register 已禁止自注册 admin）。

供应商名录写入（POST /api/procurement/suppliers）仅平台管理员可用，
需要预置供应商的用例经此获取管理员请求头。
"""

import uuid

from app.auth.paseto_handler import create_token
from app.database import async_session
from app.models.user import User


async def platform_admin_headers() -> dict:
    user_id = str(uuid.uuid4())
    phone = f"100{uuid.uuid4().int % 100000000:08d}"
    async with async_session() as db:
        db.add(User(id=user_id, phone=phone, name="平台管理员", role="admin", hashed_password="x"))
        await db.commit()
    return {"Authorization": f"Bearer {create_token(user_id, 'admin')}"}
