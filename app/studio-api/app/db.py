import os
import psycopg
from pgvector.psycopg import register_vector

POSTGRES_HOST = os.getenv("POSTGRES_HOST", "databases_postgres")
POSTGRES_PORT = int(os.getenv("POSTGRES_PORT", "5432"))
POSTGRES_DB = os.getenv("POSTGRES_DB", "inkforge")
POSTGRES_USER = os.getenv("POSTGRES_USER", "postgres")
POSTGRES_PASSWORD = os.getenv("POSTGRES_PASSWORD", "")


def get_dsn() -> str:
    return (
        f"host={POSTGRES_HOST} port={POSTGRES_PORT} dbname={POSTGRES_DB} "
        f"user={POSTGRES_USER} password={POSTGRES_PASSWORD}"
    )


def get_conn():
    conn = psycopg.connect(get_dsn(), autocommit=True)
    try:
        register_vector(conn)
    except Exception:
        pass
    return conn


def init_db():
    with psycopg.connect(get_dsn(), autocommit=True) as conn:
        conn.execute("CREATE EXTENSION IF NOT EXISTS vector;")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS media_items (
                id SERIAL PRIMARY KEY,
                series_id TEXT NOT NULL DEFAULT 'suburban-secrets',
                source_path TEXT NOT NULL UNIQUE,
                media_type TEXT NOT NULL,
                title TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'queued',
                error_message TEXT,
                transcript_preview TEXT,
                full_text TEXT,
                chunk_count INT DEFAULT 0,
                duration_seconds FLOAT,
                created_at TIMESTAMPTZ DEFAULT NOW(),
                updated_at TIMESTAMPTZ DEFAULT NOW()
            );
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS research_chunks (
                id SERIAL PRIMARY KEY,
                media_item_id INT REFERENCES media_items(id) ON DELETE CASCADE,
                series_id TEXT NOT NULL DEFAULT 'suburban-secrets',
                chunk_index INT NOT NULL,
                content TEXT NOT NULL,
                embedding vector(768),
                created_at TIMESTAMPTZ DEFAULT NOW()
            );
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_research_chunks_series
            ON research_chunks(series_id);
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_research_chunks_fts
            ON research_chunks USING GIN (to_tsvector('english', content));
        """)
