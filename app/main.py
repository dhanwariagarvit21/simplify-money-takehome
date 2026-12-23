"""FastAPI application entrypoint.

Chunk 1: app boots, /health answers, database initialised.
Chunk 2: POST /chat conversation engine (app/conversation.py).
Chunk 3 will add purchase + SIP execution routers.
"""

from contextlib import asynccontextmanager

from fastapi import FastAPI

from . import conversation, store


@asynccontextmanager
async def lifespan(_app: FastAPI):
    conn = store.connect()
    try:
        store.init_db(conn)
    finally:
        conn.close()
    yield


app = FastAPI(
    title="Kuber Gold Backend (Simplify Money take-home)", lifespan=lifespan
)


@app.get("/health")
def health() -> dict:
    return {"status": "ok"}


app.include_router(conversation.router)  # POST /chat
# Chunk 3: app.include_router(purchases.router)  # POST /purchases
# Chunk 3: app.include_router(sips.router)       # /sips CRUD + tick
