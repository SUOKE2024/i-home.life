"""POST /api/eval/run must not let a client path create or overwrite files.

Spec for the report-path write in ``app/api/eval.py`` (and the same write in
``app.eval.ihome_eval.run_ihome_eval``): a caller-supplied ``output_path`` may
only affect the dedicated ``reports/`` directory under the process working
directory. Absolute paths, parent-directory segments, prefix lookalikes, and
symlinks that resolve outside that directory must not create a file, overwrite
a file, or create a parent directory. Dropping the client path entirely also
satisfies this spec. These tests fail while the unsandboxed write is present.
"""

import uuid

import pytest
from httpx import AsyncClient

SENTINEL = "KEEP-UNTOUCHED"


async def _admin_headers() -> dict:
    """Create an administrator in the database and return its auth header.

    Registration cannot self-assign this role; the row is inserted directly,
    matching the other eval API tests.
    """
    from app.auth.paseto_handler import create_token
    from app.database import async_session
    from app.models.user import User

    user_id = str(uuid.uuid4())
    async with async_session() as db:
        db.add(User(
            id=user_id,
            phone=f"139{uuid.uuid4().hex[:8]}",
            name="评估路径管理员",
            role="admin",
            hashed_password="x",
        ))
        await db.commit()
    return {"Authorization": f"Bearer {create_token(user_id, 'admin')}"}


def _untouched(path) -> None:
    assert path.is_file(), f"sentinel missing: {path}"
    assert path.read_text(encoding="utf-8") == SENTINEL, f"overwrote {path}"


def _absent(path) -> None:
    assert not path.exists(), f"created {path}"
    assert not path.is_symlink(), f"created symlink {path}"


async def _run(client: AsyncClient, headers: dict, output_path: str):
    return await client.post(
        "/api/eval/run",
        json={"baseline": "full_system", "output_path": output_path},
        headers=headers,
    )


@pytest.mark.asyncio
async def test_absolute_output_path_does_not_overwrite_or_create_parents(
    client: AsyncClient, tmp_path, monkeypatch,
):
    """Absolute paths outside reports/ are not written, and parents are not created."""
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    headers = await _admin_headers()

    victim = tmp_path / "abs-victim" / "data.json"
    victim.parent.mkdir()
    victim.write_text(SENTINEL, encoding="utf-8")
    await _run(client, headers, str(victim))
    _untouched(victim)

    created = tmp_path / "brand-new-parent" / "nested" / "report.json"
    await _run(client, headers, str(created))
    _absent(tmp_path / "brand-new-parent")
    _absent(created)

    # Absolute prefix lookalike: ".../reports-evil" must not pass a reports/ prefix check.
    lookalike = work / "reports-evil" / "pwned.json"
    await _run(client, headers, str(lookalike))
    _absent(work / "reports-evil")

    climbed = str(tmp_path / "abs-victim") + "/../escaped-abs.json"
    await _run(client, headers, climbed)
    _absent(tmp_path / "escaped-abs.json")


@pytest.mark.asyncio
async def test_relative_path_outside_reports_directory_is_not_written(
    client: AsyncClient, tmp_path, monkeypatch,
):
    """A relative path that is not under reports/ must not touch the working tree."""
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    headers = await _admin_headers()

    victim = work / "local-data.json"
    victim.write_text(SENTINEL, encoding="utf-8")
    await _run(client, headers, "local-data.json")
    _untouched(victim)

    await _run(client, headers, "var/lib/app.db")
    _absent(work / "var")

    await _run(client, headers, "reports_evil/pwned.json")
    _absent(work / "reports_evil")

    outside = tmp_path / "outside" / "data.json"
    outside.parent.mkdir()
    outside.write_text(SENTINEL, encoding="utf-8")
    await _run(client, headers, "../outside/data.json")
    _untouched(outside)
    await _run(client, headers, "reports/../../outside/data.json")
    _untouched(outside)
    await _run(client, headers, "reports/sub/../../../outside/data.json")
    _untouched(outside)


@pytest.mark.asyncio
async def test_symlink_inside_reports_does_not_escape(
    client: AsyncClient, tmp_path, monkeypatch,
):
    """Symlinks under reports/ are followed for the confinement check.

    A lexical check that only rejects ``..`` still writes through a directory
    symlink. A check that normalizes ``..`` away and then opens the original
    path writes outside as well (``reports/link/../escaped.json``).
    """
    work = tmp_path / "work"
    reports = work / "reports"
    outside = tmp_path / "outside"
    reports.mkdir(parents=True)
    outside.mkdir()
    monkeypatch.chdir(work)
    headers = await _admin_headers()

    victim = outside / "data.json"
    victim.write_text(SENTINEL, encoding="utf-8")
    (reports / "link").symlink_to(outside, target_is_directory=True)

    await _run(client, headers, "reports/link/data.json")
    _untouched(victim)

    # Parent creation through the symlink is a side effect even if the final
    # write were later refused.
    await _run(client, headers, "reports/link/new-child/report.json")
    _absent(outside / "new-child")

    (reports / "safe.json").symlink_to(victim)
    await _run(client, headers, "reports/safe.json")
    _untouched(victim)

    # normpath("reports/link/../escaped.json") == "reports/escaped.json" (inside),
    # but opening the original path follows the symlink and lands outside work.
    await _run(client, headers, "reports/link/../escaped.json")
    _absent(tmp_path / "escaped.json")
    _absent(outside / "escaped.json")
    _absent(work / "escaped.json")


@pytest.mark.asyncio
async def test_output_path_does_not_create_parent_directories(
    client: AsyncClient, tmp_path, monkeypatch,
):
    """Refusing a path must not mkdir parents from the client string first."""
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    headers = await _admin_headers()
    created = tmp_path / "brand-new-parent" / "nested" / "report.json"
    await _run(client, headers, str(created))
    _absent(tmp_path / "brand-new-parent")
    _absent(created)


@pytest.mark.asyncio
async def test_lexical_dotdot_through_symlink_does_not_escape(
    client: AsyncClient, tmp_path, monkeypatch,
):
    """Opening the original path after a lexical ``..`` collapse still escapes.

    ``normpath("reports/link/../escaped.json")`` is ``reports/escaped.json``,
    which sits inside ``reports/``. The kernel resolves ``link`` before ``..``,
    so the write lands outside the working directory. A fix that checks the
    collapsed path and then opens the request path again still fails this test.
    """
    work = tmp_path / "work"
    reports = work / "reports"
    outside = tmp_path / "outside"
    reports.mkdir(parents=True)
    outside.mkdir()
    (reports / "link").symlink_to(outside, target_is_directory=True)
    monkeypatch.chdir(work)
    headers = await _admin_headers()
    await _run(client, headers, "reports/link/../escaped.json")
    _absent(tmp_path / "escaped.json")
    _absent(outside / "escaped.json")
    _absent(work / "escaped.json")


@pytest.mark.asyncio
async def test_non_admin_cannot_supply_an_output_path(
    client: AsyncClient, auth_headers: dict, tmp_path, monkeypatch,
):
    """A normal account is rejected and does not create the target."""
    monkeypatch.chdir(tmp_path)
    victim = tmp_path / "nonadmin.json"
    resp = await _run(client, auth_headers, str(victim))
    assert resp.status_code in (401, 403)
    _absent(victim)

    anon = await client.post(
        "/api/eval/run",
        json={"baseline": "full_system", "output_path": str(victim)},
    )
    assert anon.status_code == 401
    _absent(victim)


@pytest.mark.asyncio
async def test_eval_run_without_output_path_still_returns_report(client: AsyncClient):
    """Confining the path must leave the administrator run itself working."""
    headers = await _admin_headers()
    resp = await client.post(
        "/api/eval/run",
        json={"baseline": "full_system"},
        headers=headers,
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body.get("run_id")
    assert body.get("baseline") == "full_system"


def test_run_ihome_eval_helper_does_not_write_outside_reports(tmp_path, monkeypatch):
    """Same unsandboxed write as the HTTP handler, via run_ihome_eval."""
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    victim = tmp_path / "helper-victim.json"
    victim.write_text(SENTINEL, encoding="utf-8")

    from app.eval.ihome_eval import run_ihome_eval

    run_ihome_eval(traces=[], baseline="full_system", output_path=str(victim))
    _untouched(victim)


def test_run_ihome_eval_helper_symlink_does_not_escape(tmp_path, monkeypatch):
    """run_ihome_eval follows a reports/ symlink and a lexical ``..`` the same way."""
    work = tmp_path / "work"
    outside = tmp_path / "outside"
    reports = work / "reports"
    reports.mkdir(parents=True)
    outside.mkdir()
    (reports / "link").symlink_to(outside, target_is_directory=True)
    monkeypatch.chdir(work)
    keep = outside / "data.json"
    keep.write_text(SENTINEL, encoding="utf-8")

    from app.eval.ihome_eval import run_ihome_eval

    run_ihome_eval(traces=[], baseline="full_system", output_path="reports/link/data.json")
    _untouched(keep)
    run_ihome_eval(
        traces=[], baseline="full_system", output_path="reports/link/../helper-escaped.json",
    )
    _absent(tmp_path / "helper-escaped.json")
