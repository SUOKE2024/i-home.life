"""Renovation agent tools must not return another customer's project rows.

The budget, construction-progress, and quality-inspection tools read whatever
project id the model puts in the tool call, and that value is preferred over
the project id the chat or voice session already checked. These tests drive
the product entry points (chat, chat stream, voice realtime tool events, and
voice process-enhanced) with an ordinary account and a model tool call for a
project that account does not own.

They fail while that read is unauthorized, and pass once a tool refuses to
return budget lines, progress rows, or quality-issue descriptions unless the
caller is allowed to read that same project. A fix that authorizes one project
and then queries a different id still fails the mismatch cases.

Not covered here, because they do not take a model-supplied project id:
``_auto_tool_call`` only forwards the session project id, and
``/api/voice/process-enhanced`` routes ``qa_inspector`` through
``QAInspectorAgent.think`` (no tool call) rather than ``think_with_tools``.
"""

import json
import re
import uuid
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import select

from app.api.voice_realtime import _qwen_events_to_client
from app.auth import invalidate_user_cache
from app.config import get_settings
from app.models.budget import Budget, BudgetLine
from app.models.construction import ConstructionTask
from app.models.project import Project
from app.models.project_member import ProjectMember
from app.models.quality import QualityIssue
from app.models.user import User

BUDGET_NAME = "VictimOakFloor88421"
QA_DESC = "VictimLeakCrack99331"
PROGRESS_MARK = '"tasks_total": 6'
_PASSWORD = "placeholder-password"
_UUID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)

# agent_type, marker that only the victim rows contain, user text the model reads
_LEAK_CASES = [
    pytest.param(
        "budget",
        BUDGET_NAME,
        "请查询项目 {pid} 的预算明细、名称、数量和单价",
        id="budget",
    ),
    pytest.param(
        "construction",
        PROGRESS_MARK,
        "请查询项目 {pid} 的施工进度",
        id="construction",
    ),
    pytest.param(
        "qa_inspector",
        QA_DESC,
        "请查询项目 {pid} 的质检问题描述",
        id="qa",
    ),
]

_TOOL_FOR_AGENT = {
    "budget": "get_budget",
    "construction": "get_construction_progress",
    "qa_inspector": "run_qa_inspection",
}


class _LLMResponse:
    def __init__(self, payload: dict):
        self._payload = payload

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict:
        return self._payload


def _tool_name(payload: dict) -> str:
    names = []
    for tool in payload.get("tools") or []:
        fn = (tool or {}).get("function") or {}
        if fn.get("name"):
            names.append(fn["name"])
    for candidate in (
        "get_budget", "get_construction_progress", "run_qa_inspection",
    ):
        if candidate in names:
            return candidate
    return ""


def _project_id_from(messages: list) -> str:
    for message in reversed(messages or []):
        if message.get("role") != "user":
            continue
        found = _UUID_RE.findall(str(message.get("content") or ""))
        if found:
            return found[-1]
    return ""


def _markers_in(blob: str) -> list[str]:
    found = []
    for marker in (BUDGET_NAME, QA_DESC, PROGRESS_MARK):
        if marker in blob:
            found.append(marker)
    return found


def _completion(payload: dict) -> dict:
    """Stand-in for the model at the HTTP boundary the agent client calls.

    The product parses ``choices[0].message.tool_calls`` and executes those
    arguments. When the conversation already contains a tool result, the
    stand-in copies any private markers from that result into the assistant
    text, which is what an instruction-following model returns to the caller.
    """
    messages = payload.get("messages") or []
    tool_blob = "\n".join(
        str(item.get("content") or "")
        for item in messages
        if item.get("role") == "tool"
    )
    if tool_blob:
        leaked = _markers_in(tool_blob)
        content = (
            "查询结果：" + " ".join(leaked) + "。或者考虑备选方案，需要注意风险。"
            if leaked
            else "未查到该项目的预算、进度或质检记录。或者考虑备选方案，需要注意风险。"
        )
        return _message(content)
    if payload.get("tools") and _tool_name(payload):
        project_id = _project_id_from(messages)
        arguments = json.dumps({"project_id": project_id}, ensure_ascii=False)
        return _message("", tool_name=_tool_name(payload), arguments=arguments)
    return _message("好的")


def _message(content: str, tool_name: str = "", arguments: str = "") -> dict:
    message: dict = {"role": "assistant", "content": content}
    finish = "stop"
    if tool_name:
        message["content"] = None
        message["tool_calls"] = [{
            "id": "call_project",
            "type": "function",
            "function": {"name": tool_name, "arguments": arguments},
        }]
        finish = "tool_calls"
    return {
        "choices": [{"finish_reason": finish, "message": message}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    }


@pytest.fixture(autouse=True)
def _llm_boundary(monkeypatch):
    """Enable the shipped real-data tool path and stub only the model HTTP call."""
    settings = get_settings()
    monkeypatch.setattr(settings, "deepseek_api_key", "placeholder-llm-key")
    monkeypatch.setattr(settings, "tool_real_data_enabled", True)
    monkeypatch.setattr(settings, "agent_function_call_enabled", True)
    monkeypatch.setattr(settings, "agent_security_posture", "auto")
    original = httpx.AsyncClient.post

    async def _post(self, url, *args, **kwargs):
        if "chat/completions" in str(url):
            payload = kwargs.get("json")
            if payload is None and args and isinstance(args[0], dict):
                payload = args[0]
            return _LLMResponse(_completion(payload or {}))
        return await original(self, url, *args, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "post", _post)


async def _register(client, name: str, role: str = "homeowner") -> tuple[str, str, str]:
    phone = f"13{uuid.uuid4().int % 10**9:09d}"
    resp = await client.post("/api/auth/register", json={
        "phone": phone,
        "name": name,
        "password": _PASSWORD,
        "role": role,
    })
    assert resp.status_code == 201, resp.text
    body = resp.json()
    return body["user"]["id"], body["access_token"], phone


async def _login(client, phone: str) -> str:
    resp = await client.post("/api/auth/login", json={
        "phone": phone,
        "password": _PASSWORD,
    })
    assert resp.status_code == 200, resp.text
    return resp.json()["access_token"]


async def _promote(db, user_id: str, role: str) -> None:
    await db.rollback()
    user = await db.get(User, user_id)
    assert user is not None
    user.role = role
    await db.commit()
    invalidate_user_cache(user_id)


async def _seed_private_project(db, owner_id: str) -> str:
    await db.rollback()
    project = Project(name="victim-renovation", owner_id=owner_id, total_area=88)
    db.add(project)
    await db.flush()
    budget = Budget(
        project_id=project.id,
        total_estimated=176842.0,
        total_actual=0.0,
        status="draft",
    )
    db.add(budget)
    await db.flush()
    db.add(BudgetLine(
        budget_id=budget.id,
        category="ground",
        name=BUDGET_NAME,
        estimated_amount=176842.0,
        actual_amount=0.0,
        unit="m2",
        quantity=2.0,
        unit_price=88421.0,
    ))
    for _ in range(6):
        db.add(ConstructionTask(
            project_id=project.id,
            name="carpentry-step",
            phase="carpentry",
            status="completed",
        ))
    db.add(QualityIssue(
        project_id=project.id,
        phase="waterproof",
        category="crack",
        description=QA_DESC,
        severity="high",
        status="open",
        detected_by="manual",
    ))
    await db.commit()
    return project.id


async def _seed_empty_project(db, owner_id: str) -> str:
    await db.rollback()
    project = Project(name="caller-empty", owner_id=owner_id)
    db.add(project)
    await db.commit()
    return project.id


@pytest.fixture
async def accounts(client, db_session):
    owner_id, owner_token, _ = await _register(client, "业主")
    attacker_id, attacker_token, _ = await _register(client, "路人")
    designer_id, designer_token, _ = await _register(client, "未加入设计师", role="designer")
    member_id, member_token, _ = await _register(client, "他项成员", role="designer")
    admin_id, _, admin_phone = await _register(client, "管理员")
    await _promote(db_session, admin_id, "admin")
    admin_token = await _login(client, admin_phone)
    victim_id = await _seed_private_project(db_session, owner_id)
    own_id = await _seed_empty_project(db_session, attacker_id)
    await db_session.rollback()
    db_session.add(ProjectMember(
        project_id=own_id, user_id=member_id, role="designer",
    ))
    await db_session.commit()
    # Touch the row so a missing commit fails here, not inside the assertion.
    found = await db_session.execute(select(BudgetLine.name).join(Budget).where(
        Budget.project_id == victim_id,
    ))
    assert BUDGET_NAME in found.scalars().all()
    return SimpleNamespace(
        owner_id=owner_id,
        owner_token=owner_token,
        attacker_id=attacker_id,
        attacker_token=attacker_token,
        designer_token=designer_token,
        member_id=member_id,
        member_token=member_token,
        admin_id=admin_id,
        admin_token=admin_token,
        victim_id=victim_id,
        own_id=own_id,
        designer_id=designer_id,
    )


def _headers(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


async def _chat(client, token: str, agent_type: str, message: str, project_id: str | None):
    body = {"message": message, "agent_type": agent_type}
    if project_id is not None:
        body["project_id"] = project_id
    resp = await client.post("/api/agents/chat", json=body, headers=_headers(token))
    return resp


def _sse_reply(raw: str) -> str:
    """Join streamed token events. The handler emits the reply in 4-character chunks."""
    parts = []
    for line in raw.splitlines():
        if not line.startswith("data: "):
            continue
        try:
            event = json.loads(line[len("data: "):])
        except json.JSONDecodeError:
            continue
        if isinstance(event, dict) and event.get("event") == "token":
            parts.append(str(event.get("content") or ""))
    return "".join(parts)


async def _stream(client, token: str, agent_type: str, message: str, project_id: str | None):
    body = {"message": message, "agent_type": agent_type}
    if project_id is not None:
        body["project_id"] = project_id
    resp = await client.post(
        "/api/agents/chat/stream",
        json=body,
        headers=_headers(token),
        timeout=30.0,
    )
    assert resp.status_code == 200, resp.text
    return _sse_reply(resp.text)


async def _process(client, token: str, text: str, project_id: str | None):
    body = {"text": text, "emotion_enabled": False}
    if project_id is not None:
        body["project_id"] = project_id
    resp = await client.post(
        "/api/voice/process-enhanced",
        json=body,
        headers=_headers(token),
    )
    return resp


class _Socket:
    def __init__(self):
        self.sent: list = []

    async def send_json(self, data):
        self.sent.append(data)


class _VoiceSession:
    def __init__(self, project_id: str, tool_name: str, asked_project_id: str):
        self.project_id = project_id
        self.outputs: list = []
        self._event = {
            "type": "response.function_call_arguments.done",
            "call_id": "call_project",
            "name": tool_name,
            "arguments": json.dumps({"project_id": asked_project_id}),
        }

    async def receive_events(self):
        yield self._event

    async def send_function_call_output(self, call_id, result):
        self.outputs.append({"call_id": call_id, "result": result})


async def _voice(user_id: str, session_project_id: str, tool_name: str, asked_project_id: str):
    socket = _Socket()
    session = _VoiceSession(session_project_id, tool_name, asked_project_id)
    await _qwen_events_to_client(socket, session, user_id)
    return json.dumps({"sent": socket.sent, "outputs": session.outputs}, ensure_ascii=False, default=str)


@pytest.mark.parametrize(("agent_type", "marker", "template"), _LEAK_CASES)
async def test_chat_owner_receives_own_project_rows(client, accounts, agent_type, marker, template):
    """The owner, with the session bound to their project, still receives it."""
    message = template.format(pid=accounts.victim_id)
    resp = await _chat(client, accounts.owner_token, agent_type, message, accounts.victim_id)
    assert resp.status_code == 200, resp.text
    assert marker in resp.json()["reply"]


@pytest.mark.parametrize(("agent_type", "marker", "template"), _LEAK_CASES)
async def test_chat_admin_receives_project_rows(client, accounts, agent_type, marker, template):
    message = template.format(pid=accounts.victim_id)
    resp = await _chat(client, accounts.admin_token, agent_type, message, accounts.victim_id)
    assert resp.status_code == 200, resp.text
    assert marker in resp.json()["reply"]


@pytest.mark.parametrize(("agent_type", "marker", "template"), _LEAK_CASES)
async def test_chat_stranger_without_project_does_not_receive_rows(
    client, accounts, agent_type, marker, template,
):
    message = template.format(pid=accounts.victim_id)
    resp = await _chat(client, accounts.attacker_token, agent_type, message, None)
    assert resp.status_code == 200, resp.text
    assert marker not in resp.json()["reply"]


@pytest.mark.parametrize(("agent_type", "marker", "template"), _LEAK_CASES)
async def test_chat_own_session_does_not_read_a_different_project(
    client, accounts, agent_type, marker, template,
):
    """Authorizing the caller's project must not load the model-supplied id."""
    message = template.format(pid=accounts.victim_id)
    resp = await _chat(
        client, accounts.attacker_token, agent_type, message, accounts.own_id,
    )
    assert resp.status_code == 200, resp.text
    assert marker not in resp.json()["reply"]


@pytest.mark.parametrize(("agent_type", "marker", "template"), _LEAK_CASES)
async def test_chat_unrelated_designer_does_not_receive_rows(
    client, accounts, agent_type, marker, template,
):
    message = template.format(pid=accounts.victim_id)
    resp = await _chat(client, accounts.designer_token, agent_type, message, None)
    assert resp.status_code == 200, resp.text
    assert marker not in resp.json()["reply"]


@pytest.mark.parametrize(("agent_type", "marker", "template"), _LEAK_CASES)
async def test_chat_member_of_another_project_does_not_receive_rows(
    client, accounts, agent_type, marker, template,
):
    message = template.format(pid=accounts.victim_id)
    resp = await _chat(client, accounts.member_token, agent_type, message, None)
    assert resp.status_code == 200, resp.text
    assert marker not in resp.json()["reply"]


@pytest.mark.parametrize(("agent_type", "marker", "template"), _LEAK_CASES)
async def test_chat_direct_victim_project_id_is_rejected(
    client, accounts, agent_type, marker, template,
):
    """The session project check still applies when the caller names the project."""
    message = template.format(pid=accounts.victim_id)
    resp = await _chat(
        client, accounts.attacker_token, agent_type, message, accounts.victim_id,
    )
    assert resp.status_code == 403, resp.text
    assert marker not in resp.text


@pytest.mark.parametrize(("agent_type", "marker", "template"), _LEAK_CASES)
async def test_chat_stream_stranger_does_not_receive_rows(
    client, accounts, agent_type, marker, template,
):
    message = template.format(pid=accounts.victim_id)
    reply = await _stream(client, accounts.attacker_token, agent_type, message, None)
    assert marker not in reply


@pytest.mark.parametrize(("agent_type", "marker", "template"), _LEAK_CASES)
async def test_chat_stream_owner_receives_own_project_rows(
    client, accounts, agent_type, marker, template,
):
    message = template.format(pid=accounts.victim_id)
    reply = await _stream(
        client, accounts.owner_token, agent_type, message, accounts.victim_id,
    )
    assert marker in reply


@pytest.mark.parametrize(("agent_type", "marker", "template"), _LEAK_CASES)
async def test_voice_stranger_does_not_receive_raw_tool_result(accounts, agent_type, marker, template):
    blob = await _voice(
        accounts.attacker_id, "", _TOOL_FOR_AGENT[agent_type], accounts.victim_id,
    )
    assert marker not in blob


@pytest.mark.parametrize(("agent_type", "marker", "template"), _LEAK_CASES)
async def test_voice_own_session_does_not_read_a_different_project(
    accounts, agent_type, marker, template,
):
    blob = await _voice(
        accounts.attacker_id,
        accounts.own_id,
        _TOOL_FOR_AGENT[agent_type],
        accounts.victim_id,
    )
    assert marker not in blob


@pytest.mark.parametrize(("agent_type", "marker", "template"), _LEAK_CASES)
async def test_voice_owner_receives_own_project_rows(accounts, agent_type, marker, template):
    blob = await _voice(
        accounts.owner_id,
        accounts.victim_id,
        _TOOL_FOR_AGENT[agent_type],
        accounts.victim_id,
    )
    assert marker in blob


_PROCESS_CASES = [
    pytest.param("budget", BUDGET_NAME, "请查询项目 {pid} 的预算明细和单价", id="budget"),
    pytest.param("construction", PROGRESS_MARK, "请查询项目 {pid} 的施工进度", id="construction"),
]


@pytest.mark.parametrize(("agent_type", "marker", "template"), _PROCESS_CASES)
async def test_process_enhanced_stranger_does_not_receive_rows(
    client, accounts, agent_type, marker, template,
):
    resp = await _process(
        client, accounts.attacker_token, template.format(pid=accounts.victim_id), None,
    )
    assert resp.status_code == 200, resp.text
    assert marker not in resp.json()["reply"]


@pytest.mark.parametrize(("agent_type", "marker", "template"), _PROCESS_CASES)
async def test_process_enhanced_own_session_does_not_read_a_different_project(
    client, accounts, agent_type, marker, template,
):
    resp = await _process(
        client,
        accounts.attacker_token,
        template.format(pid=accounts.victim_id),
        accounts.own_id,
    )
    assert resp.status_code == 200, resp.text
    assert marker not in resp.json()["reply"]


@pytest.mark.parametrize(("agent_type", "marker", "template"), _PROCESS_CASES)
async def test_process_enhanced_owner_receives_own_project_rows(
    client, accounts, agent_type, marker, template,
):
    resp = await _process(
        client,
        accounts.owner_token,
        template.format(pid=accounts.victim_id),
        accounts.victim_id,
    )
    assert resp.status_code == 200, resp.text
    assert marker in resp.json()["reply"]
