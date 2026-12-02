# Arquivo: schemas/product.py
from pydantic import BaseModel, Field, field_validator
from typing import Optional

class ProductCreateRequest(BaseModel):
    name: str
    description: str
    price: float = Field(ge=0)  # preço negativo baixava o total cobrado (revisão de 02/12/2026)
    image_url: Optional[str] = None
    restaurant_gid: Optional[str] = None
    restaurant_id: Optional[str] = None # Fallback para apps antigos que enviam restaurant_id com GID
    category: str
    preparation_time: Optional[str] = None

    # Novas colunas para IA
    ingredients: Optional[str] = None
    allergens: Optional[str] = None
    dietary_tags: Optional[str] = None
    spice_level: Optional[str] = "não picante"
    serves_people: Optional[int] = None
    portion_size: Optional[str] = None
    calories: Optional[int] = None
    is_popular: Optional[bool] = False
    is_available: Optional[bool] = True
    is_surprise_box: Optional[bool] = False
    preparation_time_minutes: Optional[int] = None
    recommended_for: Optional[str] = None
    search_tags: Optional[str] = None

    # Obrigatório no formulário do KomaRestaurant (PLANO_RECOLHA_MULTI_RESTAURANTE.md, 4.4).
    # Continua Optional aqui — e não `int` obrigatório — para não quebrar de imediato a
    # criação/edição de produto vinda de uma versão do app publicada antes deste campo
    # existir; a obrigatoriedade real é aplicada no formulário. Quando vier preenchido, é
    # validado; quando não vier, cai no fallback por categoria em tempo de leitura
    # (services/transit_tolerance_service.resolve_transit_tolerance).
    transit_tolerance_minutes: Optional[int] = None

    @field_validator("transit_tolerance_minutes")
    @classmethod
    def _validar_tolerancia(cls, v: Optional[int]) -> Optional[int]:
        if v is not None and not (5 <= v <= 120):
            raise ValueError("transit_tolerance_minutes deve estar entre 5 e 120 minutos")
        return v

class ProductResponse(BaseModel):
    id: int
    name: str
    gid: Optional[str] = ""
    description: str
    price: float
    image_url: Optional[str]
    restaurant_gid: Optional[str] = ""
    category: str
    preparation_time: Optional[str]
    rating: Optional[float] = None

    # Novas colunas para IA
    ingredients: Optional[str] = None
    allergens: Optional[str] = None
    dietary_tags: Optional[str] = None
    spice_level: Optional[str] = None
    serves_people: Optional[int] = None
    portion_size: Optional[str] = None
    calories: Optional[int] = None
    is_popular: Optional[bool] = None
    is_available: Optional[bool] = None
    is_surprise_box: Optional[bool] = None
    preparation_time_minutes: Optional[int] = None
    recommended_for: Optional[str] = None
    search_tags: Optional[str] = None
    transit_tolerance_minutes: Optional[int] = None

    class Config:
        from_attributes = True