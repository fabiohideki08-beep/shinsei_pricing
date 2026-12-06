# -*- coding: utf-8 -*-
"""
services/multiempresa_correcao.py — Correção de estoque multiempresa venda a venda

Fluxo:
  1. Captura pedidos confirmados da empresa vendedora (pooling ou webhook)
  2. Para cada item: busca rota de 7 níveis (mais específico → mais genérico)
  3. Se rota encontrada: registra saída no fornecedor + entrada/ajuste no vendedor
  4. Se sem rota: marca pendente_configuracao_de_rota (reprocessado depois)
  5. Cancelamento: fluxo inverso simétrico (estorno)

Idempotência: hash SHA1 dos itens da venda; rejeita reprocessamento se status=concluido
              e hash igual. Se itens mudarem, gera versão nova com ajuste diferencial.
"""
from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import requests

logger = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parent.parent
DB_PATH  = BASE_DIR / "data" / "shinsei.db"
BLING_API = "https://api.bling.com.br/Api/v3"

# Empresas suportadas
EMPRESA_SHINSEI = "shinsei"
EMPRESA_AKG     = "akg"

# Depósitos físicos conhecidos
DEP_SHINSEI_GERAL = 14636070822
DEP_AKG_GERAL     = 14889056234

# Situações Bling que indicam NF emitida — único trigger válido
# Situação 24 = NF emitida na Shinsei (verificado ao vivo: todos os pedidos sit=24 têm nota.id)
# Situação 15 = "Faturado" genérico do Bling (mantido como fallback)
# Situações 9 (Em andamento), 12 (Verificado), 6 (Em aberto) ainda não têm NF → não processar
SITUACOES_CONFIRMADAS = {24, 15}   # NF emitida (24=Shinsei real, 15=fallback Bling padrão)
# Situações extras aceitas por empresa (só processa se o pedido tiver NF vinculada).
# AKG: pedidos vão para 9 (Atendido) logo após a NF — verificado ao vivo 27/11 (574–588 sit 9 com notaFiscal.id)
SITUACOES_CONFIRMADAS_EXTRA = {"akg": {9}}
# Situações que disparam cancelamento/estorno
SITUACOES_CANCELADAS  = {11, 14, 76}  # Cancelado, Devolvido, etc.


# ─────────────────────────────────────────────────────────────────────────────
# Banco de dados
# ─────────────────────────────────────────────────────────────────────────────

def _db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def init_db():
    """Cria/migra tabelas do módulo multiempresa."""
    conn = _db()
    conn.executescript("""
    -- Tabela de rotas de estoque (núcleo administrável)
    CREATE TABLE IF NOT EXISTS me_rotas (
        id                      INTEGER PRIMARY KEY AUTOINCREMENT,
        sku                     TEXT,               -- NULL = qualquer SKU
        empresa_vendedora       TEXT,               -- NULL = qualquer
        canal_venda             TEXT,               -- NULL = qualquer
        deposito_venda          TEXT,               -- NULL = qualquer
        empresa_fornecedora     TEXT    NOT NULL,
        deposito_fornecedor_id  INTEGER NOT NULL,
        deposito_fornecedor_nome TEXT,
        ativo                   INTEGER DEFAULT 1,
        vigencia_inicio         TEXT,               -- YYYY-MM-DD; NULL = sem limite
        vigencia_fim            TEXT,               -- YYYY-MM-DD; NULL = sem limite
        obs                     TEXT,
        criado_em               TEXT    NOT NULL,
        atualizado_em           TEXT
    );

    -- Controle de vendas processadas (idempotência por venda)
    CREATE TABLE IF NOT EXISTS me_vendas (
        id                  INTEGER PRIMARY KEY AUTOINCREMENT,
        id_pedido_bling     TEXT    NOT NULL,
        empresa_vendedora   TEXT    NOT NULL,
        hash_itens          TEXT    NOT NULL,   -- SHA1 da lista ordenada de itens
        status              TEXT    NOT NULL,
        -- pendente | processando | concluido | erro | cancelado | estornado
        total_itens         INTEGER DEFAULT 0,
        itens_ok            INTEGER DEFAULT 0,
        itens_erro          INTEGER DEFAULT 0,
        itens_sem_rota      INTEGER DEFAULT 0,
        data_venda          TEXT,
        criado_em           TEXT    NOT NULL,
        atualizado_em       TEXT,
        UNIQUE(id_pedido_bling, empresa_vendedora, hash_itens)
    );

    -- Ajustes individuais por item/venda
    CREATE TABLE IF NOT EXISTS me_ajustes (
        id                      INTEGER PRIMARY KEY AUTOINCREMENT,
        id_venda_ctrl           INTEGER REFERENCES me_vendas(id),
        id_pedido_bling         TEXT    NOT NULL,
        empresa_vendedora       TEXT    NOT NULL,
        canal_venda             TEXT,
        deposito_venda          TEXT,
        sku                     TEXT    NOT NULL,
        id_item_bling           TEXT,
        quantidade              REAL    NOT NULL,
        id_rota                 INTEGER REFERENCES me_rotas(id),
        empresa_fornecedora     TEXT,
        deposito_fornecedor_id  INTEGER,
        status                  TEXT    NOT NULL,
        -- pendente_configuracao_de_rota | processando | concluido | erro
        id_mov_saida_bling      TEXT,   -- ID movimentação saída no fornecedor
        id_mov_entrada_bling    TEXT,   -- ID movimentação entrada no vendedor
        chave_idempotencia      TEXT,   -- "VENDA:<id>-SKU:<sku>" gravada em obs
        erro_detalhe            TEXT,
        criado_em               TEXT    NOT NULL,
        aplicado_em             TEXT,
        UNIQUE(id_pedido_bling, empresa_vendedora, sku)
    );

    -- Estornos (cancelamentos e devoluções)
    CREATE TABLE IF NOT EXISTS me_estornos (
        id                  INTEGER PRIMARY KEY AUTOINCREMENT,
        id_ajuste           INTEGER REFERENCES me_ajustes(id),
        id_pedido_bling     TEXT    NOT NULL,
        sku                 TEXT    NOT NULL,
        quantidade          REAL    NOT NULL,
        status              TEXT    NOT NULL,   -- pendente | concluido | erro
        id_mov_entrada_forn TEXT,
        id_mov_saida_vend   TEXT,
        erro_detalhe        TEXT,
        criado_em           TEXT    NOT NULL,
        aplicado_em         TEXT,
        UNIQUE(id_ajuste)
    );

    CREATE INDEX IF NOT EXISTS ix_me_ajustes_status    ON me_ajustes(status);
    CREATE INDEX IF NOT EXISTS ix_me_ajustes_pedido    ON me_ajustes(id_pedido_bling);
    CREATE INDEX IF NOT EXISTS ix_me_vendas_status     ON me_vendas(status);
    CREATE INDEX IF NOT EXISTS ix_me_rotas_sku         ON me_rotas(sku);

    -- Mapeamento de SKU entre empresas (quando SKU difere entre Shinsei e AKG)
    CREATE TABLE IF NOT EXISTS me_sku_map (
        id                  INTEGER PRIMARY KEY AUTOINCREMENT,
        sku_origem          TEXT    NOT NULL,
        empresa_origem      TEXT    NOT NULL,   -- shinsei | akg
        sku_destino         TEXT    NOT NULL,
        empresa_destino     TEXT    NOT NULL,   -- shinsei | akg
        obs                 TEXT,
        criado_em           TEXT    NOT NULL,
        UNIQUE(sku_origem, empresa_origem, empresa_destino)
    );
    CREATE INDEX IF NOT EXISTS ix_me_sku_map_origem ON me_sku_map(sku_origem, empresa_origem);
    """)
    conn.commit()

    # Lógica correta: apenas AKG vende → puxa estoque da Shinsei Geral para AKG Geral.
    # Quando Shinsei vende, o próprio Bling desconta; multiempresa NÃO interfere.
    # A rota padrão Shinsei→AKG foi removida por ser conceitualmente errada.

    # Migrações incrementais (seguro repetir)
    for migration in [
        "ALTER TABLE me_ajustes ADD COLUMN numero_nf TEXT",
        # Usada pela reversão da Rota 5 — faltava na tabela e o UPDATE final
        # falhava com "no such column", repetindo as movimentações a cada ciclo.
        "ALTER TABLE me_ajustes ADD COLUMN atualizado_em TEXT",
    ]:
        try:
            conn.execute(migration)
            conn.commit()
        except Exception:
            pass  # coluna já existe

    conn.close()
    logger.info("me_*: tabelas inicializadas")


# ─────────────────────────────────────────────────────────────────────────────
# Autenticação Bling por empresa
# ─────────────────────────────────────────────────────────────────────────────

def _hdrs(empresa: str) -> dict:
    if empresa == EMPRESA_SHINSEI:
        from bling_client import BlingClient
        return BlingClient()._get_headers()
    elif empresa == EMPRESA_AKG:
        import importlib, sys
        app = sys.modules.get("app") or importlib.import_module("app")
        return app._bling_akg_headers()
    raise ValueError(f"Empresa desconhecida: {empresa}")


# ─────────────────────────────────────────────────────────────────────────────
# Extração de contexto do pedido Bling
# ─────────────────────────────────────────────────────────────────────────────

# Mapeamento de CNPJ dos intermediadores para nome de canal
_CNPJ_CANAL = {
    "03.007.331": "MERCADO_LIVRE",
    "38.098.442": "SHOPEE",
    "15.436.940": "SHOPIFY",
    "24.269.250": "AMAZON",
}


def extrair_canal(pedido: dict) -> str | None:
    """
    Deriva o canal de venda a partir dos dados do pedido Bling.
    Prioriza nomeUsuario (específico por conta) depois CNPJ do intermediador.
    """
    inter = pedido.get("intermediador") or {}
    nome = (inter.get("nomeUsuario") or "").strip().upper()
    if nome:
        return nome  # ex: "AKG_OFICIAL", "SHINSEI_HACHI"

    cnpj = (inter.get("cnpj") or "").strip()
    for prefixo, canal in _CNPJ_CANAL.items():
        if cnpj.startswith(prefixo):
            return canal

    loja = pedido.get("loja") or {}
    tipo = (loja.get("tipo") or "").upper()
    return tipo or None


def _hash_itens(itens: list[dict]) -> str:
    """SHA1 dos itens ordenados por SKU — base da idempotência."""
    chave = json.dumps(
        sorted(
            [{"sku": str(i.get("codigo") or ""), "qtd": float(i.get("quantidade") or 0)}
             for i in itens],
            key=lambda x: x["sku"]
        ),
        ensure_ascii=False
    )
    return hashlib.sha1(chave.encode()).hexdigest()


# ─────────────────────────────────────────────────────────────────────────────
# Roteamento — 7 níveis de fallback
# ─────────────────────────────────────────────────────────────────────────────

_ROTA_SQL = """
SELECT * FROM me_rotas
WHERE ativo = 1
  AND (vigencia_inicio IS NULL OR vigencia_inicio <= :data)
  AND (vigencia_fim    IS NULL OR vigencia_fim    >= :data)
  AND (
      (sku = :sku AND empresa_vendedora = :emp AND canal_venda = :canal AND deposito_venda = :dep)
   OR (sku = :sku AND empresa_vendedora = :emp AND canal_venda = :canal AND deposito_venda IS NULL)
   OR (sku = :sku AND empresa_vendedora = :emp AND canal_venda IS NULL  AND deposito_venda = :dep)
   OR (sku = :sku AND empresa_vendedora = :emp AND canal_venda IS NULL  AND deposito_venda IS NULL)
   OR (sku = :sku AND empresa_vendedora IS NULL AND canal_venda IS NULL AND deposito_venda IS NULL)
   OR (sku IS NULL AND empresa_vendedora = :emp AND canal_venda IS NULL AND deposito_venda IS NULL)
  )
ORDER BY
  (sku IS NOT NULL)              DESC,
  (empresa_vendedora IS NOT NULL) DESC,
  (canal_venda IS NOT NULL)      DESC,
  (deposito_venda IS NOT NULL)   DESC
LIMIT 1
"""


def buscar_rota(conn: sqlite3.Connection, sku: str, empresa_vendedora: str,
                canal: str | None, deposito: str | None,
                data: str) -> sqlite3.Row | None:
    return conn.execute(_ROTA_SQL, {
        "sku": sku, "emp": empresa_vendedora,
        "canal": canal, "dep": deposito, "data": data
    }).fetchone()


# ─────────────────────────────────────────────────────────────────────────────
# Movimentações de estoque Bling
# ─────────────────────────────────────────────────────────────────────────────

def _buscar_id_produto(empresa: str, sku: str, empresa_origem: str | None = None) -> int | None:
    # Checar mapeamento de SKU antes de buscar no Bling
    sku_busca = sku
    if empresa_origem and empresa_origem != empresa:
        try:
            conn = _db()
            row = conn.execute(
                "SELECT sku_destino FROM me_sku_map WHERE sku_origem=? AND empresa_origem=? AND empresa_destino=?",
                (sku, empresa_origem, empresa)
            ).fetchone()
            conn.close()
            if row:
                sku_busca = row["sku_destino"]
                logger.info("sku_map: %s/%s -> %s/%s", empresa_origem, sku, empresa, sku_busca)
        except Exception:
            pass

    hdrs = _hdrs(empresa)
    resp = requests.get(f"{BLING_API}/produtos?codigo={sku_busca}&limite=5",
                        headers=hdrs, timeout=15)
    if not resp.ok:
        return None
    for item in resp.json().get("data", []):
        if str(item.get("codigo") or "") == sku_busca:
            return item["id"]
    return None


def _expandir_virtual(empresa_vendedora: str, sku: str, quantidade: float) -> list[dict]:
    """
    Se o SKU vendido é um produto virtual (composição/kit) na empresa vendedora,
    retorna a lista de componentes físicos com quantidades proporcionais.
    Caso contrário retorna lista com o item original.
    Usado para encontrar os SKUs reais que existem no fornecedor (AKG).
    """
    hdrs = _hdrs(empresa_vendedora)
    # Busca ID do produto pelo SKU
    resp = requests.get(f"{BLING_API}/produtos?codigo={sku}&limite=5",
                        headers=hdrs, timeout=15)
    if not resp.ok:
        return [{"codigo": sku, "quantidade": quantidade, "_virtual": False}]

    id_prod = None
    for item in resp.json().get("data", []):
        if str(item.get("codigo") or "") == sku:
            id_prod = item["id"]
            break

    if not id_prod:
        return [{"codigo": sku, "quantidade": quantidade, "_virtual": False}]

    # Busca detalhe do produto para verificar estrutura.componentes
    resp2 = requests.get(f"{BLING_API}/produtos/{id_prod}", headers=hdrs, timeout=15)
    if not resp2.ok:
        return [{"codigo": sku, "quantidade": quantidade, "_virtual": False}]

    data = resp2.json().get("data") or {}
    estrutura = data.get("estrutura") or {}
    componentes = estrutura.get("componentes") or []

    # Expandir qualquer produto que tenha componentes — kits (tipoEstoque=V) E composições
    if not componentes:
        return [{"codigo": sku, "quantidade": quantidade, "_virtual": False}]

    # Produto virtual — expandir componentes
    expandidos = []
    for comp in componentes:
        comp_produto = comp.get("produto") or {}
        comp_sku = str(comp_produto.get("codigo") or comp.get("codigo") or "").strip()
        comp_id = comp_produto.get("id")
        comp_qtd = float(comp.get("quantidade") or 1)

        # Bling API retorna componentes sem campo 'codigo' em estrutura.componentes
        # (apenas produto.id). Buscar o codigo via GET /produtos/{id} quando necessario.
        if not comp_sku and comp_id:
            try:
                resp_comp = requests.get(f"{BLING_API}/produtos/{comp_id}",
                                         headers=hdrs, timeout=15)
                time.sleep(0.15)
                if resp_comp.ok:
                    comp_sku = str((resp_comp.json().get("data") or {}).get("codigo") or "").strip()
            except Exception:
                pass

        if comp_sku:
            expandidos.append({
                "codigo": comp_sku,
                "quantidade": comp_qtd * quantidade,
                "_virtual": True,
                "_sku_pai": sku,
            })

    logger.info("expandir_virtual: SKU %s (id=%s) expandido em %d componentes",
                sku, id_prod, len(expandidos))
    return expandidos if expandidos else [{"codigo": sku, "quantidade": quantidade, "_virtual": False}]


def _expandir_componentes_fornecedor(empresa: str, id_produto: int, quantidade: float) -> list[dict] | None:
    """
    Verifica se o produto é um kit virtual e retorna seus componentes.

    Retorno:
      list não-vazia  → produto virtual; mover cada componente individualmente
      list vazia []   → produto simples; usar movimentação direta
      None            → ERRO de API (429/4xx/5xx); não fazer fallback, reprocessar depois

    Usado para evitar POST /estoques em produto virtual (Bling retorna 504).
    """
    hdrs = _hdrs(empresa)
    resp = requests.get(f"{BLING_API}/produtos/{id_produto}", headers=hdrs, timeout=15)
    if not resp.ok:
        logger.warning("expandir_comp_forn: GET /produtos/%s retornou HTTP %s — retornando None (não fazer fallback)",
                       id_produto, resp.status_code)
        return None
    data = resp.json().get("data") or {}
    componentes = (data.get("estrutura") or {}).get("componentes") or []
    if not componentes:
        logger.debug("expandir_comp_forn: produto %s sem estrutura.componentes — produto simples",
                     id_produto)
        return []
    # GET /produtos/{id} retorna componentes apenas com produto.id (sem codigo)
    # o match por SKU deve ser usado em _buscar_id_produto (entre empresas),
    # mas aqui os IDs já são do próprio contexto da empresa — usar produto.id diretamente
    result = []
    for comp in componentes:
        comp_id = (comp.get("produto") or {}).get("id")
        if comp_id:
            result.append({
                "id_produto": int(comp_id),
                "quantidade": float(comp.get("quantidade") or 1) * quantidade,
            })
    logger.info("expandir_comp_forn: produto %s expandido em %d componentes", id_produto, len(result))
    return result if result else []


def _movimentar(empresa: str, id_produto: int, deposito_id: int,
                operacao: str, quantidade: float, obs: str) -> tuple[str | None, str | None]:
    """
    POST /estoques  (endpoint correto — /estoques/movimentacoes não existe).
    operacao: 'E' (entrada) ou 'S' (saída).
    campo correto: tipoOperacao (não operacao).
    Retorna (id_mov, erro_detalhe) — id_mov=None indica falha.
    """
    hdrs = _hdrs(empresa)
    payload = {
        "produto":       {"id": id_produto},
        "deposito":      {"id": deposito_id},
        "tipoOperacao":  operacao,
        "quantidade":    quantidade,
        "observacoes":   obs[:250],
    }
    resp = requests.post(
        f"{BLING_API}/estoques",
        headers={**hdrs, "Content-Type": "application/json"},
        json=payload, timeout=30
    )
    if resp.status_code == 504:
        # Bling aplica a movimentação mesmo com timeout — documentado no Albert (bling_endpoints_mapeamento)
        logger.warning("movimentar [%s/%s op=%s] HTTP 504 — operação aplicada no Bling (timeout não é falha)",
                       empresa, id_produto, operacao)
        return f"ok-504-{id_produto}", None
    if not resp.ok:
        detalhe = resp.text[:500]
        logger.error("movimentar [%s/%s op=%s] HTTP %s: %s",
                     empresa, id_produto, operacao, resp.status_code, detalhe)
        return None, f"HTTP {resp.status_code}: {detalhe}"
    data = resp.json().get("data") or {}
    return str(data.get("id") or "ok"), None


# ─────────────────────────────────────────────────────────────────────────────
# Processamento de um pedido
# ─────────────────────────────────────────────────────────────────────────────

def _agora() -> str:
    return datetime.now(timezone.utc).isoformat()


def processar_pedido(empresa_vendedora: str, pedido: dict) -> dict:
    """
    Processa um pedido completo venda a venda.
    Retorna resumo {id_pedido, status, itens: [...]}.
    """
    init_db()
    conn = _db()

    id_pedido  = str(pedido.get("id") or "")
    itens      = pedido.get("itens") or []
    canal      = extrair_canal(pedido)
    data_venda = (pedido.get("data") or _agora()[:10])[:10]
    hash_it    = _hash_itens(itens)

    # Verificar se há NF emitida — só processar quando estoque foi realmente baixado
    nota = pedido.get("nota") or pedido.get("notaFiscal") or {}
    if not nota.get("id") and not nota.get("numero"):
        conn.close()
        return {"id_pedido": id_pedido, "status": "aguardando_nf",
                "motivo": "pedido sem nota fiscal vinculada — aguardar faturamento"}

    # ── Registro de controle de venda (idempotência) ──────────────────────────
    ctrl = conn.execute(
        "SELECT * FROM me_vendas WHERE id_pedido_bling=? AND empresa_vendedora=?",
        (id_pedido, empresa_vendedora)
    ).fetchone()

    if ctrl and ctrl["status"] == "concluido" and ctrl["hash_itens"] == hash_it:
        conn.close()
        return {"id_pedido": id_pedido, "status": "duplicata_ignorada", "itens": []}

    agora = _agora()
    if ctrl:
        # Nova versão com itens diferentes ou reprocessamento de erro
        conn.execute(
            "UPDATE me_vendas SET hash_itens=?, status='processando', atualizado_em=? "
            "WHERE id_pedido_bling=? AND empresa_vendedora=?",
            (hash_it, agora, id_pedido, empresa_vendedora)
        )
        id_ctrl = ctrl["id"]
    else:
        cur = conn.execute(
            """INSERT INTO me_vendas
               (id_pedido_bling, empresa_vendedora, hash_itens, status,
                total_itens, data_venda, criado_em, atualizado_em)
               VALUES (?,?,?,?,?,?,?,?)""",
            (id_pedido, empresa_vendedora, hash_it, "processando",
             len(itens), data_venda, agora, agora)
        )
        id_ctrl = cur.lastrowid
    conn.commit()

    resultados = []
    n_ok = n_erro = n_sem_rota = 0

    for item in itens:
        sku      = str(item.get("codigo") or "").strip()
        qtd      = float(item.get("quantidade") or 0)
        id_item  = str(item.get("id") or "")
        dep_venda = str(item.get("deposito", {}).get("id") or "") or None

        if not sku or qtd <= 0:
            continue

        chave = f"VENDA:{id_pedido}-SKU:{sku}"

        # Idempotência por item
        ajuste_existente = conn.execute(
            "SELECT * FROM me_ajustes "
            "WHERE id_pedido_bling=? AND empresa_vendedora=? AND sku=?",
            (id_pedido, empresa_vendedora, sku)
        ).fetchone()

        if ajuste_existente and ajuste_existente["status"] == "concluido":
            resultados.append({"sku": sku, "status": "duplicata_ignorada"})
            n_ok += 1
            continue

        # Passo 2: roteamento
        rota = buscar_rota(conn, sku, empresa_vendedora, canal, dep_venda, data_venda)

        if not rota:
            status_item = "pendente_configuracao_de_rota"
            n_sem_rota += 1
            if not ajuste_existente:
                conn.execute(
                    """INSERT OR IGNORE INTO me_ajustes
                       (id_venda_ctrl, id_pedido_bling, empresa_vendedora,
                        canal_venda, deposito_venda, sku, id_item_bling,
                        quantidade, status, chave_idempotencia, criado_em)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                    (id_ctrl, id_pedido, empresa_vendedora,
                     canal, dep_venda, sku, id_item,
                     qtd, status_item, chave, _agora())
                )
            resultados.append({"sku": sku, "status": status_item})
            conn.commit()
            continue

        emp_forn  = rota["empresa_fornecedora"]
        dep_forn  = rota["deposito_fornecedor_id"]
        dep_vend_id = DEP_SHINSEI_GERAL if empresa_vendedora == EMPRESA_SHINSEI else DEP_AKG_GERAL

        # Verificar PRIMEIRO se o produto tem composição (kit/composição com componentes)
        # Isso cobre tanto tipoEstoque=V (kit virtual) quanto composições com 1+ componentes
        expandidos = _expandir_virtual(empresa_vendedora, sku, qtd)
        time.sleep(0.15)

        if expandidos and expandidos[0].get("_virtual"):
                for comp in expandidos:
                    comp_sku = comp["codigo"]
                    comp_qtd = comp["quantidade"]
                    comp_chave = f"VENDA:{id_pedido}-SKU:{comp_sku}-PAI:{sku}"

                    aj_exist = conn.execute(
                        "SELECT * FROM me_ajustes "
                        "WHERE id_pedido_bling=? AND empresa_vendedora=? AND sku=? AND chave_idempotencia=?",
                        (id_pedido, empresa_vendedora, comp_sku, comp_chave)
                    ).fetchone()
                    if aj_exist and aj_exist["status"] == "concluido":
                        resultados.append({"sku": comp_sku, "status": "duplicata_ignorada", "_pai": sku})
                        n_ok += 1
                        continue

                    comp_id_forn = _buscar_id_produto(emp_forn, comp_sku)
                    time.sleep(0.15)
                    comp_id_vend = _buscar_id_produto(empresa_vendedora, comp_sku) if emp_forn != empresa_vendedora else comp_id_forn
                    time.sleep(0.15)

                    if not comp_id_forn or not comp_id_vend:
                        # SKU do componente não existe em uma das empresas — ignorar (sem erro)
                        conn.execute(
                            """INSERT OR REPLACE INTO me_ajustes
                               (id_venda_ctrl, id_pedido_bling, empresa_vendedora,
                                canal_venda, deposito_venda, sku, id_item_bling,
                                quantidade, status, chave_idempotencia, criado_em)
                               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                            (id_ctrl, id_pedido, empresa_vendedora,
                             canal, dep_venda, comp_sku, id_item,
                             comp_qtd, "sem_estoque_akg", comp_chave, _agora())
                        )
                        conn.commit()
                        resultados.append({"sku": comp_sku, "status": "sem_estoque_akg", "_pai": sku})
                        n_sem_rota += 1
                        continue

                    obs_s = f"VENDA:{id_pedido}-SKU:{comp_sku}-PAI:{sku}|etapa=saida|forn={emp_forn}"
                    id_mov_s, err_s = _movimentar(emp_forn, comp_id_forn, dep_forn, "S", comp_qtd, obs_s)
                    time.sleep(0.35)
                    id_mov_e = err_e = None
                    if emp_forn != empresa_vendedora and comp_id_vend:
                        obs_e = f"VENDA:{id_pedido}-SKU:{comp_sku}-PAI:{sku}|etapa=entrada|vend={empresa_vendedora}"
                        id_mov_e, err_e = _movimentar(empresa_vendedora, comp_id_vend, dep_vend_id, "E", comp_qtd, obs_e)
                        time.sleep(0.35)

                    st_comp = "concluido" if id_mov_s else "erro"
                    n_ok += 1 if st_comp == "concluido" else 0
                    n_erro += 0 if st_comp == "concluido" else 1
                    conn.execute(
                        """INSERT OR REPLACE INTO me_ajustes
                           (id_venda_ctrl, id_pedido_bling, empresa_vendedora,
                            canal_venda, deposito_venda, sku, id_item_bling,
                            quantidade, id_rota, empresa_fornecedora, deposito_fornecedor_id,
                            status, id_mov_saida_bling, id_mov_entrada_bling,
                            chave_idempotencia, erro_detalhe, criado_em, aplicado_em)
                           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (id_ctrl, id_pedido, empresa_vendedora,
                         canal, dep_venda, comp_sku, id_item,
                         comp_qtd, rota["id"], emp_forn, dep_forn,
                         st_comp, id_mov_s, id_mov_e,
                         comp_chave, err_s or err_e, _agora(),
                         _agora() if st_comp == "concluido" else None)
                    )
                    conn.commit()
                    resultados.append({"sku": comp_sku, "qtd": comp_qtd, "status": st_comp,
                                       "_pai": sku, "mov_saida": id_mov_s})
                continue  # próximo item do pedido

        # Produto sem composição — buscar no fornecedor (com suporte a mapeamento de SKU)
        id_prod_forn = _buscar_id_produto(emp_forn, sku, empresa_origem=empresa_vendedora)
        time.sleep(0.15)
        id_prod_vend = (
            _buscar_id_produto(empresa_vendedora, sku)
            if emp_forn != empresa_vendedora else id_prod_forn
        )
        time.sleep(0.15)

        if not id_prod_forn:
            # Produto não existe em AKG → estoque próprio da Shinsei, não é da cadeia AKG
            # Não é erro: apenas não há ajuste a fazer para este SKU
            status_item = "sem_estoque_akg"
            n_sem_rota += 1
            conn.execute(
                """INSERT OR REPLACE INTO me_ajustes
                   (id_venda_ctrl, id_pedido_bling, empresa_vendedora,
                    canal_venda, deposito_venda, sku, id_item_bling,
                    quantidade, status, chave_idempotencia, criado_em)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (id_ctrl, id_pedido, empresa_vendedora,
                 canal, dep_venda, sku, id_item,
                 qtd, status_item, chave, _agora())
            )
            conn.commit()
            resultados.append({"sku": sku, "status": status_item})
            continue

        # Passo 3: saída no fornecedor — se produto virtual, mover componentes individualmente
        obs_saida = f"{chave}|etapa=saida|forn={emp_forn}"
        comps_forn = _expandir_componentes_fornecedor(emp_forn, id_prod_forn, qtd)
        time.sleep(0.15)
        if comps_forn is None:
            # Erro de API ao consultar produto — não fazer fallback (evita 504 em kit virtual)
            id_mov_saida = None
            erro_saida = f"expandir_componentes: GET /produtos/{id_prod_forn} falhou — reprocessar depois"
        elif comps_forn:
            # Produto virtual — mover componentes individualmente
            ids_movs_s: list[str] = []
            erro_saida = None
            for comp in comps_forn:
                id_c, err_c = _movimentar(emp_forn, comp["id_produto"], dep_forn, "S", comp["quantidade"], obs_saida)
                time.sleep(0.35)
                if id_c:
                    ids_movs_s.append(id_c)
                else:
                    erro_saida = err_c
                    break
            id_mov_saida = ",".join(ids_movs_s) if (not erro_saida and ids_movs_s) else None
        else:
            # Produto simples — movimentação direta
            id_mov_saida, erro_saida = _movimentar(emp_forn, id_prod_forn, dep_forn, "S", qtd, obs_saida)
        time.sleep(0.35)

        # Passo 4: entrada/ajuste no vendedor (se empresa diferente)
        id_mov_entrada = None
        erro_entrada = None
        if emp_forn != empresa_vendedora and id_prod_vend:
            obs_entrada = f"{chave}|etapa=entrada|vend={empresa_vendedora}"
            id_mov_entrada, erro_entrada = _movimentar(empresa_vendedora, id_prod_vend, dep_vend_id, "E", qtd, obs_entrada)
            time.sleep(0.35)

        erro_detalhe = erro_saida or erro_entrada
        status_item = "concluido" if id_mov_saida else "erro"
        if status_item == "concluido":
            n_ok += 1
        else:
            n_erro += 1

        conn.execute(
            """INSERT OR REPLACE INTO me_ajustes
               (id_venda_ctrl, id_pedido_bling, empresa_vendedora,
                canal_venda, deposito_venda, sku, id_item_bling,
                quantidade, id_rota, empresa_fornecedora, deposito_fornecedor_id,
                status, id_mov_saida_bling, id_mov_entrada_bling,
                chave_idempotencia, erro_detalhe, criado_em, aplicado_em)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (id_ctrl, id_pedido, empresa_vendedora,
             canal, dep_venda, sku, id_item,
             qtd, rota["id"], emp_forn, dep_forn,
             status_item, id_mov_saida, id_mov_entrada,
             chave, erro_detalhe, _agora(), _agora() if status_item == "concluido" else None)
        )
        conn.commit()
        resultados.append({
            "sku": sku, "qtd": qtd, "status": status_item,
            "fornecedor": emp_forn, "dep_forn": dep_forn,
            "mov_saida": id_mov_saida, "mov_entrada": id_mov_entrada,
        })

    # Atualiza controle
    status_ctrl = (
        "concluido"      if n_erro == 0 and n_sem_rota == 0
        else "sem_ajuste" if n_ok == 0 and n_erro == 0   # todos sem_estoque_akg / sem rota
        else "erro"       if n_ok == 0
        else "concluido_parcial"
    )
    conn.execute(
        """UPDATE me_vendas SET status=?, itens_ok=?, itens_erro=?,
           itens_sem_rota=?, atualizado_em=? WHERE id=?""",
        (status_ctrl, n_ok, n_erro, n_sem_rota, _agora(), id_ctrl)
    )
    conn.commit()
    conn.close()

    return {
        "id_pedido": id_pedido, "status": status_ctrl,
        "ok": n_ok, "erro": n_erro, "sem_rota": n_sem_rota,
        "itens": resultados,
    }


# ─────────────────────────────────────────────────────────────────────────────
# Cancelamento / estorno
# ─────────────────────────────────────────────────────────────────────────────

def estornar_pedido(empresa_vendedora: str, id_pedido: str) -> dict:
    """
    Fluxo inverso: para cada ajuste concluído do pedido,
    gera entrada no fornecedor + saída no vendedor.
    """
    init_db()
    conn = _db()

    ajustes = conn.execute(
        "SELECT * FROM me_ajustes "
        "WHERE id_pedido_bling=? AND empresa_vendedora=? AND status='concluido'",
        (id_pedido, empresa_vendedora)
    ).fetchall()

    if not ajustes:
        conn.close()
        return {"id_pedido": id_pedido, "status": "sem_ajustes_para_estornar", "itens": []}

    resultados = []
    for aj in ajustes:
        # Idempotência de estorno
        ja_estornado = conn.execute(
            "SELECT status FROM me_estornos WHERE id_ajuste=?", (aj["id"],)
        ).fetchone()
        if ja_estornado and ja_estornado["status"] == "concluido":
            resultados.append({"sku": aj["sku"], "status": "ja_estornado"})
            continue

        sku      = aj["sku"]
        qtd      = aj["quantidade"]
        emp_forn = aj["empresa_fornecedora"]
        dep_forn = aj["deposito_fornecedor_id"]
        dep_vend = DEP_SHINSEI_GERAL if empresa_vendedora == EMPRESA_SHINSEI else DEP_AKG_GERAL
        chave    = f"ESTORNO:{id_pedido}-SKU:{sku}"

        id_prod_forn = _buscar_id_produto(emp_forn, sku)
        id_prod_vend = _buscar_id_produto(empresa_vendedora, sku) if emp_forn != empresa_vendedora else id_prod_forn
        time.sleep(0.2)

        # Inverso passo 3: entrada no fornecedor
        id_mov_ef = None
        if id_prod_forn:
            id_mov_ef, _ = _movimentar(emp_forn, id_prod_forn, dep_forn, "E", qtd,
                                       f"{chave}|etapa=estorno_saida_forn")
            time.sleep(0.35)

        # Inverso passo 4: saída no vendedor
        id_mov_sv = None
        if emp_forn != empresa_vendedora and id_prod_vend:
            id_mov_sv, _ = _movimentar(empresa_vendedora, id_prod_vend, dep_vend, "S", qtd,
                                       f"{chave}|etapa=estorno_entrada_vend")
            time.sleep(0.35)

        status_est = "concluido" if id_mov_ef else "erro"
        conn.execute(
            """INSERT OR REPLACE INTO me_estornos
               (id_ajuste, id_pedido_bling, sku, quantidade, status,
                id_mov_entrada_forn, id_mov_saida_vend, criado_em, aplicado_em)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (aj["id"], id_pedido, sku, qtd, status_est,
             id_mov_ef, id_mov_sv, _agora(),
             _agora() if status_est == "concluido" else None)
        )
        conn.commit()
        resultados.append({"sku": sku, "status": status_est,
                            "mov_entrada_forn": id_mov_ef, "mov_saida_vend": id_mov_sv})

    # Marca a venda como estornada se todos OK
    todos_ok = all(r["status"] == "concluido" for r in resultados)
    conn.execute(
        "UPDATE me_vendas SET status=?, atualizado_em=? "
        "WHERE id_pedido_bling=? AND empresa_vendedora=?",
        ("estornada" if todos_ok else "estorno_parcial",
         _agora(), id_pedido, empresa_vendedora)
    )
    conn.commit()
    conn.close()

    return {
        "id_pedido": id_pedido,
        "status": "estornada" if todos_ok else "estorno_parcial",
        "itens": resultados,
    }


# ─────────────────────────────────────────────────────────────────────────────
# Job periódico
# ─────────────────────────────────────────────────────────────────────────────

def job_multiempresa():
    """
    Verifica pedidos faturados (situacao=15 = NF emitida) dos últimos 30 dias.
    Trigger: emissão de NF — só processar quando estoque já foi baixado no Bling.
    Chamado pelo scheduler a cada ~10 min.
    """
    init_db()
    # Sempre varrer os últimos 30 dias — captura pedidos que foram faturados
    # após já terem sido vistos pelo job (situação mudou de 9/12 para 15)
    data_desde = (datetime.now(timezone.utc) - timedelta(days=30)).strftime("%Y-%m-%d")

    for empresa in [EMPRESA_SHINSEI, EMPRESA_AKG]:
        hdrs = _hdrs(empresa)

        try:
            # Busca pedidos faturados (situacoes[]=15 → NF emitida)
            # Nota: parâmetro é "situacoes[]" (plural), não "situacao"
            params = f"pagina=1&limite=100&dataInicial={data_desde}&situacoes[]=15"
            resp = requests.get(f"{BLING_API}/pedidos/vendas?{params}",
                                headers=hdrs, timeout=20)
            if not resp.ok:
                logger.warning("job_me [%s] HTTP %s", empresa, resp.status_code)
                continue

            pedidos = resp.json().get("data", [])
            # Filtrar apenas situação 15 no código (parâmetro pode ser ignorado pelo Bling)
            # AKG: desde 26/11 os pedidos passam de NF emitida (24) para Atendido (9)
            # antes do job rodar. Sit 9 também tem NF — a trava de nota em
            # processar_pedido continua garantindo que só processa com NF vinculada.
            sit_ok = SITUACOES_CONFIRMADAS | SITUACOES_CONFIRMADAS_EXTRA.get(empresa, set())
            pedidos_faturados = [p for p in pedidos if int((p.get("situacao") or {}).get("id") or 0) in sit_ok]
            logger.info("job_multiempresa [%s]: %d/%d pedidos faturados desde %s", empresa, len(pedidos_faturados), len(pedidos), data_desde)

            # Evita re-buscar detalhe de pedidos sit 9 já concluídos a cada ciclo
            _c = _db()
            ja_concluidos = {r["id_pedido_bling"] for r in _c.execute(
                "SELECT id_pedido_bling FROM me_vendas WHERE empresa_vendedora=? AND status='concluido'",
                (empresa,)).fetchall()}
            _c.close()

            for pedido in pedidos_faturados:
                sit = int((pedido.get("situacao") or {}).get("id") or 0)
                id_ped = str(pedido.get("id") or "")

                if sit not in SITUACOES_CONFIRMADAS and id_ped in ja_concluidos:
                    continue

                if sit in sit_ok:
                    # Listing não retorna itens — buscar detalhe individual
                    try:
                        det = requests.get(f"{BLING_API}/pedidos/vendas/{id_ped}",
                                           headers=hdrs, timeout=20)
                        pedido_det = det.json().get("data") or pedido if det.ok else pedido
                    except Exception:
                        pedido_det = pedido
                    processar_pedido(empresa, pedido_det)
                elif sit in SITUACOES_CANCELADAS:
                    estornar_pedido(empresa, id_ped)

                time.sleep(0.3)

            # Reprocessar itens sem rota (alguém pode ter cadastrado rota nova)
            _reprocessar_sem_rota(empresa)

        except Exception as e:
            logger.error("job_multiempresa [%s]: %s", empresa, e)

    # Após processar todos, verifica se ainda há negativos no AKG
    # Negativo pós-motor = ou o motor ainda não processou (normal) ou existe erro
    _verificar_negativos_pos_motor()


def _verificar_negativos_pos_motor():
    """
    Verificação rápida pós-motor: loga warnings para qualquer produto AKG ainda negativo.
    Negativo é esperado por até 2 ciclos (~10 min). Mais que isso = possível erro.
    Não faz nenhuma alteração — apenas log para diagnóstico.
    """
    DEP_AKG = 14889056234
    try:
        hdrs = _hdrs(EMPRESA_AKG)
        r = requests.get(f"{BLING_API}/produtos", headers=hdrs,
                         params={"pagina": 1, "limite": 100, "situacao": "A", "tipo": "P"}, timeout=15)
        if not r.ok:
            return
        negativos = []
        for p in r.json().get("data", []):
            fmt = (p.get("estoque") or {}).get("tipoEstoque") or ""
            if fmt in ("V", "C"):
                continue
            saldo = float((p.get("estoque") or {}).get("saldoVirtualTotal", 0) or 0)
            if saldo < 0:
                negativos.append(f"{p.get('codigo','')} ({saldo})")
        if negativos:
            logger.warning(
                "[MONITOR-AKG] %d produto(s) ainda negativos após ciclo do motor: %s",
                len(negativos), ", ".join(negativos[:10])
            )
        else:
            logger.debug("[MONITOR-AKG] Estoque AKG sem negativos após ciclo do motor ✓")
    except Exception as e:
        logger.debug("[MONITOR-AKG] Erro ao verificar negativos pós-motor: %s", e)


def _reprocessar_sem_rota(empresa_vendedora: str):
    """Tenta reprocessar ajustes que ficaram pendentes por falta de rota."""
    conn = _db()
    pendentes = conn.execute(
        "SELECT DISTINCT id_pedido_bling FROM me_ajustes "
        "WHERE empresa_vendedora=? AND status='pendente_configuracao_de_rota'",
        (empresa_vendedora,)
    ).fetchall()
    conn.close()

    for row in pendentes:
        id_ped = row["id_pedido_bling"]
        hdrs = _hdrs(empresa_vendedora)
        try:
            resp = requests.get(f"{BLING_API}/pedidos/vendas/{id_ped}",
                                headers=hdrs, timeout=15)
            if resp.ok:
                pedido = resp.json().get("data") or {}
                if pedido:
                    processar_pedido(empresa_vendedora, pedido)
            time.sleep(0.5)
        except Exception as e:
            logger.warning("reprocessar [%s/%s]: %s", empresa_vendedora, id_ped, e)


def resetar_processando(empresa: str, limite: int = 200) -> tuple[list, int]:
    """
    Reseta me_vendas com status='processando' → 'pendente'.
    Retorna (lista de (id_pedido, empresa), total_resetados).
    Não processa — deixa o caller buscar o pedido e chamar processar_pedido.
    """
    conn = _db()
    vendas = conn.execute(
        """SELECT DISTINCT v.id, v.id_pedido_bling, v.empresa_vendedora
           FROM me_vendas v
           WHERE v.empresa_vendedora = ?
             AND v.status = 'processando'
             AND NOT EXISTS (
               SELECT 1 FROM me_ajustes a
               WHERE a.id_venda_ctrl = v.id AND a.status = 'concluido'
             )
           LIMIT ?""",
        (empresa, limite)
    ).fetchall()

    if not vendas:
        conn.close()
        return [], 0

    ids = [v["id"] for v in vendas]
    ph = ",".join("?" * len(ids))

    conn.execute(
        f"UPDATE me_vendas SET status='pendente', atualizado_em=datetime('now') WHERE id IN ({ph})",
        ids
    )
    conn.execute(
        f"UPDATE me_ajustes SET status='pendente' WHERE id_venda_ctrl IN ({ph}) AND status='processando'",
        ids
    )
    conn.commit()
    conn.close()

    pedidos = [(v["id_pedido_bling"], v["empresa_vendedora"]) for v in vendas]
    logger.info("resetar_processando [%s]: %d vendas resetadas", empresa, len(vendas))
    return pedidos, len(vendas)


# ─────────────────────────────────────────────────────────────────────────────
# Job autônomo: reverte movimentações incorretas da Rota 5 (Shinsei→AKG)
# ─────────────────────────────────────────────────────────────────────────────

def _reservar_reversao(aj_id: int) -> bool:
    """
    Marca o ajuste como 'REVERSAL em andamento' antes de qualquer movimentação.
    Retorna False se já estava marcado (outro ciclo/chamada pegou) ou se não
    foi possível gravar — nesses casos NÃO se deve movimentar no Bling.
    """
    try:
        conn = _db()
        cur = conn.execute(
            "UPDATE me_ajustes SET erro_detalhe=? WHERE id=? "
            "AND (erro_detalhe IS NULL OR erro_detalhe NOT LIKE '%REVERSAL%')",
            (f"REVERSAL em andamento {_agora()}", aj_id)
        )
        conn.commit()
        ok = cur.rowcount == 1
        conn.close()
        return ok
    except Exception as exc:
        logger.error("reversao rota5: falha ao reservar ajuste %s: %s", aj_id, exc)
        return False


def job_reverter_rota5(batch: int = 10) -> dict:
    """
    Roda automaticamente no scheduler a cada ciclo.
    Reverte até `batch` ajustes incorretos por ciclo (empresa_vendedora='shinsei'
    com id_mov_entrada_bling criado pela Rota 5 extinta).

    Para cada ajuste:
      - Cria SAÍDA no Shinsei Geral (desfaz entrada artificial)
      - Cria ENTRADA no AKG Geral (desfaz saída errada, se mov_saida era real)

    Retorna imediatamente quando não há mais pendências.
    """
    init_db()
    conn = _db()
    rows = conn.execute(
        """SELECT * FROM me_ajustes
           WHERE empresa_vendedora = 'shinsei'
             AND id_mov_entrada_bling IS NOT NULL
             AND status = 'concluido'
             AND (erro_detalhe IS NULL OR erro_detalhe NOT LIKE 'REVERSAL%')
           ORDER BY id DESC
           LIMIT ?""",
        (batch,)
    ).fetchall()
    conn.close()

    if not rows:
        return {"pendentes": 0, "processados": 0}

    ok_sh = err_sh = ok_akg = err_akg = skip_akg = 0

    for row in rows:
        aj    = dict(row)
        sku   = aj["sku"]
        qtd   = float(aj["quantidade"])
        pid_v = aj["id_pedido_bling"]
        mov_s = aj.get("id_mov_saida_bling") or ""
        aj_id = aj["id"]

        erros = []

        # 0. Reservar o ajuste ANTES de movimentar no Bling: se qualquer passo
        #    posterior falhar, o ajuste já está marcado e NÃO é reprocessado
        #    no próximo ciclo (evita movimentações duplicadas no estoque).
        if not _reservar_reversao(aj_id):
            continue

        # 1. Reverter entrada artificial em Shinsei Geral
        id_prod_sh = _buscar_id_produto(EMPRESA_SHINSEI, sku)
        if id_prod_sh:
            obs = f"REVERSAL-SHINSEI:{pid_v}-SKU:{sku}|correcao_rota5"
            mid, err = _movimentar(EMPRESA_SHINSEI, id_prod_sh, DEP_SHINSEI_GERAL, "S", qtd, obs)
            if mid:
                ok_sh += 1
            else:
                erros.append(f"sh_saida:{err}")
                err_sh += 1
        else:
            erros.append("sh:nao_encontrado")
            err_sh += 1

        time.sleep(0.3)

        # 2. Reverter saída errada de AKG Geral (apenas se a saída original foi registrada)
        if mov_s and not mov_s.startswith("ok-504"):
            id_prod_akg = _buscar_id_produto(EMPRESA_AKG, sku)
            if id_prod_akg:
                obs = f"REVERSAL-AKG:{pid_v}-SKU:{sku}|correcao_rota5"
                mid, err = _movimentar(EMPRESA_AKG, id_prod_akg, DEP_AKG_GERAL, "E", qtd, obs)
                if mid:
                    ok_akg += 1
                else:
                    erros.append(f"akg_entrada:{err}")
                    err_akg += 1
            else:
                erros.append("akg:nao_encontrado")
                err_akg += 1
            time.sleep(0.3)
        else:
            skip_akg += 1

        # Marcar o ajuste como revertido para não reprocessar
        novo_detalhe = f"REVERSAL concluido {_agora()}" if not erros else f"REVERSAL parcial: {'; '.join(erros)}"
        conn2 = _db()
        conn2.execute(
            "UPDATE me_ajustes SET erro_detalhe=?, atualizado_em=? WHERE id=?",
            (novo_detalhe, _agora(), aj_id)
        )
        conn2.commit()
        conn2.close()

    logger.info(
        "job_reverter_rota5: processados=%d sh_ok=%d sh_err=%d akg_ok=%d akg_err=%d akg_skip=%d",
        len(rows), ok_sh, err_sh, ok_akg, err_akg, skip_akg
    )
    return {
        "pendentes": max(0, len(rows) - ok_sh),
        "processados": len(rows),
        "sh_ok": ok_sh, "sh_err": err_sh,
        "akg_ok": ok_akg, "akg_err": err_akg, "akg_skip": skip_akg,
    }


def job_enriquecer_nf(batch: int = 200) -> dict:
    """
    Busca e preenche numero_nf nos me_ajustes que ainda nao tem o campo.
    Usa /pedidos/vendas?idSituacao=9 — para Bling Atendido, o campo 'numero'
    do pedido e o numero da NF emitida. Uma chamada por empresa cobre tudo.
    """
    import requests as _req

    BLING_BASE = "https://api.bling.com.br/Api/v3"

    init_db()
    conn = _db()

    # Pedidos sem NF agrupados por empresa
    rows = conn.execute(
        """SELECT DISTINCT id_pedido_bling, empresa_vendedora
           FROM me_ajustes
           WHERE status = 'concluido'
             AND numero_nf IS NULL
             AND id_mov_entrada_bling IS NOT NULL
           ORDER BY id DESC
           LIMIT ?""",
        (batch,)
    ).fetchall()
    conn.close()

    if not rows:
        return {"sem_nf": 0, "enriquecidos": 0}

    por_empresa: dict[str, set] = {}
    for r in rows:
        por_empresa.setdefault(r["empresa_vendedora"], set()).add(r["id_pedido_bling"])

    mapa_nf: dict[str, str] = {}  # id_pedido_bling -> numero_nf (numero da NF)

    for empresa, pedido_ids in por_empresa.items():
        try:
            hdrs = _hdrs(empresa)
            # Consulta situações que têm NF emitida:
            #   9  = Atendido (fluxo Shopify/padrão)
            #   24 = NF emitida (fluxo AKG TikTok/ML — situação que dispara o motor)
            #   15 = Faturado (fallback Bling genérico)
            for situacao in (24, 9, 15):
                if pedido_ids.issubset(set(mapa_nf.keys())):
                    break  # todos encontrados
                for pagina in range(1, 20):
                    r = _req.get(
                        f"{BLING_BASE}/pedidos/vendas",
                        headers=hdrs,
                        params={"limite": 100, "pagina": pagina, "idSituacao": situacao},
                        timeout=20,
                    )
                    if r.status_code == 429:
                        time.sleep(2)
                        continue
                    if r.status_code != 200:
                        break
                    data = r.json().get("data", [])
                    if not data:
                        break
                    for item in data:
                        pid = str(item.get("id", ""))
                        num = str(item.get("numero", "") or "")
                        if pid in pedido_ids and num:
                            mapa_nf[pid] = num
                    if len(data) < 100 or pedido_ids.issubset(set(mapa_nf.keys())):
                        break
                    time.sleep(0.3)
        except Exception as e:
            logger.warning("job_enriquecer_nf empresa=%s: %s", empresa, e)

    if not mapa_nf:
        return {"sem_nf": len(rows), "enriquecidos": 0}

    conn2 = _db()
    atualizados = 0
    for pid, nf in mapa_nf.items():
        cur = conn2.execute(
            "UPDATE me_ajustes SET numero_nf=? WHERE id_pedido_bling=? AND numero_nf IS NULL",
            (nf, pid)
        )
        atualizados += cur.rowcount
    conn2.commit()
    conn2.close()

    logger.info("job_enriquecer_nf: %d pedidos -> %d NFs preenchidas", len(rows), atualizados)
    return {"sem_nf": len(rows), "enriquecidos": atualizados}


# ─────────────────────────────────────────────────────────────────────────────
# CRUD de rotas (usado pela rota FastAPI)
# ─────────────────────────────────────────────────────────────────────────────

def listar_rotas(apenas_ativas: bool = True) -> list[dict]:
    conn = _db()
    where = "WHERE ativo=1" if apenas_ativas else ""
    rows = conn.execute(f"SELECT * FROM me_rotas {where} ORDER BY id DESC").fetchall()
    conn.close()
    return [dict(r) for r in rows]


def criar_rota(dados: dict) -> int:
    conn = _db()
    cur = conn.execute(
        """INSERT INTO me_rotas
           (sku, empresa_vendedora, canal_venda, deposito_venda,
            empresa_fornecedora, deposito_fornecedor_id, deposito_fornecedor_nome,
            ativo, vigencia_inicio, vigencia_fim, obs, criado_em)
           VALUES (:sku,:empresa_vendedora,:canal_venda,:deposito_venda,
                   :empresa_fornecedora,:deposito_fornecedor_id,:deposito_fornecedor_nome,
                   :ativo,:vigencia_inicio,:vigencia_fim,:obs,:criado_em)""",
        {
            "sku": dados.get("sku"),
            "empresa_vendedora": dados.get("empresa_vendedora"),
            "canal_venda": dados.get("canal_venda"),
            "deposito_venda": dados.get("deposito_venda"),
            "empresa_fornecedora": dados["empresa_fornecedora"],
            "deposito_fornecedor_id": dados["deposito_fornecedor_id"],
            "deposito_fornecedor_nome": dados.get("deposito_fornecedor_nome"),
            "ativo": dados.get("ativo", 1),
            "vigencia_inicio": dados.get("vigencia_inicio"),
            "vigencia_fim": dados.get("vigencia_fim"),
            "obs": dados.get("obs"),
            "criado_em": _agora(),
        }
    )
    conn.commit()
    rid = cur.lastrowid
    conn.close()
    return rid


def atualizar_rota(id_rota: int, dados: dict):
    conn = _db()
    campos = {k: v for k, v in dados.items()
              if k in ("sku","empresa_vendedora","canal_venda","deposito_venda",
                       "empresa_fornecedora","deposito_fornecedor_id",
                       "deposito_fornecedor_nome","ativo","vigencia_inicio","vigencia_fim","obs")}
    campos["atualizado_em"] = _agora()
    sets = ", ".join(f"{k}=:{k}" for k in campos)
    campos["id"] = id_rota
    conn.execute(f"UPDATE me_rotas SET {sets} WHERE id=:id", campos)
    conn.commit()
    conn.close()


def desativar_rota(id_rota: int):
    atualizar_rota(id_rota, {"ativo": 0})
