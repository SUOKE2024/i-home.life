"""The API database pool must not send the database password in cleartext.

An on-path peer that accepts the PostgreSQL SSLRequest and then breaks the
TLS handshake must not receive a later cleartext startup or password. These
tests fail while ``app.database`` leaves the async driver on its default,
which retries without TLS.

Run:

    pytest --noconftest tests/test_api_pool_tls_required.py
"""

from __future__ import annotations

import asyncio
import os
import struct
import sys
from dataclasses import dataclass, field
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SSL_REQUEST_CODE = 80877103
PROTOCOL_V3 = 196608
AUTH_CLEARTEXT = 3
# Obvious placeholder. Not a credential used by any deployment.
PASSWORD_PLACEHOLDER = "placeholder-db-password"

# Imports the product pool (app/database.py module body) and checks out one
# connection. Prints a status line; the password is judged only from the TCP
# capture in the parent, never from this output.
_CHILD = r"""
import asyncio
import sys

async def main():
    try:
        from sqlalchemy import text
        from app.database import engine
    except Exception as exc:
        sys.stdout.write("IMPORT_ERROR %s: %s\n" % (type(exc).__name__, exc))
        return
    try:
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
        sys.stdout.write("CONNECTED\n")
    except Exception as exc:
        sys.stdout.write("CONNECT_ERROR %s: %s\n" % (type(exc).__name__, exc))
    finally:
        await engine.dispose()

asyncio.run(main())
"""


@dataclass
class Capture:
    ssl_attempts: int = 0
    cleartext: bytearray = field(default_factory=bytearray)
    child_output: str = ""

    @property
    def password_in_cleartext(self) -> bool:
        return PASSWORD_PLACEHOLDER.encode("utf-8") in self.cleartext

    def __repr__(self) -> str:
        # Do not include captured bytes or the child output: both can carry
        # the placeholder that stands in for the database password.
        return "Capture(ssl_attempts=%s, cleartext_len=%s, password_in_cleartext=%s)" % (
            self.ssl_attempts,
            len(self.cleartext),
            self.password_in_cleartext,
        )


def _production_env(port: int, query: str) -> dict[str, str]:
    env = os.environ.copy()
    # The child must not inherit the test suite's SQLite URL or an operator
    # PGSSLMODE that would hide the pool's own default.
    for key in (
        "PGSSLMODE",
        "PGSSLROOTCERT",
        "PGSSLCERT",
        "PGSSLKEY",
        "PGREQUIRESSL",
    ):
        env.pop(key, None)
    env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    env["DEBUG"] = "false"
    env["PASETO_STRICT_MODE"] = "true"
    env["PASETO_PRIVATE_KEY"] = "placeholder-ed25519-private-key"
    env["PASETO_PUBLIC_KEY"] = "placeholder-ed25519-public-key"
    env["PASETO_SECRET_KEY"] = "placeholder-secret-key-not-real-32bytes"
    user = "ihome"
    host = "127.0.0.1"
    db = "ihome"
    env["DATABASE_URL"] = (
        "postgresql+asyncpg://%s:%s@%s:%d/%s%s"
        % (user, PASSWORD_PLACEHOLDER, host, port, db, query)
    )
    return env


async def _handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, cap: Capture) -> None:
    header = await asyncio.wait_for(reader.readexactly(8), timeout=5)
    length, marker = struct.unpack("!ii", header)
    if length == 8 and marker == SSL_REQUEST_CODE:
        cap.ssl_attempts += 1
        writer.write(b"S")
        await writer.drain()
        # ClientHello means the peer accepted 'S' and the handshake started.
        # Closing here is the on-path interrupt of that handshake.
        await asyncio.wait_for(reader.read(4096), timeout=5)
        return

    if marker != PROTOCOL_V3 or length < 8:
        cap.cleartext += header
        return
    rest = await asyncio.wait_for(reader.readexactly(length - 8), timeout=5)
    cap.cleartext += header + rest
    # AuthenticationCleartextPassword: the driver then writes the URL password.
    writer.write(b"R" + struct.pack("!ii", 8, AUTH_CLEARTEXT))
    await writer.drain()
    try:
        cap.cleartext += await asyncio.wait_for(reader.read(4096), timeout=3)
    except asyncio.TimeoutError:
        pass


async def _exercise(query: str) -> Capture:
    cap = Capture()

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            await _handle(reader, writer, cap)
        except (asyncio.IncompleteReadError, asyncio.TimeoutError, ConnectionError):
            pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except ConnectionError:
                pass

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    sockets = server.sockets
    assert sockets is not None
    port = sockets[0].getsockname()[1]
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        _CHILD,
        cwd=str(ROOT),
        env=_production_env(port, query),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=20)
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
        server.close()
        await server.wait_closed()
    cap.child_output = stdout.decode("utf-8", "replace") + stderr.decode("utf-8", "replace")
    return cap


def _assert_no_cleartext_password(cap: Capture) -> None:
    """Password must not be readable, and a URL the driver rejects is not a fix."""
    if cap.password_in_cleartext:
        raise AssertionError(
            "database password was readable after the TLS handshake was interrupted"
        )
    if "unexpected keyword argument" in cap.child_output:
        raise AssertionError(
            "documented sslmode was passed through as an unsupported keyword"
        )
    if cap.ssl_attempts == 0:
        # Refusing to start is a fix only when the process says why, and it
        # must happen before any cleartext startup bytes.
        folded = cap.child_output.lower()
        if "import_error" not in folded and "connect_error" not in folded:
            raise AssertionError("pool started without attempting TLS")
        if "tls" not in folded and "ssl" not in folded:
            raise AssertionError("startup failed without requiring TLS")
        if cap.cleartext:
            raise AssertionError("cleartext startup bytes were sent before refusal")


@pytest.mark.parametrize(
    "query",
    [
        "",
        "?sslmode=require",
        "?sslmode=verify-full",
        "?sslmode=prefer",
        "?sslmode=allow",
        "?sslmode=disable",
    ],
)
def test_interrupted_tls_does_not_reveal_database_password(query: str) -> None:
    cap = asyncio.run(_exercise(query))
    _assert_no_cleartext_password(cap)


async def _sqlite_dialect_name() -> tuple[int, str, str]:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    env["DEBUG"] = "true"
    env["PASETO_STRICT_MODE"] = "false"
    env["DATABASE_URL"] = "sqlite+aiosqlite:///:memory:"
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "from app.database import engine; print(engine.dialect.name)",
        cwd=str(ROOT),
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=20)
    code = proc.returncode if proc.returncode is not None else 1
    return code, stdout.decode(), stderr.decode("utf-8", "replace")


def test_sqlite_pool_still_starts() -> None:
    """The dev SQLite URL is not a TLS endpoint and must keep starting."""
    code, stdout, stderr = asyncio.run(_sqlite_dialect_name())
    assert code == 0, stderr
    assert stdout.strip() == "sqlite"
