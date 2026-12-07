# Arquivo: scripts/criar_admin.py
"""Cria ou gere contas do painel do CTO (/admin). Correr no servidor, na pasta da API:

    python3 scripts/criar_admin.py criar <login>          # pede a senha; mostra o segredo do 2FA
    python3 scripts/criar_admin.py repor-2fa <login>      # novo segredo (telemóvel perdido)
    python3 scripts/criar_admin.py senha <login>          # nova senha
    python3 scripts/criar_admin.py desativar <login>
    python3 scripts/criar_admin.py ativar <login>

Mudar a senha ou o 2FA termina as sessões abertas dessa conta. O segredo do 2FA aparece só aqui,
uma vez: adicione-o já na app de autenticação (Google Authenticator, 1Password, Authy...).
"""
import getpass
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import senhas, totp  # noqa: E402
from core.database import Base, SessionLocal, engine  # noqa: E402
from core.sql_models import AdminDB  # noqa: E402

TAMANHO_MINIMO_SENHA = 12


def _pedir_senha() -> str:
    while True:
        senha = getpass.getpass(f"Senha (mín. {TAMANHO_MINIMO_SENHA} caracteres): ")
        if len(senha) < TAMANHO_MINIMO_SENHA:
            print("Demasiado curta.")
        elif senha != getpass.getpass("Repita a senha: "):
            print("Não coincidem.")
        else:
            return senha


def _mostrar_2fa(admin: AdminDB) -> None:
    print("\nAdicione na app de autenticação (escolha 'introduzir chave manualmente'):")
    print(f"  Conta:  {admin.login}")
    print(f"  Chave:  {admin.totp_secret}")
    print(f"  Ou abra/converta em QR:  {totp.uri_para_app(admin.totp_secret, admin.login)}")
    print("Depois entre em https://api.leiriaeats.com/admin/ com o código de 6 dígitos.\n")


def main() -> int:
    if len(sys.argv) != 3:
        print(__doc__)
        return 2
    comando, login = sys.argv[1], sys.argv[2].strip()
    Base.metadata.create_all(bind=engine, tables=[AdminDB.__table__])
    db = SessionLocal()
    try:
        admin = db.query(AdminDB).filter(AdminDB.login == login).first()
        if comando == "criar":
            if admin:
                print(f"Já existe a conta {login}.")
                return 1
            admin = AdminDB(login=login, password=senhas.gerar_hash(_pedir_senha()),
                            totp_secret=totp.gerar_segredo(), totp_ultimo_passo=0, ativo=True)
            db.add(admin)
            db.commit()
            print(f"Conta {login} criada.")
            _mostrar_2fa(admin)
            return 0
        if admin is None:
            print(f"Não existe a conta {login}.")
            return 1
        if comando == "repor-2fa":
            admin.totp_secret = totp.gerar_segredo()
            admin.totp_ultimo_passo = 0
            db.commit()
            _mostrar_2fa(admin)
        elif comando == "senha":
            admin.password = senhas.gerar_hash(_pedir_senha())
            db.commit()
            print("Senha mudada.")
        elif comando in ("desativar", "ativar"):
            admin.ativo = comando == "ativar"
            admin.falhas_seguidas = 0
            admin.bloqueado_ate = None
            db.commit()
            print(f"Conta {login} {'ativada' if admin.ativo else 'desativada'}.")
        else:
            print(__doc__)
            return 2
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
