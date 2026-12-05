from pathlib import Path

from dotenv import load_dotenv
from fastapi import FastAPI

from .api.routes import router


load_dotenv(Path.cwd() / ".env")

app = FastAPI(title="Тираж")
app.include_router(router)
