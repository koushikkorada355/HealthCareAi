from pydantic_settings import BaseSettings
from functools import lru_cache

class Settings(BaseSettings):
    DATABASE_URL: str = "postgresql+psycopg2://care:carepass@localhost:5432/careplatform"
    JWT_SECRET: str = "change-me-to-a-long-random-secret-min-32-chars"
    JWT_ALGORITHM: str = "HS256"
    JWT_EXPIRE_MINUTES: int = 1440
    BACKEND_CORS_ORIGINS: str = "http://localhost:5173,http://localhost:3000"
    ENVIRONMENT: str = "development"
    SEED_ON_STARTUP: bool = True
    FAILURE_INJECTION_RATE: float = 0.0
    GROK_API_KEY: str = ""
    XAI_API_KEY: str = ""
    GROK_MODEL: str = "grok-3-mini"
    GROK_BASE_URL: str = "https://api.x.ai/v1"
    OPENAI_API_KEY: str = ""
    OPENAI_MODEL: str = "gpt-4o-mini"
    # Primary LLM: Muse Spark 1.3 via Meta Model API (key via .env, never hardcoded)
    # Docs: https://dev.meta.ai/docs/ — OpenAI-compatible, Bearer MODEL_API_KEY
    MUSE_SPARK_API_KEY: str = ""
    MUSE_SPARK_BASE_URL: str = "https://api.meta.ai/v1"
    MUSE_SPARK_MODEL: str = "muse-spark-1.3-contributor"
    # Temporary kill-switch: set false to run on Mercury + Groq only.
    # Re-enable later with MUSE_SPARK_ENABLED=true + restart backend.
    MUSE_SPARK_ENABLED: bool = True
    # Fallback 1 LLM: Inception Labs Mercury (user provides key in .env)
    INCEPTION_API_KEY: str = ""
    INCEPTION_BASE_URL: str = "https://api.inceptionlabs.ai/v1"
    INCEPTION_MODEL: str = "mercury-2.5"
    # Fallback 2 LLM: gpt-oss-120b via Groq
    GROQ_API_KEY: str = ""
    GROQ_BASE_URL: str = "https://api.groq.com/openai/v1"
    GROQ_MODEL: str = "openai/gpt-oss-120b"
    LLM_TIMEOUT_S: int = 25
    LLM_MAX_HOPS: int = 5
    AI_SHORT_WINDOW: int = 5
    # Router tuning (env-overridable, no code constants):
    AI_MAX_DAYS: int = 14
    AI_CANDIDATE_KEEP: int = 12
    AI_TOOL_MSG_KEEP: int = 3
    AI_SLOT_SCAN: int = 200
    AI_STEP_KEEP: int = 4
    AI_CARD_PAGE: int = 10
    # Day-part windows as "start-end" hours (global default, overridable per deploy).
    AI_DAY_MORNING: str = "5-12"
    AI_DAY_AFTERNOON: str = "12-17"
    AI_DAY_EVENING: str = "17-22"
    # Voice (Phase 1): Muse Spark stays primary brain (Mercury, then gpt-oss
    # fallbacks). STT via Groq-hosted whisper-large-v3-turbo (open weights,
    # no local). TTS v1 = browser speechSynthesis (no model/key). No telephone.
    STT_PROVIDER: str = "groq-whisper"
    STT_MODEL: str = "whisper-large-v3-turbo"
    STT_LANGUAGE: str = "en"
    TTS_PROVIDER: str = "browser"
    class Config:
        env_file = ".env"
        extra = "ignore"

@lru_cache
def get_settings() -> Settings:
    return Settings()
settings = get_settings()
