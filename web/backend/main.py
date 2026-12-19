"""Isolated preview: no bot credentials, chat data or external media URLs."""
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)


@app.get('/health')
def health():
    return {'mode': 'demo'}


app.mount('/', StaticFiles(directory=Path(__file__).with_name('static'), html=True))
