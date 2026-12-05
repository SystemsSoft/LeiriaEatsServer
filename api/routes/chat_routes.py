import base64

from fastapi import APIRouter, Depends, Header, HTTPException, WebSocket
from sqlalchemy.orm import Session
from typing import Optional, List
from pydantic import BaseModel

from core.auth_interna import token_interno_valido
from core.database import get_db
from schemas.models import UserRequest, SearchResponse, Restaurant
from services.ai_service import AIService
from services.hybrid_ai_service import HybridAIService
from services.session_service import SessionManager
from services.gemini_live_bridge import GeminiLiveBridge
from services.gemini_sales_service import GeminiSalesAgent

router = APIRouter()


# Schema para chat com IA conversacional
class ChatRequest(BaseModel):
    message: str
    restaurant_gid: Optional[str] = None
    session_id: Optional[str] = None


class ProductItem(BaseModel):
    id: int
    gid: Optional[str] = ""
    name: str
    price: float
    image_url: Optional[str] = None
    description: Optional[str] = None
    category: Optional[str] = None
    rating: Optional[float] = None
    is_popular: Optional[bool] = False
    is_available: Optional[bool] = True
    is_surprise_box: Optional[bool] = False
    surprise_box_pickup_start: Optional[str] = None
    surprise_box_pickup_end: Optional[str] = None
    serves_people: Optional[int] = None
    portion_size: Optional[str] = None
    preparation_time_minutes: Optional[int] = None
    preparation_time: Optional[str] = None
    ingredients: Optional[str] = None
    allergens: Optional[str] = None
    dietary_tags: Optional[str] = None
    spice_level: Optional[str] = None
    calories: Optional[int] = None
    recommended_for: Optional[str] = None
    search_tags: Optional[str] = None
    restaurant_gid: Optional[str] = None
    restaurant_name: Optional[str] = None
    restaurant_plan: Optional[str] = None
    quantity: int = 0


class ChatResponse(BaseModel):
    response: str
    products: List[ProductItem] # Apenas sugestões da IA
    cartProducts: List[ProductItem] = [] # Detalhes dos itens que já estão no carrinho
    intent: str
    session_id: str
    cart: dict
    show_cart: bool = False
    order_confirmed: bool = False
    restaurantResults: List[Restaurant] = []


# Rota antiga (mantida para compatibilidade)
@router.post("/chat", response_model=SearchResponse)
def semantic_search(request: UserRequest, db: Session = Depends(get_db)):
    user_query = request.text.strip()
    return AIService.process_search(user_query, db=db)


# Nova rota com IA conversacional (Gemini) + sessão
@router.post("/chat/sales", response_model=ChatResponse)
def chat_sales(request: ChatRequest, db: Session = Depends(get_db)):
    """
    Chat conversacional com agente de vendas inteligente
    Usa E5 (busca semântica) + Gemini (conversação) + Sessão (carrinho e histórico)
    """
    result = HybridAIService.process_sales_chat(
        user_message=request.message,
        restaurant_gid=request.restaurant_gid,
        cart=[],
        db=db,
        session_id=request.session_id
    )

    return ChatResponse(
        response=result["response"],
        products=result["products"],
        intent=result["intent"],
        session_id=result["session_id"],
        cart=result["cart"],
        show_cart=result.get("show_cart", False),
        order_confirmed=result.get("order_confirmed", False)
    )


from fastapi.responses import StreamingResponse
import json

@router.post("/chat/sales/stream")
def chat_sales_stream(request: ChatRequest, db: Session = Depends(get_db)):
    """
    Chat em tempo real (Streaming) usando SSE (Server-Sent Events)
    O texto aparece à medida que é gerado pela IA.
    """
    def event_generator():
        for chunk in HybridAIService.process_sales_chat_stream(
            user_message=request.message,
            restaurant_gid=request.restaurant_gid,
            db=db,
            session_id=request.session_id
        ):
            # Formato standard SSE: data: <payload>\n\n
            yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"

    return StreamingResponse(event_generator(), media_type="text/event-stream")


# Endpoint para consultar o carrinho da sessão
@router.get("/chat/cart/{session_id}")
def get_cart(session_id: str):
    """Retorna o carrinho atual de uma sessão"""
    session = SessionManager.get(session_id)
    if not session:
        return {"error": "Sessão não encontrada ou expirada", "cart": None}
    return {"session_id": session_id, "cart": session.get_cart_summary()}


# Endpoint para limpar o carrinho
@router.delete("/chat/cart/{session_id}")
def clear_cart(session_id: str):
    """Limpa o carrinho de uma sessão"""
    session = SessionManager.get(session_id)
    if not session:
        return {"error": "Sessão não encontrada ou expirada"}
    session.clear_cart()
    SessionManager.save(session)
    return {"message": "Carrinho limpo com sucesso", "session_id": session_id}


# Endpoint para encerrar sessão completamente
@router.delete("/chat/session/{session_id}")
def end_session(session_id: str):
    """Encerra uma sessão (remove do Redis/RAM)"""
    SessionManager.delete(session_id)
    return {"message": "Sessão encerrada", "session_id": session_id}


# Endpoint para resetar histórico e carrinho mantendo o ID da sessão
@router.post("/chat/session/{session_id}/reset")
def reset_session(session_id: str):
    """Limpa histórico e carrinho para iniciar um novo pedido do zero"""
    session = SessionManager.get(session_id)
    if not session:
        return {"error": "Sessão não encontrada ou expirada"}
    
    session.reset_session()
    SessionManager.save(session)
    return {"message": "Histórico e carrinho limpos com sucesso", "session_id": session_id}


@router.post("/chat/session/{session_id}/confirm")
def confirm_order(session_id: str):
    """
    Finaliza o pedido oficialmente.
    O aplicativo chama isto após o usuário confirmar na sacola.
    """
    session = SessionManager.get(session_id)
    if not session:
        return {"error": "Sessão não encontrada ou expirada"}
    
    # Gerar sumário final antes de resetar
    summary = session.get_cart_summary()
    
    # Limpa a sessão para o próximo pedido
    session.reset_session()
    SessionManager.save(session)
    
    print(f"✅ [Chat] Pedido confirmado pelo App para sessão: {session_id[:8]}...")
    
    return {
        "message": "Pedido confirmado com sucesso",
        "session_id": session_id,
        "order_confirmed": True,
        "final_cart": summary
    }


# Rota de status dos modelos
@router.get("/chat/status")
def chat_status(x_admin_token: Optional[str] = Header(None)):
    """Sem token: só "ready"/"loading" (é o que a app de pedidos verifica). Com X-Admin-Token
    (core/auth_interna.py): modelos, uso diário do Gemini e sessões ativas."""
    status = HybridAIService.get_status()
    if not token_interno_valido(x_admin_token):
        return {"status": "ready" if status["system_ready"] else "loading"}
    session_stats = SessionManager.get_stats()

    response = {
        "status": "ready" if status["system_ready"] else "loading",
        "e5_status": "loaded" if status["e5_loaded"] else "not_loaded",
        "gemini_status": "ready" if status["gemini_ready"] else "not_ready",
        "active_sessions": session_stats["active_sessions"],
        "details": status
    }

    if status.get("gemini_usage"):
        usage = status["gemini_usage"]
        response["gemini_daily_usage"] = {
            "used": usage["requests_today"],
            "limit": usage["limit_daily"],
            "remaining": usage["remaining_today"],
            "percentage": f"{usage['percentage_used']:.1f}%"
        }

    if status.get("gemini_cache"):
        response["cache_info"] = status["gemini_cache"]

    return response


# Conversa de voz em tempo real (Gemini Live API) — mesma sessão/carrinho do chat
# por texto, reaproveitando a validação de HybridAIService._executar_ferramenta.
# Ver services/gemini_live_bridge.py para o motivo do modelo escolhido e das
# limitações encontradas (native-audio não chama function-calling de verdade).
@router.websocket("/chat/voice/{session_id}")
async def chat_voice(
    websocket: WebSocket,
    session_id: str,
    nome: Optional[str] = None,
    idioma: Optional[str] = None,
    saudacao_app: Optional[str] = None,
    bloqueado: Optional[str] = None,
    db: Session = Depends(get_db),
):
    bridge = GeminiLiveBridge(session_id=session_id, db=db, nome_usuario=nome, idioma=idioma,
                              saudacao_app=saudacao_app, bloqueado=bloqueado in ("1", "true"))
    await bridge.run(websocket)


# Síntese de voz avulsa (texto → áudio) — usa a MESMA voz da ligação ao vivo
# ("Aoede", GeminiSalesAgent.TTS_VOICE) em vez das vozes nativas do Android/iOS,
# pra unificar a voz em todo o app (chat, sacola, onboarding, perfil). Devolve
# PCM16 mono 24kHz em base64 — mesmo formato do áudio da Live API, o app
# reaproveita o mesmo player (LiveAudioPlayer).
class SpeakRequest(BaseModel):
    text: str


class SpeakResponse(BaseModel):
    audio_base64: str
    mime_type: str = "audio/l16;rate=24000;channels=1"


@router.post("/chat/speak", response_model=SpeakResponse)
def speak(request: SpeakRequest):
    audio = GeminiSalesAgent.synthesize_speech(request.text)
    if audio is None:
        raise HTTPException(status_code=503, detail="Não foi possível sintetizar a fala no momento.")
    return SpeakResponse(audio_base64=base64.b64encode(audio).decode("ascii"))
