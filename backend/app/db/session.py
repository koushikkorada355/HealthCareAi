import os
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from ..core.config import settings
url = os.getenv("DATABASE_URL", settings.DATABASE_URL)
engine = create_engine(url, pool_pre_ping=True, future=True, pool_size=20, max_overflow=10, pool_timeout=30, pool_recycle=1800)
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, future=True)
def get_db():
    db = SessionLocal()
    try: yield db
    finally: db.close()
