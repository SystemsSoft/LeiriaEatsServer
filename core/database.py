import os
from urllib.parse import quote_plus

from sqlalchemy import create_engine
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.orm import sessionmaker
from dotenv import load_dotenv

load_dotenv()

# Ligação à base de dados: tudo do .env. A senha NUNCA no código — esteve aqui escrita até à revisão
# de segurança de 02/12/2026 (e no histórico do git, que esteve público), por isso tem de ser trocada na Lightsail.


DB_USER = os.getenv("DB_USER", "dbmasteruser")
DB_PASS = os.getenv("DB_PASS", "")
DB_HOST = os.getenv("DB_HOST", "ls-a35b39571f98371c2c19d0e57d94c462a12f839b.c30kaeycgg6x.eu-south-2.rds.amazonaws.com")
DB_PORT = os.getenv("DB_PORT", "3306")
DB_NAME = os.getenv("DB_NAME", "KomaDB")

if not DB_PASS:
    print("⚠️ AVISO: DB_PASS não está no .env — a ligação à base de dados vai falhar.")

# String de Conexão no formato Python (SQLAlchemy)
# Sintaxe: mysql+pymysql://usuario:senha@host:porta/nome_banco
SQLALCHEMY_DATABASE_URL = f"mysql+pymysql://{DB_USER}:{quote_plus(DB_PASS)}@{DB_HOST}:{DB_PORT}/{DB_NAME}"

# --- CRIAÇÃO DA ENGINE ---
# pool_recycle é importante para conexões AWS que caem por inatividade
engine = create_engine(
    SQLALCHEMY_DATABASE_URL,
    # ── Pool de conexões ────────────────────────────────────────────────────
    # O MySQL da Lightsail aceita 61 ligações no total, e cada worker do uvicorn tem o seu
    # pool. Com 5+10, 50 pedidos simultâneos esgotavam o pool e falhavam ao fim de 30 s
    # (teste de carga de 06/11/2026). Por omissão 8+12 = 20 por worker: 2 workers usam 40
    # e sobra margem para scripts e manutenção. DB_POOL_SIZE/DB_MAX_OVERFLOW no .env.
    pool_size=int(os.getenv("DB_POOL_SIZE", 8)),         # conexões permanentes no pool
    max_overflow=int(os.getenv("DB_MAX_OVERFLOW", 12)),  # conexões extras acima do pool_size
    pool_timeout=10,           # segundos para aguardar uma conexão livre (falha rápido num pico)
    # ── Evitar conexões mortas (AWS NAT encerra idle após ~300s) ───────────
    pool_recycle=280,          # recicla conexões ao fim de 280s (abaixo do limite AWS)
    pool_pre_ping=True,        # testa a conexão antes de usar (SELECT 1)
    # ── Timeout de rede na ligação inicial ─────────────────────────────────
    connect_args={
        "connect_timeout": 10,     # falha rápida se não conseguir ligar em 10s
        "read_timeout":    30,     # timeout para leitura de dados (evita hang indefinido)
        "write_timeout":   30,     # timeout para escrita de dados
    },
)

# --- SESSÃO DO BANCO ---
# Cada requisição vai usar uma instância dessa SessionLocal
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

# --- BASE PARA OS MODELS ---
# Todos os seus modelos (tabelas) vão herdar dessa classe
Base = declarative_base()

# Função auxiliar para pegar a conexão nas rotas (Dependency Injection)
def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()