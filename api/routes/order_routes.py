# Arquivo: api/routes/order_routes.py
from typing import List, Dict, Any, Optional
import math
import os
from datetime import datetime, timezone, timedelta

import secrets
import stripe
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, Header
from core import acesso
from fastapi.responses import HTMLResponse
from sqlalchemy.orm import Session

from core import config
from core.database import get_db, SessionLocal
from core.status_pedido import sincronizar_status_do_pedido
from core.sql_models import OrderDB, OrderItemDB, ProductDB, RestaurantDB, SavedPaymentMethodDB, ProductRatingDB, DeliveryZoneDB, DriverDB, SubOrderDB, DeliveryRouteDB
from repositories.restaurant_repo import RestaurantRepository
from schemas.models import OrderRequest, OrderResponse, OrderStatusUpdate, OrderStatusResponse, RatingRequest, DeliveryFeeRequest, SubOrderResponse, OrderItemResponse
from services.ai_service import AIService
from services.courier_notification_service import clear_dispatch_state

router = APIRouter()

# Garante que chamadas Stripe nesse módulo usem a chave secreta do backend
stripe.api_key = config.settings.STRIPE_API_KEY


# ─── Utilitário: Fórmula de Haversine ──────────────────────────────────────
def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Calcula a distância em km entre dois pontos geográficos (WGS-84)."""
    R = 6371.0  # Raio médio da Terra em km
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
    return 2 * R * math.asin(math.sqrt(a))


# ─── Helper: Resolve taxa de entrega ──────────────────────────────────────
def _resolve_delivery_fee(
    *,
    db: Session,
    restaurant: RestaurantDB,
    distance_km: float,
) -> dict:
    """
    Calcula e devolve a taxa de entrega correcta para a distância dada.

    • use_own_delivery=True  → usa as delivery_zones habilitadas do restaurante
                               (menor raio que abranja a distância).
    • use_own_delivery=False → escalões padrão da plataforma (até 6 km).

    Levanta HTTPException 400 se o endereço estiver fora da área de entrega.
    """
    if restaurant.use_own_delivery:
        zones = (
            db.query(DeliveryZoneDB)
            .filter(
                DeliveryZoneDB.restaurant_id == restaurant.id,
                DeliveryZoneDB.enabled == True,
            )
            .order_by(DeliveryZoneDB.radius_km.asc())
            .all()
        )

        matched_zone = next((z for z in zones if distance_km <= z.radius_km), None)

        if not matched_zone:
            max_radius = zones[-1].radius_km if zones else 0
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Endereço fora da área de entrega do restaurante. "
                    f"Distância calculada: {distance_km:.2f} km "
                    f"(raio máximo configurado: {max_radius:.2f} km)."
                ),
            )

        print(f"🚚 Entrega própria — Zona {matched_zone.zone}: {matched_zone.price} € (raio {matched_zone.radius_km} km)")
        return {
            "distance_km": round(distance_km, 2),
            "delivery_fee": matched_zone.price,
            "tier": matched_zone.zone,
            "zone_id": matched_zone.id,
            "use_own_delivery": True,
        }

    # ── Escalões padrão da plataforma ─────────────────────────────────────
    if distance_km <= 2.0:
        fee, tier = 1.99, 1
    elif distance_km <= 4.0:
        fee, tier = 2.99, 2
    elif distance_km <= 6.0:
        fee, tier = 3.99, 3
    else:
        raise HTTPException(
            status_code=400,
            detail=f"Endereço fora da área de entrega. Distância calculada: {distance_km:.2f} km (máximo permitido: 6 km).",
        )

    return {
        "distance_km": round(distance_km, 2),
        "delivery_fee": fee,
        "tier": tier,
        "use_own_delivery": False,
    }


# ─── Endpoint: Calcular taxa de entrega ────────────────────────────────────
@router.post("/orders/delivery-fee")
def calculate_delivery_fee(payload: DeliveryFeeRequest, db: Session = Depends(get_db)):
    """
    Calcula a taxa de entrega com base na distância entre o cliente e o restaurante.

    Se o restaurante usar entrega própria (use_own_delivery=True), aplica o preço
    definido nas zonas de entrega (delivery_zones).
    Caso contrário, aplica os escalões padrão da plataforma.
    """
    restaurant = RestaurantRepository.get_by_gid(db, payload.restaurant_gid)
    if not restaurant:
        raise HTTPException(status_code=404, detail="Restaurante não encontrado.")

    distance_km = _haversine_km(
        payload.customer_latitude,
        payload.customer_longitude,
        payload.restaurant_latitude,
        payload.restaurant_longitude,
    )
    print(f"📍 Distância calculada: {distance_km:.2f} km")

    return _resolve_delivery_fee(db=db, restaurant=restaurant, distance_km=distance_km)


def get_commission_rate(plan: str | None, use_own_delivery: bool = False) -> float:
    """Retorna a taxa de comissão com base no plano do restaurante.
    - use_own_delivery=True → 15% (fixo, independente do plano)
    - ESSENCE              → 18%
    - SMART                → 21%
    """
    if use_own_delivery:
        return 0.15
    if plan and plan.upper() == "SMART":
        return 0.21
    return 0.18  # ESSENCE é o padrão


def _try_automatic_payment_with_saved_card(
    *,
    db: Session,
    new_order: OrderDB,
    saved_method: SavedPaymentMethodDB,
    restaurant: RestaurantDB,
    amount_cents: int,
    platform_fee: int,
):
    """
    Tenta cobrar off-session usando o último cartão salvo do usuário.
    Retorna um dict com dados do pagamento quando sucesso, ou None para fallback em Checkout.

    NOTA (2026-08-27): esta função não é chamada em nenhum lugar do código hoje — é
    código morto. Ajustada mesmo assim para o fluxo de captura manual
    (PLANO_PAGAMENTO_2_ETAPAS.md) porque, se um dia for conectada (ex.: "pedir de novo"
    com 1 toque), o caminho óbvio de reintrodução repetiria o Destination Charge antigo,
    que não funciona com captura em 2 etapas nem com multi-restaurante.
    """
    if not saved_method:
        return None

    if not saved_method.stripe_customer_id or not saved_method.stripe_payment_method_id:
        return None

    # Padrão TRUE (2026-08-28): captura manual é o fluxo padrão do projeto, ainda não
    # lançado — não há pedidos antigos em produção para manter compatibilidade. Setar
    # PAGAMENTO_CAPTURA_MANUAL=false explicitamente volta ao fluxo antigo (cobrança
    # imediata), só para depuração pontual.
    usar_captura_manual = os.getenv("PAGAMENTO_CAPTURA_MANUAL", "true").strip().lower() == "true"

    try:
        # Garantir que o payment_method está anexado ao customer antes de cobrar
        try:
            stripe.PaymentMethod.attach(
                saved_method.stripe_payment_method_id,
                customer=saved_method.stripe_customer_id
            )
        except stripe.error.StripeError:
            # Já está anexado, ignora silenciosamente
            pass

        payment_intent_params = {
            "amount": amount_cents,
            "currency": "eur",
            "customer": saved_method.stripe_customer_id,
            "payment_method": saved_method.stripe_payment_method_id,
            "off_session": True,
            "confirm": True,
            "metadata": {
                "order_id": str(new_order.id),
                "user_id": new_order.user_id,
                "payment_flow": "MANUAL_CAPTURE" if usar_captura_manual else "off_session_saved_card",
            },
        }

        if usar_captura_manual:
            payment_intent_params["capture_method"] = "manual"
            # Sem transfer_data/application_fee_amount — Separate Charges and Transfers
            # (Fase 4): o repasse acontece depois da captura, por restaurante aceito.
        else:
            payment_intent_params["application_fee_amount"] = platform_fee
            payment_intent_params["transfer_data"] = {"destination": restaurant.stripe_account_id}

        payment_intent = stripe.PaymentIntent.create(**payment_intent_params)

        new_order.payment_intent_id = payment_intent.id
        new_order.stripe_customer_id = saved_method.stripe_customer_id
        if usar_captura_manual:
            new_order.payment_flow = "MANUAL_CAPTURE"
            new_order.payment_status = "REQUIRES_PAYMENT"
            new_order.authorized_amount = new_order.total
            # Status do pedido só muda para "Pendente" quando o webhook confirmar a
            # autorização (payment_intent.amount_capturable_updated) — ver Fase 1.3.
        else:
            new_order.payment_flow = "AUTO_CAPTURE"
            new_order.status = "Pendente"
            for sub in new_order.sub_orders:
                sub.status = "Pendente"
        db.commit()

        return {
            "url": None,
            "auto_paid": True,
            "order_id": new_order.id,
            "payment_intent_id": payment_intent.id,
            "status": new_order.status,
        }

    except stripe.error.CardError as e:
        # Falhas de autenticação/recusa caem para fluxo de Checkout com UI.
        print(f"⚠️ Falha no pagamento automático para pedido {new_order.id}: {str(e)}")
        return None
    except stripe.error.StripeError as e:
        print(f"⚠️ Erro Stripe no pagamento automático para pedido {new_order.id}: {str(e)}")
        return None


def _descrever_erro_stripe(e: Exception) -> str:
    """
    Extrai os campos estruturados de um erro do Stripe (code, http_status, param, type)
    quando disponíveis, em vez de só str(e) — que costuma vir genérico o suficiente para
    não dar pista nenhuma do motivo real (ex.: número de telefone em formato inválido
    vs. cliente Stripe apagado vs. chave de API inválida têm mensagens bem diferentes
    nesses campos, mas parecidas em str(e)).
    """
    if isinstance(e, stripe.error.StripeError):
        partes = [f"tipo={type(e).__name__}"]
        if getattr(e, "http_status", None) is not None:
            partes.append(f"http_status={e.http_status}")
        if getattr(e, "code", None):
            partes.append(f"code={e.code}")
        json_body = getattr(e, "json_body", None) or {}
        erro_aninhado = json_body.get("error", {}) if isinstance(json_body, dict) else {}
        if erro_aninhado.get("param"):
            partes.append(f"param={erro_aninhado['param']}")
        if erro_aninhado.get("type"):
            partes.append(f"stripe_type={erro_aninhado['type']}")
        partes.append(f"mensagem={str(e)}")
        return " | ".join(partes)
    return f"tipo={type(e).__name__} | mensagem={str(e)}"


def _validar_sub_orders(sub_orders: list, max_restaurantes: int) -> Optional[str]:
    """
    Validação pura do payload de checkout (PLANO_LIMITE_RESTAURANTES.md, Fase 1.2).

    Função sem efeitos colaterais para poder ser testada sem precisar simular Stripe
    nem banco de dados. Retorna a mensagem de erro (para virar HTTPException 400) ou
    None se o payload for válido.
    """
    if not sub_orders:
        return "O pedido não contém nenhum item."

    gids_distintos = {s.restaurant_gid for s in sub_orders if s.restaurant_gid}
    if len(gids_distintos) > max_restaurantes:
        return (
            f"Um pedido pode incluir no máximo {max_restaurantes} restaurantes "
            f"diferentes (recebidos: {len(gids_distintos)})."
        )
    return None


def _validar_restaurantes_aptos_pagamento(sub_orders: list, db: Session) -> Optional[str]:
    """
    PLANO_PAGAMENTO_2_ETAPAS.md, Fase 0 — rede de segurança do checkout.

    O filtro no pool da IA (services/hybrid_ai_service.py,
    _filtrar_pool_por_aptidao_de_pagamento) já evita que a conversa monte um pedido com
    restaurante inapto — mas essa é uma decisão de UX, não de integridade. O carrinho é
    montado ao longo de vários turnos e a situação do restaurante no Stripe pode mudar
    entre a conversa e o momento do pagamento (conta desativada, onboarding revertido).
    Este é o gate que não pode ser contornado: se algum restaurante do pedido não
    consegue receber dinheiro, o pedido inteiro é rejeitado ANTES de cobrar o cliente.

    Função separada de `_validar_sub_orders` (que é pura, sem I/O) porque esta precisa
    consultar o banco — mantém as duas testáveis sem misturar os dois tipos de teste.
    """
    gids_distintos = {s.restaurant_gid for s in sub_orders if s.restaurant_gid}
    if not gids_distintos:
        return None

    restaurantes = db.query(RestaurantDB).filter(RestaurantDB.gid.in_(gids_distintos)).all()
    restaurantes_por_gid = {r.gid: r for r in restaurantes}

    for gid in gids_distintos:
        restaurante = restaurantes_por_gid.get(gid)
        if not restaurante:
            return f"Restaurante {gid} não encontrado."
        if not restaurante.stripe_account_id or not restaurante.stripe_onboarding_completed:
            return (
                f"O restaurante {restaurante.name} não está apto a receber pagamentos "
                f"no momento. Remova os itens desse restaurante para continuar."
            )
    return None


def _validar_caixa_surpresa_exclusiva(sub_orders: list, delivery_type: str, db: Session) -> Optional[str]:
    """
    Um pedido com item de Caixa Surpresa é exclusivo (mesma regra aplicada no chat de
    IA — ver HybridAIService._bloqueado_por_caixa_surpresa_exclusiva): não pode conter
    nenhum outro produto (nem outro item de Caixa Surpresa), e a entrega é sempre
    recolha no restaurante.

    Este é o gate que não pode ser contornado, pelo mesmo motivo dos outros dois acima:
    o app monta `sub_orders`/`delivery_type` por conta própria, então a regra aplicada
    só na conversa com a IA seria cosmética.
    """
    todos_gids = {item.product_gid for so in sub_orders for item in so.items if item.product_gid}
    if not todos_gids:
        return None

    produtos = db.query(ProductDB).filter(ProductDB.gid.in_(todos_gids)).all()
    gids_surpresa = {p.gid for p in produtos if p.is_surprise_box}
    if not gids_surpresa:
        return None

    if len(todos_gids) > 1 or not todos_gids.issubset(gids_surpresa):
        return (
            "Um pedido com item de Caixa Surpresa é exclusivo — não pode conter nenhum "
            "outro produto. Finalize este pedido separadamente ou remova os demais itens."
        )

    if delivery_type != "pickup":
        return (
            "Pedidos com Caixa Surpresa só podem ser recolhidos no restaurante — "
            "selecione a opção de recolha para continuar."
        )

    return None


def _gerar_codigo_de_entrega() -> str:
    """9 algarismos aleatórios (criptograficamente seguros)."""
    return f"{secrets.randbelow(10 ** 9):09d}"


def _validar_itens_do_checkout(order_data: OrderRequest, db: Session) -> Optional[str]:
    """Mensagem de erro se algum produto não existir ou não for do restaurante do sub-pedido."""
    for sub_req in order_data.sub_orders:
        restaurante = RestaurantRepository.get_by_gid(db, sub_req.restaurant_gid)
        if not restaurante:
            return f"Restaurante {sub_req.restaurant_name} não encontrado"
        for item in sub_req.items:
            produto = db.query(ProductDB).filter(ProductDB.gid == item.product_gid).first()
            if not produto:
                return f"Produto {item.product_gid} não encontrado"
            if produto.restaurant_id != restaurante.id:
                return f"O produto {produto.name} não pertence ao restaurante {restaurante.name}"
    return None


# ── Taxas do pedido ────────────────────────────────────────────────────────────────────────────
# As taxas chegam da app (é ela que as mostra ao cliente antes de pagar), mas o servidor confere-as
# com a MESMA regra da app — senão um pedido podia ir com taxas a 0 ou negativas (revisão de
# segurança de 02/12/2026). Conferir em vez de recalcular: o cliente paga exatamente o que viu.
#   • serviço: 5% do valor dos produtos, entre 0,49 € e 1,99 € (CartScreen/AiCartScreen);
#   • entrega: um restaurante "principal" cobra a taxa normal (escalões ou zonas de entrega
#     própria, _resolve_delivery_fee) e cada um dos outros a taxa de recolha pela distância até ele
#     (presentation/util/MultiRestaurantDeliveryFee.kt na app);
#   • recolha no balcão: sem taxa de entrega.
_TOLERANCIA_TAXAS = 0.011


def _taxa_de_servico(subtotal_produtos: float) -> float:
    return min(max(subtotal_produtos * 0.05, 0.49), 1.99)


def _taxa_de_recolha(distancia_km: float) -> float:
    """Taxa por cada restaurante a mais na rota, pela distância até ao principal (igual à app)."""
    for limite, taxa in ((1.0, 0.80), (2.0, 1.20), (3.0, 1.60), (4.0, 2.00), (5.0, 2.50)):
        if distancia_km <= limite:
            return taxa
    return 3.00


def _igual(a: float, b: float) -> bool:
    return abs(a - b) <= _TOLERANCIA_TAXAS


def _validar_taxas_do_checkout(order_data: OrderRequest, db: Session) -> Optional[str]:
    """Mensagem de erro se as taxas vindas da app não forem as que a regra dá."""
    erro_generico = "As taxas do pedido mudaram. Volte à sacola e tente de novo."
    taxas = [s.delivery_fee for s in order_data.sub_orders] + [order_data.total_delivery_fee,
                                                               order_data.total_service_fee]
    if any(t is None or not math.isfinite(t) or t < 0 for t in taxas):
        return "Taxas inválidas no pedido."

    restaurantes = [RestaurantRepository.get_by_gid(db, s.restaurant_gid) for s in order_data.sub_orders]
    subtotal = 0.0
    for sub in order_data.sub_orders:
        for item in sub.items:
            produto = db.query(ProductDB).filter(ProductDB.gid == item.product_gid).first()
            subtotal += (produto.price if produto else 0.0) * item.quantity
    if not _igual(order_data.total_service_fee, _taxa_de_servico(subtotal)):
        print(f"🚫 [Checkout] Taxa de serviço {order_data.total_service_fee} ≠ {_taxa_de_servico(subtotal):.2f}")
        return erro_generico
    if not _igual(order_data.total_delivery_fee, sum(s.delivery_fee for s in order_data.sub_orders)):
        print("🚫 [Checkout] total_delivery_fee não é a soma das taxas dos sub-pedidos")
        return erro_generico

    if (order_data.delivery_type or "delivery").lower() == "pickup":
        return None if all(_igual(s.delivery_fee, 0.0) for s in order_data.sub_orders) else erro_generico

    lat, lon = order_data.delivery_latitude, order_data.delivery_longitude
    if lat is None or lon is None:
        return "Para entrega, escolha a morada no mapa: precisamos da localização para calcular a taxa."

    def tem_coordenadas(r) -> bool:
        return r is not None and r.latitude is not None and r.longitude is not None

    def normal(r) -> Optional[float]:
        if not tem_coordenadas(r):
            return 0.0  # restaurante sem localização: a app também não consegue calcular (cobra 0)
        return _resolve_delivery_fee(db=db, restaurant=r,
                                     distance_km=_haversine_km(lat, lon, r.latitude, r.longitude))["delivery_fee"]

    # Algum restaurante tem de ser o principal (taxa normal) e os outros a recolha até ele.
    erro_area = None
    normais = []
    for k, principal in enumerate(restaurantes):
        try:
            taxa_normal = normal(principal)
        except HTTPException as e:  # o cliente está fora da área de entrega deste restaurante
            erro_area = e.detail
            normais.append(None)
            continue
        normais.append(taxa_normal)
        if not _igual(order_data.sub_orders[k].delivery_fee, taxa_normal):
            continue
        ok = True
        for i, (sub, r) in enumerate(zip(order_data.sub_orders, restaurantes)):
            if i == k:
                continue
            if tem_coordenadas(r) and tem_coordenadas(principal):
                esperado = _taxa_de_recolha(_haversine_km(principal.latitude, principal.longitude, r.latitude, r.longitude))
            else:
                esperado = 0.0
            if not _igual(sub.delivery_fee, esperado):
                ok = False
                break
        if ok:
            return None
    print(f"🚫 [Checkout] Taxas de entrega {[s.delivery_fee for s in order_data.sub_orders]} ≠ regra (normais {normais})")
    return erro_area if erro_area and all(n is None for n in normais) else erro_generico


@router.post("/orders/initiate-checkout")
def initiate_order_and_create_checkout_session(order_data: OrderRequest, db: Session = Depends(get_db),
                                               authorization: Optional[str] = Header(None)):
    """
    Cria pedido Master com seus respectivos Sub-Pedidos por restaurante.
    - Suporta múltiplos restaurantes num único checkout.
    - Se houver cartão salvo e save_payment_method=true, tenta cobrança automática.
    """
    print(f"🛒 [Checkout] Iniciando checkout único para user: {order_data.user_id}")
    acesso.exigir_cliente(order_data.user_id, authorization, "checkout")

    # ── 0. Validação de restaurantes ────────────────────────────────────────
    # Gate de negócio (PLANO_LIMITE_RESTAURANTES.md, Fase 1.2) — é a ÚNICA camada
    # inviolável do limite: o carrinho do chat e o payload de checkout são desacoplados
    # (o app monta `sub_orders` por conta própria), então validar só no lado da IA seria
    # cosmético. As camadas na IA (executor, pool, prompt) existem para o cliente não
    # chegar até aqui e levar erro depois de montar o pedido inteiro.
    erro_validacao = _validar_sub_orders(order_data.sub_orders, config.settings.MAX_RESTAURANTES_POR_PEDIDO)
    if erro_validacao:
        raise HTTPException(status_code=400, detail=erro_validacao)

    # PLANO_PAGAMENTO_2_ETAPAS.md, Fase 0 — gate que não pode ser contornado: com o
    # filtro do pool da IA, isto só deve disparar se a situação do restaurante mudou
    # ENTRE a conversa e o pagamento. Sem este gate, um pedido multi-restaurante com um
    # restaurante inapto cobraria o cliente sem ter para onde repassar o dinheiro dele.
    erro_aptidao = _validar_restaurantes_aptos_pagamento(order_data.sub_orders, db)
    if erro_aptidao:
        raise HTTPException(status_code=400, detail=erro_aptidao)

    # Exclusividade da Caixa Surpresa — ver _validar_caixa_surpresa_exclusiva.
    erro_caixa_surpresa = _validar_caixa_surpresa_exclusiva(order_data.sub_orders, order_data.delivery_type, db)
    if erro_caixa_surpresa:
        raise HTTPException(status_code=400, detail=erro_caixa_surpresa)

    # Cada produto tem de existir e ser do restaurante do seu sub-pedido — senão o dinheiro desse
    # produto era repassado ao restaurante errado. Validado ANTES de criar o pedido, para um pedido
    # inválido não deixar lixo em PENDING_PAYMENT na base de dados.
    erro_itens = _validar_itens_do_checkout(order_data, db)
    if erro_itens:
        raise HTTPException(status_code=400, detail=erro_itens)

    erro_taxas = _validar_taxas_do_checkout(order_data, db)
    if erro_taxas:
        raise HTTPException(status_code=400, detail=erro_taxas)

    from ulid import ULID
    master_order_gid = order_data.gid if order_data.gid else str(ULID())

    # ── 1. Cliente Stripe ──────────────────────────────────────────────────
    # Para o SDK Nativo (PaymentSheet), precisamos SEMPRE de um Customer ID
    stripe_customer_id = None
    
    # O cliente Stripe com os cartões guardados SÓ é reutilizado com o token deste cliente: com o
    # user_id apenas, qualquer pessoa recebia uma ephemeral key desse cliente e pagava com os cartões
    # dele (revisão de segurança de 02/12/2026). Sem token, cliente Stripe novo (cartão pedido de novo).
    existing_saved_method = None
    if acesso.cliente_autenticado(order_data.user_id, authorization):
        existing_saved_method = db.query(SavedPaymentMethodDB).filter(
            SavedPaymentMethodDB.user_id == order_data.user_id
        ).order_by(SavedPaymentMethodDB.id.desc()).first()

    if existing_saved_method:
        stripe_customer_id = existing_saved_method.stripe_customer_id
    else:
        try:
            customer = stripe.Customer.create(
                name=order_data.user_name,
                phone=order_data.user_phone,
                metadata={"user_id": order_data.user_id}
            )
            stripe_customer_id = customer.id
        except Exception as e:
            print(f"❌ [Checkout] Erro ao criar cliente Stripe ({order_data.user_id}): {_descrever_erro_stripe(e)}")
            raise HTTPException(status_code=400, detail=f"Erro ao criar cliente Stripe: {str(e)}")

    # ── 2. Criar Master Order ───────────────────────────────────────────────
    new_master_order = OrderDB(
        gid=master_order_gid,
        customer_name=order_data.user_name,
        delivery_address=order_data.user_address,
        delivery_latitude=order_data.delivery_latitude,
        delivery_longitude=order_data.delivery_longitude,
        status="PENDING_PAYMENT",
        total=0.0,  # Será calculado abaixo
        user_id=order_data.user_id,
        stripe_customer_id=stripe_customer_id,
        # Código que o estafeta pede ao cliente para concluir a entrega: gerado aqui, nunca pela
        # app — um código vazio deixava concluir com qualquer código, e um previsível
        # (ex.: "000000000") também. A app mostra o que vem do servidor na lista de pedidos.
        tracking_code=_gerar_codigo_de_entrega(),
        delivery_type=order_data.delivery_type,
        order_type=order_data.order_type,
        total_delivery_fee=order_data.total_delivery_fee,
        total_service_fee=order_data.total_service_fee,
    )
    db.add(new_master_order)
    db.commit()
    db.refresh(new_master_order)

    total_products_price = 0.0
    
    # ── 3. Criar Sub-Pedidos (um para cada restaurante) ─────────────────────
    first_restaurant = None # Usado para o transfer_data (limitação do Stripe Checkout)

    for sub_req in order_data.sub_orders:
        restaurant = RestaurantRepository.get_by_gid(db, sub_req.restaurant_gid)
        if not restaurant:
            raise HTTPException(status_code=404, detail=f"Restaurante {sub_req.restaurant_name} não encontrado")
        
        if not first_restaurant:
            first_restaurant = restaurant

        sub_total_products = 0.0
        
        new_sub_order = SubOrderDB(
            gid=sub_req.gid if sub_req.gid else str(ULID()),
            master_order_gid=new_master_order.gid,
            restaurant_gid=restaurant.gid,
            restaurant_name=restaurant.name,
            restaurant_category=restaurant.category,
            restaurant_image_url=restaurant.image_url,
            restaurant_latitude=restaurant.latitude,
            restaurant_longitude=restaurant.longitude,
            status="PENDING_PAYMENT",
            delivery_fee=sub_req.delivery_fee,
            base_time=sub_req.base_time,
            total=0.0 # Calculado com os itens
        )
        db.add(new_sub_order)
        db.commit()
        db.refresh(new_sub_order)

        # Criar itens do sub-pedido
        for item_req in sub_req.items:
            product = db.query(ProductDB).filter(ProductDB.gid == item_req.product_gid).first()
            if not product:
                raise HTTPException(status_code=404, detail=f"Produto {item_req.product_gid} não encontrado")
            
            sub_total_products += product.price * item_req.quantity
            
            db_item = OrderItemDB(
                sub_order_gid=new_sub_order.gid,
                product_name=product.name,
                price=product.price,
                quantity=item_req.quantity,
                observation=item_req.observation,
                image_url=product.image_url,
                description=product.description
            )
            db.add(db_item)
        
        new_sub_order.total = sub_total_products + sub_req.delivery_fee
        total_products_price += sub_total_products
        db.commit()

    # Atualizar total da Master Order
    new_master_order.total = total_products_price + order_data.total_delivery_fee + order_data.total_service_fee
    db.commit()

    # ── 4. Pagamento Stripe ────────────────────────────────────────────────
    # round() (não int() puro) é essencial aqui: floats de dinheiro acumulam erro de
    # representação binária (ex.: 20.05 * 100 pode virar 2004.9999999999998), e
    # int() TRUNCA para 2004 em vez de 2005. Isso já causou autorização 1 cêntimo
    # abaixo do total real, fazendo a captura (que usa round(), linha ~1097) pedir
    # mais do que o autorizado -> Stripe rejeita com "capture amount is greater than
    # the amount you can capture". Todo valor monetário convertido para cêntimos
    # neste arquivo deve usar round(), nunca int() puro.
    amount_cents = int(round(new_master_order.total * 100))
    is_multi_restaurant = len(order_data.sub_orders) > 1

    # PLANO_PAGAMENTO_2_ETAPAS.md — padrão TRUE (2026-08-28): captura manual é o fluxo
    # padrão do projeto, ainda não lançado — sem pedidos antigos em produção que
    # precisem do comportamento anterior. Setar PAGAMENTO_CAPTURA_MANUAL=false
    # explicitamente volta ao fluxo antigo (cobrança imediata no checkout, Destination
    # Charge para 1 restaurante, sem repasse multi-restaurante), só para depuração.
    usar_captura_manual = os.getenv("PAGAMENTO_CAPTURA_MANUAL", "true").strip().lower() == "true"

    payment_intent_data = {}
    if not usar_captura_manual and not is_multi_restaurant and first_restaurant and first_restaurant.stripe_account_id:
        # Caminho ANTIGO: Destination Charge, só válido para 1 restaurante.
        commission_rate = get_commission_rate(first_restaurant.plan, use_own_delivery=first_restaurant.use_own_delivery)
        platform_fee = int(round((total_products_price * commission_rate + order_data.total_service_fee) * 100))

        if not first_restaurant.use_own_delivery:
            platform_fee += int(round(order_data.total_delivery_fee * 100))

        payment_intent_data = {
            "application_fee_amount": platform_fee,
            "transfer_data": {"destination": first_restaurant.stripe_account_id},
        }

    # ── 4.0 Cartão favorito: cobrança off-session, sem abrir o PaymentSheet ───────────
    # A app manda o cartão guardado (payment_method_id) e os últimos 4 dígitos que o cliente
    # confirmou. Cobramos off-session, retido para captura em 2 etapas como qualquer pedido.
    # Exige o token do cliente (o user_id sozinho não chega) e que os 4 dígitos confiram. Se a
    # Stripe pedir autenticação (3DS) ou recusar, caímos no PaymentSheet normal mais abaixo.
    if order_data.payment_method_id:
        if not acesso.cliente_autenticado(order_data.user_id, authorization):
            raise HTTPException(status_code=401, detail="Sessão em falta para usar o cartão guardado. Entre de novo na app.")
        favorito = db.query(SavedPaymentMethodDB).filter(
            SavedPaymentMethodDB.stripe_payment_method_id == order_data.payment_method_id,
            SavedPaymentMethodDB.user_id == order_data.user_id,
        ).first()
        if not favorito:
            raise HTTPException(status_code=400, detail="Cartão guardado não encontrado. Escolha outra forma de pagamento.")
        confirmados = "".join(ch for ch in (order_data.card_last4_confirm or "") if ch.isdigit())
        if not favorito.card_last4 or confirmados != favorito.card_last4:
            raise HTTPException(status_code=400, detail="Os últimos 4 dígitos não conferem. Confirme o cartão.")
        resultado = _try_automatic_payment_with_saved_card(
            db=db, new_order=new_master_order, saved_method=favorito,
            restaurant=first_restaurant, amount_cents=amount_cents, platform_fee=0,
        )
        if resultado:
            print(f"✅ [Checkout] Pedido {new_master_order.id} pago off-session no cartão terminado em {favorito.card_last4}")
            return {"order_id": new_master_order.id, "gid": master_order_gid, "auto_paid": True}
        print(f"ℹ️ [Checkout] Off-session do cartão {favorito.card_last4} não passou; a cair no PaymentSheet")

    try:
        # 4.1 Ephemeral Key (Para exibir cartões salvos no SDK)
        ephemeral_key = stripe.EphemeralKey.create(
            customer=stripe_customer_id,
            stripe_version='2022-11-15', # Versão recomendada para o SDK
        )

        # Só se guarda cartão com o token do cliente: sem ele, qualquer pessoa (ou uma app antiga)
        # gravava um cartão num id que outro aparelho já reclamou e passava a vê-lo e a usá-lo.
        guardar_cartao = order_data.save_payment_method and acesso.cliente_autenticado(
            order_data.user_id, authorization)

        # 4.2 Criar PaymentIntent centralizado
        payment_intent_params = {
            "amount": amount_cents,
            "currency": "eur",
            "customer": stripe_customer_id,
            "automatic_payment_methods": {'enabled': True},
            "metadata": {
                "order_id": str(new_master_order.id),
                "master_gid": master_order_gid,
                "user_id": order_data.user_id,
                "is_multi_restaurant": str(is_multi_restaurant).lower(),
                "payment_flow": "MANUAL_CAPTURE" if usar_captura_manual else "AUTO_CAPTURE",
                # Para o webhook (payment_intent.*) saber se grava o cartão guardado — o app usa o
                # PaymentSheet, que NÃO dispara checkout.session.completed (revisão de 04/12/2026).
                "save_payment_method": str(guardar_cartao).lower(),
            }
        }

        if usar_captura_manual:
            # Fase 1.1: autoriza sem cobrar. Nenhum transfer_data/application_fee_amount
            # aqui — o valor fica retido na conta da PLATAFORMA (Separate Charges and
            # Transfers) e é distribuído por restaurante depois da captura (Fase 4),
            # só para os sub-pedidos que o restaurante aceitar (Fases 2 e 3).
            payment_intent_params["capture_method"] = "manual"
            new_master_order.payment_flow = "MANUAL_CAPTURE"
            new_master_order.payment_status = "REQUIRES_PAYMENT"
            new_master_order.authorized_amount = new_master_order.total
        else:
            # Adicionar taxas se houver apenas um restaurante (caminho antigo)
            if payment_intent_data:
                payment_intent_params.update(payment_intent_data)
            new_master_order.payment_flow = "AUTO_CAPTURE"

        # Se o usuário quer salvar o cartão, instruímos o Stripe
        if guardar_cartao:
            payment_intent_params["setup_future_usage"] = "off_session"

        payment_intent = stripe.PaymentIntent.create(**payment_intent_params)

        new_master_order.payment_intent_id = payment_intent.id
        db.commit()

        return {
            "order_id": new_master_order.id,
            "gid": master_order_gid,
            "clientSecret": payment_intent.client_secret,
            "customerId": stripe_customer_id,
            "ephemeralKey": ephemeral_key.secret,
            "publishableKey": config.settings.STRIPE_PUBLIC_KEY,
            "auto_paid": False
        }

    except Exception as e:
        print(f"❌ [Stripe SDK Error] ({order_data.user_id}, amount_cents={amount_cents}): {_descrever_erro_stripe(e)}")
        raise HTTPException(status_code=400, detail="Não foi possível iniciar o pagamento. Tente novamente.")


@router.get("/orders/customer/{user_id}", response_model=List[OrderResponse])
def get_customer_orders(user_id: str, db: Session = Depends(get_db), authorization: Optional[str] = Header(None)):
    acesso.exigir_cliente(user_id, authorization, "get_customer_orders")
    try:
        print(f"👤 Buscando histórico de: {user_id}")

        from sqlalchemy.orm import joinedload
        master_orders = db.query(OrderDB).options(
            joinedload(OrderDB.sub_orders).joinedload(SubOrderDB.items),
            joinedload(OrderDB.sub_orders).joinedload(SubOrderDB.restaurant)
        ).filter(OrderDB.user_id == user_id).order_by(OrderDB.id.desc()).all()

        result = []
        for order in master_orders:
            sub_orders_resp = []
            for sub in order.sub_orders:
                items_resp = [
                    OrderItemResponse(
                        product_name=item.product_name if item.product_name else "Produto",
                        quantity=item.quantity if item.quantity else 1,
                        description=item.description,
                        image_url=item.image_url,
                        price=item.price if item.price else 0.0,
                        observation=item.observation
                    ) for item in sub.items
                ]
                
                sub_orders_resp.append(SubOrderResponse(
                    id=sub.id,
                    gid=sub.gid if sub.gid else "",
                    restaurant_gid=sub.restaurant_gid if sub.restaurant_gid else "",
                    restaurant_name=sub.restaurant_name if sub.restaurant_name else "",
                    restaurant_category=sub.restaurant_category if sub.restaurant_category else "",
                    restaurant_image_url=sub.restaurant_image_url,
                    status=sub.status,
                    total=sub.total if sub.total else 0.0,
                    delivery_fee=sub.delivery_fee if sub.delivery_fee else 0.0,
                    base_time=sub.base_time if sub.base_time else 0,
                    ready_at=sub.ready_at,
                    driver_name=sub.driver_name,
                    # Outros campos do driver podem ser buscados se necessário
                    items=items_resp
                ))

            result.append(OrderResponse(
                id=order.id,
                gid=order.gid if order.gid else "",
                customer_name=order.customer_name,
                delivery_address=order.delivery_address,
                total=order.total,
                status=order.status,
                tracking_code=order.tracking_code,
                delivery_type=order.delivery_type,
                delivery_latitude=order.delivery_latitude,
                delivery_longitude=order.delivery_longitude,
                total_delivery_fee=order.total_delivery_fee,
                total_service_fee=order.total_service_fee,
                sub_orders=sub_orders_resp
            ))

        return result
    except Exception as e:
        print(f"❌ Erro em get_customer_orders: {e}")
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail="Erro interno ao processar o pedido.")


@router.get("/orders/{gid}", response_model=List[SubOrderResponse])
def get_restaurant_orders(gid: str, db: Session = Depends(get_db), authorization: Optional[str] = Header(None)):
    try:
        print(f"🔎 Buscando pedidos para o Restaurante GID {gid}")

        restaurant = RestaurantRepository.get_by_gid(db, gid)
        if not restaurant:
            raise HTTPException(status_code=404, detail="Restaurante não encontrado")
        acesso.exigir_restaurante(restaurant, authorization, "get_restaurant_orders")

        from sqlalchemy.orm import joinedload
        # Busca apenas os sub-pedidos deste restaurante
        sub_orders = db.query(SubOrderDB).options(
            joinedload(SubOrderDB.items)
        ).filter(SubOrderDB.restaurant_gid == gid).order_by(SubOrderDB.id.desc()).all()

        result = []
        for sub in sub_orders:
            items_resp = [
                OrderItemResponse(
                    product_name=item.product_name if item.product_name else "Produto",
                    quantity=item.quantity if item.quantity else 1,
                    description=item.description,
                    image_url=item.image_url,
                    price=item.price if item.price else 0.0,
                    observation=item.observation
                ) for item in sub.items
            ]
            
            result.append(SubOrderResponse(
                id=sub.id,
                gid=sub.gid if sub.gid else "",
                restaurant_gid=gid,
                restaurant_name=sub.restaurant_name if sub.restaurant_name else "",
                restaurant_category=sub.restaurant_category if sub.restaurant_category else "",
                restaurant_image_url=sub.restaurant_image_url,
                status=sub.status,
                total=sub.total if sub.total else 0.0,
                delivery_fee=sub.delivery_fee if sub.delivery_fee else 0.0,
                base_time=sub.base_time if sub.base_time else 0,
                ready_at=sub.ready_at,
                driver_name=sub.driver_name,
                items=items_resp
            ))

        return result
    except HTTPException:
        raise  # 404/401/403 seguem tal como são (antes viravam 500)
    except Exception as e:
        print(f"❌ Erro em get_restaurant_orders: {e}")
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail="Erro interno ao processar o pedido.")


def _reverter_repasses_do_pedido(master: OrderDB, db: Session) -> list:
    """
    PLANO_PAGAMENTO_2_ETAPAS.md, Fase 5.1 — reverte os repasses (Transfer) já feitos
    aos restaurantes de um pedido cancelado/reembolsado.

    Necessário porque `reverse_transfer=True` no Refund só reverte o repasse
    AUTOMÁTICO de um Destination Charge — não tem nenhum efeito sobre Transfers
    criados separadamente (Separate Charges and Transfers, Fase 4). Sem este passo,
    cancelar um pedido já repassado devolveria o dinheiro ao cliente SEM retirá-lo do
    restaurante — prejuízo direto da plataforma. Validado ao vivo em modo de teste do
    Stripe nesta sessão (Transfer.create_reversal).

    Idempotente: calcula o valor ainda não revertido antes de reverter, então chamar
    esta função duas vezes para o mesmo pedido não reverte em dobro.
    """
    resultados = []
    for sub in master.sub_orders:
        if not sub.stripe_transfer_id:
            continue
        ja_revertido = sub.stripe_transfer_reversed or 0.0
        valor_restante = (sub.stripe_transfer_amount or 0.0) - ja_revertido
        if valor_restante <= 0:
            continue
        try:
            reversao = stripe.Transfer.create_reversal(
                sub.stripe_transfer_id,
                amount=int(round(valor_restante * 100)),
                idempotency_key=f"reversal_sub_{sub.gid}",
            )
            sub.stripe_transfer_reversed = ja_revertido + (reversao.amount / 100)
            db.commit()
            print(f"✅ [Reversão] Sub-pedido {sub.gid}: €{reversao.amount/100:.2f} revertido do restaurante")
            resultados.append({"sub_order_gid": sub.gid, "valor_revertido": reversao.amount / 100})
        except stripe.error.StripeError as e:
            print(f"❌ [Reversão] Falha ao reverter repasse do sub-pedido {sub.gid}: {str(e)}")
            resultados.append({"sub_order_gid": sub.gid, "erro": str(e)})
    return resultados


# ── Regras de estado partilhadas (revisão do fluxo de estados de 13/11/2026) ───────────────────
# Estados que o restaurante pode gravar num sub-pedido (PUT /orders/sub-order/{gid}/status).
ESTADOS_DO_RESTAURANTE = {"Pendente", "Em Preparo", "Saiu para Entrega", "Entregue", "Cancelado"}
# Sub-pedido com estafeta atribuído ou já fora do restaurante: não se cancela pela API.
_COM_ESTAFETA_OU_EM_ENTREGA = {"a aguardar estafeta", "a caminho", "saiu para entrega", "entregue"}


def _entregue_pela_plataforma(sub: SubOrderDB) -> bool:
    """True se a entrega deste sub-pedido é feita por um estafeta da plataforma (mesma regra do
    worker de despacho: pedido de entrega e restaurante sem entrega própria). Nesses pedidos,
    "Saiu para Entrega" e "Entregue" são do estafeta (recolha e código do cliente), não do
    restaurante."""
    master = sub.master_order
    if master is None or (master.delivery_type or "").lower() == "pickup":
        return False
    restaurante = sub.restaurant
    return restaurante is None or not restaurante.use_own_delivery


def _ja_tem_estafeta_ou_saiu(sub: SubOrderDB) -> bool:
    if (sub.status or "") == "Cancelado":
        return False
    return bool(sub.driver_gid) or (sub.status or "").strip().lower() in _COM_ESTAFETA_OU_EM_ENTREGA


@router.post("/orders/{order_id}/cancel")
def cancel_order_and_refund(order_id: int, db: Session = Depends(get_db), authorization: Optional[str] = Header(None)):
    """
    Cancela um pedido e processa o reembolso automático ao cliente via Stripe.

    Fluxo:
    1. Se payment_intent_id já está no banco → usa direto.
    2. Se ainda é null (webhook ainda não chegou) → recupera via checkout_session_id.
    3. Verifica o status real do PaymentIntent antes de tentar o reembolso:
       - succeeded      → estorno normal com reverse_transfer
       - processing     → avisa que o reembolso será feito assim que capturado
       - não capturado  → cancela o PaymentIntent diretamente (sem cobrança)
    """
    print(f"🚫 Solicitação de cancelamento para o pedido #{order_id}")

    order = db.query(OrderDB).filter(OrderDB.id == order_id).first()
    if not order:
        raise HTTPException(status_code=404, detail="Pedido não encontrado")
    acesso.exigir_cliente(order.user_id, authorization, "cancel_order_and_refund")

    if order.status == "Cancelado":
        raise HTTPException(status_code=400, detail="Pedido já está cancelado")

    if order.status == "Entregue":
        raise HTTPException(status_code=400, detail="Não é possível cancelar um pedido já entregue")

    # Com estafeta atribuído ou a comida já a caminho, reembolsar deixaria o estafeta a fazer uma
    # entrega de um pedido cancelado (o cancelamento não mexe na rota). Fica com o suporte.
    if any(_ja_tem_estafeta_ou_saiu(s) for s in order.sub_orders):
        raise HTTPException(status_code=409, detail="O pedido já tem estafeta ou saiu para entrega e não pode ser "
                                                    "cancelado aqui. Contacte o suporte.")

    refund_id = None
    refund_status = None
    refund_error = None
    repasses_revertidos = []

    payment_intent_id = order.payment_intent_id

    # ─── Passo 1: webhook ainda não chegou → recupera via checkout_session_id ───
    if not payment_intent_id and order.checkout_session_id:
        try:
            print(f"🔍 payment_intent_id ausente — buscando via Session: {order.checkout_session_id}")
            session = stripe.checkout.Session.retrieve(order.checkout_session_id)
            if session.payment_intent:
                payment_intent_id = session.payment_intent
                # Persiste para não ter que buscar novamente
                order.payment_intent_id = payment_intent_id
                db.commit()
                print(f"✅ PaymentIntent recuperado: {payment_intent_id}")
        except stripe.error.StripeError as e:
            print(f"⚠️ Não foi possível recuperar a Session no Stripe: {str(e)}")

    # ─── Passo 2: processa o reembolso conforme o estado do PaymentIntent ───
    if payment_intent_id:
        try:
            pi = stripe.PaymentIntent.retrieve(payment_intent_id)
            print(f"💳 PaymentIntent status: {pi.status}")

            if pi.status == "succeeded":
                # Pagamento capturado → estorna e reverte o repasse ao restaurante
                try:
                    refund = stripe.Refund.create(
                        payment_intent=payment_intent_id,
                        reason="requested_by_customer",
                        reverse_transfer=True,       # tenta reverter repasse automático
                        refund_application_fee=True, # tenta devolver a comissão da plataforma
                        metadata={"order_id": str(order_id)},
                    )
                except stripe.error.StripeError as e:
                    # Se falhar por causa de transfer ou application_fee, tenta o estorno básico do valor
                    print(f"ℹ️ Retentando estorno simplificado devido a erro: {str(e)}")
                    refund = stripe.Refund.create(
                        payment_intent=payment_intent_id,
                        reason="requested_by_customer",
                        reverse_transfer=False,
                        refund_application_fee=False,
                        metadata={"order_id": str(order_id)},
                    )

                refund_id = refund.id
                refund_status = refund.status
                print(f"✅ Reembolso criado! ID: {refund_id}, Status: {refund_status}")

                # PLANO_PAGAMENTO_2_ETAPAS.md, Fase 5.1 — reverse_transfer=True acima só
                # reverte o repasse automático de Destination Charge (restaurante único,
                # fluxo antigo). Para pedidos MANUAL_CAPTURE (Separate Charges and
                # Transfers), os Transfers foram criados à parte e precisam ser
                # revertidos explicitamente — sem isto o restaurante fica com o dinheiro
                # e o cliente também é reembolsado, prejuízo direto da plataforma.
                if order.payment_flow == "MANUAL_CAPTURE":
                    repasses_revertidos = _reverter_repasses_do_pedido(order, db)
                order.payment_status = "REFUNDED"

            elif pi.status == "processing":
                # Ainda em processamento — não é possível estornar agora
                refund_status = "pending_stripe_processing"
                refund_error = (
                    "Pagamento ainda em processamento pelo Stripe. "
                    "O reembolso será processado automaticamente assim que a captura for concluída."
                )
                print(f"⏳ PaymentIntent ainda em 'processing' — reembolso pendente")

            elif pi.status in ("requires_payment_method", "requires_confirmation",
                               "requires_action", "requires_capture"):
                # Nunca foi capturado → cancela diretamente, sem cobrança. É o ganho
                # central do fluxo de 2 etapas: cancelar antes do aceite nunca gera
                # reembolso, porque nunca houve cobrança.
                stripe.PaymentIntent.cancel(payment_intent_id, idempotency_key=f"cancel_order_{order.gid}")
                refund_status = "not_charged"
                order.payment_status = "CANCELED"
                print(f"✅ PaymentIntent cancelado antes de ser capturado — sem cobrança ao cliente")

            elif pi.status == "canceled":
                refund_status = "already_canceled"
                order.payment_status = "CANCELED"
                print(f"ℹ️ PaymentIntent já estava cancelado")

        except stripe.error.InvalidRequestError as e:
            print(f"⚠️ Reembolso não aplicável: {str(e)}")
            refund_error = str(e)
        except stripe.error.StripeError as e:
            print(f"❌ Erro ao processar reembolso: {str(e)}")
            raise HTTPException(status_code=400, detail=f"Erro ao processar reembolso: {str(e)}")
    else:
        print(f"ℹ️ Pedido #{order_id} sem PaymentIntent associado — sem reembolso a processar")

    order.status = "Cancelado"
    for sub in order.sub_orders:
        sub.status = "Cancelado"
    # Oferta a estafetas ainda por aceitar: retira-a, para ninguém aceitar um pedido cancelado.
    db.query(DeliveryRouteDB).filter(
        DeliveryRouteDB.master_order_gid == order.gid, DeliveryRouteDB.status == "OFFERED"
    ).update({DeliveryRouteDB.status: "CANCELLED"}, synchronize_session=False)
    db.commit()

    return {
        "message": "Pedido cancelado com sucesso",
        "order_id": order_id,
        "status": "Cancelado",
        "refund": {
            "processed": refund_id is not None,
            "refund_id": refund_id,
            "refund_status": refund_status,
            "error": refund_error,
        },
        "repasses_revertidos": repasses_revertidos,
    }


@router.post("/orders/sub-order/{gid}/cancel")
def cancel_sub_order_and_partial_refund(gid: str, db: Session = Depends(get_db), authorization: Optional[str] = Header(None)):
    """
    Cancela apenas um sub-pedido específico de um restaurante via GID e processa o 
    reembolso parcial proporcional ao valor desse restaurante.
    """
    print(f"🚫 Solicitação de cancelamento para the sub-pedido GID: {gid}")

    sub = db.query(SubOrderDB).filter(SubOrderDB.gid == gid).first()
    if not sub:
        raise HTTPException(status_code=404, detail="Sub-pedido não encontrado")
    acesso.exigir_restaurante(RestaurantRepository.get_by_gid(db, sub.restaurant_gid), authorization, "cancel_sub_order_and_partial_refund")

    if sub.status == "Cancelado":
        raise HTTPException(status_code=400, detail="Sub-pedido já está cancelado")
    if _ja_tem_estafeta_ou_saiu(sub):
        raise HTTPException(status_code=409, detail="Este pedido já tem estafeta ou saiu para entrega e não pode ser "
                                                    "cancelado aqui. Contacte o suporte.")

    master = sub.master_order
    if not master:
        raise HTTPException(status_code=404, detail="Pedido principal não encontrado")

    refund_id = None
    refund_status = None
    refund_error = None
    repasse_revertido = None
    liquidacao = None

    payment_intent_id = master.payment_intent_id

    # PLANO_PAGAMENTO_2_ETAPAS.md, Fase 5 — pedido MANUAL_CAPTURE ainda não capturado:
    # nunca houve cobrança, então cancelar este sub-pedido não precisa (nem pode) de
    # reembolso. Marca "Cancelado" e — crucial — grava declined_at: é esse campo, não
    # o status, que _liquidar_pedido_se_todos_responderam usa para saber que este
    # sub-pedido já respondeu (sem isso o pedido master ficaria "aguardando" para
    # sempre, mesmo com o sub já cancelado).
    if master.payment_flow == "MANUAL_CAPTURE" and master.payment_status == "AUTHORIZED":
        sub.status = "Cancelado"
        if sub.accepted_at is None and sub.declined_at is None:
            sub.declined_at = datetime.now(timezone.utc)
            sub.decline_reason = sub.decline_reason or "Cancelado antes da captura"
        db.commit()
        liquidacao = _liquidar_pedido_se_todos_responderam(master, db)
        return {
            "message": "Sub-pedido cancelado com sucesso (autorização ainda não capturada — sem cobrança)",
            "sub_order_gid": gid,
            "master_status": master.status,
            "refund": {"amount": 0, "processed": False, "refund_id": None, "error": None},
            "liquidacao": liquidacao,
        }

    # 1. Recuperar PaymentIntent se necessário (fallback via session)
    if not payment_intent_id and master.checkout_session_id:
        try:
            session = stripe.checkout.Session.retrieve(master.checkout_session_id)
            if session.payment_intent:
                payment_intent_id = session.payment_intent
                master.payment_intent_id = payment_intent_id
                db.commit()
        except Exception:
            pass

    # 2. Processar reembolso parcial no Stripe
    if payment_intent_id:
        try:
            pi = stripe.PaymentIntent.retrieve(payment_intent_id)
            if pi.status == "succeeded":
                # Montante a reembolsar (total do sub-pedido em cêntimos)
                refund_amount = int(round(sub.total * 100))

                try:
                    refund = stripe.Refund.create(
                        payment_intent=payment_intent_id,
                        amount=refund_amount,
                        reason="requested_by_customer",
                        reverse_transfer=True, # Tenta reverter repasse automático
                        refund_application_fee=True, # Tenta devolver comissão
                        metadata={
                            "sub_order_id": str(sub.id),
                            "sub_order_gid": gid,
                            "master_order_id": str(master.id),
                            "master_order_gid": master.gid
                        },
                    )
                except stripe.error.StripeError as e:
                    print(f"ℹ️ Retentando estorno parcial simplificado devido a erro: {str(e)}")
                    refund = stripe.Refund.create(
                        payment_intent=payment_intent_id,
                        amount=refund_amount,
                        reason="requested_by_customer",
                        reverse_transfer=False,
                        refund_application_fee=False,
                        metadata={
                            "sub_order_id": str(sub.id),
                            "sub_order_gid": gid,
                            "master_order_id": str(master.id),
                            "master_order_gid": master.gid
                        },
                    )

                refund_id = refund.id
                refund_status = refund.status
                print(f"✅ Reembolso parcial criado! Valor: {sub.total} €, ID: {refund_id}")

                # Fase 5.1 — reverse_transfer=True acima só reverte repasse automático de
                # Destination Charge. Para MANUAL_CAPTURE, o repasse DESTE sub-pedido
                # (se já tiver sido feito, Fase 4) precisa ser revertido explicitamente.
                if master.payment_flow == "MANUAL_CAPTURE" and sub.stripe_transfer_id:
                    ja_revertido = sub.stripe_transfer_reversed or 0.0
                    valor_restante = (sub.stripe_transfer_amount or 0.0) - ja_revertido
                    if valor_restante > 0:
                        try:
                            reversao = stripe.Transfer.create_reversal(
                                sub.stripe_transfer_id,
                                amount=int(round(valor_restante * 100)),
                                idempotency_key=f"reversal_sub_{sub.gid}",
                            )
                            sub.stripe_transfer_reversed = ja_revertido + (reversao.amount / 100)
                            repasse_revertido = reversao.amount / 100
                            print(f"✅ [Reversão] Sub-pedido {gid}: €{repasse_revertido:.2f} revertido do restaurante")
                        except stripe.error.StripeError as e:
                            print(f"❌ [Reversão] Falha ao reverter repasse do sub-pedido {gid}: {str(e)}")

        except stripe.error.StripeError as e:
            print(f"❌ Erro ao processar reembolso parcial: {str(e)}")
            refund_error = str(e)

    # 3. Atualizar status na base de dados
    sub.status = "Cancelado"

    # 4. Verificar se TODOS os sub-pedidos da master foram cancelados
    all_cancelled = all(s.status == "Cancelado" for s in master.sub_orders)
    if all_cancelled:
        master.status = "Cancelado"
        print(f"ℹ️ Todos os sub-pedidos do Master #{master.id} foram cancelados. Master atualizado.")

    db.commit()

    return {
        "message": "Sub-pedido cancelado com sucesso",
        "sub_order_gid": gid,
        "master_status": master.status,
        "refund": {
            "amount": sub.total,
            "processed": refund_id is not None,
            "refund_id": refund_id,
            "error": refund_error
        },
        "repasse_revertido": repasse_revertido,
    }


@router.patch("/orders/{order_id}/base_time")
def update_base_time(order_id: int, payload: dict, db: Session = Depends(get_db), authorization: Optional[str] = Header(None)):
    """
    PLANO_RECOLHA_MULTI_RESTAURANTE.md, Fase 0.1 — `order_id` aqui é o id NUMÉRICO do
    SUB-PEDIDO, não do pedido master: é o valor que o app do restaurante recebe como
    `id` em GET /orders/{restaurant_gid} (SubOrderResponse.id = sub.id, ver
    get_restaurant_orders acima). O tempo de preparo é por restaurante — faz sentido
    viver em SubOrderDB.base_time, não em OrderDB, que nem tem essa coluna.

    Bug anterior: escrevia em `OrderDB.base_time`, um atributo que o modelo não mapeia
    — o SQLAlchemy criava um atributo Python solto, o commit() não gerava UPDATE
    nenhum, e a rota devolvia 200 sem persistir nada (confirmado: 17/17 pedidos e
    23/25 sub-pedidos com base_time=0 em produção antes deste fix).
    """
    sub = db.query(SubOrderDB).filter(SubOrderDB.id == order_id).first()
    if not sub:
        raise HTTPException(status_code=404, detail="Sub-pedido não encontrado")
    acesso.exigir_restaurante(RestaurantRepository.get_by_gid(db, sub.restaurant_gid), authorization, "update_base_time")
    sub.base_time = payload["base_time"]
    db.commit()
    return {"order_id": order_id, "base_time": sub.base_time}


@router.post("/orders/{order_id}/ready")
def mark_sub_order_ready(order_id: int, db: Session = Depends(get_db), authorization: Optional[str] = Header(None)):
    """
    PLANO_RECOLHA_MULTI_RESTAURANTE.md, Fase 2 — botão "Pedido pronto" do KomaRestaurant.
    `order_id` é o id numérico do sub-pedido (mesma convenção de base_time/reset-delivery).

    Grava o sinal REAL de prontidão em `SubOrderDB.ready_at`. Deliberadamente não mexe em
    `status` — trocar o vocabulário de status é um risco à parte que toca a guarda de
    captura de pagamento (ver secção 6 do plano); este endpoint fica isolado disso.

    Idempotente: um segundo clique não sobrescreve o horário já gravado (o worker de
    despacho, em courier_notification_service.py, passa a preferir este timestamp à
    estimativa por base_time assim que ele existir).
    """
    sub = db.query(SubOrderDB).filter(SubOrderDB.id == order_id).first()
    if not sub:
        raise HTTPException(status_code=404, detail="Sub-pedido não encontrado")
    acesso.exigir_restaurante(RestaurantRepository.get_by_gid(db, sub.restaurant_gid), authorization, "mark_sub_order_ready")
    if sub.ready_at is None:
        sub.ready_at = datetime.now(timezone.utc)
        db.commit()
    return {"order_id": order_id, "ready_at": sub.ready_at}


@router.post("/orders/{order_id}/reset-delivery")
def reset_order_delivery(order_id: int, db: Session = Depends(get_db), authorization: Optional[str] = Header(None)):
    """
    Remove o estafeta atual de um sub-pedido e reinicia a busca.

    PLANO_RECOLHA_MULTI_RESTAURANTE.md, Fase 0.4 — `order_id` é o id numérico do
    SUB-PEDIDO (mesmo motivo de update_base_time, acima). Bug anterior: acedia
    `order.driver_name`/`order.driver_id`/`order.driver_delivery_fee`/
    `order.driver_payment_transfer_id` num `OrderDB` que não tem nenhuma dessas
    colunas (foram para SubOrderDB na migração de sub-pedidos) — todo acesso a
    `order.driver_id` lançava AttributeError, e a rota devolvia 500.
    """
    print(f"🔄 Reiniciando busca de estafeta para o sub-pedido #{order_id}")

    sub = db.query(SubOrderDB).filter(SubOrderDB.id == order_id).first()
    if not sub:
        raise HTTPException(status_code=404, detail="Sub-pedido não encontrado")
    acesso.exigir_restaurante(RestaurantRepository.get_by_gid(db, sub.restaurant_gid), authorization, "reset_order_delivery")

    # Armazena o estafeta anterior para log
    previous_driver = sub.driver_name or (f"GID {sub.driver_gid}" if sub.driver_gid else "nenhum")

    # Remove a atribuição do estafeta e os dados de pagamento a ele
    sub.driver_gid = None
    sub.driver_name = None
    sub.driver_delivery_fee = None
    sub.driver_payment_transfer_id = None

    # Devolve ao estado que o worker de despacho automático (courier_notification_service)
    # considera elegível — sem isto, um sub-pedido que já tinha oferta enviada ficaria preso
    # fora do pool e "reiniciar busca" não reiniciaria busca nenhuma.
    sub.status = "Em Preparo"

    db.commit()

    # Sem isto, o worker de despacho (courier_notification_service) continuaria a ignorar
    # este sub-pedido — ele já o tinha marcado como "notificado" na tentativa anterior.
    clear_dispatch_state(order_id)

    print(f"✅ Estafeta {previous_driver} removido do sub-pedido #{order_id}. Busca reiniciada.")

    return {
        "message": "Estafeta removido e busca reiniciada com sucesso",
        "order_id": order_id,
        "previous_driver": previous_driver,
        "status": sub.status
    }


@router.put("/orders/{order_id}/status", response_model=OrderStatusResponse)
def update_order_status(order_id: int, status_data: OrderStatusUpdate, db: Session = Depends(get_db),
                        authorization: Optional[str] = Header(None)):
    print(f"🔄 Atualizando pedido #{order_id} para: {status_data.status}")

    order = db.query(OrderDB).filter(OrderDB.id == order_id).first()
    if not order:
        raise HTTPException(status_code=404, detail="Pedido não encontrado")
    acesso.exigir_cliente(order.user_id, authorization, "update_order_status")

    # Esta rota é a do cliente (o "recebi" da app). O estado do pedido principal segue os
    # sub-pedidos (core/status_pedido); os restaurantes mudam os deles em /orders/sub-order/....
    # Antes aceitava qualquer texto de qualquer pessoa (revisão de segurança de 02/12/2026).
    if status_data.status not in ("Entregue", "Cancelado"):
        raise HTTPException(status_code=400, detail="Estado não permitido.")

    if status_data.status == "Cancelado":
        # Se cancelar o master, usa a lógica de cancelamento total
        return cancel_order_and_refund(order_id, db, authorization)

    order.status = status_data.status
    db.commit()

    return {"message": "Status atualizado", "status": order.status, "driver_name": None, "tracking_code": order.tracking_code}


def _liquidar_pedido_se_todos_responderam(master: OrderDB, db: Session) -> Dict:
    """
    PLANO_PAGAMENTO_2_ETAPAS.md, Fase 3 — coração do fluxo de 2 etapas. Só age quando
    TODOS os sub-pedidos já responderam (aceito ou recusado); enquanto houver algum sem
    resposta, não faz nada — devolve o estado para quem chamou decidir o que mostrar.

    IMPORTANTE (2026-08-28): "respondeu" é decidido por `sub.accepted_at`/
    `sub.declined_at`, NUNCA por `sub.status`. O `status` do sub-pedido continua só com
    valores que os apps de restaurante e cliente já conhecem ("Pendente", "Cancelado")
    — não introduzimos "AGUARDANDO_ACEITE"/"Aceito"/"Recusado" como valores visíveis,
    porque um app que não foi atualizado não sabe o que fazer com uma string de status
    que nunca viu (o pedido simplesmente não aparece na lista, por exemplo). O estado
    real do fluxo de aceite vive em `accepted_at`/`declined_at` (sub) e `payment_status`
    (master) — campos novos que nenhum app antigo lê, então são seguros para carregar a
    lógica sem quebrar compatibilidade.

    Decisão financeira fechada em 2026-08-27: quando parte dos restaurantes recusa, a
    taxa de serviço é cobrada INTEGRAL do cliente (não recalculada proporcionalmente).

    Idempotência: chamar esta função duas vezes para o mesmo pedido já liquidado é
    seguro — `idempotency_key` no Stripe garante que capture/cancel não dobram, e o
    chamador (accept/decline) já tranca a linha do master com SELECT FOR UPDATE antes
    de invocar, então duas respostas simultâneas nunca competem aqui.
    """
    pendentes = [s for s in master.sub_orders if s.accepted_at is None and s.declined_at is None]
    if pendentes:
        return {"acao": "aguardando", "pendentes": len(pendentes)}

    if master.payment_status not in ("AUTHORIZED",):
        # Já liquidado por uma chamada anterior (ou nunca chegou a ser autorizado) —
        # não repete a captura/cancelamento.
        return {"acao": "ja_liquidado", "payment_status": master.payment_status}

    aceitos = [s for s in master.sub_orders if s.accepted_at is not None]

    if not aceitos:
        # Nenhum restaurante aceitou -> libera a reserva. Sem cobrança, sem reembolso:
        # é exatamente o ganho pedido — recusa nunca gera necessidade de estorno.
        try:
            stripe.PaymentIntent.cancel(
                master.payment_intent_id,
                idempotency_key=f"cancel_order_{master.gid}",
            )
        except stripe.error.InvalidRequestError as e:
            print(f"⚠️ [Liquidação] PaymentIntent.cancel falhou para pedido #{master.id}: {str(e)}")
        master.payment_status = "CANCELED"
        master.status = "Cancelado"
        db.commit()
        print(f"✅ [Liquidação] Pedido #{master.id}: nenhum restaurante aceitou — autorização liberada, sem cobrança")
        return {"acao": "cancelado", "motivo": "nenhum_restaurante_aceitou"}

    valor_a_capturar_cents = int(round(
        (sum(s.total for s in aceitos) + (master.total_service_fee or 0.0)) * 100
    ))

    try:
        stripe.PaymentIntent.capture(
            master.payment_intent_id,
            amount_to_capture=valor_a_capturar_cents,
            idempotency_key=f"capture_order_{master.gid}",
        )
    except stripe.error.InvalidRequestError as e:
        print(f"❌ [Liquidação] Captura falhou para pedido #{master.id}: {str(e)}")
        return {"acao": "erro_captura", "detalhe": str(e)}

    # Atualiza payment_status IMEDIATAMENTE (não espera o webhook) — é o que fecha a
    # idempotência desta função: a guarda de "ja_liquidado" acima depende de
    # payment_status não ser mais "AUTHORIZED". Esperar o webhook deixaria uma janela
    # em que duas chamadas rápidas em sequência (antes do webhook chegar) tentariam
    # capturar duas vezes — o idempotency_key do Stripe evita o dinheiro dobrar, mas a
    # aplicação não devia depender só disso. O disparo do repasse (Fase 4) continua no
    # webhook payment_intent.succeeded, que é quem tem o `latest_charge` (necessário
    # para o Transfer.create com source_transaction).
    master.payment_status = "CAPTURED"
    master.captured_amount = valor_a_capturar_cents / 100
    # Sub-pedidos recusados (declined_at preenchido, status "Cancelado") permanecem
    # assim — não entram no fluxo de preparo/entrega.
    master.status = "Pendente"  # segue o fluxo normal de preparo a partir daqui
    # ...mas um restaurante que já aceitou pode estar a preparar: sem isto, quando o último
    # restaurante RECUSA, o principal voltava a "Pendente" com o outro já em preparo.
    sincronizar_status_do_pedido(master)
    db.commit()
    print(f"✅ [Liquidação] Pedido #{master.id}: captura de €{valor_a_capturar_cents/100:.2f} solicitada "
          f"({len(aceitos)}/{len(master.sub_orders)} restaurante(s) aceito(s))")
    return {"acao": "captura_solicitada", "valor_a_capturar": valor_a_capturar_cents / 100,
            "restaurantes_aceitos": len(aceitos), "restaurantes_recusados": len(master.sub_orders) - len(aceitos)}


@router.post("/orders/sub-order/{gid}/accept")
def accept_sub_order(gid: str, db: Session = Depends(get_db), authorization: Optional[str] = Header(None)):
    """
    PLANO_PAGAMENTO_2_ETAPAS.md, Fase 2.1 — o restaurante aceita o sub-pedido.

    Só existe etapa de liquidação dentro do fluxo de captura manual (payment_flow ==
    MANUAL_CAPTURE). Um pedido do fluxo antigo (AUTO_CAPTURE — cobrança já feita no
    checkout, seja porque a flag PAGAMENTO_CAPTURA_MANUAL está desligada, seja porque o
    pedido foi criado antes de ela ser ligada) não tem autorização para liquidar: o app
    de restaurante chama este mesmo endpoint para TODO pedido, então aceitar aqui só
    confirma — não há nada financeiro a fazer, e por isso NÃO é erro 400.

    NÃO muda `sub.status` (fica "Pendente", como sempre foi) — só grava
    `sub.accepted_at`. O app de restaurante não precisa saber que existe um conceito de
    "aceite" para exibir o pedido corretamente; ele já sabe mostrar "Pendente".
    """
    sub = db.query(SubOrderDB).filter(SubOrderDB.gid == gid).first()
    if not sub:
        raise HTTPException(status_code=404, detail="Sub-pedido não encontrado")
    acesso.exigir_restaurante(RestaurantRepository.get_by_gid(db, sub.restaurant_gid), authorization, "accept_sub_order")

    # Trava a linha do master ANTES de validar/decidir — sem isto, dois restaurantes
    # respondendo ao mesmo tempo poderiam ambos ver "todos responderam" e tentar
    # liquidar o pedido em paralelo. idempotency_key no Stripe protege a chamada em si,
    # mas o SELECT FOR UPDATE evita a corrida antes mesmo de chegar lá.
    master = db.query(OrderDB).filter(OrderDB.gid == sub.master_order_gid).with_for_update().first()
    if not master:
        raise HTTPException(status_code=404, detail="Pedido principal não encontrado")

    if master.payment_flow != "MANUAL_CAPTURE":
        return {
            "message": "Sub-pedido aceito (pagamento já cobrado no checkout — sem etapa de liquidação)",
            "sub_order_gid": gid,
            "status": sub.status,
            "master_status": master.status,
            "liquidacao": {"acao": "nao_aplicavel", "motivo": "payment_flow != MANUAL_CAPTURE"},
        }
    if master.payment_status != "AUTHORIZED":
        raise HTTPException(
            status_code=400,
            detail="Este pedido não está aguardando aceite de restaurante.",
        )
    if sub.accepted_at is not None or sub.declined_at is not None:
        raise HTTPException(status_code=400, detail="Este sub-pedido já respondeu (aceite ou recusa).")

    sub.accepted_at = datetime.now(timezone.utc)
    db.commit()
    print(f"✅ [Aceite] Sub-pedido {gid} aceito pelo restaurante")

    resultado = _liquidar_pedido_se_todos_responderam(master, db)

    return {
        "message": "Sub-pedido aceito",
        "sub_order_gid": gid,
        "status": sub.status,
        "master_status": master.status,
        "liquidacao": resultado,
    }


@router.post("/orders/sub-order/{gid}/decline")
def decline_sub_order(gid: str, payload: Optional[dict] = None, db: Session = Depends(get_db), authorization: Optional[str] = Header(None)):
    """
    PLANO_PAGAMENTO_2_ETAPAS.md, Fase 2.1/2.2 — o restaurante recusa o sub-pedido.

    Recusa NÃO é cancelamento com reembolso: antes da captura o cliente nunca foi
    cobrado, então não há nada a devolver. `payload` opcional: {"reason": "..."}.

    `sub.status` vira "Cancelado" (não "Recusado") — vocabulário que o app já conhece;
    o motivo real ("recusado pelo restaurante" vs. "cliente cancelou") fica em
    `declined_at`/`decline_reason`, campos que só o backend lê.

    Um pedido do fluxo antigo (AUTO_CAPTURE — payment_flow != MANUAL_CAPTURE) JÁ foi
    cobrado no checkout: recusar aqui não é "liberar autorização sem cobrança" (isso só
    existe no fluxo de captura manual), é cancelamento com reembolso de verdade — por
    isso delega para `cancel_sub_order_and_partial_refund`, a mesma lógica que o app já
    usa para cancelamento no fluxo antigo.
    """
    sub = db.query(SubOrderDB).filter(SubOrderDB.gid == gid).first()
    if not sub:
        raise HTTPException(status_code=404, detail="Sub-pedido não encontrado")
    acesso.exigir_restaurante(RestaurantRepository.get_by_gid(db, sub.restaurant_gid), authorization, "decline_sub_order")

    master = db.query(OrderDB).filter(OrderDB.gid == sub.master_order_gid).with_for_update().first()
    if not master:
        raise HTTPException(status_code=404, detail="Pedido principal não encontrado")

    if master.payment_flow != "MANUAL_CAPTURE":
        resultado = cancel_sub_order_and_partial_refund(gid, db)
        return {
            "message": resultado["message"],
            "sub_order_gid": gid,
            "status": sub.status,
            "master_status": resultado.get("master_status", master.status),
            "liquidacao": resultado.get("liquidacao"),
        }
    if master.payment_status != "AUTHORIZED":
        raise HTTPException(
            status_code=400,
            detail="Este pedido não está aguardando aceite de restaurante.",
        )
    if sub.accepted_at is not None or sub.declined_at is not None:
        raise HTTPException(status_code=400, detail="Este sub-pedido já respondeu (aceite ou recusa).")

    sub.status = "Cancelado"
    sub.declined_at = datetime.now(timezone.utc)
    sub.decline_reason = (payload or {}).get("reason")
    db.commit()
    print(f"🚫 [Recusa] Sub-pedido {gid} recusado pelo restaurante (motivo: {sub.decline_reason})")

    resultado = _liquidar_pedido_se_todos_responderam(master, db)

    return {
        "message": "Sub-pedido recusado",
        "sub_order_gid": gid,
        "status": sub.status,
        "master_status": master.status,
        "liquidacao": resultado,
    }


@router.put("/orders/sub-order/{gid}/status", response_model=OrderStatusResponse)
def update_sub_order_status(gid: str, status_data: OrderStatusUpdate, db: Session = Depends(get_db), authorization: Optional[str] = Header(None)):
    """
    Atualiza o status de um sub-pedido específico via GID (usado pelo restaurante).
    """
    print(f"🔄 Atualizando sub-pedido GID: {gid} para: {status_data.status}")

    sub = db.query(SubOrderDB).filter(SubOrderDB.gid == gid).first()
    if not sub:
        raise HTTPException(status_code=404, detail="Sub-pedido não encontrado")
    acesso.exigir_restaurante(RestaurantRepository.get_by_gid(db, sub.restaurant_gid), authorization, "update_sub_order_status")

    # O restaurante só grava os estados do seu lado; os do estafeta ("Oferta enviada", "A aguardar
    # estafeta", "A caminho") vêm do despacho e da app do estafeta. Antes aceitava qualquer texto.
    if status_data.status not in ESTADOS_DO_RESTAURANTE:
        raise HTTPException(status_code=400, detail=f"Estado inválido: {status_data.status!r}")
    # Entrega por estafeta da plataforma: a saída e a entrega são registadas pelo estafeta (recolha
    # e código do cliente). Se o restaurante as marcasse, o pedido deixava de ser despachado e
    # ficava "entregue" sem estafeta nem código (pedido #142, 13/11/2026).
    if status_data.status in ("Saiu para Entrega", "Entregue") and _entregue_pela_plataforma(sub):
        raise HTTPException(status_code=409, detail="Este pedido é entregue por um estafeta da plataforma: a saída "
                                                    "e a entrega ficam registadas pelo estafeta.")

    if status_data.status == "Cancelado":
        # Se o restaurante cancela, usa a lógica de reembolso parcial
        res = cancel_sub_order_and_partial_refund(gid, db)
        return {"message": res["message"], "status": "Cancelado", "driver_name": sub.driver_name}

    # PLANO_PAGAMENTO_2_ETAPAS.md, Fase 2.1 — compatibilidade com apps de restaurante
    # que ainda não têm o botão explícito de aceitar/recusar: se o restaurante mover o
    # sub-pedido para qualquer status de progresso (ex.: "Em preparo") enquanto o
    # pedido ainda aguarda aceite (payment_status == AUTHORIZED e este sub ainda não
    # respondeu), trata como aceite implícito. Sem isto, um app antigo travaria o
    # pedido até o prazo de aceite expirar (Fase 6).
    #
    # Checado por accepted_at/declined_at + payment_status do master — NUNCA por
    # sub.status, que continua só "Pendente"/"Cancelado" (vocabulário que o app já
    # conhece, ver nota em _liquidar_pedido_se_todos_responderam).
    #
    # `status_data.status not in ("Pendente", "Cancelado")` é essencial: sem isso, um
    # app reenviando "Pendente" (no-op inofensivo no fluxo antigo — sub já está
    # "Pendente" o tempo todo neste fluxo) disparia aceite implícito por engano a cada
    # chamada. Só uma transição de PROGRESSO de verdade (ex.: "Em preparo") conta.
    master_para_compat = sub.master_order
    aguardando_aceite = bool(
        master_para_compat
        and master_para_compat.payment_flow == "MANUAL_CAPTURE"
        and master_para_compat.payment_status == "AUTHORIZED"
        and sub.accepted_at is None
        and sub.declined_at is None
        and status_data.status not in ("Pendente", "Cancelado")
    )
    if aguardando_aceite:
        print(f"ℹ️ [Compat] Sub-pedido {gid} recebeu status '{status_data.status}' estando "
              f"sem resposta no fluxo de captura manual — tratando como aceite implícito")
        return accept_sub_order(gid, db)

    # Bug real de produção (2026-08-28): nada aqui impedia um app reenviar "Pendente"
    # DEPOIS do sub-pedido já ter avançado (ex.: "Em preparo"), sobrescrevendo o
    # progresso de volta — provavelmente por retry duplicado ou tela desatualizada no
    # app. "Pendente" só é um valor válido de ENTRADA no fluxo, nunca de retrocesso:
    # se o sub já saiu de "Pendente"/PENDING_PAYMENT, ignorar silenciosamente esse
    # pedido específico em vez de regredir o progresso.
    if status_data.status == "Pendente" and sub.status not in (None, "Pendente", "PENDING_PAYMENT"):
        print(f"⚠️ [Guard] Ignorando tentativa de regredir sub-pedido {gid} de "
              f"'{sub.status}' para 'Pendente' (retrocesso não permitido)")
        return {"message": "Status do sub-pedido não alterado (retrocesso ignorado)",
                "status": sub.status, "driver_name": sub.driver_name}

    sub.status = status_data.status
    db.commit()

    return {"message": "Status do sub-pedido atualizado", "status": sub.status, "driver_name": sub.driver_name}


def _repassar_para_restaurantes(master: OrderDB, db: Session, pi: dict) -> None:
    """
    PLANO_PAGAMENTO_2_ETAPAS.md, Fase 4 — distribui o valor capturado entre os
    restaurantes cujo sub-pedido foi Aceito. Chamado a partir do webhook
    payment_intent.succeeded quando payment_flow == "MANUAL_CAPTURE".

    Fórmula fechada com o financeiro em 2026-08-27: comissão calculada POR
    restaurante, sobre os produtos dele; a taxa do Stripe é absorvida pela plataforma
    (o restaurante recebe o repasse integral, sem dedução extra) — validado ao vivo em
    modo de teste do Stripe nesta sessão (Transfer.create com source_transaction e
    idempotency_key).

        repasse = produtos_do_sub × (1 − comissão)
                + taxa_de_entrega_do_sub   (somente se restaurante.use_own_delivery)

    Idempotência em duas camadas: idempotency_key no Stripe (protege reentrega do
    webhook) + checagem de sub.stripe_transfer_id (protege reprocessamento pelo worker
    de reconciliação da Fase 6.3).
    """
    charge_id = pi.get('latest_charge')
    if not charge_id:
        print(f"⚠️ [Repasse] Pedido #{master.id} sem latest_charge — repasse não pode ser feito ainda")
        return

    for sub in master.sub_orders:
        if sub.accepted_at is None:
            continue
        if sub.stripe_transfer_id:
            continue  # já repassado — evita repassar 2x se esta função rodar de novo

        restaurante = sub.restaurant
        # Rede de segurança adicional: o gate do checkout (Fase 0) já deveria ter
        # impedido isto, mas a situação do restaurante pode mudar depois do checkout
        # e antes da captura (aceite pode levar minutos).
        if not restaurante or not restaurante.stripe_account_id or not restaurante.stripe_onboarding_completed:
            print(f"⚠️ [Repasse] Sub-pedido {sub.gid} (restaurante {sub.restaurant_name}) sem conta "
                  f"Stripe apta — repasse PENDENTE, requer reconciliação manual")
            continue

        comissao = get_commission_rate(restaurante.plan, use_own_delivery=restaurante.use_own_delivery)
        produtos_do_sub = sub.total - (sub.delivery_fee or 0.0)
        valor_repasse = produtos_do_sub * (1 - comissao)
        if restaurante.use_own_delivery:
            valor_repasse += (sub.delivery_fee or 0.0)
        valor_repasse_cents = max(0, int(round(valor_repasse * 100)))

        if valor_repasse_cents == 0:
            print(f"ℹ️ [Repasse] Sub-pedido {sub.gid}: valor calculado é zero, nada a transferir")
            continue

        try:
            transfer = stripe.Transfer.create(
                amount=valor_repasse_cents,
                currency="eur",
                destination=restaurante.stripe_account_id,
                source_transaction=charge_id,
                metadata={
                    "sub_order_gid": sub.gid,
                    "master_order_gid": master.gid,
                    "master_order_id": str(master.id),
                },
                idempotency_key=f"transfer_sub_{sub.gid}",
            )
        except stripe.error.StripeError as e:
            print(f"❌ [Repasse] Falha ao transferir sub-pedido {sub.gid}: {str(e)}")
            continue

        sub.stripe_transfer_id = transfer.id
        sub.stripe_transfer_amount = valor_repasse_cents / 100
        db.commit()
        print(f"✅ [Repasse] Sub-pedido {sub.gid} -> {restaurante.name}: "
              f"€{sub.stripe_transfer_amount:.2f} (transfer {transfer.id})")


def _recarregar_indice_da_ia():
    """Recarrega o índice da IA com uma sessão PRÓPRIA (a da requisição já estará fechada quando a
    tarefa em segundo plano rodar). reload_data leva ~30s — por isso roda fora da requisição."""
    db = SessionLocal()
    try:
        AIService.reload_data(db)
        print("🔄 [Webhook] Índice da IA recarregado após mudança no estado de pagamento de um restaurante")
    except Exception as e:  # noqa: BLE001
        print(f"❌ [Webhook] Falha ao recarregar o índice da IA: {e}")
    finally:
        db.close()


def _campo(obj, chave, padrao=None):
    """Lê `chave` de um objeto da Stripe (StripeObject) ou de um dict. Nesta versão do
    stripe-python o StripeObject não tem .get() nem to_dict_recursive(), mas o acesso por []
    funciona nos dois. Devolve `padrao` se faltar ou for None."""
    if obj is None:
        return padrao
    try:
        valor = obj[chave]
    except (KeyError, TypeError, AttributeError, IndexError):
        return padrao
    return padrao if valor is None else valor


def _guardar_cartao_do_pagamento(pi, db: Session) -> None:
    """Grava o cartão usado como método guardado do cliente, quando o pedido pediu para guardar
    (metadata save_payment_method=true). Chamado dos eventos de PaymentIntent e do worker de
    reconciliação, porque o app usa o PaymentSheet (o checkout.session.completed só existe no
    Checkout alojado). Idempotente: o 1.º cartão do cliente fica favorito."""
    metadata = _campo(pi, 'metadata', {})
    if str(_campo(metadata, 'save_payment_method', 'false')).lower() != 'true':
        return
    user_id = _campo(metadata, 'user_id')
    pi_id = _campo(pi, 'id')
    if not user_id or not pi_id:
        return
    try:
        payment_intent = stripe.PaymentIntent.retrieve(pi_id, expand=['payment_method'])
        payment_method = _campo(payment_intent, 'payment_method')
        if isinstance(payment_method, str):  # não veio expandido
            payment_method = stripe.PaymentMethod.retrieve(payment_method)
        stripe_customer_id = _campo(pi, 'customer') or _campo(payment_intent, 'customer')
        if _campo(payment_method, 'type') != 'card' or not stripe_customer_id:
            return
        card_data = _campo(payment_method, 'card', {})
        payment_method_id = _campo(payment_method, 'id')
        existing = db.query(SavedPaymentMethodDB).filter(
            SavedPaymentMethodDB.stripe_payment_method_id == payment_method_id).first()
        if existing:
            existing.user_id = user_id
            existing.stripe_customer_id = stripe_customer_id
            existing.card_brand = _campo(card_data, 'brand')
            existing.card_last4 = _campo(card_data, 'last4')
            existing.card_exp_month = _campo(card_data, 'exp_month')
            existing.card_exp_year = _campo(card_data, 'exp_year')
        else:
            primeiro = db.query(SavedPaymentMethodDB).filter(
                SavedPaymentMethodDB.user_id == user_id).count() == 0
            db.add(SavedPaymentMethodDB(
                user_id=user_id,
                stripe_customer_id=stripe_customer_id,
                stripe_payment_method_id=payment_method_id,
                card_brand=_campo(card_data, 'brand'),
                card_last4=_campo(card_data, 'last4'),
                card_exp_month=_campo(card_data, 'exp_month'),
                card_exp_year=_campo(card_data, 'exp_year'),
                is_favorite=primeiro,
            ))
        db.commit()
        print(f"💾 Cartão guardado para {user_id}: {_campo(card_data,'brand')} ****{_campo(card_data,'last4')}")
    except Exception as e:
        print(f"⚠️ Falha ao guardar cartão do pagamento {pi_id}: {str(e)}")
        db.rollback()


@router.post("/stripe-webhook")
async def stripe_webhook(request: Request, background_tasks: BackgroundTasks, stripe_signature: str = Header(None)):
    payload = await request.body()

    print(f"🔔 Webhook recebido. Signature: {stripe_signature[:20] if stripe_signature else 'None'}...")

    # Só o segredo do webhook (whsec_...). Antes caía na chave secreta da API, que não serve para
    # assinar eventos e mascarava a falta da configuração.
    webhook_secret = config.settings.STRIPE_WEBHOOK_SECRET
    if not webhook_secret:
        print("❌ Webhook recusado: STRIPE_WEBHOOK_SECRET não está configurado no .env")
        raise HTTPException(status_code=503, detail="Webhook não configurado")

    if not stripe_signature:
        raise HTTPException(status_code=400, detail="Cabeçalho Stripe-Signature ausente")

    try:
        # Verifica se o evento veio realmente do Stripe
        event = stripe.Webhook.construct_event(
            payload=payload,
            sig_header=stripe_signature,
            secret=webhook_secret
        )
        print(f"✅ Evento validado: {event['type']}")
    except ValueError as e:
        # Payload inválido
        print(f"❌ Erro - Payload inválido: {str(e)}")
        raise HTTPException(status_code=400, detail="Payload inválido")
    except stripe.error.SignatureVerificationError as e:
        # Assinatura inválida
        print(f"❌ Erro - Assinatura inválida: {str(e)}")
        raise HTTPException(status_code=400, detail="Assinatura inválida")

    # --- Processa o evento que nos interessa ---
    if event['type'] == 'checkout.session.completed':
        print(f"🎉 Evento checkout.session.completed recebido!")
        session = event['data']['object']

        payment_intent_id = session.get('payment_intent')
        metadata = session.get('metadata', {}) or {}
        order_id = metadata.get('order_id')
        user_id = metadata.get('user_id')
        should_save_payment_method = str(metadata.get('save_payment_method', 'false')).lower() == 'true'

        print(f"📋 Order ID: {order_id}, User ID: {user_id}, PaymentIntent: {payment_intent_id}")

        db = SessionLocal()
        try:
            if order_id and payment_intent_id:
                db_order = db.query(OrderDB).filter(OrderDB.id == int(order_id)).first()
                if db_order:
                    print(f"📦 Pedido encontrado: {db_order.id}, Status anterior: {db_order.status}")
                    db_order.payment_intent_id = payment_intent_id
                    if session.get('customer'):
                        db_order.stripe_customer_id = session.get('customer')

                    if db_order.status == "PENDING_PAYMENT":
                        db_order.status = "Pendente"
                        # Propaga o status para as sub-orders
                        for sub in db_order.sub_orders:
                            sub.status = "Pendente"
                        print(f"✅ Status atualizado para: Pendente (Master + {len(db_order.sub_orders)} Sub-orders)")
                else:
                    print(f"❌ Pedido {order_id} não encontrado no banco!")

            if should_save_payment_method and user_id and payment_intent_id:
                print(f"💾 Salvando método de pagamento para user: {user_id}")
                payment_intent = stripe.PaymentIntent.retrieve(
                    payment_intent_id,
                    expand=['payment_method']
                )
                payment_method = payment_intent.get('payment_method')

                if payment_method and payment_method.get('type') == 'card':
                    card_data = payment_method.get('card', {}) or {}
                    payment_method_id = payment_method.get('id')
                    stripe_customer_id = session.get('customer') or payment_intent.get('customer')

                    if payment_method_id and stripe_customer_id:
                        existing_method = db.query(SavedPaymentMethodDB).filter(
                            SavedPaymentMethodDB.stripe_payment_method_id == payment_method_id
                        ).first()

                        if existing_method:
                            print(f"🔄 Atualizando método existente: {payment_method_id}")
                            existing_method.user_id = user_id
                            existing_method.stripe_customer_id = stripe_customer_id
                            existing_method.card_brand = card_data.get('brand')
                            existing_method.card_last4 = card_data.get('last4')
                            existing_method.card_exp_month = card_data.get('exp_month')
                            existing_method.card_exp_year = card_data.get('exp_year')
                        else:
                            print(f"➕ Criando novo método salvo: {payment_method_id}")
                            # O primeiro cartão guardado do cliente fica favorito automaticamente.
                            primeiro = db.query(SavedPaymentMethodDB).filter(
                                SavedPaymentMethodDB.user_id == user_id).count() == 0
                            db.add(SavedPaymentMethodDB(
                                user_id=user_id,
                                stripe_customer_id=stripe_customer_id,
                                stripe_payment_method_id=payment_method_id,
                                card_brand=card_data.get('brand'),
                                card_last4=card_data.get('last4'),
                                card_exp_month=card_data.get('exp_month'),
                                card_exp_year=card_data.get('exp_year'),
                                is_favorite=primeiro,
                            ))

            db.commit()
            print(f"✅ Webhook processado com sucesso!")
        except Exception as e:
            print(f"❌ Erro ao processar webhook: {str(e)}")
            db.rollback()
        finally:
            db.close()

    # PLANO_PAGAMENTO_2_ETAPAS.md, Fase 1.3 — com capture_method="manual", este evento
    # (não payment_intent.succeeded) é quem sinaliza que a AUTORIZAÇÃO foi aprovada.
    # Confirmado ao vivo em modo de teste do Stripe nesta sessão: um PaymentIntent
    # manual, ao ser confirmado, dispara amount_capturable_updated com
    # status=requires_capture — payment_intent.succeeded só dispara depois de
    # PaymentIntent.capture(). Sem tratar este evento, todo pedido MANUAL_CAPTURE
    # ficaria preso em PENDING_PAYMENT para sempre.
    if event['type'] == 'payment_intent.amount_capturable_updated':
        pi = event['data']['object']
        payment_intent_id = pi.get('id')
        order_id = pi.get('metadata', {}).get('order_id')
        print(f"🔒 Evento amount_capturable_updated: {payment_intent_id} | Order ID: {order_id}")

        db = SessionLocal()
        try:
            if order_id:
                db_order = db.query(OrderDB).filter(OrderDB.id == int(order_id)).first()
                if db_order and db_order.payment_flow == "MANUAL_CAPTURE" and db_order.status == "PENDING_PAYMENT":
                    db_order.payment_status = "AUTHORIZED"
                    db_order.payment_intent_id = payment_intent_id
                    # "Pendente" (não "AGUARDANDO_ACEITE") — apps legados/atuais só
                    # reconhecem os status já existentes. O estado real de "aguardando
                    # aceite do restaurante" fica em payment_status/accepted_at/declined_at,
                    # nunca neste campo visível às apps.
                    db_order.status = "Pendente"
                    # PLANO_PAGAMENTO_2_ETAPAS.md, Fase 6.1 — marca quando o cinto de
                    # segurança (payment_reconciliation_service) deve agir se o fluxo
                    # normal de aceite (15 min) não resolver por qualquer motivo. NÃO é
                    # o prazo real de expiração da autorização no Stripe (ainda não
                    # confirmado na documentação oficial) — é uma margem conservadora,
                    # deliberadamente bem abaixo dele.
                    db_order.authorization_expires_at = (
                        datetime.now(timezone.utc)
                        + timedelta(minutes=config.settings.PRAZO_SEGURANCA_AUTORIZACAO_MINUTOS)
                    )
                    for sub in db_order.sub_orders:
                        sub.status = "Pendente"
                    db.commit()
                    print(f"✅ Pedido #{db_order.id} autorizado — aguardando aceite dos restaurantes "
                          f"({len(db_order.sub_orders)} sub-pedido(s))")
            # Guarda o cartão (se o cliente escolheu) — o PaymentSheet não dispara checkout.session.
            _guardar_cartao_do_pagamento(pi, db)
        except Exception as e:
            print(f"❌ Erro ao processar amount_capturable_updated: {str(e)}")
            db.rollback()
        finally:
            db.close()

    # payment_intent.canceled — autorização liberada sem cobrança (Fase 3: nenhum
    # restaurante aceitou; ou Fase 5: cliente cancelou antes do aceite). Não sobrescreve
    # order.status aqui: quem chamou PaymentIntent.cancel() já definiu o status
    # específico do pedido; este handler só confirma o estado do PAGAMENTO.
    if event['type'] == 'payment_intent.canceled':
        pi = event['data']['object']
        payment_intent_id = pi.get('id')
        order_id = pi.get('metadata', {}).get('order_id')
        print(f"🚫 Evento payment_intent.canceled: {payment_intent_id} | Order ID: {order_id}")

        db = SessionLocal()
        try:
            if order_id:
                db_order = db.query(OrderDB).filter(OrderDB.id == int(order_id)).first()
                if db_order and db_order.payment_flow == "MANUAL_CAPTURE":
                    db_order.payment_status = "CANCELED"
                    db.commit()
        except Exception as e:
            print(f"❌ Erro ao processar payment_intent.canceled: {str(e)}")
            db.rollback()
        finally:
            db.close()

    # payment_intent.payment_failed — autorização recusada pelo banco/rede do cartão
    # (saldo insuficiente, cartão bloqueado). Cancela o pedido diretamente: nunca houve
    # cobrança, então não há o que reembolsar.
    if event['type'] == 'payment_intent.payment_failed':
        pi = event['data']['object']
        payment_intent_id = pi.get('id')
        order_id = pi.get('metadata', {}).get('order_id')
        print(f"❌ Evento payment_intent.payment_failed: {payment_intent_id} | Order ID: {order_id}")

        db = SessionLocal()
        try:
            if order_id:
                db_order = db.query(OrderDB).filter(OrderDB.id == int(order_id)).first()
                if db_order and db_order.status == "PENDING_PAYMENT":
                    db_order.payment_status = "FAILED"
                    db_order.status = "Cancelado"
                    for sub in db_order.sub_orders:
                        sub.status = "Cancelado"
                    db.commit()
                    print(f"✅ Pedido #{db_order.id} cancelado — autorização/cobrança falhou, sem reembolso necessário")
        except Exception as e:
            print(f"❌ Erro ao processar payment_intent.payment_failed: {str(e)}")
            db.rollback()
        finally:
            db.close()

    if event['type'] == 'payment_intent.succeeded':
        pi = event['data']['object']
        payment_intent_id = pi.get('id')
        order_id = pi.get('metadata', {}).get('order_id')
        print(f"💳 Evento payment_intent.succeeded recebido: {payment_intent_id} | Order ID: {order_id}")

        db = SessionLocal()
        try:
            db_order = None
            if order_id:
                db_order = db.query(OrderDB).filter(OrderDB.id == int(order_id)).first()

            if db_order and db_order.payment_flow == "MANUAL_CAPTURE":
                # Fase 3/4: para captura manual, succeeded = CAPTURA confirmada (o dinheiro
                # já saiu do cliente), não autorização — isso já foi tratado em
                # amount_capturable_updated. É aqui que os repasses são disparados.
                db_order.payment_status = "CAPTURED"
                db_order.captured_amount = (pi.get('amount_received') or 0) / 100
                db.commit()
                print(f"✅ Pedido #{db_order.id} capturado (€{db_order.captured_amount:.2f}) — disparando repasses")
                try:
                    _repassar_para_restaurantes(db_order, db, pi)
                except Exception as e_repasse:
                    # Falha no repasse NÃO deve impedir o ack do webhook (o dinheiro do
                    # cliente já foi capturado com sucesso) — fica visível no log para
                    # reconciliação manual/pelo worker (Fase 6.3).
                    print(f"❌ [Repasse] Falha ao repassar pedido #{db_order.id}: {str(e_repasse)}")
            else:
                # 🚀 ATUALIZAÇÃO DE STATUS PARA SDK NATIVO (caminho AUTO_CAPTURE, inalterado)
                # Quando usa o SDK, o evento principal é este succeeded, não o checkout.session
                if db_order and db_order.status == "PENDING_PAYMENT":
                    print(f"✅ [SDK SDK] Atualizando pedido #{db_order.id} para Pendente via PaymentIntent")
                    db_order.status = "Pendente"
                    db_order.payment_intent_id = payment_intent_id
                    for sub in db_order.sub_orders:
                        sub.status = "Pendente"
                    db.commit()

            # Guarda o cartão (se o cliente escolheu). Reforço do amount_capturable_updated e via
            # principal no caminho AUTO_CAPTURE. Idempotente.
            _guardar_cartao_do_pagamento(pi, db)

            # Verifica se o pedido associado foi cancelado enquanto o pagamento estava em "processing" (estorno tardio)
            order = db.query(OrderDB).filter(
                OrderDB.payment_intent_id == payment_intent_id,
                OrderDB.status == "Cancelado"
            ).first()

            if order:
                print(f"⚠️ Pedido #{order.id} estava cancelado enquanto o pagamento processava — iniciando reembolso tardio")
                stripe.Refund.create(
                    payment_intent=payment_intent_id,
                    reason="requested_by_customer",
                    reverse_transfer=True,
                    refund_application_fee=True,
                    metadata={
                        "order_id": str(order.id),
                        "late_refund": "true",
                    }
                )
                print(f"✅ Reembolso tardio processado com sucesso para o pedido #{order.id}")
            else:
                print(f"ℹ️ Nenhum pedido cancelado encontrado para PaymentIntent {payment_intent_id}")

        except stripe.error.StripeError as e:
            print(f"❌ Erro ao processar reembolso tardio: {str(e)}")
        except Exception as e:
            print(f"❌ Erro inesperado no reembolso tardio: {str(e)}")
        finally:
            db.close()

    # --- Eventos de Conta Stripe Connect (Restaurantes e Drivers) ---
    if event['type'] == 'account.updated':
        account_data = event['data']['object']
        account_id = account_data.get('id')
        is_complete = (
            account_data.get('details_submitted', False) and
            account_data.get('charges_enabled', False) and
            account_data.get('payouts_enabled', False)
        )

        print(f"🔄 Evento account.updated recebido para conta: {account_id}")
        print(f"   details_submitted={account_data.get('details_submitted')}, "
              f"charges_enabled={account_data.get('charges_enabled')}, "
              f"payouts_enabled={account_data.get('payouts_enabled')}")

        db = SessionLocal()
        try:
            # Verifica se é uma conta de restaurante
            restaurant = db.query(RestaurantDB).filter(
                RestaurantDB.stripe_account_id == account_id
            ).first()

            if restaurant:
                estava_completo = bool(restaurant.stripe_onboarding_completed)
                restaurant.stripe_onboarding_completed = is_complete
                if is_complete and restaurant.status != "ACTIVE":
                    restaurant.status = "ACTIVE"
                    restaurant.license = "ATIVO"  # Sincroniza o campo license
                    print(f"✅ Restaurante {restaurant.id} ({restaurant.name}) → status=ACTIVE, license=ATIVO")
                db.commit()

                # A IA só oferece produtos de restaurantes com pagamento apto (AIService.
                # _restaurantes_aptos_pagamento, montado NA INDEXAÇÃO). Sem recarregar o índice aqui o
                # restaurante que acabou de concluir o cadastro continuava invisível no chat até o
                # próximo reload (o dominos ficou horas sem aparecer nas sugestões). O check-status
                # manual já recarregava; o webhook, que é o caminho normal, não.
                if estava_completo != is_complete:
                    background_tasks.add_task(_recarregar_indice_da_ia)

            # Verifica se é uma conta de driver
            driver = db.query(DriverDB).filter(
                DriverDB.stripe_account_id == account_id
            ).first()

            if driver:
                driver.stripe_onboarding_completed = is_complete
                if is_complete and driver.status not in ["ACTIVE", "INACTIVE"]:
                    driver.status = "ACTIVE"
                    print(f"✅ Driver {driver.id} ({driver.login}) → status=ACTIVE")
                db.commit()

            if not restaurant and not driver:
                print(f"⚠️ Nenhum restaurante ou driver encontrado com stripe_account_id={account_id}")

        except Exception as e:
            print(f"❌ Erro ao processar account.updated: {str(e)}")
            db.rollback()
        finally:
            db.close()

    # Avisa ao Stripe que recebemos o evento com sucesso
    return {"status": "success"}


@router.get("/users/{user_id}/saved-payment-methods")
def get_user_saved_payment_methods(user_id: str, db: Session = Depends(get_db),
                                   authorization: Optional[str] = Header(None)):
    """
    Retorna todos os métodos de pagamento salvos do usuário.
    Útil para o app verificar antes de tentar pagamento automático.
    """
    print(f"💳 Buscando métodos de pagamento salvos para user: {user_id}")

    # Só com o token deste cliente — o user_id sozinho era fácil de adivinhar ("U-" + 5 dígitos).
    # Sem token (apps antigas) a lista vem vazia: o checkout pede o cartão de novo.
    if not acesso.cliente_autenticado(user_id, authorization):
        return {"has_saved_methods": False, "methods": []}

    saved_methods = db.query(SavedPaymentMethodDB).filter(
        SavedPaymentMethodDB.user_id == user_id
    ).all()

    if not saved_methods:
        return {
            "has_saved_methods": False,
            "methods": []
        }

    methods_data = [
        {
            "id": method.id,
            "brand": method.card_brand,
            "last4": method.card_last4,
            "exp_month": method.card_exp_month,
            "exp_year": method.card_exp_year,
            "stripe_payment_method_id": method.stripe_payment_method_id,
            "is_favorite": bool(method.is_favorite),
        }
        for method in saved_methods
    ]

    return {
        "has_saved_methods": True,
        "methods": methods_data
    }


@router.delete("/users/{user_id}/saved-payment-methods/{method_id}")
def delete_saved_payment_method(user_id: str, method_id: int, db: Session = Depends(get_db),
                                authorization: Optional[str] = Header(None)):
    """
    Deleta um método de pagamento salvo do usuário.
    """
    if not acesso.cliente_autenticado(user_id, authorization):
        raise HTTPException(status_code=401, detail="Sessão em falta. Atualize a app.")
    print(f"🗑️ Deletando método {method_id} do user: {user_id}")

    saved_method = db.query(SavedPaymentMethodDB).filter(
        SavedPaymentMethodDB.id == method_id,
        SavedPaymentMethodDB.user_id == user_id
    ).first()

    if not saved_method:
        raise HTTPException(status_code=404, detail="Método de pagamento não encontrado")

    try:
        # Detacha o método de pagamento do Stripe
        stripe.PaymentMethod.detach(saved_method.stripe_payment_method_id)
        print(f"✅ PaymentMethod {saved_method.stripe_payment_method_id} desanexado do Stripe")
    except stripe.error.StripeError as e:
        print(f"⚠️ Aviso ao desanexar no Stripe: {str(e)}")
        # Continua mesmo se falhar no Stripe, pois pode já estar deletado

    db.delete(saved_method)
    db.commit()

    return {"message": "Método de pagamento deletado com sucesso"}


@router.put("/users/{user_id}/saved-payment-methods/{method_id}/favorite")
def set_favorite_payment_method(user_id: str, method_id: int, db: Session = Depends(get_db),
                                authorization: Optional[str] = Header(None)):
    """Marca um cartão guardado como favorito (só um por cliente). Exige o token do cliente."""
    if not acesso.cliente_autenticado(user_id, authorization):
        raise HTTPException(status_code=401, detail="Sessão em falta. Atualize a app.")
    metodo = db.query(SavedPaymentMethodDB).filter(
        SavedPaymentMethodDB.id == method_id,
        SavedPaymentMethodDB.user_id == user_id,
    ).first()
    if not metodo:
        raise HTTPException(status_code=404, detail="Cartão guardado não encontrado")
    db.query(SavedPaymentMethodDB).filter(
        SavedPaymentMethodDB.user_id == user_id,
        SavedPaymentMethodDB.id != method_id,
    ).update({"is_favorite": False})
    metodo.is_favorite = True
    db.commit()
    return {"message": "Cartão favorito atualizado", "favorite_id": method_id}


@router.get("/restaurant/{gid}/finance-summary")
def get_restaurant_finance_summary(gid: str, db: Session = Depends(get_db), authorization: Optional[str] = Header(None)):
    print(f"💰 Buscando resumo financeiro para o Restaurante GID: {gid}")

    restaurant = RestaurantRepository.get_by_gid(db, gid)

    if not restaurant or not restaurant.stripe_account_id:
        raise HTTPException(status_code=404, detail="Restaurante não configurado para pagamentos.")
    acesso.exigir_restaurante(restaurant, authorization, "get_restaurant_finance_summary")

    try:
        # 1. Busca os saldos atuais
        balance = stripe.Balance.retrieve(stripe_account=restaurant.stripe_account_id)

        # 2. Busca os repasses futuros/pendentes (limitamos a 3 para mostrar na lista)
        upcoming_payouts = stripe.Payout.list(
            limit=3,
            status="pending",  # Traz apenas os que ainda vão cair
            stripe_account=restaurant.stripe_account_id
        )

        # 3. NOVO: Busca os repasses que JÁ FORAM PAGOS (Já caíram no banco)
        paid_payouts = stripe.Payout.list(
            limit=100,  # Puxa até os últimos 100 repasses realizados
            status="paid",
            stripe_account=restaurant.stripe_account_id
        )

        # 4. Faz as somas convertendo de centavos para Euros
        available = sum(b.amount for b in balance.available) / 100.0
        pending = sum(b.amount for b in balance.pending) / 100.0

        # Faz a soma de todo o dinheiro que já foi transferido para o banco
        total_ja_repassado = sum(p.amount for p in paid_payouts.data) / 100.0

        # Formata a lista dos próximos repasses para o Flutter
        upcoming_list = [
            {
                "amount": p.amount / 100.0,
                "status": p.status,
                "expected_arrival_date": p.arrival_date
            } for p in upcoming_payouts.data
        ]

        return {
            "saldo_disponivel_eur": available,
            "saldo_pendente_eur": pending,
            "total_ja_repassado_eur": total_ja_repassado,  # <--- NOVO CAMPO AQUI
            "proximos_repasses": upcoming_list
        }

    except Exception as e:
        print(f"❌ Erro ao consultar o pagamento: {e}")
        raise HTTPException(status_code=400, detail="Não foi possível consultar o estado do pagamento.")


@router.post("/orders/{order_id}/check-payment-status")
def check_order_payment_status(order_id: int, db: Session = Depends(get_db)):
    """
    Verifica o status real do pagamento no Stripe e atualiza o pedido no banco.
    Útil como fallback caso o webhook não seja processado imediatamente.
    """
    print(f"🔍 Verificando status de pagamento para pedido #{order_id}")

    order = db.query(OrderDB).filter(OrderDB.id == order_id).first()
    if not order:
        raise HTTPException(status_code=404, detail="Pedido não encontrado")

    # Se já foi processado, retorna o status atual
    if order.status != "PENDING_PAYMENT":
        return {
            "order_id": order_id,
            "status": order.status,
            "payment_confirmed": True,
            "already_processed": True
        }

    # Tenta buscar o status no Stripe
    try:
        payment_intent_id = order.payment_intent_id

        # Se não tem payment_intent_id ainda, tenta recuperar via checkout_session_id
        if not payment_intent_id and order.checkout_session_id:
            print(f"🔍 Buscando PaymentIntent via Session: {order.checkout_session_id}")
            session = stripe.checkout.Session.retrieve(order.checkout_session_id)

            if session.payment_intent:
                payment_intent_id = session.payment_intent
                order.payment_intent_id = payment_intent_id

                # Captura o customer_id se disponível
                if session.customer:
                    order.stripe_customer_id = session.customer

                db.commit()
                print(f"✅ PaymentIntent recuperado: {payment_intent_id}")

        # Verifica o status do pagamento
        if payment_intent_id:
            pi = stripe.PaymentIntent.retrieve(payment_intent_id)
            print(f"💳 PaymentIntent status: {pi.status}")

            if pi.status == "succeeded":
                # Pagamento confirmado → atualiza para Pendente
                order.status = "Pendente"
                for sub in order.sub_orders:
                    sub.status = "Pendente"
                db.commit()
                print(f"✅ Pedido #{order_id} atualizado: PENDING_PAYMENT → Pendente (com sub-orders)")

                return {
                    "order_id": order_id,
                    "status": "Pendente",
                    "payment_confirmed": True,
                    "updated": True
                }
            else:
                # Pagamento ainda não foi completado
                return {
                    "order_id": order_id,
                    "status": "PENDING_PAYMENT",
                    "payment_confirmed": False,
                    "payment_status": pi.status
                }
        else:
            # Sem payment_intent ainda
            return {
                "order_id": order_id,
                "status": "PENDING_PAYMENT",
                "payment_confirmed": False,
                "message": "Pagamento ainda não foi processado"
            }

    except stripe.error.StripeError as e:
        print(f"❌ Erro ao verificar status no Stripe: {str(e)}")
        raise HTTPException(status_code=400, detail=f"Erro ao verificar pagamento: {str(e)}")


@router.get("/payment-success", response_class=HTMLResponse)
def payment_success(order_id: Optional[int] = None):
    """
    Página de sucesso após pagamento completado no Stripe.
    Atualiza automaticamente o status do pedido via JavaScript.
    """
    html_content = f"""
    <!DOCTYPE html>
    <html lang="pt">
    <head>
        <meta charset="UTF-8">
        <meta name="viewport" content="width=device-width, initial-scale=1.0">
        <title>Pagamento Confirmado - Koma Ai</title>
        <style>
            * {{
                margin: 0;
                padding: 0;
                box-sizing: border-box;
            }}
            
            body {{
                font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Oxygen, Ubuntu, Cantarell, sans-serif;
                background: linear-gradient(135deg, #D4D7DD 0%, #A8ADB7 100%);
                min-height: 100vh;
                display: flex;
                align-items: center;
                justify-content: center;
                padding: 20px;
            }}
            
            .container {{
                background: white;
                border-radius: 20px;
                padding: 60px 40px;
                max-width: 500px;
                width: 100%;
                text-align: center;
                box-shadow: 0 20px 60px rgba(0, 0, 0, 0.3);
                animation: slideUp 0.5s ease-out;
            }}
            
            @keyframes slideUp {{
                from {{
                    opacity: 0;
                    transform: translateY(30px);
                }}
                to {{
                    opacity: 1;
                    transform: translateY(0);
                }}
            }}
            
            .success-icon {{
                width: 80px;
                height: 80px;
                background: linear-gradient(135deg, #D4D7DD 0%, #A8ADB7 100%);
                border-radius: 50%;
                display: flex;
                align-items: center;
                justify-content: center;
                margin: 0 auto 30px;
                animation: scaleIn 0.5s ease-out 0.2s both;
            }}
            
            @keyframes scaleIn {{
                from {{
                    transform: scale(0);
                }}
                to {{
                    transform: scale(1);
                }}
            }}
            
            .checkmark {{
                width: 40px;
                height: 40px;
                border: 4px solid white;
                border-top: none;
                border-right: none;
                transform: rotate(-45deg);
                margin-top: -10px;
            }}
            
            h1 {{
                color: #2d3748;
                font-size: 32px;
                font-weight: 700;
                margin-bottom: 20px;
            }}
            
            .message {{
                color: #4a5568;
                font-size: 18px;
                line-height: 1.6;
                margin-bottom: 30px;
            }}
            
            .status-badge {{
                display: inline-block;
                background: linear-gradient(135deg, #10b981 0%, #059669 100%);
                color: white;
                padding: 12px 30px;
                border-radius: 25px;
                font-weight: 600;
                font-size: 16px;
                margin-bottom: 30px;
                animation: pulse 2s ease-in-out infinite;
            }}
            
            @keyframes pulse {{
                0%, 100% {{
                    transform: scale(1);
                }}
                50% {{
                    transform: scale(1.05);
                }}
            }}
            
            .info-text {{
                color: #718096;
                font-size: 14px;
                line-height: 1.6;
                margin-bottom: 30px;
            }}
            
            .close-button {{
                background: linear-gradient(135deg, #D4D7DD 0%, #A8ADB7 100%);
                color: white;
                border: none;
                padding: 16px 40px;
                border-radius: 10px;
                font-size: 16px;
                font-weight: 600;
                cursor: pointer;
                transition: transform 0.2s, box-shadow 0.2s;
                box-shadow: 0 4px 15px rgba(168, 173, 183, 0.4);
            }}
            
            .close-button:hover {{
                transform: translateY(-2px);
                box-shadow: 0 6px 20px rgba(168, 173, 183, 0.6);
            }}
            
            .close-button:active {{
                transform: translateY(0);
            }}
            
            .footer {{
                margin-top: 30px;
                color: #a0aec0;
                font-size: 12px;
            }}
        </style>
        <script>
            // Função para atualizar o status do pedido automaticamente
            async function updateOrderStatus() {{
                const orderId = '{order_id}';
                if (!orderId || orderId === 'None') {{
                    console.error('Order ID não fornecido na URL');
                    return;
                }}
                
                try {{
                    const response = await fetch(`/orders/${{orderId}}/check-payment-status`, {{
                        method: 'POST',
                        headers: {{
                            'Content-Type': 'application/json'
                        }}
                    }});
                    
                    const data = await response.json();
                    console.log('Status atualizado:', data);
                    
                    if (data.payment_confirmed) {{
                        console.log('✅ Pagamento confirmado! Status:', data.status);
                    }}
                }} catch (error) {{
                    console.error('Erro ao atualizar status:', error);
                }}
            }}
            
            // Chama a atualização assim que a página carrega
            window.addEventListener('load', updateOrderStatus);
            
            // Auto-redirect depois de 3 segundos
            setTimeout(function() {{
                window.location.href = 'https://komaapp.netlify.app/';
            }}, 3000);
            
            function goHome() {{
                window.location.href = 'https://komaapp.netlify.app/';
            }}
        </script>
    </head>
    <body>
        <div class="container">
            <div class="success-icon">
                <div class="checkmark"></div>
            </div>
            
            <h1>💳 Pagamento Confirmado!</h1>
            
            <div class="status-badge">
                ✅ Pedido Realizado com Sucesso
            </div>
            
            <p class="message">
                Obrigado! Seu pagamento foi processado com sucesso.<br>
                Seu pedido já está sendo preparado.
            </p>
            
            <p class="info-text">
                Você receberá atualizações em tempo real sobre o status do seu pedido.
            </p>
            
            <button class="close-button" onclick="goHome()">
                Voltar ao Início
            </button>
            
            <p class="footer">
                Redirecionando automaticamente em 3 segundos...
            </p>
        </div>
    </body>
    </html>
    """
    return HTMLResponse(content=html_content)


@router.post("/orders/ratings")
def submit_order_ratings(payload: RatingRequest, db: Session = Depends(get_db), authorization: Optional[str] = Header(None)):
    """
    Recebe as avaliações dos produtos de um pedido.
    Calcula e atualiza o rating médio de cada produto avaliado.
    """
    order_id_int = int(payload.order_id)

    # Valida o pedido
    order = db.query(OrderDB).filter(OrderDB.id == order_id_int).first()
    if not order:
        raise HTTPException(status_code=404, detail="Pedido não encontrado")
    acesso.exigir_cliente(order.user_id, authorization, "submit_order_ratings")

    restaurant = RestaurantRepository.get_by_gid(db, payload.restaurant_gid)
    # Verifica se este restaurante faz parte do pedido Master através de uma Sub-Order
    is_part_of_order = any(sub.restaurant_gid == payload.restaurant_gid for sub in order.sub_orders)
    
    if not restaurant or not is_part_of_order:
        raise HTTPException(status_code=400, detail="restaurant_gid não corresponde a nenhum sub-pedido desta encomenda")

    saved_ratings = []
    for item in payload.ratings:
        if not (1 <= item.rating <= 5):
            raise HTTPException(
                status_code=422,
                detail=f"Rating inválido ({item.rating}) para produto {item.product_gid}. Deve ser entre 1 e 5."
            )

        product = db.query(ProductDB).filter(ProductDB.gid == item.product_gid).first()
        if not product:
            raise HTTPException(status_code=404, detail=f"Produto {item.product_gid} não encontrado")

        # Evita duplicatas por pedido+produto (upsert manual)
        existing = db.query(ProductRatingDB).filter(
            ProductRatingDB.order_id == order_id_int,
            ProductRatingDB.product_id == product.id,
        ).first()

        if existing:
            existing.rating = item.rating
        else:
            new_rating = ProductRatingDB(
                order_id=order_id_int,
                product_id=product.id,
                restaurant_id=restaurant.id,
                rating=item.rating,
            )
            db.add(new_rating)

        saved_ratings.append(product.id)

    db.commit()

    # Recalcula o rating médio de cada produto avaliado e persiste no ProductDB
    for product_id in saved_ratings:
        all_ratings = db.query(ProductRatingDB).filter(
            ProductRatingDB.product_id == product_id,
            ProductRatingDB.restaurant_id == restaurant.id
        ).all()
        if all_ratings:
            avg = sum(r.rating for r in all_ratings) / len(all_ratings)
            product = db.query(ProductDB).filter(ProductDB.id == product_id).first()
            if product:
                product.rating = round(avg, 2)

    db.commit()

    print(f"✅ Avaliações registadas para o pedido {order_id_int}: produtos {saved_ratings}")
    return {"message": "Avaliações registadas com sucesso", "rated_products": saved_ratings}
