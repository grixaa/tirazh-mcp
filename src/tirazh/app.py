from pathlib import Path

from dotenv import load_dotenv
from fastapi import FastAPI

from .api.routes import router
from .core.profiles import get_catalogs


load_dotenv(Path.cwd() / ".env")
get_catalogs()

app = FastAPI(title="Тираж")
app.include_router(router)
