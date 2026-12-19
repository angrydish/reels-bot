"""Demo and authenticated installations are explicitly separate."""
import os
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
mode = os.getenv('VIDIK_MODE', 'demo')
if mode == 'live':
    from live import configure
    configure(app)
elif mode != 'demo':
    raise RuntimeError('Invalid VIDIK_MODE')


@app.get('/health')
def health():
    return {'mode': mode}


app.mount('/', StaticFiles(directory=Path(__file__).with_name('static'), html=True))
