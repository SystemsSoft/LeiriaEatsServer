# Arquivo: api/routes/auth_routes.py
from fastapi import APIRouter, HTTPException, Depends
from sqlalchemy.orm import Session
from starlette import status

from core import acesso
from core.database import get_db
from repositories.restaurant_repo import RestaurantRepository
from schemas.auth import LoginRequest, LoginResponse
from schemas.company import CompanyCreateRequest

router = APIRouter()


def _token(restaurante) -> str:
    # Depois do login (que pode ter convertido a senha antiga para PBKDF2): a versão do token
    # segue a senha guardada agora.
    return acesso.emitir(acesso.RESTAURANTE, restaurante.gid, acesso.versao_da_senha(restaurante.password))


@router.post("/login", response_model=LoginResponse)
def login(request: LoginRequest, db: Session = Depends(get_db)):
    print(f"🔐 Tentativa de login: {request.login}")

    user = RestaurantRepository.check_credentials(db, request.login, request.password)

    if not user:
        raise HTTPException(status_code=401, detail="Login ou senha incorretos")


    if user.license is None or user.license.upper() != "ATIVO":
        print(f"🚫 Acesso negado para {user.name}: Licença '{user.license}'")

        # Cadastro na Stripe por concluir: entra no painel (para montar o cardápio, horários, etc.)
        # com stripe_pending=True — a gestão mostra um aviso fixo e o botão "Ativar pagamentos". Só
        # fica visível aos clientes quando a Stripe estiver concluída (catalogo_routes.ESTADO_VISIVEL).
        # Restaurantes desativados (INACTIVE) continuam sem acesso.
        if (user.status or "PENDING") in ("PENDING", "STRIPE_PENDING") and not user.stripe_onboarding_completed:
            print(f"🟡 {user.name} entra com o cadastro Stripe por concluir (status={user.status})")
            return {
                "authenticated": True,
                "restaurant_id": user.id,
                "gid": user.gid if user.gid else "",
                "name": user.name,
                "message": "Cadastro criado. Ative os pagamentos para começar a receber pedidos.",
                "stripe_pending": True,
                "token": _token(user)
            }

        return {
            "authenticated": False,
            "restaurant_id": 0,
            "gid": "",
            "name": "",
            "message": "Sua licença não está ATIVA. Contate o suporte."
        }

    print(f"✅ Acesso permitido para: {user.name}")
    return {
        "authenticated": True,
        "restaurant_id": user.id,
        "gid": user.gid if user.gid else "",
        "name": user.name,
        "message": "Login realizado com sucesso",
        "token": _token(user)
    }


@router.post("/company", status_code=status.HTTP_201_CREATED)
@router.post("/register", status_code=status.HTTP_201_CREATED)
def create_company(company: CompanyCreateRequest, db: Session = Depends(get_db)):
    print(f"🏭 Criando nova empresa: {company.name}")

    # Login duplicado: a restrição UNIQUE da base de dados rejeita e cai no except abaixo.
    try:
        new_restaurant = RestaurantRepository.create_company(db, company)
        return {
            "message": "Restaurante criado com sucesso!",
            "id": new_restaurant.id,
            "login": new_restaurant.login,
            "gid": new_restaurant.gid,
            "token": _token(new_restaurant),
        }
    except Exception as e:
        print(f"❌ Erro ao criar empresa: {e}")
        # Retorna erro 400 se já existir o login
        raise HTTPException(status_code=400, detail="Erro ao criar empresa. Login pode já existir.")