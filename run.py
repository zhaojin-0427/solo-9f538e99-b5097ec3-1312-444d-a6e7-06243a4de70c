"""Container entrypoint: ensure the schema exists, then serve the API."""

import os

import uvicorn

from app import db

if __name__ == "__main__":
    db.init_db()
    uvicorn.run(
        "app.main:app",
        host="0.0.0.0",
        port=int(os.environ.get("PORT", "8000")),
    )
