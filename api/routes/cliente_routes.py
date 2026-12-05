# Arquivo: api/routes/cliente_routes.py
"""Registo do cliente da app KomaAi: dá-lhe um id e o token de acesso (core/acesso.py)."""
import re
from typing import Optional

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from ulid import ULID

from core import acesso
from core.database import get_db
from core.sql_models import ClienteAppDB, SavedPaymentMethodDB

router = APIRouter()

# Formato do id que a app inventava antes desta revisão ("U-12345").
_ID_ANTIGO = re.compile(r"^U-\d{5}$")


class RegistoClienteRequest(BaseModel):
    # Id que a app já usava (para não perder o histórico de pedidos). Opcional.
    id_antigo: Optional[str] = None


class RegistoClienteResponse(BaseModel):
    user_id: str
    token: Optional[str]
    # False quando o id antigo já tinha sido reclamado por outro aparelho: a app passa a usar o novo.
    manteve_id_antigo: bool = False


@router.post("/clientes/registo", response_model=RegistoClienteResponse)
def registar_cliente(pedido: RegistoClienteRequest, db: Session = Depends(get_db)):
    antigo = (pedido.id_antigo or "").strip()
    if _ID_ANTIGO.match(antigo):
        try:
            db.add(ClienteAppDB(user_id=antigo, id_antigo_reclamado=True))
            # Quem reclama não prova que é o dono do id: não pode herdar cartões guardados antes.
            db.query(SavedPaymentMethodDB).filter(SavedPaymentMethodDB.user_id == antigo).delete()
            db.commit()
            print(f"👤 Cliente {antigo} reclamado por este aparelho")
            return RegistoClienteResponse(user_id=antigo, token=acesso.emitir(acesso.CLIENTE, antigo),
                                          manteve_id_antigo=True)
        except IntegrityError:
            db.rollback()  # já reclamado (por este ou por outro aparelho): sem token sem prova — id novo
            print(f"⚠️ Cliente {antigo} já tinha sido reclamado: este aparelho recebe um id novo")

    novo = f"C-{ULID()}"
    db.add(ClienteAppDB(user_id=novo))
    db.commit()
    return RegistoClienteResponse(user_id=novo, token=acesso.emitir(acesso.CLIENTE, novo))
