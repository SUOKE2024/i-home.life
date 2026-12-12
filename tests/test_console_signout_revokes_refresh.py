"""Console sign-out must revoke the copied refresh token on the server.

The web console sign-out button calls ApiClient.logout. These tests execute
that function. They fail while logout only deletes browser storage. They pass
once logout posts the stored access token and the stored refresh token to
POST /api/auth/logout before clearing storage, and leaves both keys in place
when that request fails.

SettingsPage.handleLogout is the only console sign-out control. Its credential
step is `await apiClient.logout()` (console-src/src/pages/SettingsPage.tsx),
so this module covers that button by running the function it calls.

Not covered here:
- flutter_app/lib/pages/settings_page.dart `_logout` only calls clearToken and
  never posts to /api/auth/logout. Same skipped server revocation, left
  untested (no Flutter runtime in this run).
- ApiClient._handleUnauthorized and the Flutter 401 clearToken paths drop
  local keys after a failed refresh. They are not the sign-out button.
"""
from __future__ import annotations

import json
import subprocess
import uuid
from pathlib import Path

from httpx import AsyncClient

REPO = Path(__file__).resolve().parents[1]
HARNESS = Path(__file__).resolve().parent / "console_logout_harness.mjs"


def _run_console_logout(access_token: str, refresh_token: str, mode: str) -> dict:
    """Run the real console logout. Return boolean flags, never token text."""
    completed = subprocess.run(
        ["node", "--experimental-strip-types", str(HARNESS)],
        input=json.dumps(
            {
                "access_token": access_token,
                "refresh_token": refresh_token,
                "mode": mode,
            }
        ).encode(),
        capture_output=True,
        cwd=REPO,
        check=False,
    )
    stdout = completed.stdout.decode()
    assert completed.returncode == 0, completed.stderr.decode()[-2000:]
    line = stdout.strip().splitlines()[-1]
    return json.loads(line)


async def _sign_in(client: AsyncClient) -> dict:
    """Register, then sign in. The copied token is the one login stores."""
    phone = f"139{uuid.uuid4().int % 100000000:08d}"
    registered = await client.post(
        "/api/auth/register",
        json={
            "phone": phone,
            "name": "console sign-out",
            "password": "placeholder-password",
            "role": "homeowner",
        },
    )
    assert registered.status_code == 201
    signed_in = await client.post(
        "/api/auth/login",
        json={"phone": phone, "password": "placeholder-password"},
    )
    assert signed_in.status_code == 200
    body = signed_in.json()
    assert body.get("access_token")
    assert body.get("refresh_token")
    assert body.get("user", {}).get("id")
    return body


async def test_console_sign_out_revokes_copied_refresh_token(client: AsyncClient):
    """A refresh token copied before console sign-out must not mint a new access token."""
    issued = await _sign_in(client)
    access = issued["access_token"]
    refresh = issued["refresh_token"]
    user_id = issued["user"]["id"]

    live = await client.get("/api/auth/me", headers={"Authorization": f"Bearer {access}"})
    assert live.status_code == 200
    assert live.json()["id"] == user_id

    report = _run_console_logout(access, refresh, "ok")
    assert report["has_logout_post"] is True
    assert report["auth_matches_stored_access"] is True
    assert report["body_refresh_matches_stored"] is True
    assert report["storage_intact_at_request"] is True
    assert report["cleared_access"] is True
    assert report["cleared_refresh"] is True

    # The harness proved the console request carries this same pair. Replay it
    # on the API the product ships. A logout that omits the refresh token, or
    # that sends it only after the access token was cleared, does not revoke
    # the family and this refresh still returns 200.
    logout = await client.post(
        "/api/auth/logout",
        json={"refresh_token": refresh},
        headers={"Authorization": f"Bearer {access}"},
    )
    assert logout.status_code == 200

    refreshed = await client.post("/api/auth/refresh", json={"refresh_token": refresh})
    assert refreshed.status_code == 401

    me = await client.get(
        "/api/auth/me",
        headers={"Authorization": f"Bearer {access}"},
    )
    assert me.status_code == 401


async def test_console_sign_out_keeps_tokens_when_logout_request_fails(client: AsyncClient):
    """If the logout request never completes, local keys stay so sign-out can be retried."""
    issued = await _sign_in(client)
    report = _run_console_logout(issued["access_token"], issued["refresh_token"], "reject")
    assert report["has_logout_post"] is True
    assert report["storage_intact_at_request"] is True
    assert report["auth_matches_stored_access"] is True
    assert report["body_refresh_matches_stored"] is True
    assert report["cleared_access"] is False
    assert report["cleared_refresh"] is False
