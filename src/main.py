from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI
from fastapi.middleware.cors import CORSMiddleware
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

import auth
from auth import get_current_user
from config import settings
from database import engine
from models import User
from routers import chat, entities, exports, imports, ratings, reviews, runs, themes
from schemas import UserOut

# Room for the multipart framing and the upload's other fields around the file itself.
REQUEST_OVERHEAD_BYTES = 1024 * 1024


class RequestSizeLimit:
    """Refuse a request body over the limit before any of it is read.

    Starlette reads a whole multipart body before the endpoint runs, so the upload's own 5 MB check
    comes after a large file has used the bandwidth, disk and time. Here the declared length is
    checked first: over the limit is a 413. A body sent in chunks has no declared length, so it is
    refused with 411 (browsers always declare one). This is a second guard; the proxy or load
    balancer in front of the API should limit request size as well.
    """

    def __init__(self, app: ASGIApp, max_bytes: int):
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            headers = dict(scope["headers"])
            length = headers.get(b"content-length")
            refusal = None
            if length is None:
                if b"transfer-encoding" in headers:
                    refusal = (411, "Send the request with a Content-Length.")
            elif not length.isdigit() or int(length) > self.max_bytes:
                megabytes = settings.max_upload_bytes // (1024 * 1024)
                refusal = (413, f"The request is too large; files are limited to {megabytes} MB.")
            if refusal is not None:
                status_code, detail = refusal
                await JSONResponse({"detail": detail}, status_code=status_code)(scope, receive, send)
                return
        await self.app(scope, receive, send)


# Tables are created by Alembic migrations (alembic upgrade head), not by the app.
@asynccontextmanager
async def lifespan(app: FastAPI):
    # Fail at startup, not on the first request, when SUPABASE_URL is missing. This builds the
    # verifier without fetching the keys.
    auth.default_verifier()
    yield
    await engine.dispose()

app = FastAPI(lifespan=lifespan)
# Starlette runs the middleware added last first, so CORS (below) wraps this one: a refusal goes out
# with the CORS headers, and the browser can show its message instead of a CORS error.
app.add_middleware(RequestSizeLimit, max_bytes=settings.max_upload_bytes + REQUEST_OVERHEAD_BYTES)
# The frontend calls the API from the browser with a bearer token, so no cookies are involved.
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
    allow_headers=["Authorization", "Content-Type"],
    # The CSV exports name their file here; a browser hides the header from scripts unless exposed.
    expose_headers=["Content-Disposition"],
)
app.include_router(chat.router)
app.include_router(entities.router)
app.include_router(exports.router)
app.include_router(imports.router)
app.include_router(ratings.router)
app.include_router(reviews.router)
app.include_router(runs.router)
app.include_router(themes.router)


@app.get("/health")
async def health():
    """For the container service's health checks: the process is up and serving. It doesn't touch
    the database, so a database outage doesn't get every container restarted."""
    return {"status": "ok"}


@app.get("/me", response_model=UserOut)
async def read_current_user(user: User = Depends(get_current_user)):
    return user
