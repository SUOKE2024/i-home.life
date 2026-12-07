"""共享建材目录写入（POST /api/materials[/categories]）需 material:write，默认仅 supplier/admin。"""

import uuid

from httpx import AsyncClient


async def catalog_publisher_headers(client: AsyncClient) -> dict:
    resp = await client.post(
        "/api/auth/register",
        json={
            "phone": "137" + f"{uuid.uuid4().int % 10**8:08d}",
            "name": "目录供应商",
            "password": "test123456",
            "role": "supplier",
        },
    )
    assert resp.status_code == 201, resp.text
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}
