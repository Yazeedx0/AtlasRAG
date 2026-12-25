import os

os.environ.setdefault(
    "ATLAS_DATABASE_URL",
    "postgresql+asyncpg://atlas:atlas@localhost:5432/atlasrag",
)
os.environ.setdefault("ATLAS_INGESTION_LEASE_SECONDS", "120")
os.environ.setdefault("ATLAS_INGESTION_HEARTBEAT_SECONDS", "30")
