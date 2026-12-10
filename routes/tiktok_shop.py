"""
TikTok Shop — rotas FastAPI (via Bling Shinsei)
Prefix: /tiktok

idLoja: 206293681 | tipoIntegracao: "TikTok Shop"

Endpoints:
  GET  /tiktok/status                — estado da integração
  GET  /tiktok/anuncios              — listar anúncios TikTok no Bling
  GET  /tiktok/anuncios/{id}         — detalhe de um anúncio
  POST /tiktok/anuncios              — publicar produto no TikTok Shop
  PUT  /tiktok/anuncios/{id}/preco   — atualizar preço de anúncio
  POST /tiktok/anuncios/lote         — publicar vários produtos em lote
  GET  /tiktok/pedidos               — listar pedidos TikTok
  GET  /tiktok/anuncios/status       — status do job de publicação em lote
  POST /tiktok/precos-override        — definir preços TikTok fixos por SKU (bypass fórmula)
  GET  /tiktok/precos-override        — listar todos os overrides de preço
  DELETE /tiktok/precos-override/{sku} — remover override de um SKU
"""
import logging
import sqlite3
import time
import threading
from pathlib import Path
from typing import Optional, List, Dict

from fastapi import APIRouter, Depends, HTTPException, Query, BackgroundTasks, Body
from pydantic import BaseModel

from auth import api_key_dep as verificar_api_key
import services.tiktok_shop as tiktok

# ── Banco de dados de overrides de preço ─────────────────────────────────
_DB_PATH = Path(__file__).parent.parent / "data" / "tiktok_price_overrides.db"
_DB_PATH.parent.mkdir(exist_ok=True)


def _get_db():
    conn = sqlite3.connect(str(_DB_PATH))
    conn.row_factory = sqlite3.Row
    return conn


def _init_db():
    with _get_db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS price_overrides (
                sku TEXT PRIMARY KEY,
                nome TEXT,
                preco_tiktok REAL NOT NULL,
                updated_at TEXT DEFAULT (datetime('now'))
            )
        """)
        conn.commit()


_init_db()


def _load_overrides() -> Dict[str, float]:
    """Retorna dict {sku: preco_tiktok} de todos os overrides."""
    try:
        with _get_db() as conn:
            rows = conn.execute("SELECT sku, preco_tiktok FROM price_overrides").fetchall()
            return {r["sku"]: r["preco_tiktok"] for r in rows}
    except Exception:
        return {}

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/tiktok", tags=["TikTok Shop"])


# ── Estado do job de publicação em lote ──────────────────────────────────
_job: dict = {
    "rodando": False, "concluido": False, "erro": None,
    "total": 0, "processados": 0, "publicados": 0, "erros_n": 0,
    "iniciado_em": None, "concluido_em": None, "erros_lista": [],
}
_job_lock = threading.Lock()


# ── Endpoints ─────────────────────────────────────────────────────────────

@router.get("/status")
def tiktok_status():
    return tiktok.status()


@router.get("/anuncios")
def listar_anuncios(
    pagina: int = 1,
    limite: int = 100,
    todos: bool = False,
    _=Depends(verificar_api_key),
):
    try:
        if todos:
            data = tiktok.listar_todos_anuncios()
            return {"total": len(data), "data": data}
        return tiktok.listar_anuncios(pagina=pagina, limite=limite)
    except Exception as e:
        raise HTTPException(500, str(e))


# ATENÇÃO: rotas estáticas DEVEM vir ANTES de /anuncios/{anuncio_id}

# Estado do job de preview (separado do job de publicação)
_preview_job: dict = {
    "rodando": False, "concluido": False, "erro": None,
    "total_ativos": 0, "processados": 0, "produtos": [],
    "iniciado_em": None, "concluido_em": None,
}
_preview_lock = threading.Lock()


def _preview_lote_bg(limite: int, dias_vendas: int):
    """
    Roda em background: rankeia por liquidez, resolve custo via 2 estratégias:
    1. precoCusto da listagem (campo direto) — sem calls individuais
    2. Para custo=0 na lista: GET /produtos/{id} com 3 camadas (composição > fornecedor > estoque)
    Ranking: detalhe dos últimos 3 páginas de pedidos (itens estão só no detalhe, não na lista).
    """
    global _preview_job
    with _preview_lock:
        _preview_job.update({
            "rodando": True, "concluido": False, "erro": None,
            "total_ativos": 0, "processados": 0, "produtos": [],
            "iniciado_em": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        })

    try:
        from bling_client import BlingClient
        client = BlingClient()

        # 1. Listar todos os produtos ativos — precoCusto JÁ VEM na listagem
        produtos_raw = []
        pagina = 1
        while True:
            resp = client._get("/produtos", {"pagina": pagina, "limite": 100, "situacao": "A"})
            data = resp.get("data", []) if isinstance(resp, dict) else []
            produtos_raw.extend(data)
            if len(data) < 100:
                break
            pagina += 1
            time.sleep(0.2)

        _preview_job["total_ativos"] = len(produtos_raw)

        # 2. Ranking de vendas — busca detalhe dos pedidos (itens só vêm no detalhe)
        from datetime import datetime, timedelta
        data_ini = (datetime.now() - timedelta(days=dias_vendas)).strftime("%Y-%m-%d")
        ranking: dict = {}
        for pag in range(1, 4):  # 3 páginas = até 300 pedidos recentes
            try:
                r = client._get("/pedidos/vendas", {"pagina": pag, "limite": 100, "dataInicio": data_ini})
                pedidos = r.get("data", []) if isinstance(r, dict) else []
                if not pedidos:
                    break
                for p in pedidos:
                    try:
                        det = client._get(f"/pedidos/vendas/{p['id']}")
                        itens = (det.get("data") or {}).get("itens") or []
                        for item in itens:
                            pid = (item.get("produto") or {}).get("id")
                            qtd = float(item.get("quantidade") or 1)
                            if pid:
                                ranking[pid] = ranking.get(pid, 0) + qtd
                        time.sleep(0.1)
                    except Exception:
                        pass
                if len(pedidos) < 100:
                    break
                time.sleep(0.2)
            except Exception:
                break

        # 3. Filtrar produtos com custo direto na listagem (precoCusto > 0)
        #    Produtos sem custo na lista (kits virtuais, etc.) recebem custo via detalhe
        produtos_com_custo = []
        sem_custo_lista = []
        for prod in produtos_raw:
            custo_lista = float(prod.get("precoCusto") or 0)
            if custo_lista > 0:
                produtos_com_custo.append({**prod, "_custo_direto": custo_lista})
            else:
                sem_custo_lista.append(prod)

        logger.info(f"TikTok preview: {len(produtos_com_custo)} com custo na lista, "
                    f"{len(sem_custo_lista)} sem custo na lista")

        # 4. Para produtos sem custo na lista, tentar detalhe (3 camadas) até completar o limite
        #    Limita a 200 calls de detalhe extra para não extrapolar o tempo
        MAX_DETALHE_EXTRA = 200
        detalhe_feitos = 0
        for prod in sem_custo_lista:
            if len(produtos_com_custo) >= limite * 3:  # já temos candidatos suficientes
                break
            if detalhe_feitos >= MAX_DETALHE_EXTRA:
                break
            try:
                det = client._get(f"/produtos/{prod['id']}")
                prod_det = det.get("data", {}) if isinstance(det, dict) else {}
                custo = _extrair_custo_bling_client(prod_det, client)
                if custo > 0:
                    produtos_com_custo.append({**prod, "_custo_direto": custo})
                detalhe_feitos += 1
                time.sleep(0.15)
            except Exception:
                detalhe_feitos += 1

        # 5. Ordenar por vendas (liquidez) e cortar no limite
        produtos_com_custo.sort(key=lambda p: ranking.get(p["id"], 0), reverse=True)
        selecionados = produtos_com_custo[:limite]

        embalagem, imposto, markup = 0.50, 4.0, 1.33
        resultado = []

        for pos, prod in enumerate(selecionados, start=1):
            prod_id = prod["id"]
            sku = prod.get("codigo", "")
            nome = prod.get("nome", "")
            qtd_vendida = ranking.get(prod_id, 0)
            custo = float(prod.get("_custo_direto", 0))
            preco_tiktok = round((custo + embalagem) * (1 + imposto / 100) * markup, 2) if custo > 0 else None
            obs = "" if custo > 0 else "sem custo"

            resultado.append({
                "pos": pos, "sku": sku, "nome": nome,
                "qtd_vendida_90d": int(qtd_vendida),
                "custo": round(custo, 2),
                "preco_tiktok": preco_tiktok,
                "obs": obs,
            })
            _preview_job["processados"] = pos

        _preview_job.update({
            "rodando": False, "concluido": True,
            "concluido_em": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "produtos": resultado,
            "com_custo_lista": len(produtos_com_custo),
            "sem_custo": sum(1 for r in resultado if not r["preco_tiktok"]),
            "possiveis_descontinuados": 0,
            "formula": f"(custo + {embalagem}) * {1 + imposto/100:.4f} * {markup}",
        })
        logger.info(f"TikTok preview-lote concluído: {len(resultado)} produtos")

    except Exception as e:
        _preview_job.update({"rodando": False, "erro": str(e)})
        logger.error(f"TikTok preview-lote erro: {e}")


def _extrair_custo_bling_client(prod_det: dict, client) -> float:
    """Resolve custo via BlingClient nas 3 camadas: composição > fornecedor > estoque."""
    # Camada 1: composição (kit) — estrutura pode ser dict ou string "P"/"K"
    estrutura = prod_det.get("estrutura") or {}
    if not isinstance(estrutura, dict):
        estrutura = {}
    componentes = estrutura.get("componentes") or []
    if isinstance(componentes, list) and componentes:
        total = 0.0
        for comp in componentes:
            if not isinstance(comp, dict):
                continue
            custo_unit = float(comp.get("precoCusto") or 0)
            qtde = float(comp.get("quantidade") or 1)
            prod_comp = comp.get("produto") or {}
            if custo_unit == 0 and isinstance(prod_comp, dict) and prod_comp.get("id"):
                try:
                    det2 = client._get(f"/produtos/{prod_comp['id']}")
                    custo_unit = _extrair_custo_simples_client(det2.get("data", {}))
                except Exception:
                    pass
            total += custo_unit * qtde
        if total > 0:
            return total
    return _extrair_custo_simples_client(prod_det)


def _extrair_custo_simples_client(prod: dict) -> float:
    """Camadas 2 e 3: fornecedor padrão e estoque/NF."""
    if not isinstance(prod, dict):
        return 0.0
    fornecedores = prod.get("fornecedores") or []
    if not isinstance(fornecedores, list):
        fornecedores = []
    # Fornecedor padrão primeiro
    for forn in fornecedores:
        if not isinstance(forn, dict):
            continue
        if forn.get("padrao") or forn.get("padrão"):
            c = float(forn.get("precoCusto") or 0)
            if c > 0:
                return c
    # Qualquer fornecedor com custo
    for forn in fornecedores:
        if not isinstance(forn, dict):
            continue
        c = float(forn.get("precoCusto") or 0)
        if c > 0:
            return c
    # Estoque (última NF)
    estoque = prod.get("estoque") or {}
    if isinstance(estoque, dict):
        c = float(estoque.get("precoCusto") or estoque.get("precoCompra") or 0)
        if c > 0:
            return c
    # Campos raiz
    return float(prod.get("precoCusto") or prod.get("precoCompra") or 0)


@router.get("/anuncios/status")
def status_lote(_=Depends(verificar_api_key)):
    return _job


@router.get("/anuncios/preview-lote")
def preview_lote_status(_=Depends(verificar_api_key)):
    """Retorna o estado atual do job de preview. Use POST /tiktok/anuncios/preview-lote para iniciar."""
    return _preview_job


@router.post("/anuncios/preview-lote")
def iniciar_preview_lote(
    limite: int = Query(300),
    dias_vendas: int = Query(90),
    background_tasks: BackgroundTasks = BackgroundTasks(),
    _=Depends(verificar_api_key),
):
    """Inicia preview em background. Consulte GET /tiktok/anuncios/preview-lote para resultados."""
    if _preview_job["rodando"]:
        raise HTTPException(409, "Preview já está rodando")
    background_tasks.add_task(_preview_lote_bg, limite, dias_vendas)
    return {"ok": True, "mensagem": f"Preview iniciado (top {limite}, últimos {dias_vendas}d). Consulte GET /tiktok/anuncios/preview-lote"}


@router.get("/anuncios/{anuncio_id}")
def detalhe_anuncio(anuncio_id: int, _=Depends(verificar_api_key)):
    try:
        return tiktok.buscar_anuncio(anuncio_id)
    except Exception as e:
        raise HTTPException(500, str(e))


class PublicarRequest(BaseModel):
    produto_id: int
    preco: float
    titulo: Optional[str] = None


@router.post("/anuncios")
def publicar_anuncio(body: PublicarRequest, _=Depends(verificar_api_key)):
    try:
        return tiktok.criar_anuncio(body.produto_id, body.preco, body.titulo)
    except Exception as e:
        raise HTTPException(500, str(e))


class AtualizarPrecoRequest(BaseModel):
    preco: float


@router.put("/anuncios/{anuncio_id}/preco")
def atualizar_preco(anuncio_id: int, body: AtualizarPrecoRequest, _=Depends(verificar_api_key)):
    try:
        return tiktok.atualizar_preco_anuncio(anuncio_id, body.preco)
    except Exception as e:
        raise HTTPException(500, str(e))


# ── Endpoints de override de preço ───────────────────────────────────────

class OverrideRequest(BaseModel):
    overrides: Dict[str, float]          # {sku: preco_tiktok}
    nomes: Optional[Dict[str, str]] = None  # {sku: nome} — opcional, para referência


@router.post("/precos-override")
def salvar_overrides(body: OverrideRequest, _=Depends(verificar_api_key)):
    """Salva overrides de preço TikTok. Esses preços são usados diretamente no lote, bypass da fórmula."""
    if not body.overrides:
        raise HTTPException(400, "Nenhum override fornecido")
    nomes = body.nomes or {}
    with _get_db() as conn:
        for sku, preco in body.overrides.items():
            conn.execute(
                """INSERT INTO price_overrides (sku, nome, preco_tiktok, updated_at)
                   VALUES (?, ?, ?, datetime('now'))
                   ON CONFLICT(sku) DO UPDATE SET
                     preco_tiktok=excluded.preco_tiktok,
                     nome=excluded.nome,
                     updated_at=excluded.updated_at""",
                (str(sku), nomes.get(sku, ""), float(preco))
            )
        conn.commit()
    return {"ok": True, "salvos": len(body.overrides)}


@router.get("/precos-override")
def listar_overrides(_=Depends(verificar_api_key)):
    """Lista todos os overrides de preço TikTok configurados."""
    with _get_db() as conn:
        rows = conn.execute(
            "SELECT sku, nome, preco_tiktok, updated_at FROM price_overrides ORDER BY updated_at DESC"
        ).fetchall()
    return {"total": len(rows), "data": [dict(r) for r in rows]}


@router.delete("/precos-override/{sku}")
def remover_override(sku: str, _=Depends(verificar_api_key)):
    """Remove override de preço para um SKU específico."""
    with _get_db() as conn:
        conn.execute("DELETE FROM price_overrides WHERE sku=?", (sku,))
        conn.commit()
    return {"ok": True, "sku": sku}


@router.delete("/precos-override")
def limpar_overrides(_=Depends(verificar_api_key)):
    """Remove TODOS os overrides de preço."""
    with _get_db() as conn:
        count = conn.execute("SELECT COUNT(*) FROM price_overrides").fetchone()[0]
        conn.execute("DELETE FROM price_overrides")
        conn.commit()
    return {"ok": True, "removidos": count}


class LoteRequest(BaseModel):
    skus: Optional[List[str]] = None            # Se vazio, processa todos os produtos ativos
    excluir_skus: Optional[List[str]] = None    # SKUs a excluir do lote mesmo que estejam ativos
    embalagem: float = 0.50                     # Custo embalagem por produto (R$)
    imposto: float = 4.0                        # Imposto % (ex: 4.0 = 4%)
    markup: float = 1.33                        # Multiplicador de markup (ex: 1.33 = 33%)
    limite: int = 300                           # Limite de anúncios (TikTok BR: 300 para contas novas)
    frete_logistico: float = 0.0                # Custo de envio por pedido (R$) — somado ao custo base antes do markup


def _extrair_custo_bling(prod_detail: dict, hdrs: dict, req) -> float:
    """
    3 camadas de custo (ordem de prioridade):
    1. Composição (kit): soma precoCusto * qtde de cada componente
    2. Fornecedor padrão: fornecedores[padrão=true].precoCusto
    3. Estoque (última NF): estoque.precoCusto
    """
    BASE = "https://api.bling.com.br/Api/v3"

    # Camada 3: composição — estrutura do produto
    estrutura = prod_detail.get("estrutura") or {}
    componentes = estrutura.get("componentes") or []
    if componentes:
        total = 0.0
        for comp in componentes:
            custo_unit = float(comp.get("precoCusto") or 0)
            qtde = float(comp.get("quantidade") or 1)
            # Se o componente não tem custo direto, busca pelo id
            if custo_unit == 0 and comp.get("produto", {}).get("id"):
                try:
                    r2 = req.get(f"{BASE}/produtos/{comp['produto']['id']}", headers=hdrs, timeout=20)
                    comp_det = r2.json().get("data", {})
                    custo_unit = _extrair_custo_simples(comp_det, hdrs, req)
                except Exception:
                    pass
            total += custo_unit * qtde
        if total > 0:
            return total

    return _extrair_custo_simples(prod_detail, hdrs, req)


def _extrair_custo_simples(prod: dict, hdrs: dict, req) -> float:
    """Camadas 1 e 2 para produto simples."""
    # Camada 2: fornecedor padrão
    for forn in (prod.get("fornecedores") or []):
        if forn.get("padrao") or forn.get("padrão"):
            custo = float(forn.get("precoCusto") or 0)
            if custo > 0:
                return custo
    # Qualquer fornecedor com custo preenchido
    for forn in (prod.get("fornecedores") or []):
        custo = float(forn.get("precoCusto") or 0)
        if custo > 0:
            return custo

    # Camada 1: estoque.precoCusto (última NF entrada)
    estoque = prod.get("estoque") or {}
    custo = float(estoque.get("precoCusto") or estoque.get("precoCompra") or 0)
    if custo > 0:
        return custo

    # Fallback: campos raiz
    return float(prod.get("precoCusto") or prod.get("precoCompra") or 0)


def _ranking_vendas_bling(hdrs: dict, req, dias: int = 90) -> dict:
    """Retorna dict {produto_id: qtd_vendida} com ranking dos últimos N dias."""
    from datetime import datetime, timedelta
    BASE = "https://api.bling.com.br/Api/v3"
    data_ini = (datetime.now() - timedelta(days=dias)).strftime("%Y-%m-%d")
    ranking: dict = {}
    pagina = 1
    while pagina <= 20:  # max 2000 pedidos
        try:
            r = req.get(
                f"{BASE}/pedidos/vendas",
                params={"pagina": pagina, "limite": 100, "dataInicio": data_ini},
                headers=hdrs, timeout=30,
            )
            pedidos = r.json().get("data", [])
            if not pedidos:
                break
            for p in pedidos:
                for item in (p.get("itens") or []):
                    pid = (item.get("produto") or {}).get("id")
                    qtd = float(item.get("quantidade") or 1)
                    if pid:
                        ranking[pid] = ranking.get(pid, 0) + qtd
            if len(pedidos) < 100:
                break
            pagina += 1
            time.sleep(0.25)
        except Exception:
            break
    return ranking


def _publicar_lote_bg(skus: Optional[List[str]], excluir_skus: Optional[List[str]], embalagem: float, imposto: float, markup: float, limite: int, frete_logistico: float = 0.0):
    """
    Precifica e publica produtos no TikTok Shop via Bling.
    Fórmula: preco_venda = (custo + embalagem) * (1 + imposto/100) * markup
    Custo: 3 camadas — composição > fornecedor padrão > estoque/NF
    """
    global _job
    import requests as _req

    with _job_lock:
        _job.update({
            "rodando": True, "concluido": False, "erro": None,
            "total": 0, "processados": 0, "publicados": 0, "erros_n": 0,
            "sem_custo": 0, "erros_lista": [],
            "iniciado_em": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "formula": f"(custo + {embalagem}) * {1 + imposto/100:.4f} * {markup}",
        })

    try:
        from bling_client import BlingClient
        client = BlingClient()

        # 1. Listar todos os produtos ativos via BlingClient
        ids_para_processar = []
        pagina = 1
        while True:
            resp = client._get("/produtos", {"pagina": pagina, "limite": 100, "situacao": "A"})
            data = resp.get("data", [])
            for p in data:
                sku = p.get("codigo")
                if skus and sku not in skus:
                    continue
                if excluir_skus and sku in excluir_skus:
                    continue
                ids_para_processar.append({"id": p["id"], "sku": sku, "nome": p.get("nome", "")})
            if len(data) < 100:
                break
            pagina += 1
            time.sleep(0.3)

        # 2. Ranking de liquidez (vendas últimos 90 dias) via BlingClient
        logger.info("TikTok lote: buscando ranking de vendas para ordenar por liquidez...")
        from datetime import datetime, timedelta
        data_ini = (datetime.now() - timedelta(days=90)).strftime("%Y-%m-%d")
        ranking: dict = {}
        for pag in range(1, 21):
            try:
                r = client._get("/pedidos/vendas", {"pagina": pag, "limite": 100, "dataInicio": data_ini})
                pedidos = r.get("data", [])
                if not pedidos:
                    break
                for p in pedidos:
                    for item in (p.get("itens") or []):
                        pid = (item.get("produto") or {}).get("id")
                        if pid:
                            ranking[pid] = ranking.get(pid, 0) + float(item.get("quantidade") or 1)
                if len(pedidos) < 100:
                    break
                time.sleep(0.25)
            except Exception:
                break

        ids_para_processar.sort(key=lambda x: ranking.get(x["id"], 0), reverse=True)
        if len(ids_para_processar) > limite:
            logger.info(f"TikTok lote: limitando {len(ids_para_processar)} → {limite} mais líquidos")
            ids_para_processar = ids_para_processar[:limite]

        _job["total"] = len(ids_para_processar)
        _job["limite_aplicado"] = limite
        logger.info(f"TikTok lote: {len(ids_para_processar)} produtos a precificar (top {limite} por liquidez)")

        # Carregar overrides de preço (bypass da fórmula para produtos precificados manualmente)
        price_overrides = _load_overrides()
        override_count = sum(1 for item in ids_para_processar if item.get("sku") in price_overrides)
        logger.info(f"TikTok lote: {override_count} produtos com preço override (bypass fórmula)")

        for item in ids_para_processar:
            prod_id = item["id"]
            sku = item["sku"]

            try:
                # Verificar override primeiro — bypassa completamente a fórmula
                if sku and sku in price_overrides:
                    preco_tiktok = round(float(price_overrides[sku]), 2)
                    tiktok.criar_anuncio(prod_id, preco_tiktok)
                    _job["publicados"] += 1
                    logger.debug(f"TikTok [{sku}] OVERRIDE → R${preco_tiktok:.2f}")
                    _job["processados"] += 1
                    time.sleep(0.3)
                    continue

                # Busca detalhes completos via BlingClient (fornecedores + estoque + estrutura)
                det = client._get(f"/produtos/{prod_id}")
                prod_det = det.get("data", {})

                custo = _extrair_custo_bling_client(prod_det, client)

                if custo <= 0:
                    _job["sem_custo"] += 1
                    _job["erros_lista"].append({"sku": sku, "erro": "sem custo no Bling"})
                    _job["processados"] += 1
                    time.sleep(0.2)
                    continue

                # Fórmula TikTok: (custo + embalagem + frete_logístico) * (1 + imposto%) * markup
                preco_tiktok = round((custo + embalagem + frete_logistico) * (1 + imposto / 100) * markup, 2)

                tiktok.criar_anuncio(prod_id, preco_tiktok)
                _job["publicados"] += 1
                logger.debug(f"TikTok [{sku}] custo={custo:.2f} → R${preco_tiktok:.2f}")

            except Exception as e:
                _job["erros_n"] += 1
                _job["erros_lista"].append({"sku": sku, "erro": str(e)})

            _job["processados"] += 1
            time.sleep(0.4)

        _job.update({
            "rodando": False, "concluido": True,
            "concluido_em": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        })
        logger.info(
            f"TikTok lote concluído: {_job['publicados']} publicados, "
            f"{_job['sem_custo']} sem custo, {_job['erros_n']} erros"
        )

    except Exception as e:
        _job.update({"rodando": False, "erro": str(e)})
        logger.error(f"TikTok lote erro fatal: {e}")


@router.post("/anuncios/lote")
def publicar_lote(
    body: LoteRequest,
    background_tasks: BackgroundTasks,
    _=Depends(verificar_api_key),
):
    if _job["rodando"]:
        raise HTTPException(409, "Job de publicação em lote já está rodando")
    background_tasks.add_task(
        _publicar_lote_bg,
        body.skus, body.excluir_skus, body.embalagem, body.imposto, body.markup, body.limite, body.frete_logistico,
    )
    return {
        "ok": True,
        "loja_id": tiktok.TIKTOK_LOJA_ID,
        "formula": f"(custo + {body.embalagem} + frete_logistico {body.frete_logistico}) * {1 + body.imposto/100:.4f} * {body.markup}",
        "mensagem": "Publicação em lote iniciada. Consulte GET /tiktok/anuncios/status",
    }


@router.get("/pedidos")
def listar_pedidos(
    pagina: int = 1,
    limite: int = 100,
    situacao: Optional[int] = None,
    _=Depends(verificar_api_key),
):
    try:
        return tiktok.listar_pedidos_tiktok(pagina=pagina, limite=limite, situacao=situacao)
    except Exception as e:
        raise HTTPException(500, str(e))


# ── Diagnóstico Bling lojas ───────────────────────────────────────────────

@router.get("/debug/bling-lojas")
def debug_bling_lojas(empresa: str = "akg", _=Depends(verificar_api_key)):
    """Lista todas as lojas virtuais configuradas no Bling para descobrir idLoja correto."""
    import requests as _req
    hdrs = tiktok._bling_headers(empresa)
    r = _req.get("https://api.bling.com.br/Api/v3/lojas/virtual", headers=hdrs, timeout=15)
    return {"status": r.status_code, "body": r.json() if r.ok else r.text}

@router.get("/debug/bling-anuncios-raw")
def debug_bling_anuncios_raw(empresa: str = "akg", id_loja: int = 0, tipo: str = "TikTok Shop", _=Depends(verificar_api_key)):
    """Chama Bling /anuncios com parâmetros customizáveis para diagnóstico."""
    import requests as _req
    hdrs = tiktok._bling_headers(empresa)
    params = {"tipoIntegracao": tipo, "pagina": 1, "limite": 100}
    if id_loja:
        params["idLoja"] = id_loja
    r = _req.get("https://api.bling.com.br/Api/v3/anuncios", headers=hdrs, params=params, timeout=15)
    return {"status": r.status_code, "params": params, "body": r.json() if r.ok else r.text}


# ── Endpoints AKG ─────────────────────────────────────────────────────────

@router.get("/akg/status")
def tiktok_akg_status():
    return tiktok.status(empresa="akg")


@router.get("/akg/anuncios")
def listar_anuncios_akg(
    pagina: int = 1,
    limite: int = 100,
    todos: bool = False,
    _=Depends(verificar_api_key),
):
    try:
        if todos:
            data = tiktok.listar_todos_anuncios(empresa="akg")
            return {"total": len(data), "data": data}
        return tiktok.listar_anuncios(pagina=pagina, limite=limite, empresa="akg")
    except Exception as e:
        raise HTTPException(500, str(e))


@router.post("/akg/anuncios")
def publicar_anuncio_akg(body: PublicarRequest, _=Depends(verificar_api_key)):
    try:
        return tiktok.criar_anuncio(body.produto_id, body.preco, body.titulo, empresa="akg")
    except Exception as e:
        raise HTTPException(500, str(e))


@router.put("/akg/anuncios/{anuncio_id}/preco")
def atualizar_preco_akg(anuncio_id: int, body: AtualizarPrecoRequest, _=Depends(verificar_api_key)):
    try:
        return tiktok.atualizar_preco_anuncio(anuncio_id, body.preco, empresa="akg")
    except Exception as e:
        raise HTTPException(500, str(e))


@router.get("/akg/pedidos")
def listar_pedidos_akg(
    pagina: int = 1,
    limite: int = 100,
    situacao: Optional[int] = None,
    _=Depends(verificar_api_key),
):
    try:
        return tiktok.listar_pedidos_tiktok(pagina=pagina, limite=limite, situacao=situacao, empresa="akg")
    except Exception as e:
        raise HTTPException(500, str(e))


# ── Shopify → TikTok Publications ─────────────────────────────────────────

import os
import requests as _req

def _shopify_headers():
    token = os.getenv("SHOPIFY_ACCESS_TOKEN", "")
    return {"X-Shopify-Access-Token": token, "Content-Type": "application/json"}

def _shopify_base():
    shop = os.getenv("SHOPIFY_SHOP", "pknw4n-eg")
    domain = shop if "." in shop else f"{shop}.myshopify.com"
    return f"https://{domain}/admin/api/2024-01"

def _shopify_graphql(query: str, variables: dict = None):
    r = _req.post(
        f"{_shopify_base()}/graphql.json",
        headers=_shopify_headers(),
        json={"query": query, "variables": variables or {}},
        timeout=30,
    )
    r.raise_for_status()
    return r.json()


@router.get("/shopify/publications")
def listar_publications(_=Depends(verificar_api_key)):
    """Lista todas as publicações (canais de venda) do Shopify."""
    try:
        r = _req.get(f"{_shopify_base()}/publications.json", headers=_shopify_headers(), timeout=30)
        r.raise_for_status()
        pubs = r.json().get("publications", [])
        return {"total": len(pubs), "publications": [{"id": p["id"], "name": p["name"]} for p in pubs]}
    except Exception as e:
        raise HTTPException(500, str(e))


@router.post("/shopify/publicar-tiktok")
def publicar_todos_no_tiktok(
    publication_id: int = Body(..., description="ID da publication TikTok (de /shopify/publications)"),
    dry_run: bool = Body(False, description="Se True, só conta sem publicar"),
    _=Depends(verificar_api_key),
):
    """
    Publica todos os produtos ativos do Shopify no canal TikTok Shopping.
    Use GET /tiktok/shopify/publications para achar o publication_id correto.
    """
    try:
        base = _shopify_base()
        hdrs = _shopify_headers()

        # 1. Buscar produtos já no TikTok
        tiktok_ids = set()
        url = f"{base}/publications/{publication_id}/products.json?limit=250&fields=id"
        while url:
            r = _req.get(url, headers=hdrs, timeout=30)
            r.raise_for_status()
            for p in r.json().get("products", []):
                tiktok_ids.add(p["id"])
            link = r.headers.get("Link", "")
            url = None
            if 'rel="next"' in link:
                for part in link.split(","):
                    if 'rel="next"' in part:
                        url = part.split(";")[0].strip().strip("<>")
                        break

        # 2. Buscar todos os produtos ativos
        all_ids = []
        url = f"{base}/products.json?limit=250&status=active&fields=id,title"
        params = {}
        while url:
            r = _req.get(url, headers=hdrs, params=params, timeout=30)
            r.raise_for_status()
            for p in r.json().get("products", []):
                all_ids.append({"id": p["id"], "title": p["title"]})
            params = {}
            link = r.headers.get("Link", "")
            url = None
            if 'rel="next"' in link:
                for part in link.split(","):
                    if 'rel="next"' in part:
                        url = part.split(";")[0].strip().strip("<>")
                        break

        # 3. Identificar os que faltam
        faltando = [p for p in all_ids if p["id"] not in tiktok_ids]

        if dry_run:
            return {
                "dry_run": True,
                "ja_no_tiktok": len(tiktok_ids),
                "total_ativos": len(all_ids),
                "faltando": len(faltando),
                "amostra_faltando": faltando[:10],
            }

        # 4. Publicar via GraphQL (publishablePublish)
        MUTATION = """
mutation publishablePublish($id: ID!, $input: [PublicationInput!]!) {
  publishablePublish(id: $id, input: $input) {
    publishable { ... on Product { id title } }
    userErrors { field message }
  }
}
"""
        pub_gid = f"gid://shopify/Publication/{publication_id}"
        ok = 0
        erros = []
        for p in faltando:
            prod_gid = f"gid://shopify/Product/{p['id']}"
            result = _shopify_graphql(MUTATION, {"id": prod_gid, "input": [{"publicationId": pub_gid}]})
            ue = result.get("data", {}).get("publishablePublish", {}).get("userErrors", [])
            if ue:
                erros.append({"id": p["id"], "titulo": p["title"], "erro": ue})
            else:
                ok += 1
            import time as _time
            _time.sleep(0.2)  # rate limit

        return {
            "ja_no_tiktok": len(tiktok_ids),
            "total_ativos": len(all_ids),
            "publicados_agora": ok,
            "erros": len(erros),
            "detalhes_erros": erros[:20],
        }
    except Exception as e:
        raise HTTPException(500, str(e))


# ── API direta TikTok Shop: loja, busca por SKU e alteração só do preço ──────
# Usa a credencial TIKTOK_* do Render. O Bling só sobrescreve o preço se for
# enviado o comando de atualização de preço do anúncio.

@router.get("/api/loja")
def tts_loja(_=Depends(verificar_api_key)):
    from tiktok_pricing_engine import _req
    try:
        return _req("GET", "/authorization/202309/shops", com_loja=False)
    except Exception as e:
        raise HTTPException(502, str(e))


def _tts_skus(sku: str) -> list:
    from tiktok_pricing_engine import _req
    d = _req("POST", "/product/202309/products/search", {"page_size": "20"}, {"seller_skus": [sku]})
    out = []
    for p in d.get("products") or []:
        for k in p.get("skus") or []:
            if (k.get("seller_sku") or "").strip() == sku.strip():
                out.append({"product_id": p.get("id"), "titulo": p.get("title"), "status": p.get("status"),
                            "sku_id": k.get("id"), "seller_sku": k.get("seller_sku"),
                            "preco": float(((k.get("price") or {}).get("tax_exclusive_price")
                                            or (k.get("price") or {}).get("sale_price") or 0))})
    return out


@router.get("/api/skus")
def tts_skus(sku: str, _=Depends(verificar_api_key)):
    try:
        itens = _tts_skus(sku)
    except Exception as e:
        raise HTTPException(502, str(e))
    return {"sku": sku, "total": len(itens), "itens": itens}


class TTSPrecoRequest(BaseModel):
    product_id: str
    sku_id: str
    preco: float


@router.post("/api/preco")
def tts_preco(body: TTSPrecoRequest, _=Depends(verificar_api_key)):
    """Altera só o preço de um SKU no TikTok Shop e devolve o preço lido de volta."""
    from tiktok_pricing_engine import _req
    if body.preco <= 0:
        raise HTTPException(400, "Preço deve ser maior que zero.")
    try:
        _req("POST", f"/product/202309/products/{body.product_id}/prices/update", None,
             {"skus": [{"id": str(body.sku_id), "price": {"amount": f"{body.preco:.2f}", "currency": "BRL"}}]})
        d = _req("GET", f"/product/202309/products/{body.product_id}")
    except Exception as e:
        raise HTTPException(502, str(e))
    k = next((k for k in d.get("skus") or [] if str(k.get("id")) == str(body.sku_id)), {})
    pr = k.get("price") or {}
    return {"ok": True, "product_id": body.product_id, "sku_id": body.sku_id, "seller_sku": k.get("seller_sku"),
            "preco_lido": float(pr.get("tax_exclusive_price") or pr.get("sale_price") or 0), "price_raw": pr}
