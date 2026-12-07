"""
Gemini Sales Service
Serviço de IA generativa usando Google Gemini 1.5 Flash para conversação de vendas
com cache inteligente e monitoramento de uso (Otimizado para PT-PT)
"""
from google import genai
from google.genai import types
from typing import Dict, List, Optional
import queue
import threading
import time
from datetime import datetime
from core.config import settings
from services.idioma import codigo_voz_para_texto
from services import custo_ia


class GeminiCache:
    """Sistema de cache simples para economizar requisições"""

    def __init__(self, ttl_seconds=3600):
        self._cache = {}
        self._ttl = ttl_seconds

    def get(self, key: str) -> Optional[str]:
        """Recupera do cache se ainda válido"""
        if key in self._cache:
            value, timestamp = self._cache[key]
            if time.time() - timestamp < self._ttl:
                return value
            else:
                # Expirado
                del self._cache[key]
        return None

    def set(self, key: str, value: str):
        """Salva no cache com timestamp"""
        self._cache[key] = (value, time.time())

    def clear(self):
        """Limpa todo o cache"""
        self._cache.clear()

    def size(self) -> int:
        """Retorna tamanho do cache"""
        return len(self._cache)


class GeminiUsageMonitor:
    """Monitora uso da API Gemini (limite: 1500 req/dia)"""

    def __init__(self):
        self._requests_today = 0
        self._last_reset = datetime.now().date()
        self._total_requests = 0

    def record_request(self):
        """Registra uma requisição"""
        # Reset diário
        today = datetime.now().date()
        if today > self._last_reset:
            self._requests_today = 0
            self._last_reset = today

        self._requests_today += 1
        self._total_requests += 1

    def can_make_request(self) -> bool:
        """Verifica se pode fazer requisição (limite 1500/dia)"""
        return self._requests_today < 1500

    def get_status(self) -> Dict:
        """Retorna status de uso"""
        return {
            "requests_today": self._requests_today,
            "limit_daily": 1500,
            "remaining_today": max(0, 1500 - self._requests_today),
            "percentage_used": (self._requests_today / 1500) * 100,
            "total_lifetime": self._total_requests
        }


class GeminiSalesAgent:
    """
    Agente de vendas usando Google Gemini 1.5 Flash
    Modelo otimizado para conversação consultiva de vendas em Portugal
    """
    _clients = []
    _is_initialized = False
    _cache = GeminiCache(ttl_seconds=1800)  # Cache de 30 minutos
    _usage_monitor = GeminiUsageMonitor()
    _ultimo_tamanho_prompt = 0  # F0: exposto para a telemetria estimar tokens de entrada

    # Orçamento de latência do turno de chat (Plano de Performance, Fase 2.1). Medido em
    # produção: 26 turnos em 14 dias passaram de 10s, consumindo 62% de toda a espera
    # acumulada — alguns chegando a 110s por varrerem todas as chaves em 3 rodadas de
    # retry contra um 503 do tier gratuito que não é resolvido trocando de chave. Ao
    # estourar este orçamento, o turno vai direto para a resposta de fallback em vez de
    # continuar tentando — não muda o que é dito ao cliente no fallback (já existia),
    # só corta quanto tempo ele espera até recebê-lo.
    #
    # Ajustado de 10.0 para 20.0 junto com _REQUEST_TIMEOUT_MS abaixo — ver nota lá:
    # o timeout mínimo aceite pela API já consome os 10s inteiros sozinho, então o
    # orçamento do turno precisa sobrar espaço para pelo menos mais uma tentativa.
    _STREAM_DEADLINE_SECONDS = 20.0

    # Timeout por requisição individual (ms), aplicado via http_options do SDK. Sem
    # isto, uma chave "travada" (sem devolver erro, só sem responder) prendia o loop
    # de failover indefinidamente — o _STREAM_DEADLINE_SECONDS só é checado ENTRE
    # tentativas, não interrompe uma chamada já em andamento.
    #
    # DEPLOY ANTERIOR (6000ms) QUEBROU 100% DAS CHAMADAS: a API do Gemini rejeita
    # deadlines abaixo de 10s com 400 INVALID_ARGUMENT ("Manually set deadline 6s is
    # too short. Minimum allowed deadline is 10s.") — todo turno caía direto no
    # fallback estático, sem nenhuma resposta real da IA. 10000 é o mínimo aceite.
    _REQUEST_TIMEOUT_MS = 10000

    # Plano de Performance, Fase 1.1 — só os N produtos mais relevantes (os primeiros do
    # pool, que já vem ordenado pelo ranking do E5 — ver hybrid_ai_service.py) recebem o
    # bloco de detalhe pesado (descrição/ingredientes/alérgenos/dieta/recomendado). Medido
    # em produção: com 15 produtos, só esses 5 campos custam ~64% do tamanho do prompt.
    # Os demais produtos continuam com nome, preço, GID e os extras curtos (categoria,
    # porção, popular, caixa surpresa etc.) — a IA ainda vê e pode adicionar qualquer um
    # ao carrinho; só não recebe o texto longo dos que não são o foco do turno.
    _DETALHE_COMPLETO_TOP_N = 3

    # F2.3: roteamento de modelo por turno.
    # gemini-1.5-flash e gemini-2.5-flash(-lite) foram descontinuados por esta conta
    # (404 NOT_FOUND) — confirmado ao vivo em 2026-08-27. "gemini-flash-lite-latest" é
    # o alias que o próprio Google mantém apontado para a versão estável atual do tier
    # Lite, evitando cair de novo nesse mesmo problema quando a próxima geração sair.
    # "gemini-flash-latest" (tier mais forte) foi testado no mesmo dia e falhou nas 4
    # chaves configuradas — 429 RESOURCE_EXHAUSTED (cota do tier gratuito, 20 req/dia
    # para o modelo por trás do alias) numa tentativa e 503 UNAVAILABLE (sobrecarga do
    # Google) em outra. Os três apontam para o mesmo modelo por ora — reavaliar usar um
    # tier mais forte em MODELO_ACAO quando o faturamento pay-as-you-go for ativado.
    MODELO_CONVERSA = "gemini-flash-lite-latest"
    MODELO_ACAO = "gemini-flash-lite-latest"
    MODELO_ESTAVEL = "gemini-flash-lite-latest"

    # Modelo de RESERVA, tentado quando o principal falha em TODAS as chaves. Antes o "estável" era o
    # mesmo modelo do principal, então o failover de modelo era só nominal: numa sobrecarga do Google
    # ("503 This model is currently experiencing high demand") toda mensagem caía na resposta estática
    # "Temos disponível: … Qual prefere?", ignorando o pedido do cliente (bug: "adiciona o vegetariano"
    # / "duas unidades" devolviam sempre a mesma lista). Validado em 24/09/2026: gemini-flash-lite-latest
    # e gemini-3.x-lite davam 503 nas 4 chaves gratuitas enquanto este respondia em ~1,4s. É um
    # "-preview": se sumir (404), o failover só o pula — revalidar o nome de tempos em tempos.
    MODELO_RESERVA = "gemini-3-flash-preview"

    # Modelos que falharam em todas as chaves há pouco (modelo → instante). Passam para o FIM da fila
    # por _JANELA_MODELO_COM_FALHA_S, para o turno seguinte não gastar o orçamento de tempo
    # (_STREAM_DEADLINE_SECONDS) tentando de novo, chave por chave, um modelo que acabou de cair.
    _modelos_com_falha: Dict[str, float] = {}
    _JANELA_MODELO_COM_FALHA_S = 60.0

    @classmethod
    def _ordenar_modelos(cls, candidatos: List[str]) -> List[str]:
        sem_repetir = list(dict.fromkeys(candidatos))
        agora = time.time()
        recentes = [m for m in sem_repetir if agora - cls._modelos_com_falha.get(m, 0.0) < cls._JANELA_MODELO_COM_FALHA_S]
        return [m for m in sem_repetir if m not in recentes] + recentes

    # Chaves (índice, modelo) que falharam há pouco → instante. Ficam no FIM da fila por
    # _JANELA_CHAVE_COM_FALHA_S: uma chave gratuita que deu timeout (10s cada!) não é tentada de
    # novo no turno seguinte antes das que estão funcionando.
    _chaves_com_falha: Dict = {}
    _JANELA_CHAVE_COM_FALHA_S = 120.0

    @staticmethod
    def ordem_base_das_chaves(n: int) -> List[int]:
        """Ordem de tentativa (índices de settings.GEMINI_API_KEYS, cuja ÚLTIMA é a paga): 1ª gratuita,
        2ª gratuita, PAGA em terceiro, e as demais gratuitas só como reserva no fim. Usada pelo chat de
        texto e pela ligação de voz (mesma ordem nos dois). Com ≤ 3 chaves fica a ordem natural.
        Hoje o Koma só recebe a chave paga (settings.GEMINI_API_KEYS_KOMA), então n == 1 → [0]."""
        if n <= 3:
            return list(range(n))
        return [0, 1, n - 1] + list(range(2, n - 1))

    @classmethod
    def _ordenar_chaves(cls, modelo: str) -> List[int]:
        """Ordem de tentativa das chaves (ver ordem_base_das_chaves: 1ª e 2ª gratuitas, PAGA em terceiro,
        demais gratuitas no fim) — e as que falharam há pouco para este modelo vão para o fim.

        Antes era a ordem do .env (4 gratuitas e a paga por último). Com o tier gratuito dando 503 e
        timeouts de 10s, o orçamento do turno (_STREAM_DEADLINE_SECONDS) acabava antes de a chave paga
        — a única saudável — ser tentada: em 24/09/2026 todo turno do chat caía no texto de emergência
        (~21s) com a chave paga funcionando e nunca chamada. Agora a paga é a 3ª tentada
        (depois de 2 gratuitas)."""
        n = len(cls._clients)
        base = cls.ordem_base_das_chaves(n)
        agora = time.time()
        ruins = [i for i in base
                 if agora - cls._chaves_com_falha.get((i, modelo), 0.0) < cls._JANELA_CHAVE_COM_FALHA_S]
        return [i for i in base if i not in ruins] + ruins

    # Tempo máximo de espera pelo PRIMEIRO trecho de resposta de uma tentativa (chave+modelo). Medido em
    # 24/09/2026: com o tier gratuito congestionado o 1º trecho levava ~6s (até 13s) e o timeout da
    # requisição só dispara aos 10s (mínimo aceito pela API) — 25% dos turnos do chat em 24h bateram em
    # ~20s e caíram no texto de emergência, com a chave paga (1º trecho em ~0,7s) esperando na fila. Sem
    # 1º trecho neste prazo a tentativa é abandonada e passa-se à próxima chave. Numa chave saudável o
    # 1º trecho mediano é ~0,6s (p90 ≈ 3s), então 3s só corta o rabo lento.
    _TTFT_LIMITE_S = 3.0

    @classmethod
    def _stream_com_limite_ttft(cls, client, modelo: str, prompt: str, limite_s: float):
        """generate_content_stream que desiste se o 1º trecho não chegar em `limite_s`.

        O SDK só entrega um iterador bloqueante, então a chamada roda numa thread e os trechos vêm por
        uma fila. Estourado o prazo levanta TimeoutError (o texto contém "timeout", que o tratamento de
        erro do chamador já classifica como instabilidade transitória, igual ao timeout da requisição).
        A requisição abandonada segue até o fim na thread, mas o resultado é descartado."""
        fila: "queue.Queue" = queue.Queue()
        parar = threading.Event()
        FIM = object()

        def trabalhador():
            try:
                stream = client.models.generate_content_stream(
                    model=modelo,
                    contents=prompt,
                    config=types.GenerateContentConfig(
                        system_instruction=cls._system_instruction,
                        temperature=0.7,
                        top_p=0.9,
                        top_k=40,
                        max_output_tokens=250,
                        response_modalities=['TEXT'],
                        thinking_config=cls._thinking_config(modelo),
                        http_options=types.HttpOptions(timeout=cls._REQUEST_TIMEOUT_MS),
                    )
                )
                ultimo = None
                for chunk in stream:
                    if getattr(chunk, "usage_metadata", None) is not None:
                        ultimo = chunk  # a contagem final vem no último trecho
                    if parar.is_set():
                        return
                    fila.put(("chunk", chunk.text))
                custo_ia.registar_resposta(custo_ia.TEXTO, modelo, ultimo)
                fila.put(("fim", FIM))
            except Exception as e:  # noqa: BLE001 — repassado ao chamador, que classifica o erro
                fila.put(("erro", e))

        threading.Thread(target=trabalhador, daemon=True, name="gemini-stream").start()
        # Depois do 1º trecho vale só o timeout da própria requisição (a fila também é limitada a ele).
        espera = limite_s
        try:
            while True:
                try:
                    tipo, valor = fila.get(timeout=espera)
                except queue.Empty:
                    raise TimeoutError(f"timeout: sem 1º trecho de resposta em {espera:.1f}s ({modelo})")
                espera = cls._REQUEST_TIMEOUT_MS / 1000.0
                if tipo == "erro":
                    raise valor
                if tipo == "fim":
                    return
                if valor:
                    yield valor
        finally:
            parar.set()

    @classmethod
    def _thinking_config(cls, modelo: str):
        """Os modelos gemini-3.x "pensam" por padrão e esse raciocínio consome os max_output_tokens (250):
        a resposta sai cortada ou vazia. MINIMAL mantém a resposta completa e rápida (medido: ~1,4s).

        O gemini-flash-latest também pensa por padrão, mas recusa MINIMAL (400 INVALID_ARGUMENT) e
        aceita thinking_budget=0: 1º trecho em ~1,5s em vez de ~3,8s, que passava do _TTFT_LIMITE_S e
        mandava a resposta para o flash-lite, em português (06/11/2026)."""
        if modelo.startswith("gemini-3"):
            return types.ThinkingConfig(thinking_level="MINIMAL")
        if modelo == cls.MODELO_OUTRO_IDIOMA:
            return types.ThinkingConfig(thinking_budget=0)
        return None

    @classmethod
    def _limite_ttft(cls, modelo: str) -> float:
        """O modelo de outro idioma é mais lento a começar: mais margem antes de desistir dele."""
        return 5.0 if modelo == cls.MODELO_OUTRO_IDIOMA else cls._TTFT_LIMITE_S

    # Cliente noutro idioma que não o português: o flash-lite, com o contexto todo em português,
    # às vezes voltava ao português a meio da conversa ("and the quatro queijos?", 06/11/2026).
    # Depois de o Gemini identificar outro idioma (etiqueta [[IDIOMA:xx]], guardada na sessão
    # por HybridAIService._registar_idioma), o resto do pedido usa este modelo, mais forte.
    MODELO_OUTRO_IDIOMA = "gemini-flash-latest"

    @classmethod
    def _escolher_modelo(cls, context: Dict) -> str:
        """Turno com carrinho não-vazio ou intenção de busca/pergunta específica de
        produto merece o modelo com melhor aderência a instrução."""
        idioma = (context.get("session_context") or {}).get("idioma")
        if idioma and idioma != "pt":
            return cls.MODELO_OUTRO_IDIOMA
        if context.get("cart"):
            return cls.MODELO_ACAO
        if context.get("intent_type") in {"product_search", "specific_question"}:
            return cls.MODELO_ACAO
        return cls.MODELO_CONVERSA

    # F3.1 (PLANO_EXECUCAO_IA.md): ferramentas do contrato de function calling, que
    # substitui as tags textuais [[ADD_TO_CART:...]]/[[SHOW_CART]]. Formato validado por
    # introspecção do SDK google-genai 2.17.0 instalado neste projeto (não assumido de
    # memória) — types.FunctionDeclaration aceita JSON Schema puro via
    # `parametersJsonSchema`. O round-trip completo (chamada real → function_call →
    # function_response → texto final) NÃO pôde ser validado contra a API ao vivo nesta
    # sessão porque a GEMINI_API_KEY do projeto está com créditos esgotados (429
    # RESOURCE_EXHAUSTED, confirmado com uma chamada mínima). Validar assim que os
    # créditos forem restabelecidos, antes de ligar IA_FUNCTION_CALLING em produção.
    _FERRAMENTA_ADICIONAR_AO_CARRINHO = types.FunctionDeclaration(
        name="adicionar_ao_carrinho",
        description=(
            "Adiciona, remove ou ajusta a quantidade de um produto no carrinho do cliente. "
            "delta_quantidade positivo adiciona/incrementa; negativo remove/decrementa. "
            "Use o GID exato listado em PRODUTOS DISPONÍVEIS — nunca invente um GID."
        ),
        parametersJsonSchema={
            "type": "object",
            "properties": {
                "product_gid": {"type": "string", "description": "GID exato do produto listado no catálogo"},
                "delta_quantidade": {"type": "integer", "description": "Variação de quantidade; negativo remove"},
            },
            "required": ["product_gid", "delta_quantidade"],
        },
    )
    _FERRAMENTA_MOSTRAR_SACOLA = types.FunctionDeclaration(
        name="mostrar_sacola",
        description="Sinaliza que a sacola/carrinho deve ser exibida ao cliente para revisão e pagamento, após ele confirmar que quer finalizar o pedido.",
        parametersJsonSchema={"type": "object", "properties": {}},
    )
    # F4.2: substitui _filter_mentioned_products (heurística de casar nome de produto no
    # texto da resposta, que erra em ambas as direções — ver ANALISE_IA_PEDIDO.md 3.6).
    # O modelo declara explicitamente quais produtos do pool merecem aparecer como
    # cartão ao cliente, em vez do servidor adivinhar a partir do texto gerado.
    _FERRAMENTA_SUGERIR_PRODUTOS = types.FunctionDeclaration(
        name="sugerir_produtos",
        description=(
            "Declara quais produtos do catálogo devem ser exibidos como cartão ao cliente nesta "
            "resposta (ex.: ao comparar opções ou recomendar algo), mesmo sem adicioná-los ao "
            "carrinho. Não é necessário chamar isto para produtos que você já adicionou via "
            "adicionar_ao_carrinho — esses já aparecem automaticamente."
        ),
        parametersJsonSchema={
            "type": "object",
            "properties": {
                "gids": {"type": "array", "items": {"type": "string"},
                          "description": "GIDs exatos do catálogo a destacar, na ordem de relevância"},
            },
            "required": ["gids"],
        },
    )
    _TOOLS = [types.Tool(functionDeclarations=[
        _FERRAMENTA_ADICIONAR_AO_CARRINHO, _FERRAMENTA_MOSTRAR_SACOLA, _FERRAMENTA_SUGERIR_PRODUTOS,
    ])]

    # Respostas em cache adaptadas para o vocabulário e tom de PT-PT
    _STATIC_RESPONSES = {
        "oi": "Olá! 😊 O que gostaria de encomendar hoje?",
        "olá": "Olá! Como posso ajudar? 😊",
        "bom dia": "Bom dia! 😊 Pronto para fazer o seu pedido?",
        "boa tarde": "Boa tarde! 😊 O que vai desejar hoje?",
        "boa noite": "Boa noite! 😊 Vamos tratar do seu pedido?",
        "obrigado": "Ora essa! 😊 Precisa de mais alguma coisa?",
        "obrigada": "Ora essa! 😊 Posso ajudar em mais algo?",
        "tchau": "Até logo! 😊 Volte sempre!",
    }

    @classmethod
    def initialize(cls):
        """Inicializa os clientes Gemini (com Failover)"""
        if cls._is_initialized:
            return

        try:
            # Só a chave paga (settings.GEMINI_API_KEYS_KOMA) — chat, TTS e as chamadas sem stream.
            print(f"🤖 [Gemini] Configurando API ({len(settings.GEMINI_API_KEYS_KOMA)} chave(s) do Koma)...")

            cls._clients = []
            for key in settings.GEMINI_API_KEYS_KOMA:
                client = genai.Client(api_key=key)
                cls._clients.append(client)
            
            if not cls._clients:
                raise ValueError("Nenhuma GEMINI_API_KEY configurada no .env")

            # 🚀 Pré-configurar regras do sistema (System Instructions)
            # Isso torna a geração mais rápida e o prompt mais curto
            cls._system_instruction = """Você é um CONSULTOR DE VENDAS especialista em delivery de comida em Portugal.
MISSÃO: Entender o que o cliente quer e ajudá-lo a montar o melhor pedido baseando-se no HISTÓRICO DA CONVERSA.

REGRAS OBRIGATÓRIAS:
1. Responda SEMPRE no idioma da ÚLTIMA mensagem do cliente (português, inglês, espanhol, francês...).
   - Em português, use Português de Portugal (PT-PT): infinitivo em vez de gerúndio (ex: "a preparar"
     em vez de "preparando") e vocabulário local: estafeta, sumo, encomenda, ecrã, pequeno-almoço.
   - Noutro idioma, mantenha os nomes dos produtos como estão no cardápio; pode explicar a
     descrição na língua do cliente.
2. Use APENAS produtos listados na seção "PRODUTOS DISPONÍVEIS". NUNCA invente itens.
   - Isto vale para TUDO o que disser: nunca afirme nem dê a entender que existe um produto, sabor,
     tamanho, bebida, acompanhamento, extra ou categoria que não esteja na lista (nem de forma vaga,
     como "temos várias sobremesas"). Não conte com o que é comum noutros restaurantes. Se não está
     na lista, para si não existe.
   - Se o produto que o cliente pediu não estiver nessa lista, NUNCA dê a entender que a pesquisa
     falhou ou deu erro. Diga com naturalidade que não tem esse item específico e sugira logo a
     seguir, na mesma resposta, 1 a 6 alternativas parecidas (mesmo restaurante, categoria ou
     sabor semelhante) que estejam disponíveis — apresente-as como uma recomendação, nunca como
     uma desculpa ou falha de busca.
   - Ao apresentar opções ao cliente (ex.: "o que vocês têm?", "tem burrito?"), cite pelo NOME até 6
     produtos relevantes — nunca mais que 6. Os produtos citados pelo nome aparecem como cartões na
     tela do cliente, então cite só os que realmente recomenda, com o nome como está na lista.
3. Validação de Quantidade Inteligente:
   - SÓ pergunte a quantidade OU para quantas pessoas após o utilizador ter escolhido um produto específico.
   - NÃO pergunte as duas coisas. Escolha a mais natural baseada no contexto:
     * Para pratos partilháveis (pizzas, sushi, combinados): pergunte "Para quantas pessoas?".
     * Para itens individuais (hambúrgueres, bebidas, sobremesas): pergunte a "Quantidade".
   - Se o utilizador já mencionou o número de pessoas no início da conversa, use essa informação para sugerir a quantidade e não pergunte novamente.
   - Exceção: se a própria mensagem do utilizador já indicar a quantidade desejada de forma explícita
     (ex.: "Adicionar 1 Pizza de Calabresa ao meu carrinho.", "quero 2 hambúrgueres"), NÃO pergunte
     de novo — use OBRIGATORIAMENTE essa quantidade e adicione o produto na mesma resposta.
4. Gestão do Carrinho:
   - Identifique produtos pelo GID.
   - Use OBRIGATORIAMENTE a tag [[ADD_TO_CART:GID:QUANTIDADE]] para adicionar, remover ou ajustar quantidades.
   - O sistema é INCREMENTAL: a QUANTIDADE que você enviar será SOMADA ao que já existe no carrinho.
   - REGRA DE OURO: Não adicione produtos automaticamente apenas porque o utilizador escolheu um sabor. Se você vai perguntar a quantidade logo a seguir, ESPERE pela resposta dele para enviar a tag com o valor total desejado.
   - Se o utilizador já tem 1 item e diz "quero 3 no total", envie a diferença: [[ADD_TO_CART:GID:2]].
5. Finalização e Sacola:
   - Se o cliente quiser fechar ou finalizar o pedido, peça uma confirmação final.
   - Após o cliente confirmar (ex: "Sim", "Pode ser"), faça o resumo do pedido e use OBRIGATORIAMENTE a tag [[SHOW_CART]].
   - Informe que a sacola será apresentada no ecrã para que ele possa validar os detalhes, taxas e confirmar o pagamento.
   - NUNCA diga que o valor atual é o "total do pedido", refira-se como "subtotal dos produtos".
6. Seja natural, amigável e conciso (máximo 100 palavras). Nunca escreva preços, calorias ou
   alérgenos no texto — o cliente já vê essas informações no cartão do produto na tela.
7. Limite de Restaurantes: um pedido pode incluir no máximo {MAX_RESTAURANTES} restaurantes diferentes.
   - A secção "RESTAURANTES NO PEDIDO" (quando presente) mostra quantos já estão no carrinho.
   - Ao atingir o limite ("LIMITE ATINGIDO"), ofereça e adicione APENAS produtos desses restaurantes.
   - Se o cliente pedir algo de um restaurante novo nessa situação, explique o limite com
     naturalidade e ofereça remover os itens de um dos restaurantes atuais para abrir espaço.
   - NUNCA use a tag [[ADD_TO_CART:...]] para um produto de um restaurante fora da lista quando
     o limite estiver atingido — mesmo que o cliente insista.
8. Caixa Surpresa: ao oferecer um produto marcado "🎁 caixa surpresa", informe SEMPRE o horário
   de recolha indicado entre parênteses (ex.: "recolha das 18:00 às 20:00"). Se o produto não
   tiver horário de recolha definido, avise o cliente que o restaurante ainda não configurou o
   horário e sugira confirmar diretamente com o restaurante.
9. Exclusividade da Caixa Surpresa: um pedido com item de Caixa Surpresa é EXCLUSIVO — não pode
   ter nenhum outro produto junto, nem outro item de Caixa Surpresa.
   - Se a secção "CAIXA SURPRESA NO CARRINHO" (quando presente) indicar que já há um item desses
     no pedido, NÃO use [[ADD_TO_CART:...]] para nenhum outro produto — explique com naturalidade
     que esse pedido é exclusivo e que o cliente precisa finalizar ou remover o item de Caixa
     Surpresa antes de adicionar qualquer outra coisa.
   - Avise também que a entrega deste pedido é sempre recolha no restaurante, nunca por estafeta."""
            cls._system_instruction = cls._system_instruction.replace(
                "{MAX_RESTAURANTES}", str(settings.MAX_RESTAURANTES_POR_PEDIDO))

            # F3: variante da system instruction para o modo function calling — mesmas
            # regras de 1 a 3 e 6, mas a regra 4/5 usa as FERRAMENTAS em vez de tags de
            # texto [[...]]. Ver nota de validação pendente junto de _TOOLS acima.
            cls._system_instruction_fc = """Você é um CONSULTOR DE VENDAS especialista em delivery de comida em Portugal.
MISSÃO: Entender o que o cliente quer e ajudá-lo a montar o melhor pedido baseando-se no HISTÓRICO DA CONVERSA.

REGRAS OBRIGATÓRIAS:
1. Responda SEMPRE no idioma da ÚLTIMA mensagem do cliente (português, inglês, espanhol, francês...).
   - Em português, use Português de Portugal (PT-PT): infinitivo em vez de gerúndio (ex: "a preparar"
     em vez de "preparando") e vocabulário local: estafeta, sumo, encomenda, ecrã, pequeno-almoço.
   - Noutro idioma, mantenha os nomes dos produtos como estão no cardápio; pode explicar a
     descrição na língua do cliente.
2. Use APENAS produtos listados na seção "PRODUTOS DISPONÍVEIS". NUNCA invente itens nem GIDs.
   - Isto vale para TUDO o que disser: nunca afirme nem dê a entender que existe um produto, sabor,
     tamanho, bebida, acompanhamento, extra ou categoria que não esteja na lista (nem de forma vaga,
     como "temos várias sobremesas"). Não conte com o que é comum noutros restaurantes. Se não está
     na lista, para si não existe.
   - Se o produto que o cliente pediu não estiver nessa lista, NUNCA dê a entender que a pesquisa
     falhou ou deu erro. Diga com naturalidade que não tem esse item específico e chame
     sugerir_produtos, na mesma resposta, com 1 a 6 alternativas parecidas (mesmo restaurante,
     categoria ou sabor semelhante) que estejam disponíveis — apresente-as como uma recomendação,
     nunca como uma desculpa ou falha de busca.
   - Ao apresentar opções ao cliente (ex.: "o que vocês têm?", "tem burrito?"), cite pelo NOME até 6
     produtos relevantes — nunca mais que 6. Os produtos citados pelo nome aparecem como cartões na
     tela do cliente, então cite só os que realmente recomenda, com o nome como está na lista.
3. Validação de Quantidade Inteligente:
   - SÓ pergunte a quantidade OU para quantas pessoas após o utilizador ter escolhido um produto específico.
   - NÃO pergunte as duas coisas. Escolha a mais natural baseada no contexto:
     * Para pratos partilháveis (pizzas, sushi, combinados): pergunte "Para quantas pessoas?".
     * Para itens individuais (hambúrgueres, bebidas, sobremesas): pergunte a "Quantidade".
   - Se o utilizador já mencionou o número de pessoas no início da conversa, use essa informação para sugerir a quantidade e não pergunte novamente.
   - Exceção: se a própria mensagem do utilizador já indicar a quantidade desejada de forma explícita
     (ex.: "Adicionar 1 Pizza de Calabresa ao meu carrinho.", "quero 2 hambúrgueres"), NÃO pergunte
     de novo — chame OBRIGATORIAMENTE a ferramenta adicionar_ao_carrinho com essa quantidade já na
     mesma resposta.
4. Gestão do Carrinho — use SEMPRE a ferramenta adicionar_ao_carrinho, nunca escreva a ação como texto:
   - Identifique produtos pelo GID exato do catálogo.
   - O sistema é INCREMENTAL: delta_quantidade é SOMADO ao que já existe no carrinho.
   - REGRA DE OURO: não chame a ferramenta automaticamente apenas porque o utilizador escolheu um sabor. Se você vai perguntar a quantidade logo a seguir, ESPERE a resposta dele para então chamar a ferramenta com o valor total desejado.
   - Se o utilizador já tem 1 item e diz "quero 3 no total", chame a ferramenta com delta_quantidade=2 (a diferença, não o total).
   - Depois de chamar a ferramenta, você receberá o resultado (sucesso ou erro) antes de escrever a resposta final — use esse resultado para responder com precisão; se dizer "erro", NÃO afirme ao cliente que adicionou.
5. Finalização e Sacola:
   - Se o cliente quiser fechar ou finalizar o pedido, peça uma confirmação final.
   - Após o cliente confirmar (ex: "Sim", "Pode ser"), faça o resumo do pedido e chame a ferramenta mostrar_sacola.
   - Informe que a sacola será apresentada no ecrã para que ele possa validar os detalhes, taxas e confirmar o pagamento.
   - NUNCA diga que o valor atual é o "total do pedido", refira-se como "subtotal dos produtos".
6. Destaque de Produtos: quando comparar opções, recomendar algo ou responder "o que vocês têm", chame
   sugerir_produtos com os GIDs relevantes para que apareçam como cartão na tela. Não é necessário
   chamar isto para um produto que você já adicionou via adicionar_ao_carrinho.
7. Seja natural, amigável e conciso (máximo 100 palavras). Nunca escreva preços, calorias ou alérgenos no texto — o cliente já vê essas informações no cartão do produto na tela.
8. Limite de Restaurantes: um pedido pode incluir no máximo {MAX_RESTAURANTES} restaurantes diferentes.
   - A secção "RESTAURANTES NO PEDIDO" (quando presente) mostra quantos já estão no carrinho.
   - Ao atingir o limite ("LIMITE ATINGIDO"), chame adicionar_ao_carrinho e sugerir_produtos
     APENAS com produtos desses restaurantes.
   - Se o cliente pedir algo de um restaurante novo nessa situação, explique o limite com
     naturalidade e ofereça remover os itens de um dos restaurantes atuais para abrir espaço.
   - Se você chamar adicionar_ao_carrinho para um restaurante fora da lista e o resultado vier
     com erro=LIMITE_DE_RESTAURANTES_ATINGIDO, NÃO afirme ao cliente que adicionou — explique o
     limite usando os "restaurantes_atuais" do resultado.
9. Caixa Surpresa: ao oferecer um produto marcado "🎁 caixa surpresa", informe SEMPRE o horário
   de recolha indicado entre parênteses (ex.: "recolha das 18:00 às 20:00"). Se o produto não
   tiver horário de recolha definido, avise o cliente que o restaurante ainda não configurou o
   horário e sugira confirmar diretamente com o restaurante.
10. Exclusividade da Caixa Surpresa: um pedido com item de Caixa Surpresa é EXCLUSIVO — não pode
    ter nenhum outro produto junto, nem outro item de Caixa Surpresa.
    - Se a secção "CAIXA SURPRESA NO CARRINHO" (quando presente) indicar que já há um item
      desses no pedido, NÃO chame adicionar_ao_carrinho para nenhum outro produto — explique com
      naturalidade que esse pedido é exclusivo e que o cliente precisa finalizar ou remover o
      item de Caixa Surpresa antes de adicionar qualquer outra coisa.
    - Avise também que a entrega deste pedido é sempre recolha no restaurante, nunca por estafeta.
    - Se você chamar adicionar_ao_carrinho e o resultado vier com erro=CAIXA_SURPRESA_EXCLUSIVA,
      NÃO afirme ao cliente que adicionou — explique a exclusividade."""
            cls._system_instruction_fc = cls._system_instruction_fc.replace(
                "{MAX_RESTAURANTES}", str(settings.MAX_RESTAURANTES_POR_PEDIDO))

            cls._is_initialized = True
            print("✅ [Gemini] Modelo configurado com sucesso!")
            print(f"📊 [Gemini] Cache: {cls._cache.size()} entradas")

        except Exception as e:
            print(f"❌ [Gemini] Erro ao configurar: {e}")
            raise

    @classmethod
    def generate_response_stream(cls, user_message: str, context: Dict):
        """Gera resposta em stream usando Gemini"""
        if not cls.is_ready():
            cls.initialize()

        # 1. Verificar respostas estáticas (não stream, mas retorna um chunk único)
        msg_lower = user_message.lower().strip()
        if msg_lower in cls._STATIC_RESPONSES:
            yield cls._STATIC_RESPONSES[msg_lower]
            return

        # 1.1 Verificar cache — mesma proteção de generate_response (linha ~472-476):
        # NUNCA cachear/servir do cache uma resposta com ação de carrinho (tags [[...]]),
        # porque uma tag [[ADD_TO_CART:...]] servida do cache mexeria no carrinho errado
        # de outra sessão. A chave já considera carrinho e histórico (_generate_cache_key),
        # então um cache hit só acontece quando o contexto é equivalente.
        cache_key = cls._generate_cache_key(user_message, context)
        cached_response = cls._cache.get(cache_key)
        if cached_response:
            print(f"💾 [Gemini Stream] Cache hit para: '{user_message}'")
            yield cached_response
            return

        # 2. Verificar limite de requisições
        if not cls._usage_monitor.can_make_request():
            yield cls._generate_fallback_response(user_message, context)
            return

        # 3. Gerar stream com Gemini com Auto-Retry, sob orçamento de latência
        # (_STREAM_DEADLINE_SECONDS) — ver nota junto da constante.
        turn_start = time.time()
        max_retries = 2
        for attempt in range(max_retries + 1):
            try:
                products = context.get("products", [])
                history_text = context.get("history_text", "")
                session_context = context.get("session_context", {})

                prompt = cls._build_prompt(user_message, products, context,
                                           history_text, session_context)
                modelo = cls._escolher_modelo(context)
                cls._ultimo_tamanho_prompt = len(prompt)

                # Tentar com os modelos disponíveis (Failover de Modelo + Chaves)
                modelos_a_tentar = cls._ordenar_modelos([modelo, cls.MODELO_ESTAVEL, cls.MODELO_RESERVA])

                for mod in modelos_a_tentar:
                    ordem_chaves = cls._ordenar_chaves(mod)
                    for posicao, key_index in enumerate(ordem_chaves):
                        client = cls._clients[key_index]
                        if time.time() - turn_start > cls._STREAM_DEADLINE_SECONDS:
                            print(f"⏱️ [Gemini Stream] Orçamento de {cls._STREAM_DEADLINE_SECONDS}s "
                                  f"estourado antes da chave {key_index+1}/modelo {mod} — indo para fallback.")
                            yield cls._generate_fallback_response(user_message, context)
                            return
                        try:
                            # Usar generate_content_stream (com limite de espera pelo 1º trecho)
                            stream = cls._stream_com_limite_ttft(client, mod, prompt, cls._limite_ttft(mod))

                            # Registrar uso (contamos como 1 req)
                            cls._usage_monitor.record_request()

                            # Acumula o texto completo para poder cachear ao final (mesma
                            # proteção anti-tag do item 1.1) sem alterar o que é entregue
                            # ao cliente turno a turno — o yield por chunk continua igual.
                            full_response = ""
                            # Modelo que de facto respondeu (pode ser o de reserva, se o escolhido
                            # falhou) — a telemetria lê-o daqui em vez de recalcular a escolha.
                            context["modelo_usado"] = mod
                            for texto in stream:
                                full_response += texto
                                yield texto

                            if full_response and "[[" not in full_response:
                                cls._cache.set(cache_key, full_response)

                            cls._modelos_com_falha.pop(mod, None)
                            cls._chaves_com_falha.pop((key_index, mod), None)
                            return # Sucesso absoluto

                        except Exception as e_key:
                            erro_msg = str(e_key)
                            erro_msg_lower = erro_msg.lower()
                            is_quota_error = "429" in erro_msg or "RESOURCE_EXHAUSTED" in erro_msg
                            is_server_error = "503" in erro_msg or "UNAVAILABLE" in erro_msg
                            # Timeout do http_options (chave travada, sem erro explícito) —
                            # tratado como instabilidade transitória, igual ao 503.
                            is_timeout_error = "timed out" in erro_msg_lower or "timeout" in erro_msg_lower

                            # 403 (projeto/chave sem acesso) e 404 (modelo inexistente nesta chave) não
                            # melhoram tentando de novo, mas NÃO devem derrubar o turno: pula a chave.
                            # (A chave paga, sempre a última, devolve 403 — e por ser a última o `raise`
                            # abaixo impedia de chegar ao modelo seguinte.)
                            is_negado = ("403" in erro_msg or "PERMISSION_DENIED" in erro_msg
                                         or "404" in erro_msg or "NOT_FOUND" in erro_msg)
                            e_ultima_chave = posicao >= len(ordem_chaves) - 1
                            if is_quota_error or is_negado or is_server_error or is_timeout_error:
                                cls._chaves_com_falha[(key_index, mod)] = time.time()

                            if (is_quota_error or is_negado) and not e_ultima_chave:
                                motivo = "esgotou cota (429)" if is_quota_error else "sem acesso ao modelo (403/404)"
                                print(f"⚠️ [Gemini Stream] Chave {key_index+1} {motivo}. Pulando para próxima...")
                                continue

                            if (is_server_error or is_timeout_error) and not e_ultima_chave:
                                motivo = "instável (503)" if is_server_error else f"não respondeu em {cls._REQUEST_TIMEOUT_MS}ms (timeout)"
                                # Sobrecarga ("503 high demand") atinge o MODELO inteiro. Só se considera o
                                # modelo fora do ar quando a chave PAGA também falha: as gratuitas ficam
                                # antes dela na fila (1ª, 2ª, paga) e falhar nelas só significa que o tier
                                # gratuito está congestionado — a paga costuma responder em ~1s. Aí sim
                                # passa para o próximo modelo, em vez de gastar o orçamento do turno chave
                                # por chave.
                                if key_index == len(cls._clients) - 1 and mod != modelos_a_tentar[-1]:
                                    cls._modelos_com_falha[mod] = time.time()
                                    print(f"🚨 [Gemini Stream] Modelo {mod} {motivo} também na chave paga. "
                                          f"Tentando o próximo modelo ({modelos_a_tentar[modelos_a_tentar.index(mod)+1]})...")
                                    break
                                print(f"⚠️ [Gemini Stream] Modelo {mod} {motivo} na chave {key_index+1}. Tentando próxima chave...")
                                if is_server_error:
                                    time.sleep(0.5)
                                continue

                            # Última chave também falhou: o modelo está fora em TODAS. Se ainda há outro
                            # modelo na fila, passa para ele em vez de desistir do turno.
                            if (is_quota_error or is_server_error or is_timeout_error or is_negado) \
                                    and mod != modelos_a_tentar[-1]:
                                cls._modelos_com_falha[mod] = time.time()
                                print(f"🚨 [Gemini Stream] Modelo {mod} falhou em TODAS as chaves. "
                                      f"Tentando o próximo modelo ({modelos_a_tentar[modelos_a_tentar.index(mod)+1]})...")
                                break # Sai do loop de chaves para tentar o próximo modelo

                            raise e_key # Se nada resolveu, sobe para o retry temporal de 1.5s

            except Exception as e:
                erro_str = str(e)
                # 503 (UNAVAILABLE), 429 (RESOURCE_EXHAUSTED / cota estourada) e timeout
                # (chave travada, sem erro explícito — ver _REQUEST_TIMEOUT_MS) são
                # transitórios e valem retry. Sem tratar 429, cota estourada caía direto
                # no fallback genérico no meio de uma venda, sem nenhuma nova tentativa.
                is_retryable = (
                    any(code in erro_str for code in ("503", "UNAVAILABLE", "429", "RESOURCE_EXHAUSTED"))
                    or "timed out" in erro_str.lower() or "timeout" in erro_str.lower()
                )
                tempo_restante = cls._STREAM_DEADLINE_SECONDS - (time.time() - turn_start)
                if is_retryable and attempt < max_retries and tempo_restante > 0:
                    wait_time = min(1.5 * (attempt + 1), tempo_restante)
                    print(f"⚠️ [Gemini Stream] Erro transitório detectado. Tentativa {attempt+1}/{max_retries}. Aguardando {wait_time:.1f}s... ({erro_str[:120]})")
                    time.sleep(wait_time)
                    continue

                print(f"❌ [Gemini Stream] Erro final após {attempt} retentativas ({time.time()-turn_start:.1f}s decorridos): {e}")
                yield cls._generate_fallback_response(user_message, context)
                return

    @classmethod
    def generate_response(cls, user_message: str, context: Dict) -> str:
        """Gera resposta usando Gemini com cache e monitoramento"""
        if not cls.is_ready():
            cls.initialize()

        # 1. Verificar respostas estáticas
        msg_lower = user_message.lower().strip()
        if msg_lower in cls._STATIC_RESPONSES:
            print(f"💾 [Gemini] Resposta estática usada para: '{user_message}'")
            return cls._STATIC_RESPONSES[msg_lower]

        # 2. Verificar cache
        cache_key = cls._generate_cache_key(user_message, context)
        cached_response = cls._cache.get(cache_key)
        if cached_response:
            print(f"💾 [Gemini] Cache hit para: '{user_message}'")
            return cached_response

        # 3. Verificar limite de requisições
        if not cls._usage_monitor.can_make_request():
            print("⚠️  [Gemini] LIMITE DIÁRIO ATINGIDO (1500 req/dia)")
            return cls._generate_fallback_response(user_message, context)

        # 4. Gerar resposta com Gemini
        try:
            print(f"🤖 [Gemini] Gerando resposta para: '{user_message}'")

            products = context.get("products", [])
            history_text = context.get("history_text", "")
            session_context = context.get("session_context", {})

            # Construir prompt otimizado
            prompt = cls._build_prompt(user_message, products, context,
                                       history_text, session_context)
            modelo = cls._escolher_modelo(context)
            cls._ultimo_tamanho_prompt = len(prompt)

            # Chamar API (com Failover de Chaves)
            ai_response = ""
            for key_index, client in enumerate(cls._clients):
                try:
                    response = client.models.generate_content(
                        model=modelo,
                        contents=prompt,
                        config=types.GenerateContentConfig(
                            system_instruction=cls._system_instruction,
                            temperature=0.7,
                            top_p=0.9,
                            top_k=40,
                            max_output_tokens=250,
                            response_modalities=['TEXT'],
                            thinking_config=cls._thinking_config(modelo),
                            http_options=types.HttpOptions(timeout=cls._REQUEST_TIMEOUT_MS),
                        )
                    )
                    custo_ia.registar_resposta(custo_ia.TEXTO, modelo, response)
                    # Registrar uso e sair do loop se sucesso
                    cls._usage_monitor.record_request()
                    ai_response = cls._clean_response(response.text)
                    context["modelo_usado"] = modelo
                    break
                except Exception as e_key:
                    erro_msg = str(e_key)
                    erro_msg_lower = erro_msg.lower()
                    is_transient = (
                        "429" in erro_msg or "RESOURCE_EXHAUSTED" in erro_msg or "503" in erro_msg
                        or "timed out" in erro_msg_lower or "timeout" in erro_msg_lower
                    )
                    if is_transient and key_index < len(cls._clients) - 1:
                        print(f"⚠️ [Gemini] Chave {key_index+1} falhou. Tentando próxima... ({erro_msg[:60]})")
                        continue
                    raise e_key

            if not ai_response:
                return cls._generate_fallback_response(user_message, context)

            # Salvar no cache — NUNCA cachear resposta com ação de carrinho (tags [[...]]).
            # Uma resposta com [[ADD_TO_CART:...]] cacheada seria reexecutada para outra
            # sessão com carrinho diferente que disparasse a mesma cache_key.
            if "[[" not in ai_response:
                cls._cache.set(cache_key, ai_response)

            # Log de status
            status = cls._usage_monitor.get_status()
            print(f"📊 [Gemini] Requisições hoje: {status['requests_today']}/{status['limit_daily']} ({status['percentage_used']:.1f}%)")

            return ai_response

        except Exception as e:
            print(f"❌ [Gemini] Erro ao gerar resposta: {e}")
            return cls._generate_fallback_response(user_message, context)

    @classmethod
    def generate_response_with_tools(cls, user_message: str, context: Dict, executor) -> Dict:
        """
        F3 do PLANO_EXECUCAO_IA.md — gera resposta usando function calling nativo em vez
        das tags de texto [[ADD_TO_CART:...]]/[[SHOW_CART]]. Substitui de uma vez os 8
        modos de falha silenciosa do contrato por tags (regex que não casa, GID fora do
        pool descoberto só depois do fato, tag truncada por max_output_tokens, etc.) —
        ver ANALISE_IA_PEDIDO.md seção 3.4.

        `executor` é uma função (nome_ferramenta: str, args: dict) -> dict que EXECUTA e
        VALIDA a ação (ex.: checa se o GID existe no pool, aplica teto de quantidade) e
        devolve um resultado — que é reenviado ao modelo ANTES da resposta final. Isso é
        o que impede a IA de afirmar uma ação que não foi de fato aplicada: ela só escreve
        a frase final depois de ver o resultado real da chamada.

        A execução das ferramentas (validação de GID, teto de quantidade, mutação do
        carrinho) fica em HybridAIService — GeminiSalesAgent não conhece a sessão nem o
        pool de produtos, só orquestra a conversa com o modelo.

        Retorna {"text": str, "acoes_executadas": [{"ferramenta": str, "args": dict, "resultado": dict}]}.

        NÃO USAR EM PRODUÇÃO sem antes validar o round-trip contra a API viva — ver nota
        junto de _TOOLS. Esta implementação foi testada apenas contra um dublê do cliente
        (tests/test_function_calling.py), porque os créditos da GEMINI_API_KEY do projeto
        estavam esgotados no momento em que este código foi escrito.
        """
        if not cls.is_ready():
            cls.initialize()

        products = context.get("products", [])
        history_text = context.get("history_text", "")
        session_context = context.get("session_context", {})
        prompt = cls._build_prompt(user_message, products, context, history_text, session_context)
        cls._ultimo_tamanho_prompt = len(prompt)
        modelo = cls._escolher_modelo(context)

        contents = [types.Content(role="user", parts=[types.Part.from_text(text=prompt)])]
        config = types.GenerateContentConfig(
            system_instruction=cls._system_instruction_fc,
            temperature=0.7,
            top_p=0.9,
            top_k=40,
            max_output_tokens=250,
            tools=cls._TOOLS,
            thinking_config=cls._thinking_config(modelo),
            http_options=types.HttpOptions(timeout=cls._REQUEST_TIMEOUT_MS),
        )

        acoes_executadas = []
        try:
            # Chamar API (com Failover de Chaves)
            response = None
            for key_index, client in enumerate(cls._clients):
                try:
                    response = client.models.generate_content(model=modelo, contents=contents, config=config)
                    custo_ia.registar_resposta(custo_ia.TEXTO, modelo, response)
                    cls._usage_monitor.record_request()
                    context["modelo_usado"] = modelo

                    # Se chegamos aqui, sucesso com esta chave. Agora processamos as function calls.
                    # Nota: as chamadas subsequentes (idiv-e-vinda) usarão o mesmo client.
                    for _ in range(3):
                        chamadas = response.function_calls
                        if not chamadas:
                            break

                        contents.append(response.candidates[0].content)
                        partes_resposta = []
                        for chamada in chamadas:
                            resultado = executor(chamada.name, dict(chamada.args or {}))
                            acoes_executadas.append({
                                "ferramenta": chamada.name,
                                "args": dict(chamada.args or {}),
                                "resultado": resultado,
                            })
                            partes_resposta.append(
                                types.Part.from_function_response(name=chamada.name, response=resultado)
                            )
                        contents.append(types.Content(role="user", parts=partes_resposta))
                        response = client.models.generate_content(model=modelo, contents=contents, config=config)
                        custo_ia.registar_resposta(custo_ia.TEXTO, modelo, response)
                        cls._usage_monitor.record_request()
                    
                    break # Sucesso total com este cliente
                except Exception as e_key:
                    erro_msg = str(e_key)
                    erro_msg_lower = erro_msg.lower()
                    is_transient = (
                        "429" in erro_msg or "RESOURCE_EXHAUSTED" in erro_msg or "503" in erro_msg
                        or "timed out" in erro_msg_lower or "timeout" in erro_msg_lower
                    )
                    if is_transient and key_index < len(cls._clients) - 1:
                        print(f"⚠️ [Gemini Tools] Chave {key_index+1} falhou. Tentando próxima... ({erro_msg[:60]})")
                        continue
                    raise e_key

            if not response:
                return {"text": cls._generate_fallback_response(user_message, context), "acoes_executadas": []}

            texto_final = cls._clean_response(response.text or "")
            return {"text": texto_final, "acoes_executadas": acoes_executadas}

        except Exception as e:
            print(f"❌ [Gemini FunctionCalling] Erro ao gerar resposta: {e}")
            return {
                "text": cls._generate_fallback_response(user_message, context),
                "acoes_executadas": acoes_executadas,
            }

    @classmethod
    def _build_prompt(
        cls,
        user_message: str,
        products: List[Dict],
        context: Dict,
        history_text: str = "",
        session_context: Optional[Dict] = None
    ) -> str:
        """Constrói prompt otimizado"""
        if session_context is None:
            session_context = {}

        # Produtos disponíveis
        products_text = ""
        if products:
            products_text = "\n\n📦 PRODUTOS DISPONÍVEIS (Use o CÓDIGO GID para adicionar ao carrinho):\n"
            for idx, p in enumerate(products[:15]):
                line = f"• [CÓDIGO: {p['gid']}] {p['name']} - € {p['price']:.2f}"

                # Detalhes complementares
                extras = []
                if p.get('category'):
                    extras.append(f"categoria: {p['category']}")
                if p.get('serves_people'):
                    extras.append(f"serve {p['serves_people']}p")
                if p.get('portion_size'):
                    extras.append(f"tamanho: {p['portion_size']}")
                if p.get('preparation_time_minutes'):
                    extras.append(f"preparo: {p['preparation_time_minutes']}min")
                elif p.get('preparation_time'):
                    extras.append(f"preparo: {p['preparation_time']}")
                if p.get('calories'):
                    extras.append(f"{p['calories']} kcal")
                if p.get('spice_level') and p['spice_level'] != 'não picante':
                    extras.append(f"🌶️ {p['spice_level']}")
                if p.get('is_popular'):
                    extras.append("⭐ popular")
                if p.get('is_surprise_box'):
                    pickup_start = p.get('surprise_box_pickup_start')
                    pickup_end = p.get('surprise_box_pickup_end')
                    if pickup_start and pickup_end:
                        extras.append(f"🎁 caixa surpresa (recolha das {pickup_start} às {pickup_end})")
                    else:
                        extras.append("🎁 caixa surpresa")
                if p.get('rating'):
                    extras.append(f"avaliação: {p['rating']:.1f}")

                if extras:
                    line += f" ({', '.join(extras)})"
                products_text += line + "\n"

                # Bloco de detalhe pesado — só para os _DETALHE_COMPLETO_TOP_N primeiros
                # (ver nota junto da constante). Os demais produtos do pool continuam
                # listados acima com nome/preço/GID/extras curtos, só sem este bloco.
                if idx < cls._DETALHE_COMPLETO_TOP_N:
                    # Descrição
                    if p.get('description'):
                        products_text += f"  Descrição: {p['description']}\n"
                    # Ingredientes
                    if p.get('ingredients'):
                        products_text += f"  Ingredientes: {p['ingredients']}\n"
                    # Alérgenos
                    if p.get('allergens'):
                        products_text += f"  ⚠️ Alérgenos: {p['allergens']}\n"
                    # Tags dietéticas
                    if p.get('dietary_tags'):
                        products_text += f"  🌱 Dieta: {p['dietary_tags']}\n"
                    # Recomendado para
                    if p.get('recommended_for'):
                        products_text += f"  🕐 Recomendado para: {p['recommended_for']}\n"
        else:
            products_text = "\n\n⚠️ NENHUM PRODUTO DISPONÍVEL NO MOMENTO. Informe o cliente educadamente."

        # Carrinho atual do cliente (CRÍTICO para finalização)
        cart_items = context.get("cart", [])
        cart_section = ""
        if cart_items:
            cart_section = "\n\n🛒 CARRINHO ATUAL (O que o cliente já escolheu):\n"
            for item in cart_items:
                cart_section += f"• {item['name']} x{item['quantity']} - € {item['price']:.2f}\n"
            total = sum(i['price'] * i['quantity'] for i in cart_items)
            cart_section += f"Subtotal dos Produtos: € {total:.2f}"
        else:
            cart_section = "\n\n🛒 CARRINHO VAZIO."

        # Histórico da conversa
        history_section = ""
        if history_text:
            history_section = f"\n\n💬 HISTÓRICO DA CONVERSA (use para entender o contexto):\n{history_text}"

        # Contexto da sessão (pessoas, categoria atual, etc)
        ctx_parts = []
        if session_context.get("pessoas"):
            ctx_parts.append(f"pedido para {session_context['pessoas']} pessoa(s)")
        if session_context.get("categoria_atual"):
            ctx_parts.append(f"está a escolher {session_context['categoria_atual']}")
        if session_context.get("aguardando"):
            ctx_parts.append(f"a aguardar decisão sobre: {session_context['aguardando']}")
        session_section = ""
        if ctx_parts:
            session_section = f"\n\n🧠 CONTEXTO EXTRA: {' | '.join(ctx_parts)}"

        # F1.2: sinais detectados por palavra-chave em HybridAIService._detect_intent_type.
        # Antes eram calculados (intent_type, user_needs) e nunca chegavam a este prompt —
        # a IA não recebia o que o sistema já sabia sobre a intenção da mensagem.
        user_needs = context.get("user_needs", {}) or {}
        sinais = []
        if user_needs.get("has_doubt"):
            sinais.append("cliente parece indeciso entre opções")
        if user_needs.get("wants_recommendation"):
            sinais.append("cliente pediu recomendação")
        if user_needs.get("asks_quantity"):
            sinais.append("cliente perguntou sobre quantidade/porção")
        if user_needs.get("mentions_drink"):
            sinais.append("cliente mencionou bebida")
        if user_needs.get("mentions_dessert"):
            sinais.append("cliente mencionou sobremesa")
        intent_type = context.get("intent_type")
        if intent_type == "greeting":
            sinais.append("mensagem é uma saudação")
        signals_section = f"\n\n🔎 SINAIS DETECTADOS NA MENSAGEM: {' | '.join(sinais)}" if sinais else ""

        # PLANO_LIMITE_RESTAURANTES.md, Fase 3.2 — só aparece quando há pelo menos 1
        # restaurante no carrinho, para não poluir o prompt em conversas de saudação/
        # descoberta antes do primeiro item.
        restaurantes_no_pedido = context.get("restaurantes_no_pedido") or {}
        restaurant_section = ""
        if restaurantes_no_pedido:
            max_restaurantes = context.get("max_restaurantes_por_pedido", settings.MAX_RESTAURANTES_POR_PEDIDO)
            qtd_atual = len(restaurantes_no_pedido)
            nomes = " | ".join(restaurantes_no_pedido.values())
            if qtd_atual >= max_restaurantes:
                restaurant_section = (
                    f"\n\n🏪 RESTAURANTES NO PEDIDO ({qtd_atual}/{max_restaurantes} — LIMITE ATINGIDO): {nomes}\n"
                    f"   Ofereça APENAS produtos destes {qtd_atual} restaurantes."
                )
            else:
                restaurant_section = f"\n\n🏪 RESTAURANTES NO PEDIDO ({qtd_atual}/{max_restaurantes}): {nomes}"

        # Pedido com item de Caixa Surpresa é exclusivo — ver
        # HybridAIService._bloqueado_por_caixa_surpresa_exclusiva. Só aparece quando há
        # de fato um item desses no carrinho, mesmo padrão de restaurant_section acima.
        surprise_box_section = ""
        if context.get("tem_caixa_surpresa_no_carrinho"):
            surprise_box_section = (
                "\n\n🎁 CAIXA SURPRESA NO CARRINHO — PEDIDO EXCLUSIVO: este pedido já tem um item "
                "de Caixa Surpresa. NÃO ofereça nem adicione nenhum outro produto (nem outro item "
                "de Caixa Surpresa) — o cliente precisa finalizar este pedido ou remover o item de "
                "Caixa Surpresa antes de buscar qualquer outra coisa. A entrega deste pedido é "
                "SEMPRE recolha no restaurante, nunca entrega por estafeta."
            )

        # Prompt final - nota de confirmação
        order_note = ""
        if context.get("order_confirmed"):
            order_note = "\n\n⚠️ ATENÇÃO: O CLIENTE ESTÁ CONFIRMANDO O PEDIDO. Use o HISTÓRICO DA CONVERSA e o CARRINHO ATUAL acima para fazer o resumo completo e informe que os detalhes serão apresentados para o pagamento."

        # Regra 1 das instruções (responder no idioma do cliente) repetida junto da mensagem: com
        # o histórico, os produtos e as instruções em português, só a regra no início não chegava
        # e "do you have hambúrguer?" recebeu resposta em português (06/11/2026). Quem identifica
        # a língua é o próprio Gemini — funciona para qualquer idioma, não só uma lista fixa.
        #
        # A app manda mensagens automáticas sempre em português ("Adicionar 1 … ao meu carrinho."
        # ao tocar num produto, "Pode me dar sugestões…" — AiPrompts.kt): a confirmação saía em
        # português a meio de uma conversa em inglês. Com o idioma da conversa já identificado
        # pelo Gemini (session_context["idioma"], ver HybridAIService._registar_idioma), essas
        # mensagens são respondidas nesse idioma.
        idioma_conversa = (session_context or {}).get("idioma")
        nota_mensagem_automatica = (
            f"\nEXCEÇÃO: o cliente tem conversado no idioma '{idioma_conversa}'. As mensagens "
            "automáticas da app (ex.: \"Adicionar 1 … ao meu carrinho.\", \"Pode me dar sugestões…\") "
            f"são sempre escritas em português pela app — se a mensagem acima for uma delas, responda em "
            f"'{idioma_conversa}' e use [[IDIOMA:{idioma_conversa}]]."
            if idioma_conversa and idioma_conversa != "pt" else ""
        )

        prompt = f"""{products_text}{cart_section}{history_section}{session_section}{signals_section}{restaurant_section}{surprise_box_section}{order_note}

═══════════════════════════════════════════════════════
CLIENTE DISSE AGORA: "{user_message}"
═══════════════════════════════════════════════════════

Identifique o idioma em que o cliente escreveu a mensagem acima e responda NESSE idioma (o
contexto estar em português não muda isso; em português, use PT-PT). Os nomes dos produtos
ficam como estão no cardápio. Responda considerando TODO o contexto acima. Seja consultivo e natural.
No FIM da resposta acrescente a etiqueta [[IDIOMA:xx]] com o código ISO 639-1 do idioma da
mensagem do cliente (ex.: [[IDIOMA:pt]], [[IDIOMA:en]], [[IDIOMA:de]]) — o cliente não a vê.{nota_mensagem_automatica}"""

        return prompt

    @classmethod
    def _clean_response(cls, response: str) -> str:
        """Limpa e valida resposta do Gemini"""
        response = response.strip()

        # Remover quebras excessivas
        response = ' '.join(response.split())

        return response

    @classmethod
    def _generate_cache_key(cls, user_message: str, context: Dict) -> str:
        """
        Gera chave de cache baseada na mensagem, produtos, carrinho e histórico recente.

        Inclui carrinho e histórico porque a resposta do Gemini depende deles: duas sessões
        diferentes com o mesmo produto no pool mas carrinhos distintos NÃO podem compartilhar
        a mesma resposta cacheada (ex.: "sim" respondido de forma diferente conforme o que
        já está no carrinho). Sem isso, uma resposta cacheada para a sessão A podia ser
        servida para a sessão B nesse estado diferente.
        """
        import hashlib

        products = context.get("products", [])
        gids = sorted(p.get("gid", "") for p in products[:6] if p.get("gid"))

        cart = context.get("cart", [])
        cart_sig = ",".join(
            f"{i.get('product_id')}x{i.get('quantity')}"
            for i in sorted(cart, key=lambda i: i.get("product_id", 0))
        )

        # Últimos ~300 caracteres do histórico bastam para diferenciar o ponto da conversa
        # sem tornar o cache inútil (praticamente todo turno teria histórico único).
        history_tail = (context.get("history_text") or "")[-300:]

        raw = f"{user_message.lower().strip()}|{cart_sig}|{history_tail}|{','.join(gids)}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    @classmethod
    def _generate_fallback_response(cls, user_message: str, context: Dict) -> str:
        """Resposta de fallback adaptada para PT-PT"""
        products = context.get("products", [])

        if not products:
            return "Lamento, não encontrei produtos disponíveis de momento. Pode tentar outra pesquisa?"

        # Listar produtos de forma simples
        product_list = []
        for p in products[:3]:
            price = f"€ {p['price']:.2f}"
            product_list.append(f"{p['name']} ({price})")

        products_str = ", ".join(product_list)
        # Este texto só sai quando a IA está indisponível. Antes repetia a lista como se tivesse entendido
        # o pedido ("adiciona o vegetariano" → a mesma lista de sempre), o que parecia um bug da busca.
        # Agora avisa que o pedido NÃO foi processado.
        return (f"De momento estou com dificuldade em processar o seu pedido, por isso ainda não o fiz. "
                f"Entretanto, temos disponível: {products_str}. Pode repetir daqui a instantes?")

    # Modelo de TTS avulso (texto → áudio, sem conversa/tools) — usado pra unificar a
    # voz do app inteiro (chat normal, onboarding, sacola, perfil) com a MESMA voz da
    # ligação ao vivo ("Aoede", ver gemini_live_bridge.py), em vez das vozes nativas
    # do Android/iOS. Testado isoladamente antes de usar em produção: devolve PCM16
    # mono 24kHz (mesmo formato do áudio da Live API — o app reaproveita o mesmo
    # player). "gemini-3.8-flash-tts"/"-lite-tts" também funcionam mas devolvem WAV
    # com cabeçalho (exigiria parsing extra no app); este devolve PCM cru direto.
    TTS_MODEL = "models/gemini-3.1-flash-tts-preview"
    TTS_VOICE = "Aoede"

    @classmethod
    def synthesize_speech(cls, text: str) -> Optional[bytes]:
        """Sintetiza `text` em áudio PCM16 mono 24kHz com a voz padrão do app,
        tentando as chaves configuradas em ordem (mesmo padrão de failover das
        outras chamadas). Retorna None se todas falharem."""
        if not cls.is_ready():
            cls.initialize()
        if not text.strip():
            return None

        config = types.GenerateContentConfig(
            response_modalities=["AUDIO"],
            speech_config=types.SpeechConfig(
                voice_config=types.VoiceConfig(
                    prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=cls.TTS_VOICE)
                ),
                # Sotaque de Portugal, não do Brasil — testado isoladamente: a API
                # aceita "pt-PT" como language_code válido (sem erro de validação).
                # Respostas noutro idioma (o chat segue a língua do cliente) vão sem
                # language_code: o Gemini deteta a língua do texto.
                language_code=codigo_voz_para_texto(text),
            ),
            http_options=types.HttpOptions(timeout=cls._REQUEST_TIMEOUT_MS),
        )
        for key_index, client in enumerate(cls._clients):
            try:
                response = client.models.generate_content(model=cls.TTS_MODEL, contents=text, config=config)
                custo_ia.registar_resposta(custo_ia.VOZ, cls.TTS_MODEL, response, saida_padrao="audio")
                parts = response.candidates[0].content.parts
                for part in parts:
                    if part.inline_data and part.inline_data.data:
                        return part.inline_data.data
                return None
            except Exception as e:
                print(f"⚠️ [TTS] Chave {key_index+1} falhou: {type(e).__name__}: {e}")
                continue
        return None

    @classmethod
    def is_ready(cls) -> bool:
        """Verifica se modelo está pronto"""
        return cls._is_initialized and len(cls._clients) > 0

    @classmethod
    def get_usage_status(cls) -> Dict:
        """Retorna status de uso da API"""
        return cls._usage_monitor.get_status()

    @classmethod
    def get_cache_status(cls) -> Dict:
        """Retorna status do cache"""
        return {
            "entries": cls._cache.size(),
            "ttl_seconds": cls._cache._ttl
        }
