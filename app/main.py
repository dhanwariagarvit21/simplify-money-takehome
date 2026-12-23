"""FastAPI application entrypoint.

Chunk 1 scope: the app boots, /health answers, the database is
initialised. Conversation, purchase, and SIP routers land in
chunks 2-3 (see app/conversation.py, app/purchases.py, app/sips.py).
"""

from contextlib import asynccontextmanager

from fastapi import FastAPI

from . import store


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


# Chunk 2: app.include_router(conversation.router)  # POST /chat
# Chunk 3: app.include_router(purchases.router)     # POST /purchases
# Chunk 3: app.include_router(sips.router)          # /sips CRUD + tick
