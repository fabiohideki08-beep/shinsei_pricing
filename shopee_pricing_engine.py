"""
shopee_pricing_engine.py — Shinsei Pricing
Taxas Shopee Brasil em tempo real, derivadas de pedidos recentes.
Cache de 12h.

A Shopee não expõe comissões via API pública. Este engine:
  1. Analisa os últimos 20 pedidos via /payment/get_escrow_detail
     para calcular a comissão efetiva média real da loja
  2. Fallback: tabela de comissões Shopee Brasil por categoria (2024-2025)
"""
from __future__ import annotations
import hashlib
import hmac
import json
import logging
import os
import time
from pathlib import Path

logger = logging.getLogger(__name__)

BASE_DIR   = Path(__file__).parent
CACHE_PATH = BASE_DIR / "data" / "shopee_taxas_cache.json"
CACHE_TTL  = 43200  # 12h

# ── Tabela Shopee Brasil (valores sem negociação especial) ────────────────────
# commission + payment_fee (médias publicadas seller center BR 2024-2025)
_SHOPEE_FEES_BR: dict[str, dict] = {
    "beleza":            {"comissao": 0.1257, "pagamento": 0.02},
    "saude":             {"comissao": 0.1257, "pagamento": 0.02},
    "moda":              {"comissao": 0.12,   "pagamento": 0.02},
    "calcados":          {"comissao": 0.12,   "pagamento": 0.02},
    "eletronicos":       {"comissao": 0.10,   "pagamento": 0.02},
    "informatica":       {"comissao": 0.10,   "pagamento": 0.02},
    "games":             {"comissao": 0.10,   "pagamento": 0.02},
    "casa":              {"comissao": 0.11,   "pagamento": 0.02},
    "cozinha":           {"comissao": 0.11,   "pagamento": 0.02},
    "esportes":          {"comissao": 0.11,   "pagamento": 0.02},
    "brinquedos":        {"comissao": 0.11,   "pagamento": 0.02},
    "pet":               {"comissao": 0.10,   "pagamento": 0.02},
    "alimentos":         {"comissao": 0.10,   "pagamento": 0.02},
    "automotivo":        {"comissao": 0.10,   "pagamento": 0.02},
    "ferramentas":       {"comissao": 0.10,   "pagamento": 0.02},
    "default":           {"comissao": 0.1257, "pagamento": 0.02},  # derivado de pedidos reais Shopee BR
}


# ── Tabela OFICIAL Shopee CNPJ 2026 + extras medidos no escrow (11/12/2026) ─────
# Conferida em 39 repasses (payment/get_escrow_detail) da Shopee Shinsei e 41 pedidos
# da Shopee AKG (taxa informada ao Bling): commission_fee 18,6% + service_fee 1,4%
# + R$4,50 por unidade = tabela 20% + R$4,50; além disso o escrow desconta
# ads_escrow_top_up_fee_or_technical_support_fee (1,5%) e
# shipping_seller_protection_fee_amount (R$0,49 por pedido). Frete: R$0 (Frete Grátis).
SHOPEE_FAIXAS_BR: list[tuple[float, float, float, float]] = [
    # (preco_min, preco_max, comissao_pct, taxa_fixa_por_unidade)
    (0.0,    79.99,        0.20, 4.50),
    (80.0,   99.99,        0.14, 16.00),
    (100.0,  199.99,       0.14, 20.00),
    (200.0,  999999999.0,  0.14, 26.00),
]
SHOPEE_LIMIAR_MEIO_PRECO = 9.0   # abaixo disso a taxa fixa é metade do preço do item
SHOPEE_EXTRA_PCT = 0.015         # ads/suporte técnico descontado no repasse
SHOPEE_TAXA_PEDIDO = 0.49        # proteção de envio do vendedor, por pedido


def tabela_shopee(preco: float, unidades_no_pedido: int = 1) -> dict:
    """
    Taxas Shopee BR para um item ao preço `preco` (Shinsei e AKG — mesma tabela).
    Retorna comissão (%), extra (%), total_pct e taxa fixa por unidade já com a
    parcela da taxa por pedido (R$0,49 / unidades_no_pedido).
    """
    preco = float(preco or 0)
    pmin, pmax, com, fixo = SHOPEE_FAIXAS_BR[-1]
    for fmin, fmax, fcom, ffixo in SHOPEE_FAIXAS_BR:
        if preco <= fmax + 1e-9:
            pmin, pmax, com, fixo = fmin, fmax, fcom, ffixo
            break
    meio_preco = preco < SHOPEE_LIMIAR_MEIO_PRECO
    if meio_preco:
        fixo = round(preco / 2, 2)
    unid = max(int(unidades_no_pedido or 1), 1)
    taxa_fixa = round(fixo + SHOPEE_TAXA_PEDIDO / unid, 2)
    total_pct = round(com + SHOPEE_EXTRA_PCT, 4)
    total = round(preco * total_pct + taxa_fixa, 2)
    return {
        "comissao_pct": com,
        "extra_pct": SHOPEE_EXTRA_PCT,
        "total_pct": total_pct,
        "taxa_fixa_unidade": fixo,
        "taxa_pedido": SHOPEE_TAXA_PEDIDO,
        "taxa_fixa": taxa_fixa,
        "meio_preco": meio_preco,
        "preco_min": pmin,
        "preco_max": pmax,
        "total_shopee": total,
        "voce_recebe": round(preco - total, 2),
        "source": "tabela_oficial_cnpj+escrow_11_12_2026",
    }


def _load_cache() -> dict:
    if not CACHE_PATH.exists():
        return {}
    try:
        return json.loads(CACHE_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_cache(cache: dict):
    try:
        CACHE_PATH.write_text(
            json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except Exception:
        pass


def _load_tokens(akg: bool = False) -> dict | None:
    if akg:
        # AKG: token file dedicado (ainda sem suporte a auto-refresh)
        path = BASE_DIR / "data" / "shopee_tokens_akg.json"
        if path.exists():
            try:
                return json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                pass
        return None
    # Shinsei: tenta via service (suporta auto-refresh)
    try:
        from services.shopee import _carregar_tokens
        t = _carregar_tokens()
        if t and t.get("access_token"):
            return t
    except Exception:
        pass
    path = BASE_DIR / "data" / "shopee_tokens.json"
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            pass
    return None


def _assinar(path: str, ts: int, partner_id: int, partner_key: str,
             access_token: str = "", shop_id: int = 0) -> str:
    # Tenta usar o signing do service (credenciais corretas)
    try:
        from services.shopee import _assinar as _svc_assinar
        return _svc_assinar(path, ts, access_token, shop_id)
    except Exception:
        pass
    base = f"{partner_id}{path}{ts}{access_token}{shop_id if shop_id else ''}"
    return hmac.new(partner_key.encode(), base.encode(), hashlib.sha256).hexdigest()


def _fallback_taxa(price: float, category_hint: str = "") -> dict:
    cat   = (category_hint or "default").lower()
    rates = _SHOPEE_FEES_BR.get(cat, _SHOPEE_FEES_BR["default"])
    com   = rates["comissao"]
    pag   = rates["pagamento"]
    total = round(price * (com + pag), 2)
    return {
        "comissao_pct":  com,
        "pagamento_pct": pag,
        "total_pct":     com + pag,
        "total_shopee":  total,
        "voce_recebe":   round(price - total, 2),
        "source":        "tabela_br",
        "categoria":     cat,
    }


def _get_shopee_http(path: str, params: dict, tokens: dict) -> dict:
    """Faz GET na Shopee API. path deve ser sem /api/v2 (ex: /order/get_order_list)."""
    try:
        import httpx
        from services.shopee import _assinar as _svc_sign, PARTNER_ID, SHOP_ID, API_BASE
        ts    = int(time.time())
        at    = tokens.get("access_token", "")
        sid   = int(tokens.get("shop_id", SHOP_ID or 0))
        # Shopee exige /api/v2 + path no base_string para signing
        sign_path = f"/api/v2{path}"
        p = {"partner_id": PARTNER_ID, "shop_id": sid, "timestamp": ts,
             "access_token": at, "sign": _svc_sign(sign_path, ts, at, sid), **params}
        r = httpx.get(API_BASE + path, params=p, timeout=15)
        return r.json()
    except Exception as e:
        logger.warning("Shopee HTTP falhou: %s", e)
        return {}


def _calcular_taxa_efetiva_de_pedidos() -> dict | None:
    """
    Analisa os últimos pedidos via Shopee API para calcular a taxa efetiva real.
    Retorna {comissao_pct, pagamento_pct, total_pct} ou None se não disponível.
    """
    tokens = _load_tokens()
    if not tokens or not tokens.get("access_token"):
        return None

    try:
        # Pedidos dos últimos 7 dias (Shopee limita janela a 15 dias)
        r = _get_shopee_http("/order/get_order_list", {
            "time_range_field": "create_time",
            "time_from": int(time.time()) - 7 * 86400,
            "time_to":   int(time.time()),
            "page_size": 20,
            "cursor":    "",
        }, tokens)

        orders = r.get("response", {}).get("order_list", [])
        if not orders or r.get("error"):
            logger.debug("Shopee orders: %s %s", r.get("error"), r.get("message",""))
            return None

        total_receita   = 0.0
        total_comissao  = 0.0
        total_pagamento = 0.0
        count = 0

        for order in orders[:10]:
            sn = order.get("order_sn", "")
            r2 = _get_shopee_http("/payment/get_escrow_detail", {"order_sn": sn}, tokens)
            resp = r2.get("response", {})
            oi   = resp.get("order_income") or resp
            # Usa preço do produto (sem frete) como base do cálculo
            items = oi.get("items") or []
            # discounted_price do escrow já é o TOTAL da linha (qtd × unitário)
            product_price = sum(
                float(it.get("discounted_price", 0) or 0) for it in items
            ) or float(oi.get("order_discounted_price", 0) or oi.get("buyer_total_amount", 0) or 0)
            if product_price <= 0:
                continue
            # Usa taxa de serviço proporcional (exclui taxas fixas)
            # Aproximação: 2% de taxa de pagamento publicada pela Shopee BR
            if not float(oi.get("commission_fee", 0) or 0):
                continue  # cancelado/devolvido: repasse sem comissão
            total_receita   += product_price
            total_comissao  += float(oi.get("commission_fee", 0) or 0)
            # service_fee (1,4% + fixo/unid), transação e demais descontos do repasse
            total_pagamento += sum(float(oi.get(k, 0) or 0) for k in (
                "service_fee", "seller_transaction_fee", "seller_order_processing_fee",
                "campaign_fee", "order_ams_commission_fee",
                "ads_escrow_top_up_fee_or_technical_support_fee",
                "shipping_seller_protection_fee_amount"))
            count += 1
            time.sleep(0.2)

        if count == 0 or total_receita == 0:
            return None

        return {
            "comissao_pct":  round(total_comissao  / total_receita, 4),
            "pagamento_pct": round(total_pagamento / total_receita, 4),
            "total_pct":     round((total_comissao + total_pagamento) / total_receita, 4),
            "source":        "pedidos_reais (diagnóstico; inclui taxas fixas no %)",
            "amostras":      count,
        }
    except Exception as e:
        logger.warning("Shopee análise de pedidos falhou: %s", e)
        return None


def get_shopee_taxa_real(
    price: float,
    category_hint: str = "",
    force_refresh: bool = False,
    akg: bool = False,
) -> dict:
    """
    Taxas Shopee para precificação (Shinsei e AKG).

    Usa a tabela oficial CNPJ + extras medidos no repasse (ver tabela_shopee).
    Antes (até 11/12/2026) a média de commission_fee de 10 pedidos sobrescrevia a
    comissão (≈9,9–14,6%) e ignorava a taxa fixa por unidade — subestimava a taxa
    real em ~R$3,50 por unidade. A análise de pedidos ficou só como diagnóstico
    (_calcular_taxa_efetiva_de_pedidos).
    """
    return tabela_shopee(price)
