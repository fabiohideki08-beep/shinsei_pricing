# -*- coding: utf-8 -*-
"""
routes/estoque_universal.py — Estoque Universal Shinsei Pricing
===============================================================
Auditoria de sincronização de estoque em todos os canais de venda.

Fonte de verdade: Bling Shinsei (saldoVirtualTotal).
Canais auditados: Bling AKG, ML Shinsei, ML AKG, Shopee Shinsei, Shopify.

Endpoints:
  POST /estoque-universal/iniciar  — dispara job assíncrono de coleta
  GET  /estoque-universal/resultado — retorna resultado/andamento do job
  GET  /estoque-universal/status   — status resumido do último job
"""
from __future__ import annotations

import json
import logging
import math
import os
import threading
import time
from pathlib import Path
from typing import Any

import requests
from fastapi import APIRouter

logger = logging.getLogger(__name__)
router = APIRouter(tags=["estoque-universal"])

DATA_DIR = Path(__file__).parent.parent / "data"

# ─────────────────────────────────────────────────────────────────────────────
# Tokens / helpers
# ─────────────────────────────────────────────────────────────────────────────

BLING_BASE = "https://api.bling.com.br/Api/v3"
ML_BASE    = "https://api.mercadolibre.com"


def _bling_token(empresa: str) -> str:
    """Lê token Bling dos arquivos locais (tokens frescos, atualizados pelo OAuth)."""
    if empresa == "akg":
        f = DATA_DIR / "bling_tokens_akg.json"
        if f.exists():
            try:
                return json.loads(f.read_text()).get("access_token", "")
            except Exception:
                pass
        return os.getenv("BLING_ACCESS_TOKEN_AKG", "")
    # Shinsei: usar BlingClient
    try:
        import sys
        sys.path.insert(0, str(Path(__file__).parent.parent))
        from bling_client import BlingClient
        bc = BlingClient()
        if bc.has_local_tokens():
            return bc._load_tokens().get("access_token", "")
    except Exception:
        pass
    return os.getenv("BLING_ACCESS_TOKEN", "")


def _bling_hdrs(empresa: str) -> dict:
    return {"Authorization": f"Bearer {_bling_token(empresa)}"}


def _ml_token(empresa: str) -> str:
    """Lê token ML dos arquivos locais (tokens frescos, atualizados pelo OAuth).

    NÃO usa os.getenv — a env var é definida no startup do Render e expira
    em ~6h sem redeploy. Os arquivos ml_tokens*.json são atualizados pelo refresh.
    """
    if empresa == "akg":
        f = DATA_DIR / "ml_tokens_akg.json"
    else:
        f = DATA_DIR / "ml_tokens.json"
    if f.exists():
        try:
            return json.loads(f.read_text()).get("access_token", "")
        except Exception:
            pass
    # Fallback para env var se arquivo não existir
    if empresa == "akg":
        return os.getenv("ML_ACCESS_TOKEN_AKG", "")
    return os.getenv("ML_ACCESS_TOKEN", "")


def _shopify_hdrs() -> dict:
    return {
        "X-Shopify-Access-Token": os.getenv("SHOPIFY_ACCESS_TOKEN", ""),
        "Content-Type": "application/json",
    }


def _shopee_token_shinsei() -> dict:
    return {
        "access_token": os.getenv("SHOPEE_ACCESS_TOKEN", ""),
        "shop_id":      os.getenv("SHOPEE_SHOP_ID", ""),
        "partner_id":   os.getenv("SHOPEE_PARTNER_ID", ""),
    }


# ─────────────────────────────────────────────────────────────────────────────
# Cache do job
# ─────────────────────────────────────────────────────────────────────────────

_eu_cache: dict = {}


# ─────────────────────────────────────────────────────────────────────────────
# Coleta Bling (paginada)
# ─────────────────────────────────────────────────────────────────────────────

def _coletar_bling(empresa: str) -> dict[str, dict]:
    """Retorna {sku: {saldo, nome, formato, id}} para todos os produtos ativos."""
    result: dict[str, dict] = {}
    pagina = 1
    while True:
        for _ in range(5):
            try:
                r = requests.get(
                    f"{BLING_BASE}/produtos",
                    headers=_bling_hdrs(empresa),
                    params={"pagina": pagina, "limite": 100, "situacao": "A", "tipo": "P"},
                    timeout=25,
                )
                if r.status_code in (429, 401):
                    # 401: token renovado no meio da coleta (refresh forçado 3h) → relê o token
                    time.sleep(5 if r.status_code == 401 else 3)
                    continue
                break
            except Exception:
                time.sleep(2)
        if not r.ok:
            break
        prods = r.json().get("data", [])
        if not prods:
            break
        for p in prods:
            sku = str(p.get("codigo") or "").strip()
            if not sku:
                continue
            est = p.get("estoque") or {}
            saldo = float(est.get("saldoVirtualTotal", 0) or 0)
            result[sku] = {
                "saldo": saldo,
                "nome": str(p.get("nome") or "")[:80],
                "formato": p.get("formato", ""),
                "id": p.get("id"),
            }
        pagina += 1
        time.sleep(0.3)
    return result


# ─────────────────────────────────────────────────────────────────────────────
# Coleta ML (todos os items ativos)
# ─────────────────────────────────────────────────────────────────────────────

def _sku_ml(obj: dict, codigos: set | None = None) -> str:
    """SKU do anúncio/variação ML — mesma regra do Horus (estoque_sync._sku_ml):
    atributo SELLER_SKU se existe no Bling > seller_custom_field se existe no Bling >
    atributo > legado. (29/11: 313 anúncios com os 2 campos divergentes.)"""
    legado = str(obj.get("seller_custom_field") or "").strip()
    attr = ""
    for a in obj.get("attributes") or []:
        if a.get("id") == "SELLER_SKU":
            attr = str(a.get("value_name") or "").strip()
            break
    if codigos:
        if attr in codigos:
            return attr
        if legado in codigos:
            return legado
    return attr or legado


def _coletar_ml(empresa: str, codigos: set | None = None) -> dict[str, dict]:
    """
    Retorna {sku: {"qty": N, "item_ids": ["MLB123", ...]}} para itens ML ativos.
    Um SKU pode ter múltiplos anúncios (item_ids) — todos são registrados.
    """
    token = _ml_token(empresa)
    if not token:
        return {}

    # Descobrir user_id
    try:
        me = requests.get(f"{ML_BASE}/users/me",
                          headers={"Authorization": f"Bearer {token}"}, timeout=15)
        if not me.ok:
            return {}
        user_id = me.json().get("id")
    except Exception:
        return {}

    result: dict[str, dict] = {}
    offset = 0
    limit = 100
    while True:
        try:
            r = requests.get(
                f"{ML_BASE}/users/{user_id}/items/search",
                headers={"Authorization": f"Bearer {token}"},
                params={"status": "active", "offset": offset, "limit": limit},
                timeout=25,
            )
        except Exception:
            break
        if not r.ok:
            break
        data = r.json()
        item_ids = data.get("results", [])
        if not item_ids:
            break

        # Buscar detalhes em batch (até 20 por vez)
        hdr = {"Authorization": f"Bearer {token}"}
        for i in range(0, len(item_ids), 20):
            batch = item_ids[i:i+20]
            itens: list[dict] = []
            try:
                rb = requests.get(f"{ML_BASE}/items", headers=hdr,
                                  params={"ids": ",".join(batch), "include_attributes": "all"},
                                  timeout=25)
                if rb.ok:
                    itens = [e.get("body", {}) for e in rb.json() if e.get("code") == 200]
                else:
                    # Lote pode voltar 403 embora cada item responda 200 sozinho
                    for iid in batch:
                        ri = requests.get(f"{ML_BASE}/items/{iid}", headers=hdr,
                                          params={"include_attributes": "all"}, timeout=25)
                        if ri.ok:
                            itens.append(ri.json())
                        time.sleep(0.05)
            except Exception:
                pass
            for item in itens:
                mlb_id = str(item.get("id") or "").strip()
                vars_ = item.get("variations") or []
                # Anúncio com variações: cada variação tem SKU e estoque próprios
                pares = ([(_sku_ml(v, codigos) or _sku_ml(item, codigos),
                           int(v.get("available_quantity", 0) or 0)) for v in vars_]
                         if vars_ else
                         [(_sku_ml(item, codigos), int(item.get("available_quantity", 0) or 0))])
                for sku, qty in pares:
                    if not sku:
                        continue
                    if sku not in result:
                        result[sku] = {"qty": 0, "item_ids": [], "qtys": {}}
                    # Cada anúncio tem o estoque do SKU inteiro — NÃO somar anúncios
                    # (bug anterior: 2 anúncios do mesmo SKU mostravam o dobro)
                    if mlb_id:
                        result[sku]["qtys"][mlb_id] = qty
                    result[sku]["qty"] = max(result[sku]["qtys"].values() or [qty])
                    if mlb_id and mlb_id not in result[sku]["item_ids"]:
                        result[sku]["item_ids"].append(mlb_id)
            time.sleep(0.1)

        total = data.get("paging", {}).get("total", 0)
        offset += limit
        if offset >= total:
            break
        time.sleep(0.3)

    return result


# ─────────────────────────────────────────────────────────────────────────────
# Coleta Shopify
# ─────────────────────────────────────────────────────────────────────────────

def _coletar_shopify() -> dict[str, int]:
    """Retorna {sku: inventory_quantity} para variantes Shopify ativas."""
    store = os.getenv("SHOPIFY_SHOP", "pknw4n-eg")
    base = f"https://{store}.myshopify.com/admin/api/2024-01"
    hdrs = _shopify_hdrs()
    import re
    # {sku: {variant_id: qty}} — dedupe por variante (evita somar a mesma variante 2x)
    por_sku: dict[str, dict] = {}
    page_info = None
    vistos: set = set()

    while True:
        params: dict = {"limit": 250, "fields": "id,status,variants"}
        if page_info:
            params = {"limit": 250, "page_info": page_info, "fields": "id,status,variants"}
        try:
            r = requests.get(f"{base}/products.json", headers=hdrs, params=params, timeout=30)
            if not r.ok:
                break
            for prod in r.json().get("products", []):
                if prod.get("status") and prod.get("status") != "active":
                    continue
                for v in prod.get("variants", []):
                    sku = str(v.get("sku") or "").strip()
                    qty = int(v.get("inventory_quantity", 0) or 0)
                    if sku:
                        por_sku.setdefault(sku, {})[v.get("id")] = qty
            # Paginação via Link header — pegar SOMENTE o link rel="next"
            # (bug anterior: regex gulosa pegava o page_info do rel="previous",
            #  relendo páginas e somando estoque centenas de vezes)
            page_info = None
            for parte in r.headers.get("Link", "").split(","):
                if 'rel="next"' in parte:
                    m = re.search(r"page_info=([^&>]+)", parte)
                    page_info = m.group(1) if m else None
            if page_info in vistos:
                break
            if page_info:
                vistos.add(page_info)
        except Exception:
            break
        if not page_info:
            break
        time.sleep(0.2)

    # Uma variante por SKU é o normal; com várias, usa a de maior estoque
    return {sku: max(vs.values()) for sku, vs in por_sku.items()}


# ─────────────────────────────────────────────────────────────────────────────
# Coleta Shopee Shinsei
# ─────────────────────────────────────────────────────────────────────────────

def _coletar_shopee() -> dict[str, int]:
    """
    Retorna {sku: stock} da Shopee Shinsei.
    Usa services.shopee (token do arquivo + auto-refresh) — a versão anterior lia
    SHOPEE_ACCESS_TOKEN da env var, que fica velha porque o token rotaciona (voltava vazio).
    Itens com variações: SKU e estoque vêm de get_model_list (model_sku).
    """
    try:
        from services.shopee import ShopeeService, obter_token_shopee, API_BASE
        obter_token_shopee()          # renova se expirado
        svc = ShopeeService()
    except Exception as e:
        logger.warning("estoque_universal Shopee: sem token (%s)", e)
        return {}

    import httpx

    def _stock_model(m: dict) -> int:
        si = m.get("stock_info_v2") or {}
        summ = si.get("summary_info") or {}
        if "total_available_stock" in summ:
            return int(summ.get("total_available_stock") or 0)
        return int(sum(int(s.get("stock") or 0) for s in (si.get("seller_stock") or [])))

    result: dict[str, int] = {}
    offset = 0
    while True:
        data = svc.listar_produtos(offset=offset, page_size=100)
        resp = (data or {}).get("response") or {}
        items = resp.get("item") or []
        if not items:
            if data.get("error"):
                logger.warning("estoque_universal Shopee get_item_list: %s", data.get("message") or data.get("error"))
            break
        ids = [i["item_id"] for i in items]
        for i in range(0, len(ids), 50):
            info = svc.obter_info_items(ids[i:i+50])
            for it in ((info or {}).get("response") or {}).get("item_list") or []:
                if it.get("has_model"):
                    path = "/api/v2/product/get_model_list"
                    params = svc._params_auth(path)
                    params["item_id"] = int(it["item_id"])
                    try:
                        with httpx.Client(timeout=20) as c:
                            md = c.get(f"{API_BASE}/product/get_model_list", params=params).json()
                        for m in (md.get("response") or {}).get("model") or []:
                            sku = str(m.get("model_sku") or "").strip()
                            if sku:
                                result[sku] = max(result.get(sku, 0), _stock_model(m))
                    except Exception as e:
                        logger.warning("estoque_universal Shopee models %s: %s", it.get("item_id"), e)
                    time.sleep(0.1)
                else:
                    sku = str(it.get("item_sku") or "").strip()
                    if sku:
                        result[sku] = max(result.get(sku, 0), _stock_model(it))
            time.sleep(0.2)
        if not resp.get("has_next_page"):
            break
        offset = resp.get("next_offset") or (offset + 100)
        time.sleep(0.3)

    return result


# ─────────────────────────────────────────────────────────────────────────────
# Coleta Amazon Shinsei (SP-API — relatório de anúncios)
# ─────────────────────────────────────────────────────────────────────────────

def _coletar_amazon() -> dict[str, int]:
    """
    Retorna {seller_sku: quantity} das ofertas ATIVAS da Amazon (envio próprio).
    Usa o relatório GET_MERCHANT_LISTINGS_ALL_DATA (1 chamada para o catálogo todo).
    Anúncios inativos ficam fora: não vendem, então não há risco de estoque.
    """
    import csv, gzip, io
    try:
        from routes.amazon import _amz_headers, AMAZON_SP_BASE, AMAZON_MARKETPLACE
        hdrs = _amz_headers()
    except Exception as e:
        logger.warning("estoque_universal Amazon: sem credenciais (%s)", e)
        return {}
    base = f"{AMAZON_SP_BASE}/reports/2021-06-30"
    try:
        r = requests.post(f"{base}/reports", headers=hdrs, timeout=30,
                          json={"reportType": "GET_MERCHANT_LISTINGS_ALL_DATA",
                                "marketplaceIds": [AMAZON_MARKETPLACE]})
        r.raise_for_status()
        rid = r.json()["reportId"]
        st: dict = {}
        for _ in range(90):                       # até ~15 min
            time.sleep(10)
            st = requests.get(f"{base}/reports/{rid}", headers=hdrs, timeout=30).json()
            if st.get("processingStatus") in ("DONE", "FATAL", "CANCELLED"):
                break
        if st.get("processingStatus") != "DONE":
            logger.warning("estoque_universal Amazon: relatório %s", st.get("processingStatus"))
            return {}
        doc = requests.get(f"{base}/documents/{st['reportDocumentId']}", headers=hdrs, timeout=30).json()
        raw = requests.get(doc["url"], timeout=120).content
        if doc.get("compressionAlgorithm") == "GZIP":
            raw = gzip.decompress(raw)
        try:
            txt = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            txt = raw.decode("cp1252")
    except Exception as e:
        logger.warning("estoque_universal Amazon: %s", e)
        return {}

    result: dict[str, int] = {}
    for row in csv.DictReader(io.StringIO(txt), delimiter="\t"):
        status = next((v for k, v in row.items() if k and k.lower().startswith("status")), "")
        if status != "Active" or (row.get("fulfillment-channel") or "DEFAULT") != "DEFAULT":
            continue
        sku = str(row.get("seller-sku") or "").strip()
        if sku:
            try:
                result[sku] = int(float(row.get("quantity") or 0))
            except ValueError:
                continue
    return result


# ─────────────────────────────────────────────────────────────────────────────
# Job principal
# ─────────────────────────────────────────────────────────────────────────────

# ─────────────────────────────────────────────────────────────────────────────
# Kits (formato E): referência por COMPONENTE, igual ao Bling/Horus
#   kit = min( floor((Shinsei + AKG do componente) / qtd) ), piso 0
# Somar o saldo virtual do kit nas duas empresas dá falso 0 quando um componente
# compartilhado (ex.: Ox 20vol) está −1 na AKG mas sobra na Shinsei (28/11/2026).
# ─────────────────────────────────────────────────────────────────────────────

_kit_estrutura_cache: dict[int, list[tuple[int, float]] | None] = {}
_codigo_por_id_cache: dict[int, str] = {}


def _get_produto_shinsei(pid: int) -> dict | None:
    for _ in range(4):
        try:
            r = requests.get(f"{BLING_BASE}/produtos/{pid}", headers=_bling_hdrs("shinsei"), timeout=25)
            if r.status_code == 429:
                time.sleep(3)
                continue
            time.sleep(0.35)
            return r.json().get("data") if r.ok else None
        except Exception:
            time.sleep(2)
    return None


def _estrutura_kit(pid: int) -> list[tuple[int, float]] | None:
    """[(id_componente, qtd)] do kit no Bling Shinsei; None se não conseguir ler."""
    if pid in _kit_estrutura_cache:
        return _kit_estrutura_cache[pid]
    det = _get_produto_shinsei(pid)
    if det is None:
        return None  # não cacheia falha
    comps = [(int((c.get("produto") or {}).get("id") or 0), float(c.get("quantidade") or 0))
             for c in ((det.get("estrutura") or {}).get("componentes") or [])]
    comps = [c for c in comps if c[0] and c[1] > 0] or None
    _kit_estrutura_cache[pid] = comps
    return comps


_saldo_extra_cache: dict[str, tuple[float, float] | None] = {}


def _get_json(empresa: str, path: str, params: dict | None = None) -> dict | None:
    for _ in range(4):
        try:
            r = requests.get(f"{BLING_BASE}{path}", headers=_bling_hdrs(empresa), params=params, timeout=25)
            if r.status_code == 429:
                time.sleep(3)
                continue
            time.sleep(0.35)
            return r.json() if r.ok else None
        except Exception:
            time.sleep(2)
    return None


def _expandir_variacoes(empresa: str, dados: dict) -> int:
    """Variações-filhas não vêm na listagem /produtos: busca o detalhe de cada pai V
    (traz id, codigo, formato e saldoVirtualTotal de cada variação) e adiciona ao dict.
    Retorna quantas variações foram adicionadas."""
    n = 0
    pais = [(k, v) for k, v in list(dados.items()) if v.get("formato") == "V" and v.get("id")]
    for cod_pai, info in pais:
        d = _get_json(empresa, f"/produtos/{info['id']}")
        for v in ((d or {}).get("data") or {}).get("variacoes") or []:
            cod = str(v.get("codigo") or "").strip()
            if not cod or cod in dados or v.get("situacao") not in (None, "A"):
                continue
            dados[cod] = {
                "saldo": float(((v.get("estoque") or {}).get("saldoVirtualTotal")) or 0),
                "nome": str(v.get("nome") or "")[:80],
                "formato": v.get("formato", ""),
                "id": v.get("id"),
                "pai": cod_pai,
            }
            n += 1
    return n


def _saldo_componente_extra(cid: int, cod: str) -> tuple[float, float] | None:
    """(saldo Shinsei, saldo AKG) de componente fora da listagem (ex.: variação). Cache por execução."""
    if cod in _saldo_extra_cache:
        return _saldo_extra_cache[cod]
    d = _get_json("shinsei", "/estoques/saldos", {"idsProdutos[]": cid})
    linhas = (d or {}).get("data") or []
    if d is None:
        return None  # falha de API: não cacheia
    shin = float((linhas[0].get("saldoVirtualTotal") if linhas else 0) or 0)
    a = _get_json("akg", "/produtos", {"codigo": cod, "limite": 5})
    akg_s = 0.0
    for p in ((a or {}).get("data") or []):
        if str(p.get("codigo") or "").strip() == cod:
            akg_s = float(((p.get("estoque") or {}).get("saldoVirtualTotal")) or 0)
            break
    _saldo_extra_cache[cod] = (shin, akg_s)
    return shin, akg_s


def _ref_kit(kit_id: int, shinsei: dict, akg: dict, codigo_por_id: dict) -> float | None:
    comps = _estrutura_kit(kit_id)
    if not comps:
        return None
    possiveis = []
    for cid, qtd in comps:
        cod = codigo_por_id.get(cid) or _codigo_por_id_cache.get(cid)
        if not cod:
            det = _get_produto_shinsei(cid)
            cod = str((det or {}).get("codigo") or "").strip()
            if not cod:
                return None
            _codigo_por_id_cache[cid] = cod
        shin = (shinsei.get(cod) or {}).get("saldo")
        akg_s = (akg.get(cod) or {}).get("saldo")
        if shin is None:
            # Variação (filha) não vem na listagem /produtos → busca saldo direto
            extra = _saldo_componente_extra(cid, cod)
            if extra is None:
                return None
            shin, akg_extra = extra
            if akg_s is None:
                akg_s = akg_extra
        tot = shin + (akg_s or 0)
        possiveis.append(math.floor(tot / qtd))
    return float(max(0, min(possiveis)))


def _job_estoque_universal():
    _eu_cache.clear()
    _eu_cache.update({
        "status": "em_andamento",
        "iniciado_em": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "etapa": "coletando Bling Shinsei",
        "total_skus_shinsei": 0,
        "total_divergencias": 0,
        "canais": {},
        "skus": [],
    })

    # 1. Bling Shinsei (fonte de verdade)
    _eu_cache["etapa"] = "coletando Bling Shinsei"
    shinsei = _coletar_bling("shinsei")
    _eu_cache["total_skus_shinsei"] = len(shinsei)
    _eu_cache["canais"]["bling_shinsei"] = {"total": len(shinsei), "ok": True}

    # 2. Bling AKG
    _eu_cache["etapa"] = "coletando Bling AKG"
    akg = _coletar_bling("akg")
    _eu_cache["canais"]["bling_akg"] = {"total": len(akg), "ok": True}

    # 2b. Variações-filhas (fora da listagem) — auditadas pelo código de cada variação
    _eu_cache["etapa"] = "expandindo variações"
    _eu_cache["variacoes_shinsei"] = _expandir_variacoes("shinsei", shinsei)
    _eu_cache["variacoes_akg"] = _expandir_variacoes("akg", akg)
    _eu_cache["total_skus_shinsei"] = len(shinsei)

    # 3. ML Shinsei
    _eu_cache["etapa"] = "coletando ML Shinsei"
    codigos_bling = set(shinsei) | set(akg)
    ml_shin = _coletar_ml("shinsei", codigos_bling)
    _eu_cache["canais"]["ml_shinsei"] = {"total": len(ml_shin), "ok": bool(ml_shin)}

    # 4. ML AKG
    _eu_cache["etapa"] = "coletando ML AKG"
    ml_akg_data = _coletar_ml("akg", codigos_bling)
    _eu_cache["canais"]["ml_akg"] = {"total": len(ml_akg_data), "ok": bool(ml_akg_data)}

    # 5. Shopify
    _eu_cache["etapa"] = "coletando Shopify"
    shopify = _coletar_shopify()
    _eu_cache["canais"]["shopify"] = {"total": len(shopify), "ok": bool(shopify)}

    # 6. Shopee Shinsei
    _eu_cache["etapa"] = "coletando Shopee"
    shopee = _coletar_shopee()
    _eu_cache["canais"]["shopee"] = {"total": len(shopee), "ok": bool(shopee)}

    # 6b. Amazon Shinsei (ofertas ativas, envio próprio)
    _eu_cache["etapa"] = "coletando Amazon"
    amazon = _coletar_amazon()
    _eu_cache["canais"]["amazon"] = {"total": len(amazon), "ok": bool(amazon)}

    # 7. Cruzamento — iterar sobre todos os SKUs Shinsei
    # 7a. Kits presentes em algum canal → referência por componente
    _eu_cache["etapa"] = "calculando kits por componente"
    _saldo_extra_cache.clear()  # saldo muda entre execuções; estrutura/código ficam em cache
    codigo_por_id = {int(v["id"]): k for k, v in shinsei.items() if v.get("id")}
    ref_kits: dict[str, float] = {}
    kits_sem_estrutura = 0
    for sku, info in shinsei.items():
        if info.get("formato") != "E" or not info.get("id"):
            continue
        if not (ml_shin.get(sku) or ml_akg_data.get(sku) or sku in shopify or sku in shopee or sku in amazon):
            continue
        rk = _ref_kit(int(info["id"]), shinsei, akg, codigo_por_id)
        if rk is None:
            kits_sem_estrutura += 1
        else:
            ref_kits[sku] = rk
    _eu_cache["kits_por_componente"] = len(ref_kits)
    _eu_cache["kits_sem_estrutura"] = kits_sem_estrutura

    _eu_cache["etapa"] = "cruzando dados"
    skus_result = []
    divergencias = 0
    resumo_risco = {"acima": 0, "abaixo": 0}
    por_canal: dict[str, dict] = {}

    for sku, shin_info in shinsei.items():
        shin_saldo = shin_info["saldo"]

        # Canais e seus saldos — ML retorna {"qty": N, "item_ids": [...]}
        akg_saldo      = akg.get(sku, {}).get("saldo")          # None = não cadastrado
        # Referência dos canais = depósito MULTIEMPRESA (Geral Shinsei + Geral AKG).
        # Confirmado 28/11: Shopify/Shopee/ML batem com a soma (ex.: 42+2=44, 22-4=18).
        # A API do Bling devolve 0 para o depósito multiempresa, então somamos aqui.
        # Canal não mostra negativo → piso 0. Kits: por componente (ref_kits).
        ref = ref_kits.get(sku)
        ref_fonte = "kit_componentes" if ref is not None else "soma_empresas"
        if ref is None:
            ref = max(0.0, shin_saldo + (akg_saldo or 0))
        ml_shin_info   = ml_shin.get(sku)
        ml_akg_info    = ml_akg_data.get(sku)
        # Exibe o anúncio mais distante da referência (o que precisa de atenção)
        def _pior(info):
            if not info:
                return None
            qs = list((info.get("qtys") or {}).values()) or [info["qty"]]
            return max(qs, key=lambda q: abs(q - ref))
        ml_shin_qty    = _pior(ml_shin_info)
        ml_akg_qty     = _pior(ml_akg_info)
        ml_shin_ids    = ml_shin_info["item_ids"] if ml_shin_info else []
        ml_akg_ids     = ml_akg_info["item_ids"]  if ml_akg_info  else []
        shopify_qty    = shopify.get(sku)
        shopee_qty     = shopee.get(sku)
        amazon_qty     = amazon.get(sku)

        # Detectar divergências (canal presente mas diferente do multiempresa)
        canais_divergentes = []
        # ML: diverge se QUALQUER anúncio do SKU estiver diferente
        if ml_shin_info and any(q != ref for q in (ml_shin_info.get("qtys") or {"_": ml_shin_qty}).values()):
            canais_divergentes.append("ml_shinsei")
        if ml_akg_info and any(q != ref for q in (ml_akg_info.get("qtys") or {"_": ml_akg_qty}).values()):
            canais_divergentes.append("ml_akg")
        if shopify_qty is not None and shopify_qty != ref:
            canais_divergentes.append("shopify")
        if shopee_qty is not None and shopee_qty != ref:
            canais_divergentes.append("shopee")
        if amazon_qty is not None and amazon_qty != ref:
            canais_divergentes.append("amazon")

        # Canais onde o SKU não foi encontrado
        canais_ausentes = []
        if akg_saldo is None:
            canais_ausentes.append("bling_akg")
        if ml_shin_qty is None:
            canais_ausentes.append("ml_shinsei")
        if ml_akg_qty is None:
            canais_ausentes.append("ml_akg")
        if shopify_qty is None:
            canais_ausentes.append("shopify")
        if shopee_qty is None:
            canais_ausentes.append("shopee")
        if amazon_qty is None:
            canais_ausentes.append("amazon")

        # Pai com variações (V): o anúncio informa a SOMA das variações sob o código
        # do pai; não há saldo próprio para comparar. As variações são auditadas
        # pelo código de cada uma (etapa 2b).
        if shin_info.get("formato") == "V":
            canais_divergentes = []
            ref_fonte = "pai_variacoes"

        tem_divergencia = bool(canais_divergentes)
        # Classificação: canal ACIMA do real = risco de vender sem estoque;
        # só ABAIXO = perda de venda (não vende o que tem).
        _qty_canal = {"ml_shinsei": ml_shin_info, "ml_akg": ml_akg_info,
                      "shopify": shopify_qty, "shopee": shopee_qty, "amazon": amazon_qty}
        excesso = 0.0
        falta = 0.0
        for c in canais_divergentes:
            v = _qty_canal[c]
            qs = list((v.get("qtys") or {"_": v["qty"]}).values()) if isinstance(v, dict) else [v]
            for q in qs:
                excesso = max(excesso, q - ref)
                falta = max(falta, ref - q)
        risco = "acima" if excesso > 0 else ("abaixo" if tem_divergencia else None)
        if tem_divergencia:
            divergencias += 1
            resumo_risco[risco] += 1
            for c in canais_divergentes:
                v = _qty_canal[c]
                qs = list((v.get("qtys") or {"_": v["qty"]}).values()) if isinstance(v, dict) else [v]
                por_canal.setdefault(c, {"acima": 0, "abaixo": 0})[
                    "acima" if any(q > ref for q in qs) else "abaixo"] += 1

        skus_result.append({
            "sku": sku,
            "nome": shin_info["nome"],
            "formato": shin_info["formato"],
            "pai": shin_info.get("pai"),     # código do pai V, se for variação
            "bling_shinsei": shin_saldo,
            "bling_akg":     akg_saldo,
            "multiempresa":  ref,            # referência dos canais (Geral Shinsei + Geral AKG)
            "ref_fonte":     ref_fonte,      # kit_componentes | soma_empresas
            "ml_shinsei":    ml_shin_qty,
            "ml_akg":        ml_akg_qty,
            "ml_shinsei_ids": ml_shin_ids,   # MLBs do canal Shinsei com divergência
            "ml_akg_ids":     ml_akg_ids,    # MLBs do canal AKG com divergência
            "shopify":       shopify_qty,
            "shopee":        shopee_qty,
            "amazon":        amazon_qty,
            "divergencias":  canais_divergentes,
            "ausentes":      canais_ausentes,
            "tem_divergencia": tem_divergencia,
            "risco":         risco,          # acima (vende sem ter) | abaixo (perde venda) | None
            "excesso":       excesso,        # maior unidade a mais anunciada
            "falta":         falta,          # maior unidade a menos anunciada
        })

    _eu_cache["total_divergencias"] = divergencias
    _eu_cache["divergencias_risco"] = resumo_risco["acima"]
    _eu_cache["divergencias_perda"] = resumo_risco["abaixo"]
    _eu_cache["divergencias_por_canal"] = por_canal
    _eu_cache["skus"] = skus_result
    _eu_cache["status"] = "concluido"
    _eu_cache["etapa"] = "concluido"
    _eu_cache["concluido_em"] = time.strftime("%Y-%m-%dT%H:%M:%S")


# ─────────────────────────────────────────────────────────────────────────────
# Endpoints
# ─────────────────────────────────────────────────────────────────────────────

@router.post("/estoque-universal/iniciar")
def iniciar_estoque_universal():
    """
    Dispara o job de coleta e cruzamento de estoque em todos os canais.
    Pode demorar 3–10 minutos dependendo do volume.
    Acompanhe em GET /estoque-universal/resultado
    """
    if _eu_cache.get("status") == "em_andamento":
        return {"ok": False, "msg": "Job já em andamento", "etapa": _eu_cache.get("etapa")}

    t = threading.Thread(target=_job_estoque_universal, daemon=True)
    t.start()
    return {"ok": True, "msg": "Job iniciado em background", "resultado_em": "/estoque-universal/resultado"}


@router.get("/estoque-universal/resultado")
def resultado_estoque_universal(apenas_divergencias: bool = False):
    """
    Retorna o resultado do último job de estoque universal.
    apenas_divergencias=true filtra apenas SKUs com diferença entre canais.
    """
    if not _eu_cache:
        return {"ok": False, "msg": "Nenhum job iniciado. Use POST /estoque-universal/iniciar"}

    resp = {k: v for k, v in _eu_cache.items() if k != "skus"}
    skus = _eu_cache.get("skus", [])
    if apenas_divergencias:
        skus = [s for s in skus if s.get("tem_divergencia")]
    resp["skus"] = skus
    resp["total_retornado"] = len(skus)
    return {"ok": True, **resp}


@router.get("/estoque-universal/status")
def status_estoque_universal():
    """Retorna apenas o status/progresso do job (sem os dados dos SKUs)."""
    if not _eu_cache:
        return {"ok": False, "msg": "Nenhum job iniciado"}
    return {
        "ok": True,
        "status": _eu_cache.get("status"),
        "etapa": _eu_cache.get("etapa"),
        "total_skus_shinsei": _eu_cache.get("total_skus_shinsei", 0),
        "total_divergencias": _eu_cache.get("total_divergencias", 0),
        "divergencias_risco": _eu_cache.get("divergencias_risco"),
        "divergencias_perda": _eu_cache.get("divergencias_perda"),
        "divergencias_por_canal": _eu_cache.get("divergencias_por_canal", {}),
        "canais": _eu_cache.get("canais", {}),
        "iniciado_em": _eu_cache.get("iniciado_em"),
        "concluido_em": _eu_cache.get("concluido_em"),
    }
