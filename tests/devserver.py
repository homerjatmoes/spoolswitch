"""Run the real app against the fake Spoolman/Moonraker world: python -m tests.devserver"""
import httpx, uvicorn
from pathlib import Path
from app.config import Printer, Settings
from app.main import create_app
from tests.conftest import SM, World

w = World()
printers = [Printer(name="QIDI Q2", alias="Q2", host="10.0.0.1", type="qidi"),
            Printer(name="SPARKX Den", alias="Den", host="10.0.0.3", type="creality")]
s = Settings(spoolman_url=SM, data_dir=Path("/tmp/ss-data"), printers=printers, poll_seconds=2,
             public_url="https://spools.test")
app = create_app(s, httpx.AsyncClient(transport=httpx.MockTransport(w.handler)))
uvicorn.run(app, host="127.0.0.1", port=8099, log_level="warning")
