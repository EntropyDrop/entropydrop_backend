import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from fastapi.testclient import TestClient

import sys
import os
sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))
# These tests exercise the API against the isolated test DB, even when the
# developer's .env sends real Space traffic to a separate DS service.
os.environ.setdefault('SPACE_SERVICE_URL', '')
# TestClient uses HTTP; do not inherit the developer's HTTPS cookie setting.
os.environ.setdefault('AUTH_SESSION_COOKIE_SECURE', 'false')
# Override developer .env CORS_ORIGINS so both entropydrop.com and localhost are allowed in tests.
os.environ['CORS_ORIGINS'] = ''
os.environ.setdefault('DATABASE_URL', 'sqlite:///:memory:')
os.environ.setdefault('JWT_SECRET_KEY', 'test-secret-key-32-bytes-long-for-tests-1234')
os.environ.setdefault('JWT_ALGORITHM', 'HS256')
os.environ.setdefault('AWS_REGION', 'us-east-1')
os.environ.setdefault('AWS_BUCKET_NAME', 'test-bucket')
os.environ.setdefault('AWS_PRIVATE_BUCKET_NAME', 'test-private-bucket')

# Mock Redis globally for testing to avoid polluting real Redis
import redis
from unittest.mock import MagicMock

class FakeRedis(MagicMock):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._store = {}
    
    def get(self, name):
        return self._store.get(name)
        
    def set(self, name, value, ex=None, px=None, nx=False, xx=False, keepttl=False):
        # Redis stores keys/values as bytes or string. Let's store as bytes or convert to match Redis behavior.
        self._store[name] = str(value).encode('utf-8') if not isinstance(value, bytes) else value
        return True
        
    def delete(self, *names):
        for name in names:
            self._store.pop(name, None)
        return len(names)

    def mset(self, mapping):
        for name, value in mapping.items():
            self.set(name, value)
        return True

    def incr(self, name, amount=1):
        val = self._store.get(name, b"0")
        try:
            val_int = int(val)
        except ValueError:
            val_int = 0
        new_val = val_int + amount
        self._store[name] = str(new_val).encode('utf-8')
        return new_val

    def expire(self, name, time):
        return True

    def ttl(self, name):
        return 60 if name in self._store else -2

_fake_redis_instance = FakeRedis()
redis.Redis.from_url = classmethod(lambda cls, *args, **kwargs: _fake_redis_instance)

from main import app
from database import Base, get_db
import models # Ensure all models are loaded into Base.metadata

from sqlalchemy.pool import StaticPool

# Use SQLite in-memory database for testing
SQLALCHEMY_DATABASE_URL = "sqlite:///:memory:"

engine = create_engine(
    SQLALCHEMY_DATABASE_URL, 
    connect_args={"check_same_thread": False},
    poolclass=StaticPool
)
TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

@pytest.fixture
def generate_from_image(client, monkeypatch):
    """Use the public image-to-skin product with a local PNG and no external storage."""
    import io
    from PIL import Image
    from pipeline_registry import SKING_DDJ_V131

    buffer = io.BytesIO()
    Image.new("RGB", (768, 768), color="red").save(buffer, format="PNG")
    monkeypatch.setattr("routers.generate.upload_to_s3", MagicMock())

    def submit(**fields):
        return client.post("/skin/api/generate", data={
            "mode": "aigc_image_to_skin",
            "model_version": SKING_DDJ_V131,
            **fields,
        }, files={"file": ("source.png", buffer.getvalue(), "image/png")})

    return submit


@pytest.fixture
def withdrawal_storage(monkeypatch):
    """Storage boundary for explicit withdrawal tests; never access real AWS."""
    import skin_withdrawal
    storage = MagicMock()
    cdn = MagicMock()
    cdn.create_invalidation.return_value = {"Invalidation": {"Id": "invalidation-test"}}
    cdn.get_invalidation.return_value = {"Invalidation": {"Status": "Completed"}}
    monkeypatch.setattr(skin_withdrawal, "s3_client", storage)
    monkeypatch.setattr(skin_withdrawal, "cloudfront_client", lambda: cdn)
    monkeypatch.setattr(skin_withdrawal.settings, "AWS_CDN_DOMAIN", "cdn.example.test")
    monkeypatch.setattr(skin_withdrawal.settings, "AWS_CLOUDFRONT_DISTRIBUTION_ID", "distribution-test")
    return storage, cdn

@pytest.fixture(scope="function")
def db():
    _fake_redis_instance._store.clear()
    # Only this isolated in-memory store opts into the checkout test scenarios.
    # Production and an empty store must keep both gates closed.
    _fake_redis_instance.set("config:payment_enabled", "1")
    _fake_redis_instance.set("config:figure_orders_enabled", "1")
    # Create tables before each test
    Base.metadata.create_all(bind=engine)
    db = TestingSessionLocal()
    try:
        yield db
    finally:
        db.close()
        # Drop tables after each test
        Base.metadata.drop_all(bind=engine)
        _fake_redis_instance._store.clear()

@pytest.fixture(scope="function")
def client(db):
    def override_get_db():
        try:
            yield db
        finally:
            pass
    
    # Override dependency
    app.dependency_overrides[get_db] = override_get_db
    
    # Disable rate limiting for testing
    if hasattr(app.state, "limiter"):
        app.state.limiter.enabled = False

    # Create client
    c = TestClient(app)
    yield c
    
    # Re-enable rate limiting after test if needed
    if hasattr(app.state, "limiter"):
        app.state.limiter.enabled = True

    # Clear overrides
    app.dependency_overrides.clear()
