"""Token verification, /me, /health, the request size guard, and the database connection settings.

The verifier is the most security-critical code in the API: every way a token can be wrong must be
a 401, and only a token signed by the project's key, for this project and this audience, passes.
"""
import base64
import hashlib
import hmac
import json
import time
import uuid

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

import auth
import database
from tests.conftest import ISSUER, StubKeys
from main import RequestSizeLimit


def claims(**changes) -> dict:
    now = int(time.time())
    payload = {"iss": ISSUER, "aud": "authenticated", "sub": str(uuid.uuid4()),
               "email": "carol@example.com", "iat": now, "exp": now + 3600}
    payload.update(changes)
    return {key: value for key, value in payload.items() if value is not None}


def es256(signing_key, payload: dict) -> str:
    return jwt.encode(payload, signing_key, algorithm="ES256", headers={"kid": "test"})


@pytest.fixture
def verifier(signing_key):
    return auth.TokenVerifier(ISSUER, "unused", StubKeys(signing_key))


async def test_a_good_token_gives_the_user(verifier, signing_key):
    payload = claims(user_metadata={"full_name": "Carol"})
    verified = await verifier.verify(es256(signing_key, payload))
    assert verified.user_id == uuid.UUID(payload["sub"]) and verified.email == "carol@example.com"
    assert verified.display_name == "Carol"


def hs256_with_the_public_key(signing_key) -> str:
    # The classic algorithm-confusion attack: sign with HMAC, using the public key as the secret, so
    # a verifier that takes the algorithm from the token checks it with the key it already trusts.
    # PyJWT refuses to make such a token, so it is put together by hand.
    public = signing_key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )

    def part(value: bytes) -> bytes:
        return base64.urlsafe_b64encode(value).rstrip(b"=")

    signed = part(json.dumps({"alg": "HS256", "typ": "JWT", "kid": "test"}).encode()) + b"." + part(
        json.dumps(claims()).encode()
    )
    signature = hmac.new(public, signed, hashlib.sha256).digest()
    return (signed + b"." + part(signature)).decode()


def unsigned() -> str:
    return jwt.encode(claims(), None, algorithm="none")


def other_key() -> str:
    return es256(ec.generate_private_key(ec.SECP256R1()), claims())


BAD_TOKENS = {
    "expired": lambda key: es256(key, claims(exp=int(time.time()) - 60)),
    "no expiry": lambda key: es256(key, claims(exp=None)),
    "wrong issuer": lambda key: es256(key, claims(iss="https://other-project.supabase.co/auth/v1")),
    "wrong audience": lambda key: es256(key, claims(aud="anon")),
    "no audience": lambda key: es256(key, claims(aud=None)),
    "HS256": hs256_with_the_public_key,
    "alg none": lambda key: unsigned(),
    "signed by another key": lambda key: other_key(),
    "anonymous": lambda key: es256(key, claims(is_anonymous=True)),
    "no email": lambda key: es256(key, claims(email=None)),
    "subject not a UUID": lambda key: es256(key, claims(sub="service-role")),
    "not a token": lambda key: "not.a.token",
}


@pytest.mark.parametrize("name", BAD_TOKENS)
async def test_bad_tokens_are_refused(verifier, signing_key, name):
    with pytest.raises(auth.TokenError):
        await verifier.verify(BAD_TOKENS[name](signing_key))


@pytest.mark.parametrize("name", ["expired", "HS256", "alg none", "anonymous"])
async def test_a_bad_token_is_a_401_over_http(client, signing_key, name):
    response = await client.get("/me", headers={"Authorization": f"Bearer {BAD_TOKENS[name](signing_key)}"})
    assert response.status_code == 401 and response.json()["detail"] == "Invalid or expired token."
    assert response.headers["www-authenticate"] == "Bearer"


async def test_unreachable_keys_are_a_503(client, signing_key):
    class Unreachable:
        def get_signing_key_from_jwt(self, token):
            raise jwt.PyJWKClientConnectionError("timed out")

    from main import app
    app.dependency_overrides[auth.get_verifier] = lambda: auth.TokenVerifier(ISSUER, "unused", Unreachable())
    response = await client.get("/me", headers={"Authorization": f"Bearer {es256(signing_key, claims())}"})
    assert response.status_code == 503


async def test_me_returns_the_declared_fields(call, alice):
    body = (await call("GET", "/me")).json()
    assert set(body) == {"id", "email", "display_name", "created_at"}
    assert body["id"] == str(alice.id) and body["email"] == alice.email


async def test_health_needs_no_sign_in(client):
    response = await client.get("/health")
    assert response.status_code == 200 and response.json() == {"status": "ok"}


# --- the request size guard -----------------------------------------------------------------

class Recorder:
    """A stand-in for the app behind the guard: records whether a request reached it."""

    def __init__(self):
        self.reached = False

    async def __call__(self, scope, receive, send):
        self.reached = True
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})


async def through_guard(headers: list[tuple[bytes, bytes]]) -> tuple[int, bool]:
    inner = Recorder()
    guard = RequestSizeLimit(inner, max_bytes=100)
    sent = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    await guard({"type": "http", "method": "POST", "path": "/", "headers": headers}, receive, send)
    return sent[0]["status"], inner.reached


@pytest.mark.parametrize("headers,status,reached", [
    ([(b"content-length", b"100")], 200, True),                  # exactly at the limit
    ([(b"content-length", b"101")], 413, False),
    ([(b"content-length", b"-5")], 413, False),                  # not a number
    ([(b"transfer-encoding", b"chunked")], 411, False),          # no declared length
    ([], 200, True),                                             # no body (a GET)
])
async def test_the_size_guard_refuses_before_reading(headers, status, reached):
    assert await through_guard(headers) == (status, reached)


async def test_a_refused_upload_still_carries_the_cors_headers(client, monkeypatch):
    # The guard sits inside CORS, so the browser can read the 413 rather than a CORS error.
    response = await client.post(
        "/entities/1/imports",
        headers={"Origin": "http://localhost:3000", "Content-Length": str(50 * 1024 * 1024)},
        content=b"",
    )
    assert response.status_code == 413 and "MB" in response.json()["detail"]
    assert response.headers["access-control-allow-origin"] == "http://localhost:3000"


# --- the database connection ----------------------------------------------------------------

def test_sessions_use_utc_and_only_the_transaction_pooler_turns_off_prepared_statements():
    direct = database.connect_args("postgresql+asyncpg://u:p@db.abc.supabase.co:5432/postgres")
    assert direct == {"server_settings": {"timezone": "UTC"}}
    pooled = database.connect_args("postgresql+asyncpg://u:p@aws-0-eu.pooler.supabase.com:6543/postgres")
    assert pooled["statement_cache_size"] == 0 and pooled["prepared_statement_cache_size"] == 0
    assert pooled["prepared_statement_name_func"]() != pooled["prepared_statement_name_func"]()


async def test_the_database_session_runs_in_utc(db):
    from sqlalchemy import text
    assert await db.scalar(text("show timezone")) == "UTC"
