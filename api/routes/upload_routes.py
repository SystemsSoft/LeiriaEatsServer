# Arquivo: api/routes/upload_routes.py
from io import BytesIO

from typing import Optional

from fastapi import APIRouter, Depends, File, Header, HTTPException, Query, UploadFile
from sqlalchemy.orm import Session

from core import acesso
from core.database import get_db
from services.imagens import e_imagem, url_da_miniatura
from services.s3_service import upload_file_to_s3

router = APIRouter()

# Fotos de telemóvel cabem folgadas; o nginx corta acima de 20 MB (client_max_body_size).
TAMANHO_MAXIMO_UPLOAD = 10 * 1024 * 1024


@router.post("/upload/image")
async def upload_image(
        file: UploadFile = File(...),
        # NOVO: Recebe o tipo de upload (padrão é 'company')
        type: str = Query("company", enum=["company", "product"]),
        db: Session = Depends(get_db),
        authorization: Optional[str] = Header(None),
):
    print(f"📸 Recebendo imagem ({type}) para upload: {file.filename}")
    acesso.exigir_algum_restaurante(authorization, db, "upload_image")

    # Define a pasta com base no tipo
    target_folder = "Restaurants"
    if type == "product":
        target_folder = "Cardapio"

    # Só imagens: o bucket é público, e sem esta verificação qualquer ficheiro (HTML, SVG com
    # script, executáveis) ficava alojado lá com o nosso domínio (revisão de 02/12/2026).
    conteudo = await file.read(TAMANHO_MAXIMO_UPLOAD + 1)
    if len(conteudo) > TAMANHO_MAXIMO_UPLOAD:
        raise HTTPException(status_code=413, detail="Imagem demasiado grande (máximo 10 MB).")
    if not e_imagem(conteudo):
        raise HTTPException(status_code=400, detail="O ficheiro enviado não é uma imagem.")

    # Passa a pasta correta para o serviço
    image_url = upload_file_to_s3(BytesIO(conteudo), file.filename, folder=target_folder)

    if not image_url:
        raise HTTPException(status_code=500, detail="Falha ao fazer upload da imagem")

    # "url" continua a ser a imagem grande (a que se guarda no produto/restaurante); a miniatura
    # vai à parte para quem a quiser usar em listas (ver services/imagens.py).
    return {"url": image_url, "thumbnail_url": url_da_miniatura(image_url)}