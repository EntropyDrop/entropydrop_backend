"""Optional cross-repo check. The runner binds only to loopback and uses a disposable database."""
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import secrets
import socket
import subprocess
import threading
import time

from fastapi import FastAPI
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
import uvicorn

import auth
from config import settings
from database import Base, get_db
from models import User
from routers import pets


@pytest.mark.skipif(not os.environ.get("PET_FRONTEND_TEST_DIR"), reason="Requires sibling frontend and Chrome")
def test_pet_library_browser(tmp_path, monkeypatch):
    frontend = Path(os.environ["PET_FRONTEND_TEST_DIR"]).resolve()
    server_app = FastAPI()
    server_app.include_router(pets.router)
    engine = create_engine(f"sqlite:///{tmp_path / 'pets.db'}", connect_args={"check_same_thread": False})
    db_factory = sessionmaker(bind=engine)
    Base.metadata.create_all(engine)
    monkeypatch.setattr(settings, "JWT_SECRET_KEY", secrets.token_urlsafe(48))
    monkeypatch.setattr(settings, "JWT_ALGORITHM", "HS256")
    now = datetime.now(timezone.utc)
    pro_until = now + timedelta(days=1)
    tokens = {}
    with db_factory() as db:
        for name in ("Mint", "Maple"):
            pro = name == "Mint"
            user = User(id=name, username=name, email=f"{name}@example.invalid",
                        last_login_date=now.date(), terms_agreed=True,
                        pro_level="pro-plus" if pro else "free", pro_expires_at=pro_until if pro else None)
            assert user.is_pro_active is pro
            db.add(user)
            tokens[f"PET_TEST_{name.upper()}"] = auth.create_access_token({"sub": name})
        db.commit()

    def sessions():
        with db_factory() as db:
            yield db
    server_app.dependency_overrides[get_db] = sessions
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(server_app, log_level="warning"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            for _ in range(100):
                if server.started:
                    break
                time.sleep(.05)
            assert server.started
            subprocess.run(["node", "scripts/check-pet-library.mjs"], cwd=frontend,
                           env={**os.environ, **tokens, "PET_TEST_MINT_PRO_UNTIL": pro_until.isoformat(),
                                "VITE_API_BASE_URL": f"http://127.0.0.1:{port}"},
                           check=True, timeout=240)
        finally:
            server.should_exit = True
            thread.join(timeout=5)
            engine.dispose()
