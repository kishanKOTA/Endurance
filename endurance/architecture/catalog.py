"""Known packages: what an import or dependency tells Atlas about a project.

Each entry maps Python import names, Python distribution names and npm package
names to a category and, for packages that talk to an external service, the
service node they imply plus the call shapes that indicate such a call.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from endurance.core.contracts import NodeKind

__all__ = [
    "KNOWN_PACKAGES",
    "LLM_SHAPE_COLLISIONS",
    "KnownPackage",
    "by_dist",
    "by_import",
    "by_npm",
    "normalize_dist",
]

# Categories
LLM_PROVIDER = "llm_provider"
LLM_FRAMEWORK = "llm_framework"
WEB_FRAMEWORK = "web_framework"
DATABASE = "database"
VECTOR_STORE = "vector_store"
ML_FRAMEWORK = "ml_framework"
DATA_ENGINEERING = "data_engineering"
BLOCKCHAIN = "blockchain"
CLOUD_SDK = "cloud_sdk"
FRONTEND_FRAMEWORK = "frontend_framework"
MOBILE_FRAMEWORK = "mobile_framework"
RATE_LIMITING = "rate_limiting"


@dataclass(frozen=True)
class KnownPackage:
    key: str
    category: str
    display: str
    imports: tuple[str, ...] = ()
    dists: tuple[str, ...] = ()
    npm: tuple[str, ...] = ()
    service_id: str | None = None
    service_kind: NodeKind | None = None
    shapes: tuple[str, ...] = ()
    """Call suffixes that indicate a call to this package's service."""
    embedding_shapes: tuple[str, ...] = ()


def _p(key: str, category: str, display: str, **kw: object) -> KnownPackage:
    return KnownPackage(key=key, category=category, display=display, **kw)  # type: ignore[arg-type]


_LLM = NodeKind.LANGUAGE_MODEL
_DB = NodeKind.DATABASE
_VEC = NodeKind.VECTOR_STORE

_SQL_SHAPES = ("execute", "executemany", "executescript", "fetch", "fetchrow", "fetchval")
_MONGO_SHAPES = (
    "find", "find_one", "insert_one", "insert_many", "update_one", "update_many",
    "delete_one", "delete_many", "aggregate", "count_documents",
)
_REDIS_SHAPES = ("setex", "hget", "hset", "hgetall", "incr", "expire", "lpush", "rpush", "zadd", "pipeline")

KNOWN_PACKAGES: tuple[KnownPackage, ...] = (
    # ---- LLM providers ----------------------------------------------------
    _p("openai", LLM_PROVIDER, "OpenAI", imports=("openai",), dists=("openai",), npm=("openai",),
       service_id="llm:openai", service_kind=_LLM,
       shapes=("chat.completions.create", "chat.completions.parse", "completions.create", "responses.create"),
       embedding_shapes=("embeddings.create",)),
    _p("anthropic", LLM_PROVIDER, "Anthropic", imports=("anthropic",), dists=("anthropic",),
       npm=("@anthropic-ai/sdk",), service_id="llm:anthropic", service_kind=_LLM,
       shapes=("messages.create", "messages.stream")),
    _p("google-genai", LLM_PROVIDER, "Google Gemini",
       imports=("google.generativeai", "google.genai", "vertexai"),
       dists=("google-generativeai", "google-genai", "google-cloud-aiplatform"),
       npm=("@google/generative-ai", "@google/genai"), service_id="llm:google", service_kind=_LLM,
       shapes=("generate_content", "generate_content_async"),
       embedding_shapes=("embed_content",)),
    _p("groq", LLM_PROVIDER, "Groq", imports=("groq",), dists=("groq",), npm=("groq-sdk",),
       service_id="llm:groq", service_kind=_LLM, shapes=("chat.completions.create",)),
    _p("together", LLM_PROVIDER, "Together AI", imports=("together",), dists=("together",),
       service_id="llm:together", service_kind=_LLM, shapes=("chat.completions.create",)),
    _p("mistral", LLM_PROVIDER, "Mistral", imports=("mistralai",), dists=("mistralai",),
       service_id="llm:mistral", service_kind=_LLM, shapes=("chat.complete", "chat.stream"),
       embedding_shapes=("embeddings.create",)),
    _p("cohere", LLM_PROVIDER, "Cohere", imports=("cohere",), dists=("cohere",), npm=("cohere-ai",),
       service_id="llm:cohere", service_kind=_LLM, shapes=("chat", "generate"), embedding_shapes=("embed",)),
    _p("litellm", LLM_PROVIDER, "LiteLLM (provider chosen at runtime)", imports=("litellm",),
       dists=("litellm",), service_id="llm:litellm", service_kind=_LLM,
       shapes=("completion", "acompletion"), embedding_shapes=("embedding", "aembedding")),
    _p("ollama", LLM_PROVIDER, "Ollama (local)", imports=("ollama",), dists=("ollama",), npm=("ollama",),
       service_id="llm:ollama", service_kind=_LLM, shapes=("chat", "generate"),
       embedding_shapes=("embeddings", "embed")),
    # ---- LLM / agent frameworks -------------------------------------------
    _p("langchain", LLM_FRAMEWORK, "LangChain", imports=("langchain", "langchain_core", "langchain_community",
       "langchain_openai", "langchain_anthropic", "langgraph"),
       dists=("langchain", "langchain-core", "langchain-community", "langchain-openai",
              "langchain-anthropic", "langgraph"), npm=("langchain", "@langchain/core")),
    _p("llama-index", LLM_FRAMEWORK, "LlamaIndex", imports=("llama_index",), dists=("llama-index",)),
    _p("crewai", LLM_FRAMEWORK, "CrewAI", imports=("crewai",), dists=("crewai",)),
    _p("autogen", LLM_FRAMEWORK, "AutoGen", imports=("autogen", "autogen_agentchat"),
       dists=("pyautogen", "autogen-agentchat")),
    # ---- Web frameworks ---------------------------------------------------
    _p("fastapi", WEB_FRAMEWORK, "FastAPI", imports=("fastapi",), dists=("fastapi",)),
    _p("starlette", WEB_FRAMEWORK, "Starlette", imports=("starlette",), dists=("starlette",)),
    _p("flask", WEB_FRAMEWORK, "Flask", imports=("flask",), dists=("flask",)),
    _p("django", WEB_FRAMEWORK, "Django", imports=("django",), dists=("django",)),
    _p("aiohttp", WEB_FRAMEWORK, "aiohttp", imports=("aiohttp",), dists=("aiohttp",)),
    _p("litestar", WEB_FRAMEWORK, "Litestar", imports=("litestar",), dists=("litestar",)),
    _p("express", WEB_FRAMEWORK, "Express", npm=("express",)),
    _p("fastify", WEB_FRAMEWORK, "Fastify", npm=("fastify",)),
    _p("nestjs", WEB_FRAMEWORK, "NestJS", npm=("@nestjs/core",)),
    # ---- Rate limiting ----------------------------------------------------
    _p("slowapi", RATE_LIMITING, "SlowAPI", imports=("slowapi",), dists=("slowapi",)),
    _p("fastapi-limiter", RATE_LIMITING, "fastapi-limiter", imports=("fastapi_limiter",),
       dists=("fastapi-limiter",)),
    _p("flask-limiter", RATE_LIMITING, "Flask-Limiter", imports=("flask_limiter",), dists=("flask-limiter",)),
    # ---- Databases --------------------------------------------------------
    _p("postgresql", DATABASE, "PostgreSQL", imports=("psycopg2", "psycopg", "asyncpg"),
       dists=("psycopg2", "psycopg2-binary", "psycopg", "psycopg-binary", "asyncpg"), npm=("pg", "postgres"),
       service_id="db:postgresql", service_kind=_DB, shapes=_SQL_SHAPES),
    _p("mysql", DATABASE, "MySQL", imports=("pymysql", "MySQLdb", "mysql.connector", "aiomysql"),
       dists=("pymysql", "mysqlclient", "mysql-connector-python", "aiomysql"), npm=("mysql", "mysql2"),
       service_id="db:mysql", service_kind=_DB, shapes=_SQL_SHAPES),
    _p("sqlite", DATABASE, "SQLite", imports=("sqlite3", "aiosqlite"), dists=("aiosqlite",),
       npm=("sqlite3", "better-sqlite3"), service_id="db:sqlite", service_kind=_DB, shapes=_SQL_SHAPES),
    _p("sqlalchemy", DATABASE, "SQL database (via SQLAlchemy)", imports=("sqlalchemy", "sqlmodel"),
       dists=("sqlalchemy", "sqlmodel"), service_id="db:sql", service_kind=_DB,
       shapes=("execute", "scalars", "scalar", "query")),
    _p("prisma", DATABASE, "SQL database (via Prisma)", npm=("@prisma/client", "prisma")),
    _p("mongodb", DATABASE, "MongoDB", imports=("pymongo", "motor"), dists=("pymongo", "motor"),
       npm=("mongodb", "mongoose"), service_id="db:mongodb", service_kind=_DB, shapes=_MONGO_SHAPES),
    _p("redis", DATABASE, "Redis", imports=("redis",), dists=("redis",), npm=("redis", "ioredis"),
       service_id="db:redis", service_kind=_DB, shapes=_REDIS_SHAPES),
    _p("elasticsearch", DATABASE, "Elasticsearch", imports=("elasticsearch",), dists=("elasticsearch",),
       service_id="db:elasticsearch", service_kind=_DB, shapes=("search", "index")),
    # ---- Vector stores ----------------------------------------------------
    _p("chromadb", VECTOR_STORE, "Chroma", imports=("chromadb",), dists=("chromadb",), npm=("chromadb",),
       service_id="vector:chroma", service_kind=_VEC, shapes=("query", "add", "upsert")),
    _p("pinecone", VECTOR_STORE, "Pinecone", imports=("pinecone",), dists=("pinecone", "pinecone-client"),
       npm=("@pinecone-database/pinecone",), service_id="vector:pinecone", service_kind=_VEC,
       shapes=("query", "upsert")),
    _p("qdrant", VECTOR_STORE, "Qdrant", imports=("qdrant_client",), dists=("qdrant-client",),
       service_id="vector:qdrant", service_kind=_VEC, shapes=("search", "query_points", "upsert")),
    _p("weaviate", VECTOR_STORE, "Weaviate", imports=("weaviate",), dists=("weaviate-client",),
       service_id="vector:weaviate", service_kind=_VEC, shapes=("near_text", "near_vector", "hybrid")),
    _p("faiss", VECTOR_STORE, "FAISS (in-process)", imports=("faiss",), dists=("faiss-cpu", "faiss-gpu"),
       service_id="vector:faiss", service_kind=_VEC, shapes=("search", "add")),
    _p("pgvector", VECTOR_STORE, "pgvector", imports=("pgvector",), dists=("pgvector",)),
    _p("lancedb", VECTOR_STORE, "LanceDB", imports=("lancedb",), dists=("lancedb",),
       service_id="vector:lancedb", service_kind=_VEC, shapes=("search",)),
    _p("milvus", VECTOR_STORE, "Milvus", imports=("pymilvus",), dists=("pymilvus",),
       service_id="vector:milvus", service_kind=_VEC, shapes=("search", "insert")),
    # ---- ML frameworks ----------------------------------------------------
    _p("torch", ML_FRAMEWORK, "PyTorch", imports=("torch",), dists=("torch",)),
    _p("tensorflow", ML_FRAMEWORK, "TensorFlow", imports=("tensorflow", "keras"),
       dists=("tensorflow", "keras"), npm=("@tensorflow/tfjs",)),
    _p("jax", ML_FRAMEWORK, "JAX", imports=("jax",), dists=("jax",)),
    _p("onnxruntime", ML_FRAMEWORK, "ONNX Runtime", imports=("onnxruntime",),
       dists=("onnxruntime", "onnxruntime-gpu")),
    _p("transformers", ML_FRAMEWORK, "Hugging Face Transformers", imports=("transformers",),
       dists=("transformers",)),
    _p("sentence-transformers", ML_FRAMEWORK, "Sentence Transformers", imports=("sentence_transformers",),
       dists=("sentence-transformers",), service_id="embedding:sentence-transformers",
       service_kind=NodeKind.EMBEDDING_MODEL, embedding_shapes=("encode",)),
    _p("scikit-learn", ML_FRAMEWORK, "scikit-learn", imports=("sklearn",), dists=("scikit-learn",)),
    _p("xgboost", ML_FRAMEWORK, "XGBoost", imports=("xgboost",), dists=("xgboost",)),
    # ---- Data engineering -------------------------------------------------
    _p("spark", DATA_ENGINEERING, "Apache Spark", imports=("pyspark",), dists=("pyspark",)),
    _p("kafka", DATA_ENGINEERING, "Apache Kafka", imports=("kafka", "confluent_kafka", "aiokafka"),
       dists=("kafka-python", "confluent-kafka", "aiokafka"), npm=("kafkajs",)),
    _p("airflow", DATA_ENGINEERING, "Apache Airflow", imports=("airflow",), dists=("apache-airflow",)),
    _p("dask", DATA_ENGINEERING, "Dask", imports=("dask",), dists=("dask",)),
    _p("beam", DATA_ENGINEERING, "Apache Beam", imports=("apache_beam",), dists=("apache-beam",)),
    _p("dbt", DATA_ENGINEERING, "dbt", imports=("dbt",), dists=("dbt-core",)),
    # ---- Blockchain -------------------------------------------------------
    _p("web3", BLOCKCHAIN, "web3", imports=("web3",), dists=("web3",), npm=("web3",)),
    _p("ethers", BLOCKCHAIN, "ethers", npm=("ethers",)),
    _p("hardhat", BLOCKCHAIN, "Hardhat", npm=("hardhat",)),
    _p("brownie", BLOCKCHAIN, "Brownie", imports=("brownie",), dists=("eth-brownie",)),
    # ---- Cloud SDKs -------------------------------------------------------
    _p("aws", CLOUD_SDK, "AWS SDK", imports=("boto3", "botocore", "aioboto3"),
       dists=("boto3", "botocore", "aioboto3"), npm=("aws-sdk",)),
    _p("gcp", CLOUD_SDK, "Google Cloud SDK", imports=("google.cloud",), dists=("google-cloud-storage",)),
    _p("azure", CLOUD_SDK, "Azure SDK", imports=("azure",), dists=("azure-identity", "azure-storage-blob")),
    # ---- Frontend / mobile (npm) -----------------------------------------
    _p("react", FRONTEND_FRAMEWORK, "React", npm=("react",)),
    _p("next", FRONTEND_FRAMEWORK, "Next.js", npm=("next",)),
    _p("vue", FRONTEND_FRAMEWORK, "Vue", npm=("vue", "nuxt")),
    _p("svelte", FRONTEND_FRAMEWORK, "Svelte", npm=("svelte", "@sveltejs/kit")),
    _p("angular", FRONTEND_FRAMEWORK, "Angular", npm=("@angular/core",)),
    _p("react-native", MOBILE_FRAMEWORK, "React Native", npm=("react-native", "expo")),
)

# Non-LLM packages whose APIs share an LLM call shape (e.g. Twilio's
# client.messages.create sends an SMS). If one is imported, a matching call is
# not reported as an unidentified LLM provider.
LLM_SHAPE_COLLISIONS: dict[str, frozenset[str]] = {
    "messages.create": frozenset({"twilio", "slack_sdk", "vonage"}),
    "completions.create": frozenset(),
}


def normalize_dist(name: str) -> str:
    """PEP 503 normalisation of a Python distribution name."""
    return re.sub(r"[-_.]+", "-", name).lower()


_BY_DIST = {normalize_dist(d): p for p in KNOWN_PACKAGES for d in p.dists}
_BY_NPM = {n: p for p in KNOWN_PACKAGES for n in p.npm}
_BY_IMPORT = sorted(
    ((imp, p) for p in KNOWN_PACKAGES for imp in p.imports), key=lambda t: -len(t[0])
)


def by_dist(name: str) -> KnownPackage | None:
    return _BY_DIST.get(normalize_dist(name))


def by_npm(name: str) -> KnownPackage | None:
    return _BY_NPM.get(name)


def by_import(module: str) -> KnownPackage | None:
    """Longest known import prefix of a dotted module name (``google.genai.types`` -> google-genai)."""
    for imp, pkg in _BY_IMPORT:
        if module == imp or module.startswith(imp + "."):
            return pkg
    return None
