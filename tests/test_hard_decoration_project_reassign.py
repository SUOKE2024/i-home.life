"""硬装方案 PATCH 不得把方案挂到调用方无权访问的项目上。

漏洞在时这些用例失败，修复后通过：
``PATCH /api/hard-decoration/schemes/{id}`` 先按方案当前所属项目做
``verify_project_access``，再把原始 JSON 里每个对得上的属性写回去，其中包含
``project_id``。调用方只要拥有自己的方案、并知道另一个客户的项目 id，就能把
地面 / 墙面 / 吊顶方案写进对方的项目。

修复若只是在写入前再查一次「当前」项目，这些断言仍然失败：被授权的对象是
源项目，落库后的归属必须仍是源项目，不能变成请求体里的目标项目。

本模块没有第二条会在鉴权之后拷贝客户端 ``project_id`` 的写接口。地面、墙面、
吊顶只有创建和列表；创建时路径上的 ``scheme_id`` 会覆盖请求体。它们作为方案的
子记录一并断言：方案被挪走时，这三份数据会跟着出现在受害者的项目里。
"""

import uuid

import pytest
from httpx import AsyncClient


def _phone() -> str:
    return f"139{uuid.uuid4().int % 100_000_000:08d}"


async def _register(client: AsyncClient, name: str, role: str = "homeowner") -> tuple[str, dict, str]:
    resp = await client.post(
        "/api/auth/register",
        json={"phone": _phone(), "name": name, "password": "test123456", "role": role},
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    token = body["access_token"]
    return token, {"Authorization": f"Bearer {token}"}, body["user"]["id"]


async def _create_project(client: AsyncClient, headers: dict, name: str) -> str:
    resp = await client.post(
        "/api/projects",
        json={"name": name, "total_area": 88.0},
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


async def _create_scheme(client: AsyncClient, headers: dict, project_id: str, room_name: str) -> str:
    resp = await client.post(
        "/api/hard-decoration/schemes",
        json={
            "project_id": project_id,
            "room_name": room_name,
            "scheme_type": "floor",
            "floor_area": 18.0,
            "wall_area": 42.0,
            "ceiling_area": 18.0,
            "notes": "attacker-controlled-finish-notes",
        },
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


async def _add_children(client: AsyncClient, headers: dict, scheme_id: str) -> dict[str, str]:
    floor = await client.post(
        f"/api/hard-decoration/schemes/{scheme_id}/floors",
        json={
            "scheme_id": scheme_id,
            "material_type": "tile",
            "material_spec": "attacker-floor-spec",
            "pattern": "直铺",
            "coverage_area": 18.0,
            "unit_price": 120.0,
        },
        headers=headers,
    )
    assert floor.status_code == 201, floor.text
    wall = await client.post(
        f"/api/hard-decoration/schemes/{scheme_id}/walls",
        json={
            "scheme_id": scheme_id,
            "finish_type": "paint",
            "color_name": "attacker-wall-color",
            "coverage_area": 42.0,
            "unit_price": 36.0,
        },
        headers=headers,
    )
    assert wall.status_code == 201, wall.text
    ceiling = await client.post(
        f"/api/hard-decoration/schemes/{scheme_id}/ceilings",
        json={
            "scheme_id": scheme_id,
            "ceiling_type": "suspended",
            "material": "attacker-ceiling-material",
            "total_area": 18.0,
            "unit_price": 200.0,
        },
        headers=headers,
    )
    assert ceiling.status_code == 201, ceiling.text
    return {
        "floor_id": floor.json()["id"],
        "wall_id": wall.json()["id"],
        "ceiling_id": ceiling.json()["id"],
    }


def _ids(payload: list) -> set[str]:
    return {item["id"] for item in payload}


@pytest.mark.asyncio
async def test_patch_cannot_attach_owned_scheme_to_another_customers_project(client: AsyncClient):
    """业主 A 把自己的硬装方案 PATCH 到业主 B 的项目后，方案仍只属于 A。

    请求同时改房间名，用来卡住「整包拒绝」和「丢掉 project_id、其余字段照常更新」
    两种修法都能满足的安全结果：无论响应码是多少，B 的项目里都不能出现这条方案，
    A 仍能按原项目读到它。只在写入前再校验一次源项目、然后仍然拷贝 project_id
    的修法过不了这里。
    """
    _, headers_a, _ = await _register(client, "SchemeOwner")
    _, headers_b, _ = await _register(client, "VictimOwner")
    project_a = await _create_project(client, headers_a, "业主A的项目")
    project_b = await _create_project(client, headers_b, "业主B的项目")
    scheme_id = await _create_scheme(client, headers_a, project_a, "客厅")
    children = await _add_children(client, headers_a, scheme_id)

    # B 的项目列表对 A 不可读，确认 A 对目标项目没有 owner/admin 访问权。
    denied = await client.get(f"/api/projects/{project_b}", headers=headers_a)
    assert denied.status_code == 403, denied.text

    patched = await client.patch(
        f"/api/hard-decoration/schemes/{scheme_id}",
        json={
            "project_id": project_b,
            "room_name": "被搬到别人项目的客厅",
            "notes": "attacker-controlled-finish-notes",
        },
        headers=headers_a,
    )
    # 成功的更新可以忽略 project_id；拒绝也可以。两种都不能把方案挂到 B。
    assert patched.status_code in (200, 400, 403, 422), patched.text
    if patched.status_code == 200:
        assert patched.json()["project_id"] == project_a
        assert patched.json()["id"] == scheme_id

    owned = await client.get(
        f"/api/hard-decoration/schemes/project/{project_a}",
        headers=headers_a,
    )
    assert owned.status_code == 200, owned.text
    assert scheme_id in _ids(owned.json())
    stored = next(item for item in owned.json() if item["id"] == scheme_id)
    assert stored["project_id"] == project_a

    detail = await client.get(
        f"/api/hard-decoration/schemes/{scheme_id}",
        headers=headers_a,
    )
    assert detail.status_code == 200, detail.text
    assert detail.json()["project_id"] == project_a

    victim_list = await client.get(
        f"/api/hard-decoration/schemes/project/{project_b}",
        headers=headers_b,
    )
    assert victim_list.status_code == 200, victim_list.text
    assert scheme_id not in _ids(victim_list.json())

    victim_detail = await client.get(
        f"/api/hard-decoration/schemes/{scheme_id}",
        headers=headers_b,
    )
    assert victim_detail.status_code in (403, 404), victim_detail.text

    for suffix, child_id in (
        ("floors", children["floor_id"]),
        ("walls", children["wall_id"]),
        ("ceilings", children["ceiling_id"]),
    ):
        victim_children = await client.get(
            f"/api/hard-decoration/schemes/{scheme_id}/{suffix}",
            headers=headers_b,
        )
        assert victim_children.status_code in (403, 404), victim_children.text
        owner_children = await client.get(
            f"/api/hard-decoration/schemes/{scheme_id}/{suffix}",
            headers=headers_a,
        )
        assert owner_children.status_code == 200, owner_children.text
        assert child_id in _ids(owner_children.json())


@pytest.mark.asyncio
async def test_patch_project_id_alone_does_not_move_scheme(client: AsyncClient):
    """只提交 project_id（攻击路径里的请求体）同样不能改变归属。"""
    _, headers_a, _ = await _register(client, "SchemeOwnerOnlyId")
    _, headers_b, _ = await _register(client, "VictimOwnerOnlyId")
    project_a = await _create_project(client, headers_a, "仅改id的源项目")
    project_b = await _create_project(client, headers_b, "仅改id的目标项目")
    scheme_id = await _create_scheme(client, headers_a, project_a, "主卧")

    patched = await client.patch(
        f"/api/hard-decoration/schemes/{scheme_id}",
        json={"project_id": project_b},
        headers=headers_a,
    )
    assert patched.status_code in (200, 400, 403, 422), patched.text

    owned = await client.get(
        f"/api/hard-decoration/schemes/project/{project_a}",
        headers=headers_a,
    )
    assert owned.status_code == 200, owned.text
    assert scheme_id in _ids(owned.json())
    assert all(item["project_id"] == project_a for item in owned.json() if item["id"] == scheme_id)

    victim_list = await client.get(
        f"/api/hard-decoration/schemes/project/{project_b}",
        headers=headers_b,
    )
    assert victim_list.status_code == 200, victim_list.text
    assert scheme_id not in _ids(victim_list.json())

    victim_detail = await client.get(
        f"/api/hard-decoration/schemes/{scheme_id}",
        headers=headers_b,
    )
    assert victim_detail.status_code in (403, 404), victim_detail.text


@pytest.mark.asyncio
async def test_destination_member_cannot_import_their_own_scheme(client: AsyncClient):
    """目标项目的协作成员不是 owner，也不能把自己的方案挂进去。

    设计师对目标项目已有协作读权限。硬装方案的创建和地面/墙面/吊顶写入仍只放行
    owner/admin。若修复改成「调用方能读目标项目就可以改 project_id」，本用例失败：
    被授权读取的项目不是被授权写入方案归属的项目。
    """
    _, headers_a, user_a = await _register(client, "DesignerMember", role="designer")
    _, headers_b, _ = await _register(client, "DestinationOwner")
    project_a = await _create_project(client, headers_a, "设计师自己的项目")
    project_b = await _create_project(client, headers_b, "邀请了设计师的项目")
    scheme_id = await _create_scheme(client, headers_a, project_a, "书房")
    children = await _add_children(client, headers_a, scheme_id)

    added = await client.post(
        f"/api/projects/{project_b}/members",
        json={"user_id": user_a, "role": "designer"},
        headers=headers_b,
    )
    assert added.status_code == 201, added.text

    # 成员可以读目标项目的方案列表，但不能因此获得写入归属的权利。
    readable = await client.get(
        f"/api/hard-decoration/schemes/project/{project_b}",
        headers=headers_a,
    )
    assert readable.status_code == 200, readable.text
    assert scheme_id not in _ids(readable.json())

    patched = await client.patch(
        f"/api/hard-decoration/schemes/{scheme_id}",
        json={"project_id": project_b, "room_name": "书房"},
        headers=headers_a,
    )
    assert patched.status_code in (200, 400, 403, 422), patched.text
    if patched.status_code == 200:
        assert patched.json()["project_id"] == project_a

    owned = await client.get(
        f"/api/hard-decoration/schemes/project/{project_a}",
        headers=headers_a,
    )
    assert owned.status_code == 200, owned.text
    assert scheme_id in _ids(owned.json())

    victim_list = await client.get(
        f"/api/hard-decoration/schemes/project/{project_b}",
        headers=headers_b,
    )
    assert victim_list.status_code == 200, victim_list.text
    assert scheme_id not in _ids(victim_list.json())

    for suffix, child_id in (
        ("floors", children["floor_id"]),
        ("walls", children["wall_id"]),
        ("ceilings", children["ceiling_id"]),
    ):
        victim_children = await client.get(
            f"/api/hard-decoration/schemes/{scheme_id}/{suffix}",
            headers=headers_b,
        )
        assert victim_children.status_code in (403, 404), victim_children.text
        owner_children = await client.get(
            f"/api/hard-decoration/schemes/{scheme_id}/{suffix}",
            headers=headers_a,
        )
        assert owner_children.status_code == 200, owner_children.text
        assert child_id in _ids(owner_children.json())
