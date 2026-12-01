#!/usr/bin/env python3
"""
Monitor de precos: eBay "Hammond Collection" (Jurassic World, Mattel) -> Discord + site

O que faz:
  1. Autentica na eBay Browse API (OAuth client credentials).
  2. Busca anuncios ativos para a linha "Hammond Collection" da Mattel.
  3. Classifica cada anuncio por especie de dinossauro (Rex, Raptor, etc.),
     e separa lotes/leiloes/anuncios com mais de um bicho num tab proprio.
  4. Ordena cada grupo do menor pro maior preco.
  5. Descarta anuncios com preco muito acima da mediana (outliers).
  6. Salva tudo em data/listings.json (o site le esse arquivo).
  7. Compara com os anuncios ja notificados (seen_items.json) e manda os
     anuncios novos (e nao-outliers) para um webhook do Discord.

Variaveis de ambiente esperadas:
  EBAY_CLIENT_ID       - Client ID (App ID) do eBay Developer Program (Production)
  EBAY_CLIENT_SECRET   - Client Secret (Cert ID) do eBay Developer Program (Production)
  DISCORD_WEBHOOK_URL  - URL do webhook do canal do Discord (opcional: se nao
                          estiver definida, o script so atualiza o site e pula
                          o Discord)
"""

import base64
import json
import os
import re
import statistics
import sys
import time
from pathlib import Path

import requests

# ----------------------------------------------------------------------------
# Configuracao
# ----------------------------------------------------------------------------

# Buscas "estritas": a API do eBay so retorna item se TODAS as palavras da
# query aparecerem no titulo, entao qualquer resultado dessas aqui ja vem
# com "Hammond Collection" garantido no titulo.
STRICT_SEARCH_QUERIES = [
    "Jurassic World Hammond Collection",
    "Hammond Collection Jurassic Park",
    "Mattel Hammond Collection dinosaur",
    "Hammond Collection True FX",
]
# Buscas "amplas": pegam exclusivos que vendedores as vezes anunciam sem
# escrever "Hammond Collection" (ex.: o Buck da SDCC). Como essas buscas nao
# exigem a palavra "Hammond", elas tambem trazem lixo de OUTRAS linhas da
# Mattel que usam o mesmo nome de especie (Legacy, Camp Cretaceous, Dino
# Trackers, Dino Escape, pelucia, blind bag etc.). Por isso, um item que so
# aparece numa busca ampla (nunca numa estrita) precisa passar por um
# segundo filtro de confirmacao (ver BROAD_CONFIRM_PATTERN mais abaixo).
BROAD_SEARCH_QUERIES = [
    "Jurassic World Buck Convention Crasher",
    "Mattel Buck SDCC Jurassic",
    "Jurassic World Brachiosaurus Mattel",
    "Jurassic Park Brachiosaurus True FX",
    "Jurassic World Hammond Brachiosaurus",
    "Mattel Hammond Collection Brachiosaurus",
    # Buscas mais genericas adicionadas pra pegar anuncios que o vendedor
    # descreve so como "True FX" / "Mattel Creations" / so o nome do bicho,
    # sem escrever "Hammond Collection" no titulo. Como nao mencionam
    # "Hammond", o BROAD_CONFIRM_PATTERN abaixo e quem garante que so entra
    # o que realmente e da linha (filtra lixo de outras linhas da Mattel).
    "Jurassic Park True FX Mattel",
    "Jurassic World True FX dinosaur",
    "Mattel Creations Jurassic dinosaur",
    "Mattel Creations Jurassic Park",
    "Jurassic World Mattel dinosaur figure",
    "Jurassic Park Mattel dinosaur figure",
]
SEARCH_QUERIES = STRICT_SEARCH_QUERIES + BROAD_SEARCH_QUERIES

# Confirma que um item achado so por busca ampla e mesmo Hammond Collection
# (e nao Legacy, Camp Cretaceous, Dino Trackers, pelucia, Rebirth etc. que
# por acaso citam o mesmo nome de dinossauro/personagem).
BROAD_CONFIRM_PATTERN = re.compile(
    r"hammond\s*collection|true\s*fx|convention\s*crasher|mattel\s*creations",
    re.I,
)
MARKETPLACE_ID = "EBAY_US"
RESULTS_LIMIT = 1000         # teto de seguranca (nao mais um corte cedo da paginacao)
SORT = "newlyListed"
# CEP de destino usado pra pedir ao eBay o frete ja calculado (quando o
# vendedor usa frete "calculado", que depende de pra onde vai) em vez de
# deixar em branco. O eBay devolve o valor exato pra esse CEP direto na
# busca, sem precisar de outra chamada por item.
SHIP_TO_ZIP = "32824"
SHIP_TO_COUNTRY = "US"

OUTLIER_MULTIPLIER = 1.5
SEEN_TTL_DAYS = 45
# Se mais de X itens novos aparecerem numa unica execucao (ex.: primeira vez
# que uma busca nova entra no ar), manda 1 mensagem-resumo no Discord em vez
# de 1 mensagem por item, pra nao estourar o rate limit do webhook.
MAX_DISCORD_ALERTS_PER_RUN = 20

# Anuncios que vem de buscas mais largas podem trazer coisa de fora da linha
# Hammond Collection (ex.: "Amber Collection", "Legacy Collection"). Se o
# titulo bater num desses padroes E NAO mencionar "Hammond Collection" (ou
# so "Hammond" perto de "Collection"), o anuncio e descartado.
OTHER_LINE_PATTERN = re.compile(
    r"\bamber collection\b|\blegacy collection\b|\bworld tour\b|\bepic evolution\b|\bprotoceratops lockup\b"
    r"|\btopps\b|\bskybox\b|\btrading card\b|\bfunko\b|\bbitty pop\b|\bcard #",
    re.I,
)
HAMMOND_PATTERN = re.compile(r"hammond\s*collection", re.I)

# Usado pra separar a media de preco entre "novo" e "usado": qualquer
# variacao de condicao que contenha "new" (New, New with tags, New other,
# New with defects etc.) conta como novo; o resto (Used, Pre-owned, For
# parts, Open box, Seller refurbished etc.) conta como usado.
NEW_CONDITION_PATTERN = re.compile(r"new", re.I)

ROOT = Path(__file__).parent
STATE_FILE = ROOT / "seen_items.json"
DATA_FILE = ROOT / "data" / "listings.json"
PRICE_HISTORY_FILE = ROOT / "price_history.json"
PRICE_HISTORY_DAYS = 30

EBAY_OAUTH_URL = "https://api.ebay.com/identity/v1/oauth2/token"
EBAY_SEARCH_URL = "https://api.ebay.com/buy/browse/v1/item_summary/search"

# Figuras/tabs da Hammond Collection, do checklist do colecionador.
# A ORDEM IMPORTA: variantes nomeadas (Blue, Delta, Ghost, Buck...) sao
# checadas antes das especies genericas, senao "Velociraptor Blue" cairia
# na aba generica "Raptor" em vez da aba "Blue".
SPECIES = [
    # --- variantes/figuras nomeadas (checar primeiro) ---
    ("Buck (T-Rex Convention Crasher)", re.compile(r"convention crasher|\bbuck\b", re.I)),
    ("Comic-Style Velociraptor (SDCC)", re.compile(r"comic-?style|25th anniversary", re.I)),
    ("Jimmy Buffett ‘Bubbles Up’ (SDCC)", re.compile(r"jimmy buffe?tt?|bubbles up", re.I)),
    ("Release 'n Rampage (Ghost + Cage)", re.compile(r"release\s*n'?\s*rampage", re.I)),
    ("Ghost (Atrociraptor)", re.compile(r"\bghost\b|atrociraptor", re.I)),
    ("Blue", re.compile(r"\bblue\b", re.I)),
    ("Delta", re.compile(r"\bdelta\b", re.I)),
    ("Dolores (Aquilops)", re.compile(r"\bdolores\b|aquilops", re.I)),
    ("Velociraptor The Lost World", re.compile(r"lost world.*(raptor|velociraptor)|(raptor|velociraptor).*lost world", re.I)),
    ("Young T-Rex (The Lost World)", re.compile(r"(young|juvenile).*t-?\s?rex|(young|juvenile).*tyrannosaurus", re.I)),
    ("Young Stegosaurus (The Lost World)", re.compile(r"(young|juvenile).*stegosaurus", re.I)),
    ("Juvenile Triceratops", re.compile(r"juvenile.*triceratops", re.I)),
    ("Outhouse Chaos Set", re.compile(r"outhouse chaos", re.I)),
    ("Isla Sorna Velociraptor Encounter Pack", re.compile(r"isla sorna.*(encounter|raptor pack)|velociraptor encounter pack", re.I)),
    # --- personagens ---
    ("Dr. Alan Grant", re.compile(r"alan grant", re.I)),
    ("Dr. Ian Malcolm", re.compile(r"ian malcolm", re.I)),
    ("Dr. Ellie Sattler", re.compile(r"ellie sattler", re.I)),
    ("Robert Muldoon", re.compile(r"muldoon", re.I)),
    ("Ray Arnold", re.compile(r"ray arnold|john raymond arnold", re.I)),
    ("Dennis Nedry", re.compile(r"dennis nedry|\bnedry\b", re.I)),
    ("Dr. John Hammond", re.compile(r"john hammond|dr\.?\s?hammond", re.I)),
    ("Dr. Henry Wu", re.compile(r"henry wu", re.I)),
    ("Steven Spielberg", re.compile(r"steven spielberg|spielberg", re.I)),
    ("Owen Grady", re.compile(r"owen grady", re.I)),
    ("Claire Dearing", re.compile(r"claire dearing", re.I)),
    ("Duncan Kincaid", re.compile(r"duncan kincaid", re.I)),
    # --- especies/figuras genericas (checklist completo) ---
    ("T-Rex", re.compile(r"\bt-?\s?rex\b|tyrannosaurus", re.I)),
    ("Indominus Rex", re.compile(r"indominus", re.I)),
    ("Raptor", re.compile(r"raptor", re.I)),  # velociraptor, indoraptor etc. nao cobertos acima
    ("Triceratops", re.compile(r"triceratops", re.I)),
    ("Baryonyx", re.compile(r"baryonyx|baryonx", re.I)),
    ("Parasaurolophus", re.compile(r"parasaurolophus", re.I)),
    ("Gallimimus", re.compile(r"gallimimus", re.I)),
    ("Ceratosaurus", re.compile(r"ceratosaurus", re.I)),
    ("Dilophosaurus", re.compile(r"dilophosaurus", re.I)),
    ("Pachycephalosaurus", re.compile(r"pachycephalosaurus", re.I)),
    ("Geosternbergia", re.compile(r"geosternbergia", re.I)),
    ("Concavenator", re.compile(r"concav[ei]nator", re.I)),
    ("Ankylosaurus", re.compile(r"ankylosaurus", re.I)),
    ("Corythosaurus", re.compile(r"corythosaurus", re.I)),
    ("Irritator", re.compile(r"irritator", re.I)),
    ("Metriacanthosaurus", re.compile(r"metriacanthosaurus", re.I)),
    ("Brachiosaurus", re.compile(r"brachiosaurus", re.I)),
    ("Carnotaurus", re.compile(r"carnotaurus", re.I)),
    ("Dimetrodon", re.compile(r"dimetrodon", re.I)),
    ("Pyroraptor", re.compile(r"pyroraptor", re.I)),
    ("Therizinosaurus", re.compile(r"therizinosaurus", re.I)),
    ("Giganotosaurus", re.compile(r"giganotosaurus|\bgiga\b", re.I)),
    ("Scutosaurus", re.compile(r"scutosaurus", re.I)),
    ("Stygimoloch", re.compile(r"stygimoloch", re.I)),
    ("Troodon", re.compile(r"troodon", re.I)),
    ("Allosaurus", re.compile(r"allosaurus", re.I)),
    ("Stegosaurus", re.compile(r"stegosaurus", re.I)),
    ("Spinosaurus", re.compile(r"spinosaurus", re.I)),
    ("Sinoceratops", re.compile(r"sinoceratops", re.I)),
    ("Mussaurus", re.compile(r"mussaurus|museaurus", re.I)),
    ("Ornitholestes", re.compile(r"ornitholestes|omitholestes", re.I)),
    ("Dryosaurus", re.compile(r"dryosaurus", re.I)),
    ("Hypsilophodon", re.compile(r"hypsilophodon", re.I)),
    ("Mutadon", re.compile(r"mutadon", re.I)),
    ("Scorpios Rex", re.compile(r"scorpios\s*rex", re.I)),
    ("Compsognathus", re.compile(r"compsognathus", re.I)),
    ("Mosasaurus", re.compile(r"mosasaurus", re.I)),
    ("Pteranodon", re.compile(r"pteranodon", re.I)),
    ("Monolophosaurus", re.compile(r"monolophosaurus", re.I)),
    ("Archaeornithomimus", re.compile(r"archaeornithomimus", re.I)),
    ("Tylosaurus", re.compile(r"tylosaurus", re.I)),
    ("Anurognathus", re.compile(r"anurognathus", re.I)),
]

LOT_PATTERN = re.compile(
    r"\blot\b|\blote\b|\bbundle\b|\bset of\b|\bx\s?\d\b|\d\s?x\b|\bcollection of\b",
    re.I,
)


# ----------------------------------------------------------------------------
# eBay
# ----------------------------------------------------------------------------

def get_ebay_token(client_id: str, client_secret: str) -> str:
    credentials = base64.b64encode(f"{client_id}:{client_secret}".encode()).decode()
    resp = requests.post(
        EBAY_OAUTH_URL,
        headers={
            "Authorization": f"Basic {credentials}",
            "Content-Type": "application/x-www-form-urlencoded",
        },
        data={
            "grant_type": "client_credentials",
            "scope": "https://api.ebay.com/oauth/api_scope",
        },
        timeout=30,
    )
    resp.raise_for_status()
    return resp.json()["access_token"]


def search_ebay(token: str, query: str) -> list[dict]:
    items = []
    offset = 0
    while True:
        resp = requests.get(
            EBAY_SEARCH_URL,
            headers={
                "Authorization": f"Bearer {token}",
                "X-EBAY-C-MARKETPLACE-ID": MARKETPLACE_ID,
                "X-EBAY-C-ENDUSERCTX": (
                    f"contextualLocation=country={SHIP_TO_COUNTRY},zip={SHIP_TO_ZIP}"
                ),
            },
            params={
                "q": query,
                "limit": str(min(RESULTS_LIMIT, 200)),
                "offset": str(offset),
                "sort": SORT,
            },
            timeout=30,
        )
        resp.raise_for_status()
        payload = resp.json()
        batch = payload.get("itemSummaries", [])
        items.extend(batch)
        total = payload.get("total", 0)
        offset += len(batch)
        if not batch or offset >= total or offset >= RESULTS_LIMIT:
            break
    return items


# ----------------------------------------------------------------------------
# Classificacao
# ----------------------------------------------------------------------------

def is_other_product_line(title: str) -> bool:
    """True se o anuncio parece ser de outra linha da Mattel (Amber Collection,
    Legacy Collection etc.) que so apareceu na busca por mencionar palavras
    soltas, sem realmente ser da linha Hammond Collection."""
    if HAMMOND_PATTERN.search(title):
        return False
    return bool(OTHER_LINE_PATTERN.search(title))


def classify(title: str, buying_options: list[str]) -> str:
    is_auction = "AUCTION" in (buying_options or [])
    is_lot_text = bool(LOT_PATTERN.search(title))
    if is_auction or is_lot_text:
        return "Lotes e Leilao"
    # SPECIES esta em ordem de especificidade: a primeira que bater vence
    # (ex.: "Velociraptor Blue" bate em "Blue" e tambem na generica "Raptor",
    # mas "Blue" vem primeiro na lista e e a classificacao correta).
    for name, pattern in SPECIES:
        if pattern.search(title):
            return name
    return "Outros"


def item_price(it: dict):
    try:
        return float(it["price"]["value"])
    except (KeyError, TypeError, ValueError):
        return None


# ----------------------------------------------------------------------------
# Estado (itens ja notificados no Discord)
# ----------------------------------------------------------------------------

def load_state() -> dict:
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text())
    return {}


def save_state(state: dict) -> None:
    STATE_FILE.write_text(json.dumps(state, indent=2, ensure_ascii=False, sort_keys=True))


def prune_state(state: dict) -> dict:
    cutoff = time.time() - SEEN_TTL_DAYS * 86400
    return {item_id: ts for item_id, ts in state.items() if ts >= cutoff}


# ----------------------------------------------------------------------------
# Historico de preco: guarda o menor preco visto POR CATEGORIA, por dia, pra
# poder mostrar "menor preco em 30 dias" no site (ajuda a saber se um preco
# "bom" hoje e realmente bom ou e so a media de sempre). So compara o VALOR
# do item (sem frete) pra manter consistencia com o historico anterior.
# ----------------------------------------------------------------------------

def load_price_history() -> dict:
    if PRICE_HISTORY_FILE.exists():
        try:
            return json.loads(PRICE_HISTORY_FILE.read_text())
        except json.JSONDecodeError:
            return {}
    return {}


def save_price_history(history: dict) -> None:
    PRICE_HISTORY_FILE.write_text(
        json.dumps(history, indent=2, ensure_ascii=False, sort_keys=True)
    )


def _hist_min(day_val) -> float:
    """Le o minimo do dia, aceitando tanto o formato antigo (so um numero)
    quanto o novo (dict com min/avg/count)."""
    return day_val["min"] if isinstance(day_val, dict) else day_val


def _hist_bucket_avg(day_val, bucket: str):
    """Le a media (preco + frete) do dia pra um bucket ('novo'/'usado'), se
    existir (formatos antigos nao tinham isso ainda)."""
    if not isinstance(day_val, dict):
        return None
    sub = day_val.get(bucket)
    return sub.get("avgLanded") if isinstance(sub, dict) else None


def condition_bucket(condition) -> str:
    return "novo" if condition and NEW_CONDITION_PATTERN.search(condition) else "usado"


def update_price_history(history: dict, groups: dict[str, list[dict]]) -> dict:
    today = time.strftime("%Y-%m-%d", time.gmtime())
    cutoff_date = time.strftime(
        "%Y-%m-%d", time.gmtime(time.time() - PRICE_HISTORY_DAYS * 86400)
    )
    for category, entries in groups.items():
        if category == "Lotes e Leilao":
            continue  # preco de lote nao e comparavel ao de uma figura avulsa
        priced = [e for e in entries if e["price"] is not None]
        if not priced:
            continue
        today_min = min(e["price"] for e in priced)
        cat_hist = history.setdefault(category, {})
        existing = cat_hist.get(today)
        new_min = min(_hist_min(existing), today_min) if existing is not None else today_min
        day_entry = {"min": new_min}
        # Media do dia (preco + frete, quando o frete e conhecido), separada
        # por novo/usado. Como cada execucao reflete o estado atual de TODOS
        # os anuncios ativos (nao so os novos), a ultima execucao do dia e a
        # que fica valendo (nao da pra fazer media das medias sem saber o
        # peso de cada run).
        for bucket in ("novo", "usado"):
            bucket_items = [e for e in priced if condition_bucket(e.get("condition")) == bucket]
            if bucket_items:
                landed = [e["price"] + (e.get("shippingCost") or 0) for e in bucket_items]
                day_entry[bucket] = {
                    "avgLanded": statistics.mean(landed),
                    "count": len(bucket_items),
                }
        cat_hist[today] = day_entry
        for day in list(cat_hist.keys()):
            if day < cutoff_date:
                del cat_hist[day]
    return history


# ----------------------------------------------------------------------------
# Discord
# ----------------------------------------------------------------------------

def send_discord_alert(webhook_url: str, item: dict, category: str) -> None:
    title = item.get("title", "Anuncio sem titulo")
    price = item.get("price", {})
    price_str = f"{price.get('value', '?')} {price.get('currency', '')}".strip()
    url = item.get("itemWebUrl", "")
    condition = item.get("condition", "")
    image = (item.get("image") or {}).get("imageUrl")
    seller = (item.get("seller") or {}).get("username", "desconhecido")

    embed = {
        "title": title[:256],
        "url": url,
        "color": 0x2ECC71,
        "fields": [
            {"name": "Categoria", "value": category, "inline": True},
            {"name": "Preco", "value": price_str or "N/A", "inline": True},
            {"name": "Condicao", "value": condition or "N/A", "inline": True},
            {"name": "Vendedor", "value": seller, "inline": True},
        ],
    }
    if image:
        embed["thumbnail"] = {"url": image}

    payload = {
        "content": "Novo anuncio de Hammond Collection no eBay!",
        "embeds": [embed],
    }

    resp = requests.post(webhook_url, json=payload, timeout=30)
    if resp.status_code == 429:
        retry_after = resp.json().get("retry_after", 1)
        time.sleep(float(retry_after) + 0.5)
        resp = requests.post(webhook_url, json=payload, timeout=30)
    resp.raise_for_status()


def send_discord_summary(webhook_url: str, new_items: list[tuple[dict, str]]) -> None:
    """Manda 1 mensagem so, resumindo varios itens novos de uma vez (usado
    quando ha itens novos demais pra notificar 1 por 1 sem estourar o rate
    limit do Discord)."""
    by_category: dict[str, list[dict]] = {}
    for it, category in new_items:
        by_category.setdefault(category, []).append(it)

    lines = []
    for category, cat_items in by_category.items():
        prices = [item_price(it) for it in cat_items]
        prices = [p for p in prices if p is not None]
        price_range = f" (de {min(prices):.2f} a {max(prices):.2f})" if prices else ""
        lines.append(f"**{category}**: {len(cat_items)} anuncio(s){price_range}")

    embed = {
        "title": f"{len(new_items)} novos anuncios de Hammond Collection!",
        "description": "\n".join(lines)[:4000],
        "color": 0x2ECC71,
        "footer": {"text": "Lista completa no site."},
    }
    payload = {
        "content": "Muitos anuncios novos de uma vez, aqui vai o resumo:",
        "embeds": [embed],
    }

    resp = requests.post(webhook_url, json=payload, timeout=30)
    if resp.status_code == 429:
        retry_after = resp.json().get("retry_after", 1)
        time.sleep(float(retry_after) + 0.5)
        resp = requests.post(webhook_url, json=payload, timeout=30)
    resp.raise_for_status()


# ----------------------------------------------------------------------------
# Main
# ----------------------------------------------------------------------------

def main() -> int:
    client_id = os.environ.get("EBAY_CLIENT_ID")
    client_secret = os.environ.get("EBAY_CLIENT_SECRET")
    webhook_url = os.environ.get("DISCORD_WEBHOOK_URL")

    missing = [
        name
        for name, val in [
            ("EBAY_CLIENT_ID", client_id),
            ("EBAY_CLIENT_SECRET", client_secret),
        ]
        if not val
    ]
    if missing:
        print(f"Faltam variaveis de ambiente: {', '.join(missing)}", file=sys.stderr)
        return 1

    token = get_ebay_token(client_id, client_secret)

    all_items = {}
    found_via_strict: set[str] = set()
    for q in STRICT_SEARCH_QUERIES:
        for it in search_ebay(token, q):
            item_id = it.get("itemId")
            if item_id:
                all_items[item_id] = it
                found_via_strict.add(item_id)
    for q in BROAD_SEARCH_QUERIES:
        for it in search_ebay(token, q):
            item_id = it.get("itemId")
            if item_id:
                all_items.setdefault(item_id, it)

    # Itens que SO vieram de busca ampla precisam de confirmacao extra no
    # titulo (ver BROAD_CONFIRM_PATTERN); senao e provavel que seja de outra
    # linha da Mattel que por acaso cita o mesmo dinossauro/personagem.
    items = []
    skipped_broad_unconfirmed = 0
    for item_id, it in all_items.items():
        if item_id in found_via_strict:
            items.append(it)
            continue
        if BROAD_CONFIRM_PATTERN.search(it.get("title", "")):
            items.append(it)
        else:
            skipped_broad_unconfirmed += 1

    if not items:
        print("Nenhum anuncio encontrado nesta busca.")
        return 0

    prices = [p for p in (item_price(it) for it in items) if p is not None]
    median_price = statistics.median(prices) if prices else None

    state = prune_state(load_state())
    now = time.time()

    # Classifica tudo primeiro (sem descartar por preco ainda). O filtro de
    # outlier compara cada item com a MEDIANA DA PROPRIA CATEGORIA, nao com
    # uma mediana global: assim um exclusivo caro de verdade (ex.: Buck da
    # SDCC, ~US$350, ou o Brachiossauro, uma peca grande/premium) nao e
    # descartado so por custar bem mais que um raptor comum de US$15. Uma
    # mediana global derrubava esses itens antes mesmo de serem
    # classificados.
    classified: list[tuple[dict, str, float | None]] = []
    for it in items:
        item_id = it.get("itemId")
        if not item_id:
            continue
        title = it.get("title", "")
        if is_other_product_line(title):
            continue
        buying_options = it.get("buyingOptions", [])
        category = classify(title, buying_options)
        price_val = item_price(it)
        classified.append((it, category, price_val))

    prices_by_category: dict[str, list[float]] = {}
    for _, category, price_val in classified:
        if price_val is not None:
            prices_by_category.setdefault(category, []).append(price_val)

    ceiling_by_category: dict[str, float] = {}
    for category, cat_prices in prices_by_category.items():
        # So aplica o filtro de outlier em categorias com itens suficientes
        # pra uma mediana fazer sentido (lotes/leiloes ficam de fora, pois
        # tem precos naturalmente mais espalhados).
        if len(cat_prices) >= 3 and category != "Lotes e Leilao":
            ceiling_by_category[category] = statistics.median(cat_prices) * OUTLIER_MULTIPLIER

    groups: dict[str, list[dict]] = {}
    skipped_outliers = 0
    # (item_bruto_da_api, categoria) dos itens novos, pra notificar DEPOIS
    # de ja termos salvo o site (assim um erro no Discord nunca impede o
    # site de atualizar).
    new_items: list[tuple[dict, str]] = []

    for it, category, price_val in classified:
        item_id = it.get("itemId")

        ceiling = ceiling_by_category.get(category)
        if ceiling is not None and price_val is not None and price_val > ceiling:
            skipped_outliers += 1
            continue

        price = it.get("price", {})

        # frete: o eBay manda isso nos proprios resultados de busca (nao
        # precisa de outra chamada). Quando o vendedor usa frete calculado
        # (depende do endereco do comprador), o valor as vezes nao vem --
        # nesses casos ship_cost fica None e o site mostra "frete a calcular".
        shipping_options = it.get("shippingOptions") or []
        ship_cost = None
        ship_currency = None
        if shipping_options:
            ship_info = shipping_options[0].get("shippingCost") or {}
            raw_val = ship_info.get("value")
            if raw_val is not None:
                try:
                    ship_cost = float(raw_val)
                    ship_currency = ship_info.get("currency")
                except (TypeError, ValueError):
                    ship_cost = None

        seller_obj = it.get("seller") or {}

        entry = {
            "id": item_id,
            "title": it.get("title", ""),
            "price": price_val,
            "currency": price.get("currency"),
            "url": it.get("itemWebUrl"),
            "image": (it.get("image") or {}).get("imageUrl"),
            "condition": it.get("condition"),
            "seller": seller_obj.get("username"),
            "sellerFeedbackPct": seller_obj.get("feedbackPercentage"),
            "sellerFeedbackScore": seller_obj.get("feedbackScore"),
            "buyingOptions": it.get("buyingOptions", []),
            "shippingCost": ship_cost,
            "shippingCurrency": ship_currency,
        }
        groups.setdefault(category, []).append(entry)

        already_seen = item_id in state
        state[item_id] = now
        if already_seen:
            continue

        new_items.append((it, category))

    for cat in groups:
        groups[cat].sort(key=lambda e: (e["price"] is None, e["price"]))

    # ordem das abas: alfabetica (a-z, ignorando maiusculas/acentos simples)
    # entre os nomes de dino/figura, com "Outros" e "Lotes e Leilao" sempre
    # por ultimo (nao fazem sentido misturados no alfabeto).
    special_last = [c for c in ("Outros", "Lotes e Leilao") if c in groups]
    alpha_categories = sorted(
        (c for c in groups if c not in ("Outros", "Lotes e Leilao")),
        key=lambda n: n.lower(),
    )
    ordered_categories = alpha_categories + special_last

    price_history = update_price_history(load_price_history(), groups)
    min_price_30d = {
        cat: (
            min(_hist_min(v) for v in price_history[cat].values())
            if price_history.get(cat)
            else None
        )
        for cat in ordered_categories
    }
    avg_price_30d = {}
    for cat in ordered_categories:
        cat_hist = price_history.get(cat) or {}
        bucket_result = {}
        for bucket in ("novo", "usado"):
            vals = [
                _hist_bucket_avg(v, bucket)
                for v in cat_hist.values()
                if _hist_bucket_avg(v, bucket) is not None
            ]
            bucket_result[bucket] = (sum(vals) / len(vals)) if vals else None
        avg_price_30d[cat] = bucket_result

    output = {
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "median_price": median_price,
        "total_items": sum(len(v) for v in groups.values()),
        "categories": [
            {
                "name": cat,
                "items": groups[cat],
                "minPrice30d": min_price_30d.get(cat),
                "avgPrice30dNovo": avg_price_30d.get(cat, {}).get("novo"),
                "avgPrice30dUsado": avg_price_30d.get(cat, {}).get("usado"),
            }
            for cat in ordered_categories
        ],
    }

    # 1) Salva o site e o estado PRIMEIRO. Se o Discord der algum problema
    # depois disso, o site continua atualizado.
    DATA_FILE.parent.mkdir(parents=True, exist_ok=True)
    DATA_FILE.write_text(json.dumps(output, indent=2, ensure_ascii=False))
    save_state(state)
    save_price_history(price_history)

    # 2) Notifica o Discord. Se forem muitos itens novos de uma vez (ex.:
    # primeira vez que uma busca nova entra no ar), manda um resumo em vez
    # de inundar o canal com uma mensagem por item (o que estourava o
    # rate limit do Discord e derrubava o script no meio).
    discord_errors = 0
    if webhook_url and new_items:
        if len(new_items) > MAX_DISCORD_ALERTS_PER_RUN:
            try:
                send_discord_summary(webhook_url, new_items)
            except Exception as exc:  # nao deixa o Discord quebrar o run
                discord_errors += 1
                print(f"Aviso: falha ao mandar resumo pro Discord: {exc}", file=sys.stderr)
        else:
            for it, category in new_items:
                try:
                    send_discord_alert(webhook_url, it, category)
                except Exception as exc:
                    discord_errors += 1
                    print(f"Aviso: falha ao notificar item no Discord: {exc}", file=sys.stderr)
                time.sleep(1)

    print(
        f"OK. {len(items)} anuncios verificados, {len(new_items)} novos, "
        f"{skipped_outliers} outliers ignorados, "
        f"{skipped_broad_unconfirmed} de busca ampla sem confirmacao Hammond, "
        f"mediana={median_price}, "
        f"{discord_errors} erros no Discord. "
        f"Categorias: {', '.join(ordered_categories)}."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
