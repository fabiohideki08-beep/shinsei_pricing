# -*- coding: utf-8 -*-
"""
routes/multiempresa_correcao.py — API de correção de estoque multiempresa

Endpoints:
  GET  /multiempresa/rotas               — listar rotas de estoque
  POST /multiempresa/rotas               — criar rota
  PUT  /multiempresa/rotas/{id}          — atualizar rota
  DELETE /multiempresa/rotas/{id}        — desativar rota

  POST /multiempresa/processar/{empresa}/{id_pedido}  — processar pedido manual
  POST /multiempresa/estornar/{empresa}/{id_pedido}   — estornar pedido manual
  POST /multiempresa/job                  — disparar job completo manualmente

  GET  /multiempresa/vendas              — histórico de vendas processadas
  GET  /multiempresa/ajustes            — histórico de ajustes por item
  GET  /multiempresa/pendentes           — itens sem rota cadastrada
  GET  /multiempresa/status             — sumário geral
"""
from __future__ import annotations

import logging
import sqlite3
from pathlib import Path

from fastapi import APIRouter, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse

logger = logging.getLogger(__name__)
router = APIRouter()

BASE_DIR  = Path(__file__).resolve().parent.parent
PAGES_DIR = BASE_DIR / "pages"

import hashlib
import hmac as _hmac
import os

from fastapi import Request, BackgroundTasks

# Import do serviço
from services.multiempresa_correcao import (
    init_db, listar_rotas, criar_rota, atualizar_rota, desativar_rota,
    processar_pedido, estornar_pedido, job_multiempresa, job_reverter_rota5,
    job_enriquecer_nf, resetar_processando,
    DB_PATH, EMPRESA_SHINSEI, EMPRESA_AKG, _hdrs,
    _buscar_id_produto, _movimentar, _agora, _expandir_componentes_fornecedor,
)
_proc = processar_pedido

import requests as _req


def _db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


# ─────────────────────────────────────────────────────────────────────────────
# CRUD Rotas
# ─────────────────────────────────────────────────────────────────────────────

@router.get("/multiempresa", response_class=HTMLResponse)
def get_page():
    return HTMLResponse((PAGES_DIR / "multiempresa_movimentacoes.html").read_text(encoding="utf-8"))


@router.get("/multiempresa/rotas")
def get_rotas(todas: bool = False):
    init_db()
    return {"data": listar_rotas(apenas_ativas=not todas)}


@router.post("/multiempresa/rotas")
def post_rota(body: dict):
    init_db()
    obrigatorios = ("empresa_fornecedora", "deposito_fornecedor_id")
    for campo in obrigatorios:
        if campo not in body:
            raise HTTPException(400, f"Campo obrigatório ausente: {campo}")
    rid = criar_rota(body)
    return {"id": rid, "ok": True}


@router.put("/multiempresa/rotas/{id_rota}")
def put_rota(id_rota: int, body: dict):
    init_db()
    atualizar_rota(id_rota, body)
    return {"ok": True}


@router.delete("/multiempresa/rotas/{id_rota}")
def delete_rota(id_rota: int):
    init_db()
    desativar_rota(id_rota)
    return {"ok": True}


# ─────────────────────────────────────────────────────────────────────────────
# Processamento manual
# ─────────────────────────────────────────────────────────────────────────────

def _fetch_pedido(empresa: str, id_pedido: str) -> dict:
    hdrs = _hdrs(empresa)
    resp = _req.get(
        f"https://api.bling.com.br/Api/v3/pedidos/vendas/{id_pedido}",
        headers=hdrs, timeout=20
    )
    if not resp.ok:
        raise HTTPException(502, f"Bling HTTP {resp.status_code}: {resp.text[:200]}")
    data = resp.json().get("data")
    if not data:
        raise HTTPException(404, "Pedido não encontrado no Bling")
    return data


def _recalcular_venda_ctrl(conn: sqlite3.Connection, id_ctrl: int):
    """Recalcula e grava status de me_vendas baseado nos ajustes atuais."""
    row = conn.execute(
        """SELECT
             COUNT(*) AS total,
             SUM(CASE WHEN status='concluido' THEN 1 ELSE 0 END) AS ok,
             SUM(CASE WHEN status='erro' THEN 1 ELSE 0 END) AS erro,
             SUM(CASE WHEN status IN ('pendente_configuracao_de_rota','sem_estoque_akg') THEN 1 ELSE 0 END) AS sem_rota
           FROM me_ajustes WHERE id_venda_ctrl=?""",
        (id_ctrl,)
    ).fetchone()
    if not row or not row["total"]:
        return
    n_ok     = row["ok"] or 0
    n_erro   = row["erro"] or 0
    n_semr   = row["sem_rota"] or 0
    total    = row["total"]
    if n_erro == 0 and n_ok > 0:
        status = "concluido"
    elif n_ok > 0:
        status = "concluido_parcial"
    elif n_semr == total:
        status = "sem_ajuste"
    else:
        status = "erro"
    conn.execute(
        """UPDATE me_vendas SET status=?, itens_ok=?, itens_erro=?,
           itens_sem_rota=?, atualizado_em=? WHERE id=?""",
        (status, n_ok, n_erro, n_semr, _agora(), id_ctrl)
    )


@router.post("/multiempresa/processar/{empresa}/{id_pedido}")
def post_processar(empresa: str, id_pedido: str):
    if empresa not in (EMPRESA_SHINSEI, EMPRESA_AKG):
        raise HTTPException(400, f"Empresa inválida: {empresa}")
    init_db()
    pedido = _fetch_pedido(empresa, id_pedido)
    resultado = processar_pedido(empresa, pedido)
    return resultado


@router.post("/multiempresa/estornar/{empresa}/{id_pedido}")
def post_estornar(empresa: str, id_pedido: str):
    if empresa not in (EMPRESA_SHINSEI, EMPRESA_AKG):
        raise HTTPException(400, f"Empresa inválida: {empresa}")
    init_db()
    resultado = estornar_pedido(empresa, id_pedido)
    return resultado


@router.post("/multiempresa/job")
def post_job():
    """Dispara o job completo manualmente (bloqueante, pode demorar)."""
    init_db()
    import threading
    t = threading.Thread(target=job_multiempresa, daemon=True)
    t.start()
    return {"ok": True, "msg": "Job disparado em background"}


# ─────────────────────────────────────────────────────────────────────────────
# Consultas / histórico
# ─────────────────────────────────────────────────────────────────────────────

@router.get("/multiempresa/vendas")
def get_vendas(limit: int = 100, status: str | None = None):
    init_db()
    conn = _db()
    where = f"WHERE status='{status}'" if status else ""
    rows = conn.execute(
        f"SELECT * FROM me_vendas {where} ORDER BY id DESC LIMIT ?", (limit,)
    ).fetchall()
    conn.close()
    return {"data": [dict(r) for r in rows], "total": len(rows)}


@router.get("/multiempresa/ajustes")
def get_ajustes(limit: int = 200, page: int = 1, status: str | None = None, sku: str | None = None):
    init_db()
    conn = _db()
    conditions = []
    params: list = []
    if status:
        conditions.append("status=?"); params.append(status)
    if sku:
        conditions.append("sku=?"); params.append(sku)
    where = ("WHERE " + " AND ".join(conditions)) if conditions else ""
    total = conn.execute(
        f"SELECT COUNT(*) FROM me_ajustes {where}", params
    ).fetchone()[0]
    offset = (page - 1) * limit
    rows = conn.execute(
        f"SELECT * FROM me_ajustes {where} ORDER BY id DESC LIMIT ? OFFSET ?",
        params + [limit, offset]
    ).fetchall()
    conn.close()
    return {"data": [dict(r) for r in rows], "total": total}


@router.get("/multiempresa/pendentes")
def get_pendentes():
    """Itens aguardando configuração de rota."""
    init_db()
    conn = _db()
    rows = conn.execute(
        """SELECT sku, empresa_vendedora, canal_venda, deposito_venda,
                  COUNT(*) as total_vendas,
                  SUM(quantidade) as total_qtd,
                  MIN(criado_em) as primeira_venda
           FROM me_ajustes
           WHERE status='pendente_configuracao_de_rota'
           GROUP BY sku, empresa_vendedora, canal_venda, deposito_venda
           ORDER BY total_vendas DESC"""
    ).fetchall()
    conn.close()
    return {"data": [dict(r) for r in rows], "total": len(rows)}


@router.get("/multiempresa/divergencias")
def get_divergencias():
    """SKUs com divergência de match entre empresas (sem_estoque_akg ou comp_parcial).
    Inclui mapeamentos de SKU já cadastrados para indicar se a divergência foi corrigida."""
    init_db()
    conn = _db()
    rows = conn.execute(
        """SELECT
               a.sku,
               a.empresa_vendedora,
               a.status,
               COUNT(*) as total_ocorrencias,
               SUM(a.quantidade) as total_qtd,
               MAX(a.criado_em) as ultima_ocorrencia,
               m.sku_destino as sku_mapeado
           FROM me_ajustes a
           LEFT JOIN me_sku_map m
               ON m.sku_origem = a.sku AND m.empresa_origem = a.empresa_vendedora
           WHERE a.status IN ('sem_estoque_akg', 'comp_parcial')
           GROUP BY a.sku, a.empresa_vendedora, a.status
           ORDER BY total_ocorrencias DESC, ultima_ocorrencia DESC"""
    ).fetchall()
    conn.close()
    items = [dict(r) for r in rows]
    return {
        "data": items,
        "total": len(items),
        "total_ocorrencias": sum(i["total_ocorrencias"] for i in items),
    }


@router.post("/multiempresa/corrigir-sku")
def post_corrigir_sku(body: dict):
    """Salva mapeamento de SKU e reprocessa os pedidos afetados.
    Body: {sku_origem, empresa_origem, sku_destino}
    empresa_destino é derivada da rota (fornecedora da empresa_origem).
    """
    sku_origem    = (body.get("sku_origem") or "").strip()
    empresa_orig  = (body.get("empresa_origem") or "").strip()
    sku_destino   = (body.get("sku_destino") or "").strip()

    if not sku_origem or not empresa_orig or not sku_destino:
        raise HTTPException(400, "sku_origem, empresa_origem e sku_destino são obrigatórios")
    if empresa_orig not in (EMPRESA_SHINSEI, EMPRESA_AKG):
        raise HTTPException(400, f"empresa_origem inválida: {empresa_orig}")

    # empresa_destino = fornecedora da empresa_origem
    empresa_dest = EMPRESA_AKG if empresa_orig == EMPRESA_SHINSEI else EMPRESA_SHINSEI

    init_db()
    conn = _db()
    try:
        conn.execute(
            """INSERT OR REPLACE INTO me_sku_map
               (sku_origem, empresa_origem, sku_destino, empresa_destino, criado_em)
               VALUES (?, ?, ?, ?, ?)""",
            (sku_origem, empresa_orig, sku_destino, empresa_dest, _agora())
        )
        conn.commit()
    finally:
        conn.close()

    # Reprocessar os pedidos com esse SKU que estavam sem estoque
    pedidos_afetados = []
    conn2 = _db()
    rows = conn2.execute(
        """SELECT DISTINCT id_pedido_bling FROM me_ajustes
           WHERE sku=? AND empresa_vendedora=? AND status IN ('sem_estoque_akg','comp_parcial')""",
        (sku_origem, empresa_orig)
    ).fetchall()
    conn2.close()

    reprocessados = 0
    for row in rows:
        id_ped = row["id_pedido_bling"]
        try:
            hdrs = _hdrs(empresa_orig)
            resp = _req.get(
                f"https://api.bling.com.br/Api/v3/pedidos/vendas/{id_ped}",
                headers=hdrs, timeout=20
            )
            if resp.ok:
                pedido = resp.json().get("data") or {}
                if pedido:
                    # Resetar o ajuste para permitir reprocessamento
                    conn3 = _db()
                    conn3.execute(
                        "DELETE FROM me_ajustes WHERE id_pedido_bling=? AND empresa_vendedora=? AND sku=? AND status IN ('sem_estoque_akg','comp_parcial')",
                        (id_ped, empresa_orig, sku_origem)
                    )
                    # Resetar me_vendas para reprocessamento
                    conn3.execute(
                        "UPDATE me_vendas SET status='pendente', atualizado_em=? WHERE id_pedido_bling=? AND empresa_vendedora=?",
                        (_agora(), id_ped, empresa_orig)
                    )
                    conn3.commit()
                    conn3.close()
                    _proc(empresa_orig, pedido)
                    reprocessados += 1
                    pedidos_afetados.append(id_ped)
        except Exception as e:
            logger.warning("corrigir_sku reprocess [%s/%s]: %s", empresa_orig, id_ped, e)

    return {
        "ok": True,
        "mapeamento": {"sku_origem": sku_origem, "empresa_origem": empresa_orig,
                       "sku_destino": sku_destino, "empresa_destino": empresa_dest},
        "pedidos_reprocessados": reprocessados,
        "pedidos": pedidos_afetados,
    }


@router.get("/multiempresa/sku-map")
def get_sku_map():
    """Lista todos os mapeamentos de SKU cadastrados."""
    init_db()
    conn = _db()
    rows = conn.execute("SELECT * FROM me_sku_map ORDER BY criado_em DESC").fetchall()
    conn.close()
    return {"data": [dict(r) for r in rows], "total": len(rows)}


@router.delete("/multiempresa/sku-map/{id_map}")
def delete_sku_map(id_map: int):
    """Remove um mapeamento de SKU."""
    init_db()
    conn = _db()
    conn.execute("DELETE FROM me_sku_map WHERE id=?", (id_map,))
    conn.commit()
    conn.close()
    return {"ok": True}


@router.post("/multiempresa/rota5/marcar-resolvido")
def rota5_marcar_resolvido(sku: str, nota: str = "balanco", dry_run: bool = True):
    """
    Marca como resolvidos (sem movimentar no Bling) os ajustes Rota 5 pendentes
    de UM SKU — usado quando o estoque do SKU já foi acertado por balanço/contagem
    física e a reversão automática não deve mais ser feita.
    dry_run=True (padrão): só lista o que seria marcado.
    """
    sku = (sku or "").strip()
    if not sku:
        return {"ok": False, "erro": "sku obrigatório"}
    init_db()
    conn = _db()
    where = """WHERE sku = ?
                 AND empresa_vendedora = 'shinsei'
                 AND id_mov_entrada_bling IS NOT NULL
                 AND status = 'concluido'
                 AND (erro_detalhe IS NULL OR erro_detalhe NOT LIKE '%REVERSAL%')"""
    rows = conn.execute(f"SELECT id, quantidade FROM me_ajustes {where}", (sku,)).fetchall()
    ids = [r["id"] for r in rows]
    qtd = sum(float(r["quantidade"] or 0) for r in rows)
    marcados = 0
    if not dry_run and ids:
        cur = conn.execute(
            f"UPDATE me_ajustes SET erro_detalhe=?, atualizado_em=? {where}",
            (f"REVERSAL resolvido sem movimentar ({nota[:120]}) {_agora()}", _agora(), sku),
        )
        conn.commit()
        marcados = cur.rowcount
    conn.close()
    return {"ok": True, "dry_run": dry_run, "sku": sku, "encontrados": len(ids),
            "quantidade_total": qtd, "marcados": marcados, "ids": ids}


@router.post("/multiempresa/reverter-rota5")
def reverter_rota5(dry_run: bool = True, limit: int = 50):
    """
    Reverte as movimentações incorretas criadas pela Rota 5 (Shinsei vende → AKG Geral).

    Para cada ajuste errado (empresa_vendedora='shinsei' com id_mov_entrada_bling):
      - Cria SAÍDA no Shinsei Geral para desfazer a entrada artificial
      - Cria ENTRADA no AKG Geral para desfazer a saída errada (se mov_saida existia)

    dry_run=True (padrão): apenas lista o que seria feito, sem movimentar.
    limit: quantos ajustes processar por chamada (evitar timeout).
    """
    from services.multiempresa_correcao import DEP_SHINSEI_GERAL, DEP_AKG_GERAL

    init_db()
    conn = _db()
    rows = conn.execute(
        """SELECT * FROM me_ajustes
           WHERE empresa_vendedora = 'shinsei'
             AND id_mov_entrada_bling IS NOT NULL
             AND status = 'concluido'
             AND (erro_detalhe IS NULL OR erro_detalhe NOT LIKE '%REVERSAL%')
           ORDER BY id DESC
           LIMIT ?""",
        (limit,)
    ).fetchall()
    conn.close()

    resultados = []
    ok_sh = err_sh = ok_akg = err_akg = skip_akg = 0

    for row in rows:
        aj = dict(row)
        sku     = aj["sku"]
        qtd     = float(aj["quantidade"])
        pid_v   = aj["id_pedido_bling"]
        mov_e   = aj["id_mov_entrada_bling"]
        mov_s   = aj.get("id_mov_saida_bling") or ""
        aj_id   = aj["id"]

        item = {"ajuste_id": aj_id, "sku": sku, "qtd": qtd, "pedido": pid_v,
                "shinsei_saida": None, "akg_entrada": None, "erros": []}

        if dry_run:
            item["shinsei_saida"] = "DRY_RUN"
            item["akg_entrada"]   = "DRY_RUN" if (mov_s and not mov_s.startswith("ok-504")) else "SKIP"
            resultados.append(item)
            continue

        # ── 0. Reservar antes de movimentar (evita reversão duplicada) ───
        from services.multiempresa_correcao import _reservar_reversao
        if not _reservar_reversao(aj_id):
            item["erros"].append("ja_reservado_ou_falha_ao_marcar")
            resultados.append(item)
            continue

        # ── 1. Reverter entrada artificial em Shinsei Geral ──────────────
        id_prod_sh = _buscar_id_produto("shinsei", sku)
        if id_prod_sh:
            obs = f"REVERSAL-SHINSEI:{pid_v}-SKU:{sku}|correcao_rota5"
            mid, err = _movimentar("shinsei", id_prod_sh, DEP_SHINSEI_GERAL, "S", qtd, obs)
            if mid:
                item["shinsei_saida"] = mid
                ok_sh += 1
            else:
                item["erros"].append(f"shinsei_saida: {err}")
                err_sh += 1
        else:
            item["erros"].append("shinsei: produto não encontrado")
            err_sh += 1

        # ── 2. Reverter saída errada de AKG Geral ────────────────────────
        if mov_s and not mov_s.startswith("ok-504"):
            id_prod_akg = _buscar_id_produto("akg", sku)
            if id_prod_akg:
                obs = f"REVERSAL-AKG:{pid_v}-SKU:{sku}|correcao_rota5"
                mid, err = _movimentar("akg", id_prod_akg, DEP_AKG_GERAL, "E", qtd, obs)
                if mid:
                    item["akg_entrada"] = mid
                    ok_akg += 1
                else:
                    item["erros"].append(f"akg_entrada: {err}")
                    err_akg += 1
            else:
                item["erros"].append("akg: produto não encontrado")
                err_akg += 1
        else:
            item["akg_entrada"] = "SKIP_504"
            skip_akg += 1

        # Marcar o resultado final (o ajuste já está reservado e não volta à fila)
        detalhe = (f"REVERSAL concluido em {_agora()}" if not item["erros"]
                   else f"REVERSAL parcial: {'; '.join(item['erros'])}")
        conn2 = _db()
        conn2.execute(
            "UPDATE me_ajustes SET erro_detalhe=?, atualizado_em=? WHERE id=?",
            (detalhe, _agora(), aj_id)
        )
        conn2.commit()
        conn2.close()

        resultados.append(item)

    return {
        "dry_run": dry_run,
        "total_encontrados": len(rows),
        "resumo": {"shinsei_saida_ok": ok_sh, "shinsei_saida_err": err_sh,
                   "akg_entrada_ok": ok_akg, "akg_entrada_err": err_akg, "akg_skip_504": skip_akg},
        "itens": resultados[:20],  # limitar resposta
    }


@router.post("/multiempresa/enriquecer-nf")
def enriquecer_nf(batch: int = 20):
    """
    Dispara manualmente o enriquecimento de numero_nf nos ajustes multiempresa.
    Consulta GET /notas-fiscais?idPedidoVenda={id} para cada pedido sem NF.
    batch: quantos pedidos consultar por chamada (default 20).
    """
    resultado = job_enriquecer_nf(batch=batch)
    return {"ok": True, **resultado}


@router.post("/multiempresa/transferir-akg-shinsei")
def transferir_akg_para_shinsei(dry_run: bool = True, data_corte: str = "2026-09-04"):
    """
    Corrige o bug multiempresa transferindo estoque AKG Geral → Shinsei Geral.

    Apenas as quantidades vendidas na Shinsei APÓS data_corte (padrão: 04/09/2026,
    data da última nota da General Corporate na AKG). Não cobre negativos históricos.

    Para cada SKU afetado:
      qtd_transferir = min(qty_vendida_após_corte, abs(saldo_negativo_shinsei))
      1. ENTRADA no Shinsei Geral (zera o negativo causado pela venda)
      2. SAÍDA no AKG Geral (debita de onde o estoque realmente saiu)

    dry_run=true (padrão): apenas lista, não altera.
    """
    import re
    import time
    from datetime import datetime

    DEP_SHINSEI = 14636070822
    DEP_AKG     = 14889056234
    base        = "https://api.bling.com.br/Api/v3"
    OBS         = f"Correcao bug multiempresa pos {data_corte} — AKG Geral -> Shinsei Geral"

    hdrs_s = _hdrs(EMPRESA_SHINSEI)
    hdrs_a = _hdrs(EMPRESA_AKG)

    def _bling_get(url, headers, params=None, retries=5):
        """GET com retry exponencial em 429."""
        for i in range(retries):
            r = _req.get(url, headers=headers, params=params, timeout=30)
            if r.status_code == 429:
                wait = 2 ** i  # 1s, 2s, 4s, 8s, 16s
                time.sleep(wait)
                continue
            return r
        return r

    # ── 1) Listar produtos Shinsei com saldo total negativo ────────────────────
    # /produtos retorna estoque.saldoVirtualTotal (total geral); depois confirmamos por depósito
    saldo_negativo: dict[str, dict] = {}   # sku → {produto_id, nome, saldo}
    pagina = 1
    while True:
        r = _bling_get(f"{base}/produtos", hdrs_s,
                       params={"pagina": pagina, "limite": 100, "situacao": "A",
                               "tipo": "P"})
        if not r.ok:
            return {"ok": False, "erro": f"Shinsei produtos HTTP {r.status_code}: {r.text[:300]}"}
        prods = r.json().get("data", [])
        if not prods:
            break
        time.sleep(0.35)
        for p in prods:
            est = p.get("estoque") or {}
            saldo_total = float(est.get("saldoVirtualTotal", 0) or 0)
            if saldo_total >= 0:
                continue
            # Confirmar saldo no depósito específico (kits tipo=P não têm registro por depósito)
            prod_id = p["id"]
            time.sleep(0.4)  # Bling rate limit: 3 req/s
            rs = _bling_get(f"{base}/estoques/saldos", hdrs_s,
                            params={"produto": prod_id, "deposito": DEP_SHINSEI})
            if rs.ok:
                saldos = rs.json().get("data", [])
                saldo_dep = float((saldos[0].get("saldoVirtualTotal", 0) if saldos else 0) or 0)
            else:
                # Kits ou produtos sem registro de depósito: usar saldo total como proxy
                saldo_dep = saldo_total
            if saldo_dep < 0:
                sku = p.get("codigo", "")
                if sku:
                    saldo_negativo[sku] = {
                        "produto_id_shinsei": prod_id,
                        "nome": p.get("nome", ""),
                        "saldo_shinsei": saldo_dep,
                    }
        pagina += 1

    if not saldo_negativo:
        return {"ok": True, "msg": "Nenhum saldo negativo no Shinsei Geral.", "total": 0}

    # ── 2) Pedidos de venda Shinsei confirmados após data_corte ───────────────
    # situacoes confirmadas: 9=Atendido, 12=Em andamento, 15=Em andamento
    SITUACOES_OK = {9, 12, 15}
    vendas_pos_corte: dict[str, int] = {}   # sku → qtd vendida após corte

    # Bling limita período a 366 dias — usar hoje+1 como dataFinal
    # Listing /pedidos/vendas NÃO retorna itens — precisa GET /pedidos/vendas/{id} por pedido
    import datetime as _dt
    data_final = (_dt.datetime.now() + _dt.timedelta(days=1)).strftime("%Y-%m-%d")
    pagina = 1
    ids_confirmados: list[int] = []
    while True:
        r = _bling_get(f"{base}/pedidos/vendas", hdrs_s,
                       params={"pagina": pagina, "limite": 100,
                               "dataInicial": data_corte, "dataFinal": data_final})
        if not r.ok:
            break
        pedidos = r.json().get("data", [])
        if not pedidos:
            break
        time.sleep(0.35)
        for ped in pedidos:
            sit_id = (ped.get("situacao") or {}).get("id", 0)
            if int(sit_id or 0) in SITUACOES_OK:
                ids_confirmados.append(ped["id"])
        pagina += 1

    # Buscar detalhe de cada pedido confirmado para extrair itens
    for ped_id in ids_confirmados:
        time.sleep(0.4)
        rd = _bling_get(f"{base}/pedidos/vendas/{ped_id}", hdrs_s)
        if not rd.ok:
            continue
        ped_det = rd.json().get("data", {})
        for item in (ped_det.get("itens") or []):
            sku = item.get("codigo", "")
            qtd = float(item.get("quantidade", 0))
            if sku and qtd > 0:
                vendas_pos_corte[sku] = vendas_pos_corte.get(sku, 0) + int(qtd)

    def _get_componentes(prod_id, hdrs):
        """Retorna lista de {id, qtd_por_kit} dos componentes físicos. Vazio se produto simples."""
        time.sleep(0.4)
        rd = _bling_get(f"{base}/produtos/{prod_id}", hdrs)
        if not rd.ok:
            return []
        estrutura = rd.json().get("data", {}).get("estrutura", {}) or {}
        comps = estrutura.get("componentes", []) or []
        return [{"id": c["produto"]["id"], "qtd_por_kit": float(c.get("quantidade", 1))}
                for c in comps if c.get("produto", {}).get("id")]

    # ── 3) Identificar kits e propagar vendas para componentes físicos ─────────
    # Produtos virtuais (kits) não têm estoque próprio — o débito ocorre nos componentes.
    # O mesmo físico pode ser componente de centenas de kits; ajustar o kit expandido
    # duplicaria a correção se o físico também aparecer na lista de negativos.
    # Solução: propagar vendas dos kits para os IDs dos componentes, ajustar só físicos.
    _comp_cache: dict[int, list] = {}  # prod_id → [componentes]
    vendas_fisico_extra: dict[int, int] = {}  # prod_id_componente → qtd adicional via kits

    for sku, info in saldo_negativo.items():
        qtd_kit_vendida = vendas_pos_corte.get(sku, 0)
        if qtd_kit_vendida == 0:
            continue
        prod_id = info["produto_id_shinsei"]
        comps = _get_componentes(prod_id, hdrs_s)
        _comp_cache[prod_id] = comps
        if comps:
            # Kit virtual — propagar vendas para componentes físicos
            info["eh_kit"] = True
            for c in comps:
                qtd_comp = int(c["qtd_por_kit"] * qtd_kit_vendida)
                vendas_fisico_extra[c["id"]] = vendas_fisico_extra.get(c["id"], 0) + qtd_comp

    # ── 4) Calcular quantidade a transferir — apenas físicos ──────────────────
    # Kits virtuais são pulados; seus componentes físicos recebem as vendas propagadas
    prod_id_to_sku = {v["produto_id_shinsei"]: k for k, v in saldo_negativo.items()}
    transferencias: list[dict] = []
    for sku, info in saldo_negativo.items():
        if info.get("eh_kit"):
            continue  # kit virtual — ajuste vai nos componentes físicos
        prod_id = info["produto_id_shinsei"]
        vendas_diretas = vendas_pos_corte.get(sku, 0)
        vendas_via_kit = vendas_fisico_extra.get(prod_id, 0)
        vendido = vendas_diretas + vendas_via_kit
        if vendido == 0:
            continue  # negativo histórico — pula
        qtd = min(vendido, abs(info["saldo_shinsei"]))
        if qtd > 0:
            transferencias.append({
                "sku": sku,
                "nome": info["nome"],
                "produto_id_shinsei": prod_id,
                "saldo_shinsei": info["saldo_shinsei"],
                "vendido_direto": vendas_diretas,
                "vendido_via_kit": vendas_via_kit,
                "vendido_pos_corte": vendido,
                "qtd_transferir": qtd,
                "produto_id_akg": None,
            })

    if not transferencias:
        return {
            "ok": True,
            "msg": "Nenhum SKU negativo com vendas após data_corte encontrado.",
            "negativos_total": len(saldo_negativo),
            "negativos_historicos": len(saldo_negativo),
        }

    # ── 5) Buscar IDs AKG para os SKUs afetados ───────────────────────────────
    # Renovar token AKG (pode ter expirado durante saldo checks longos)
    hdrs_a = _hdrs(EMPRESA_AKG)
    skus_afetados = {t["sku"] for t in transferencias}
    sku_to_akg_id: dict[str, int] = {}
    for sku in skus_afetados:
        time.sleep(0.4)
        r = _bling_get(f"{base}/produtos", hdrs_a,
                       params={"codigo": sku, "situacao": "A"})
        if not r.ok:
            continue
        prods = r.json().get("data", [])
        if prods:
            sku_to_akg_id[sku] = prods[0]["id"]

    for t in transferencias:
        t["produto_id_akg"] = sku_to_akg_id.get(t["sku"])

    def _ajustar_estoque(prod_id, deposito, operacao, qtd, hdrs):
        """POST /estoques para produto físico. Retorna (ok, err_msg)."""
        time.sleep(0.4)
        try:
            r = _req.post(f"{base}/estoques", headers=hdrs, json={
                "produto": {"id": prod_id}, "deposito": {"id": deposito},
                "tipoOperacao": operacao, "quantidade": int(qtd), "observacoes": OBS,
            }, timeout=30)
            return r.ok, ("" if r.ok else f"HTTP {r.status_code}: {r.text[:150]}")
        except Exception as exc:
            return False, str(exc)[:150]

    # ── 6) Construir lista de ajustes — apenas físicos ────────────────────────
    # Todos os produtos em transferencias já são físicos (kits foram pulados na etapa 4)
    ajustes: list[dict] = []
    for t in transferencias:
        ajustes.append({
            "sku": t["sku"], "nome": t["nome"],
            "prod_id_s": t["produto_id_shinsei"], "prod_id_a": t["produto_id_akg"],
            "qtd": t["qtd_transferir"], "tipo": "fisico",
        })

    kits_ignorados = sum(1 for info in saldo_negativo.values() if info.get("eh_kit"))
    if dry_run:
        sem_akg = [t for t in transferencias if not t["produto_id_akg"]]
        return {
            "ok": True,
            "dry_run": True,
            "data_corte": data_corte,
            "negativos_total": len(saldo_negativo),
            "negativos_kits_ignorados": kits_ignorados,
            "negativos_historicos_ignorados": len(saldo_negativo) - kits_ignorados - len(transferencias),
            "a_transferir": len(transferencias),
            "sem_id_akg": len(sem_akg),
            "itens": transferencias,
        }

    # ── 7) Aplicar movimentações ───────────────────────────────────────────────
    corrigidos, erros = [], []
    for aj in ajustes:
        entry = {"sku": aj["sku"], "nome": aj["nome"], "qtd": aj["qtd"]}

        # Entrada Shinsei Geral
        ok_e, err_e = _ajustar_estoque(aj["prod_id_s"], DEP_SHINSEI, "E", aj["qtd"], hdrs_s)
        if not ok_e:
            erros.append({**entry, "etapa": "entrada_shinsei", "erro": err_e})
            continue

        # Saída AKG Geral
        saida_ok, saida_err = False, "produto não encontrado na AKG"
        if aj["prod_id_a"]:
            saida_ok, saida_err = _ajustar_estoque(aj["prod_id_a"], DEP_AKG, "S", aj["qtd"], hdrs_a)

        corrigidos.append({**entry, "entrada_shinsei": True,
                           "saida_akg": saida_ok, "saida_akg_err": saida_err})

    return {
        "ok": True,
        "dry_run": False,
        "data_corte": data_corte,
        "total_fisicos": len(transferencias),
        "corrigidos": len(corrigidos),
        "erros": len(erros),
        "detalhes_erro": erros[:10],
        "detalhes": corrigidos[:30],
    }


@router.post("/multiempresa/transferir-shinsei-akg")
def transferir_shinsei_para_akg(dry_run: bool = True, data_corte: str = "2026-09-04"):
    """
    Direção inversa: vendas AKG que debitaram do AKG Geral indevidamente,
    quando o estoque real estava no Shinsei Geral.

    ENTRADA AKG Geral + SAÍDA Shinsei Geral para os físicos negativos na AKG
    com vendas após data_corte.
    """
    import time
    import datetime as _dt

    DEP_SHINSEI = 14636070822
    DEP_AKG     = 14889056234
    base        = "https://api.bling.com.br/Api/v3"
    OBS         = f"Correcao bug multiempresa pos {data_corte} — Shinsei Geral -> AKG Geral"

    hdrs_s = _hdrs(EMPRESA_SHINSEI)
    hdrs_a = _hdrs(EMPRESA_AKG)

    def _bling_get(url, headers, params=None, retries=5):
        for i in range(retries):
            r = _req.get(url, headers=headers, params=params, timeout=30)
            if r.status_code == 429:
                time.sleep(2 ** i)
                continue
            return r
        return r

    def _get_componentes(prod_id, hdrs):
        time.sleep(0.4)
        rd = _bling_get(f"{base}/produtos/{prod_id}", hdrs)
        if not rd.ok:
            return []
        estrutura = rd.json().get("data", {}).get("estrutura", {}) or {}
        comps = estrutura.get("componentes", []) or []
        return [{"id": c["produto"]["id"], "qtd_por_kit": float(c.get("quantidade", 1))}
                for c in comps if c.get("produto", {}).get("id")]

    def _ajustar_estoque(prod_id, deposito, operacao, qtd, hdrs):
        time.sleep(0.4)
        try:
            r = _req.post(f"{base}/estoques", headers=hdrs, json={
                "produto": {"id": prod_id}, "deposito": {"id": deposito},
                "tipoOperacao": operacao, "quantidade": int(qtd), "observacoes": OBS,
            }, timeout=30)
            return r.ok, ("" if r.ok else f"HTTP {r.status_code}: {r.text[:150]}")
        except Exception as exc:
            return False, str(exc)[:150]

    # 1) Negativos na AKG
    saldo_negativo: dict[str, dict] = {}
    pagina = 1
    while True:
        r = _bling_get(f"{base}/produtos", hdrs_a,
                       params={"pagina": pagina, "limite": 100, "situacao": "A", "tipo": "P"})
        if not r.ok:
            return {"ok": False, "erro": f"AKG produtos HTTP {r.status_code}: {r.text[:300]}"}
        prods = r.json().get("data", [])
        if not prods:
            break
        time.sleep(0.35)
        for p in prods:
            est = p.get("estoque") or {}
            saldo_total = float(est.get("saldoVirtualTotal", 0) or 0)
            if saldo_total >= 0:
                continue
            prod_id = p["id"]
            time.sleep(0.4)
            rs = _bling_get(f"{base}/estoques/saldos", hdrs_a,
                            params={"produto": prod_id, "deposito": DEP_AKG})
            if rs.ok:
                saldos = rs.json().get("data", [])
                saldo_dep = float((saldos[0].get("saldoVirtualTotal", 0) if saldos else 0) or 0)
            else:
                saldo_dep = saldo_total
            if saldo_dep < 0:
                sku = p.get("codigo", "")
                if sku:
                    saldo_negativo[sku] = {
                        "produto_id_akg": prod_id,
                        "nome": p.get("nome", ""),
                        "saldo_akg": saldo_dep,
                    }
        pagina += 1

    if not saldo_negativo:
        return {"ok": True, "msg": "Nenhum saldo negativo na AKG Geral.", "total": 0}

    # 2) Pedidos AKG confirmados após data_corte
    SITUACOES_OK = {9, 12, 15}
    vendas_pos_corte: dict[str, int] = {}
    data_final = (_dt.datetime.now() + _dt.timedelta(days=1)).strftime("%Y-%m-%d")
    pagina = 1
    ids_confirmados: list[int] = []
    while True:
        r = _bling_get(f"{base}/pedidos/vendas", hdrs_a,
                       params={"pagina": pagina, "limite": 100,
                               "dataInicial": data_corte, "dataFinal": data_final})
        if not r.ok:
            break
        pedidos = r.json().get("data", [])
        if not pedidos:
            break
        time.sleep(0.35)
        for ped in pedidos:
            sit_id = (ped.get("situacao") or {}).get("id", 0)
            if int(sit_id or 0) in SITUACOES_OK:
                ids_confirmados.append(ped["id"])
        pagina += 1

    for ped_id in ids_confirmados:
        time.sleep(0.4)
        rd = _bling_get(f"{base}/pedidos/vendas/{ped_id}", hdrs_a)
        if not rd.ok:
            continue
        for item in (rd.json().get("data", {}).get("itens") or []):
            sku = item.get("codigo", "")
            qtd = float(item.get("quantidade", 0))
            if sku and qtd > 0:
                vendas_pos_corte[sku] = vendas_pos_corte.get(sku, 0) + int(qtd)

    # 3) Propagar vendas de kits para componentes físicos
    _comp_cache: dict[int, list] = {}
    vendas_fisico_extra: dict[int, int] = {}
    for sku, info in saldo_negativo.items():
        qtd_kit_vendida = vendas_pos_corte.get(sku, 0)
        if qtd_kit_vendida == 0:
            continue
        prod_id = info["produto_id_akg"]
        comps = _get_componentes(prod_id, hdrs_a)
        _comp_cache[prod_id] = comps
        if comps:
            info["eh_kit"] = True
            for c in comps:
                qtd_comp = int(c["qtd_por_kit"] * qtd_kit_vendida)
                vendas_fisico_extra[c["id"]] = vendas_fisico_extra.get(c["id"], 0) + qtd_comp

    # 4) Transferências — apenas físicos AKG
    transferencias: list[dict] = []
    for sku, info in saldo_negativo.items():
        if info.get("eh_kit"):
            continue
        prod_id = info["produto_id_akg"]
        vendas_diretas = vendas_pos_corte.get(sku, 0)
        vendas_via_kit = vendas_fisico_extra.get(prod_id, 0)
        vendido = vendas_diretas + vendas_via_kit
        if vendido == 0:
            continue
        qtd = min(vendido, abs(info["saldo_akg"]))
        if qtd > 0:
            transferencias.append({
                "sku": sku, "nome": info["nome"],
                "produto_id_akg": prod_id,
                "saldo_akg": info["saldo_akg"],
                "vendido_direto": vendas_diretas,
                "vendido_via_kit": vendas_via_kit,
                "vendido_pos_corte": vendido,
                "qtd_transferir": qtd,
                "produto_id_shinsei": None,
            })

    if not transferencias:
        kits_ign = sum(1 for i in saldo_negativo.values() if i.get("eh_kit"))
        return {
            "ok": True,
            "msg": "Nenhum SKU negativo AKG com vendas após data_corte.",
            "negativos_total": len(saldo_negativo),
            "negativos_kits_ignorados": kits_ign,
            "negativos_historicos": len(saldo_negativo) - kits_ign,
        }

    # 5) Buscar IDs Shinsei
    hdrs_s = _hdrs(EMPRESA_SHINSEI)
    for t in transferencias:
        time.sleep(0.4)
        r = _bling_get(f"{base}/produtos", hdrs_s,
                       params={"codigo": t["sku"], "situacao": "A"})
        if not r.ok:
            continue
        prods = r.json().get("data", [])
        if prods:
            t["produto_id_shinsei"] = prods[0]["id"]

    kits_ignorados = sum(1 for i in saldo_negativo.values() if i.get("eh_kit"))
    if dry_run:
        sem_shinsei = [t for t in transferencias if not t["produto_id_shinsei"]]
        return {
            "ok": True, "dry_run": True, "data_corte": data_corte,
            "negativos_total": len(saldo_negativo),
            "negativos_kits_ignorados": kits_ignorados,
            "negativos_historicos_ignorados": len(saldo_negativo) - kits_ignorados - len(transferencias),
            "a_transferir": len(transferencias),
            "sem_id_shinsei": len(sem_shinsei),
            "itens": transferencias,
        }

    # 6) Aplicar movimentações
    corrigidos, erros = [], []
    for t in transferencias:
        entry = {"sku": t["sku"], "nome": t["nome"], "qtd": t["qtd_transferir"]}
        ok_e, err_e = _ajustar_estoque(t["produto_id_akg"], DEP_AKG, "E", t["qtd_transferir"], hdrs_a)
        if not ok_e:
            erros.append({**entry, "etapa": "entrada_akg", "erro": err_e})
            continue
        saida_ok, saida_err = False, "produto não encontrado na Shinsei"
        if t["produto_id_shinsei"]:
            saida_ok, saida_err = _ajustar_estoque(t["produto_id_shinsei"], DEP_SHINSEI, "S",
                                                    t["qtd_transferir"], hdrs_s)
        corrigidos.append({**entry, "entrada_akg": True,
                           "saida_shinsei": saida_ok, "saida_shinsei_err": saida_err})

    return {
        "ok": True, "dry_run": False, "data_corte": data_corte,
        "total_fisicos": len(transferencias),
        "corrigidos": len(corrigidos), "erros": len(erros),
        "detalhes_erro": erros[:10], "detalhes": corrigidos[:30],
    }


def _varrer_negativos_akg(incluir_positivos: bool = False,
                          apenas_sku: str | None = None) -> list[dict]:
    """
    Varre todos os produtos físicos AKG com saldoVirtualTotal != 0.
    incluir_positivos=False (padrão): só negativos (saldo < 0).
    incluir_positivos=True: todos com saldo != 0 (estratégia depósito virtual).
    Para cada item, busca o produto e saldo no Shinsei Geral.
    Headers renovados a cada 50 itens para não expirar em varreduras longas.
    """
    import time as _t
    import requests as _req

    BLING_API = "https://api.bling.com.br/Api/v3"
    DEP_SHINSEI = 14636070822

    def _get(url, hdrs, params=None):
        for _ in range(4):
            r = _req.get(url, headers=hdrs, params=params, timeout=25)
            if r.status_code == 429:
                _t.sleep(3)
                continue
            return r
        return r

    DEP_AKG = 14889056234
    negativos = []
    pais_v = []
    pagina = 1
    while True:
        hdrs_a = _hdrs(EMPRESA_AKG)  # renovar a cada página
        r = _get(f"{BLING_API}/produtos", hdrs_a,
                 params={"pagina": pagina, "limite": 100, "situacao": "A", "tipo": "P"})
        if not r.ok:
            break
        prods = r.json().get("data", [])
        if not prods:
            break
        _t.sleep(0.25)
        for p in prods:
            # Pai com variações (V) e kit virtual (E) não têm estoque próprio:
            # lançar neles não move nada (ou move componentes). Pais V são
            # expandidos abaixo nas variações simples.
            if p.get("formato") == "V":
                pais_v.append(p["id"])
                continue
            if p.get("formato") == "E":
                continue
            est = p.get("estoque") or {}
            saldo = float(est.get("saldoVirtualTotal", 0) or 0)
            if saldo == 0:
                continue
            if saldo > 0 and not incluir_positivos:
                continue
            negativos.append({
                "sku": p.get("codigo", ""),
                "nome": str(p.get("nome", ""))[:80],
                "id_akg": p["id"],
                "saldo_akg": saldo,
                "saldo_shinsei": None,
                "id_shinsei": None,
            })
        pagina += 1

    # Variações-filhas não vêm na listagem /produtos → expandir cada pai V.
    # Só NEGATIVOS de variações simples (formato S); kits-variação (E) se
    # ajustam pelos componentes.
    # Variações no ciclo automático: ligado (teste 6.3 OK 29/11). Desligar: NEGATIVOS_AKG_VARIACOES=0
    # (ou quando apenas_sku é pedido manualmente) — testar 1 antes de escalar.
    import os as _os
    if not (apenas_sku or _os.getenv("NEGATIVOS_AKG_VARIACOES", "1") == "1"):
        pais_v = []
    ja = {n["id_akg"] for n in negativos}
    var_ids = {}
    for i, pid in enumerate(pais_v):
        if i % 50 == 0:
            hdrs_a = _hdrs(EMPRESA_AKG)
        _t.sleep(0.3)
        r = _get(f"{BLING_API}/produtos/{pid}", hdrs_a)
        if not r.ok:
            continue
        for v in (r.json().get("data") or {}).get("variacoes") or []:
            if v.get("id") and v["id"] not in ja:
                var_ids[v["id"]] = v
    ids = list(var_ids)
    for i in range(0, len(ids), 50):
        hdrs_a = _hdrs(EMPRESA_AKG)
        _t.sleep(0.3)
        r = _get(f"{BLING_API}/estoques/saldos/{DEP_AKG}", hdrs_a,
                 params={"idsProdutos[]": ids[i:i + 50]})
        if not r.ok:
            continue
        for row in r.json().get("data") or []:
            saldo = float(row.get("saldoFisicoTotal", 0) or 0)
            if saldo >= 0:
                continue
            vid = (row.get("produto") or {}).get("id")
            _t.sleep(0.3)
            rd = _get(f"{BLING_API}/produtos/{vid}", hdrs_a)
            det = (rd.json().get("data") or {}) if rd.ok else {}
            if det.get("formato") != "S":
                continue
            negativos.append({
                "sku": det.get("codigo") or var_ids[vid].get("codigo", ""),
                "nome": str(det.get("nome") or var_ids[vid].get("nome", ""))[:80],
                "id_akg": vid,
                "saldo_akg": saldo,
                "saldo_shinsei": None,
                "id_shinsei": None,
                "variacao": True,
            })

    if apenas_sku:
        negativos = [n for n in negativos if n["sku"] == apenas_sku]

    # Enriquecer com dados Shinsei — renovar headers a cada 50 itens
    for i, n in enumerate(negativos):
        if i % 50 == 0:
            hdrs_s = _hdrs(EMPRESA_SHINSEI)
        if not n["sku"]:
            continue
        _t.sleep(0.25)
        r = _get(f"{BLING_API}/produtos", hdrs_s,
                 params={"codigo": n["sku"], "situacao": "A"})
        if not r.ok:
            continue
        prods_s = r.json().get("data", [])
        if not prods_s:
            continue
        prod_s = next((p for p in prods_s if str(p.get("codigo","")) == n["sku"]), prods_s[0])
        n["id_shinsei"] = prod_s["id"]
        _t.sleep(0.25)
        # Saldo do Geral Shinsei (de onde sai a mercadoria) — não o total,
        # que inclui Full ML.
        rs = _get(f"{BLING_API}/estoques/saldos/{DEP_SHINSEI}", hdrs_s,
                  params={"idsProdutos[]": prod_s["id"]})
        if rs.ok:
            saldos = rs.json().get("data", [])
            n["saldo_shinsei"] = float(saldos[0].get("saldoFisicoTotal", 0) or 0) if saldos else 0
        else:
            # Sem saldo confiável do Geral → não movimenta (cai em "Shinsei insuficiente")
            n["saldo_shinsei"] = None

    negativos.sort(key=lambda x: x["saldo_akg"])
    return negativos


def _varrer_negativos_shinsei() -> list[dict]:
    """
    Varre todos os produtos físicos Shinsei com saldoVirtualTotal < 0.
    Para cada negativo, busca o produto e saldo na AKG Geral.
    Headers renovados a cada 50 itens para não expirar.
    """
    import time as _t
    import requests as _req

    BLING_API = "https://api.bling.com.br/Api/v3"
    DEP_AKG = 14889056234

    def _get(url, hdrs, params=None):
        for _ in range(4):
            r = _req.get(url, headers=hdrs, params=params, timeout=25)
            if r.status_code == 429:
                _t.sleep(3)
                continue
            return r
        return r

    negativos = []
    pagina = 1
    while True:
        hdrs_s = _hdrs(EMPRESA_SHINSEI)
        r = _get(f"{BLING_API}/produtos", hdrs_s,
                 params={"pagina": pagina, "limite": 100, "situacao": "A", "tipo": "P"})
        if not r.ok:
            break
        prods = r.json().get("data", [])
        if not prods:
            break
        _t.sleep(0.25)
        for p in prods:
            est = p.get("estoque") or {}
            saldo = float(est.get("saldoVirtualTotal", 0) or 0)
            if saldo >= 0:
                continue
            negativos.append({
                "sku": p.get("codigo", ""),
                "nome": str(p.get("nome", ""))[:80],
                "id_shinsei": p["id"],
                "saldo_shinsei": saldo,
                "saldo_akg": None,
                "id_akg": None,
            })
        pagina += 1

    # Enriquecer com dados AKG — renovar headers a cada 50 itens
    for i, n in enumerate(negativos):
        if i % 50 == 0:
            hdrs_a = _hdrs(EMPRESA_AKG)
        if not n["sku"]:
            continue
        _t.sleep(0.25)
        r = _get(f"{BLING_API}/produtos", hdrs_a,
                 params={"codigo": n["sku"], "situacao": "A"})
        if not r.ok:
            continue
        prods_a = r.json().get("data", [])
        if not prods_a:
            continue
        prod_a = next((p for p in prods_a if str(p.get("codigo","")) == n["sku"]), prods_a[0])
        n["id_akg"] = prod_a["id"]
        _t.sleep(0.25)
        rs = _get(f"{BLING_API}/estoques/saldos", hdrs_a,
                  params={"produto": prod_a["id"], "deposito": DEP_AKG})
        if rs.ok:
            saldos = rs.json().get("data", [])
            n["saldo_akg"] = float(saldos[0].get("saldoVirtualTotal", 0) or 0) if saldos else 0
        else:
            n["saldo_akg"] = float((prod_a.get("estoque") or {}).get("saldoVirtualTotal", 0) or 0)

    negativos.sort(key=lambda x: x["saldo_shinsei"])
    return negativos


_negativos_akg_cache: dict = {}      # armazena resultado da última varredura AKG
_negativos_shinsei_cache: dict = {}  # armazena resultado da última varredura Shinsei


def _job_negativos_shinsei(aplicar: bool, obs_extra: str = "") -> None:
    """Executa varredura de negativos Shinsei + correção em background."""
    import time as _t
    import requests as _req

    BLING_API = "https://api.bling.com.br/Api/v3"
    DEP_SHINSEI = 14636070822
    DEP_AKG     = 14889056234
    OBS = f"Correcao bug multiempresa — componentes Shinsei nao transferidos da AKG{' ' + obs_extra if obs_extra else ''}"

    _negativos_shinsei_cache["status"] = "em_andamento"
    _negativos_shinsei_cache["iniciado_em"] = _agora()
    _negativos_shinsei_cache["aplicar"] = aplicar

    try:
        itens = _varrer_negativos_shinsei()
        _negativos_shinsei_cache["itens"] = itens
        _negativos_shinsei_cache["total_negativos"] = len(itens)

        if not aplicar:
            _negativos_shinsei_cache["status"] = "concluido_dry_run"
            _negativos_shinsei_cache["concluido_em"] = _agora()
            return

        corrigidos, erros = [], []
        for n in itens:
            if not n.get("id_shinsei") or not n.get("id_akg"):
                erros.append({"sku": n["sku"], "erro": "sem id em uma das empresas"})
                continue
            qtd = min(abs(n["saldo_shinsei"]), max(0, n.get("saldo_akg") or 0))
            if qtd == 0:
                erros.append({"sku": n["sku"], "nome": n["nome"],
                               "saldo_shinsei": n["saldo_shinsei"],
                               "erro": f"AKG insuficiente (saldo={n.get('saldo_akg')})"})
                continue
            hdrs_s = _hdrs(EMPRESA_SHINSEI)
            hdrs_a = _hdrs(EMPRESA_AKG)
            _t.sleep(0.35)
            re = _req.post(f"{BLING_API}/estoques", headers=hdrs_s, json={
                "produto": {"id": n["id_shinsei"]}, "deposito": {"id": DEP_SHINSEI},
                "tipoOperacao": "E", "quantidade": int(qtd), "observacoes": OBS,
            }, timeout=30)
            entrada_ok = re.ok or re.status_code == 504
            _t.sleep(0.35)
            rs = _req.post(f"{BLING_API}/estoques", headers=hdrs_a, json={
                "produto": {"id": n["id_akg"]}, "deposito": {"id": DEP_AKG},
                "tipoOperacao": "S", "quantidade": int(qtd), "observacoes": OBS,
            }, timeout=30)
            saida_ok = rs.ok or rs.status_code == 504
            entry = {"sku": n["sku"], "nome": n["nome"], "qtd": qtd,
                     "saldo_shinsei_antes": n["saldo_shinsei"],
                     "entrada_shinsei": entrada_ok, "saida_akg": saida_ok}
            (corrigidos if entrada_ok else erros).append(entry)

        _negativos_shinsei_cache.update({
            "status": "concluido",
            "concluido_em": _agora(),
            "corrigidos": len(corrigidos),
            "erros_count": len(erros),
            "detalhes_corrigidos": corrigidos,
            "detalhes_erros": erros,
        })
    except Exception as exc:
        _negativos_shinsei_cache["status"] = "erro"
        _negativos_shinsei_cache["erro"] = str(exc)[:300]
        _negativos_shinsei_cache["concluido_em"] = _agora()


def _job_negativos_akg(aplicar: bool, obs_extra: str = "",
                       incluir_positivos: bool = True,
                       apenas_sku: str | None = None) -> None:
    """
    Sincroniza depósito AKG com Shinsei: mantém AKG em zero.
    saldo_akg < 0: ENTRADA AKG + SAÍDA Shinsei (repor do estoque pai).
    saldo_akg > 0: SAÍDA AKG + ENTRADA Shinsei (devolver ao estoque pai).
    incluir_positivos=True (padrão): trata ambos os casos (estratégia depósito virtual).
    """
    import time as _t
    import requests as _req

    BLING_API  = "https://api.bling.com.br/Api/v3"
    DEP_AKG    = 14889056234
    DEP_SHIN   = 14636070822
    OBS_BASE   = f"Sync deposito virtual AKG->Shinsei{' ' + obs_extra if obs_extra else ''}"

    hdrs_a = _hdrs(EMPRESA_AKG)
    hdrs_s = _hdrs(EMPRESA_SHINSEI)

    _negativos_akg_cache["status"] = "em_andamento"
    _negativos_akg_cache["iniciado_em"] = _agora()
    _negativos_akg_cache["aplicar"] = aplicar

    try:
        itens = _varrer_negativos_akg(incluir_positivos=incluir_positivos,
                                      apenas_sku=apenas_sku)
        _negativos_akg_cache["itens"] = itens
        _negativos_akg_cache["total_negativos"] = len(itens)

        if not aplicar:
            _negativos_akg_cache["status"] = "concluido_dry_run"
            _negativos_akg_cache["concluido_em"] = _agora()
            return

        corrigidos, erros = [], []
        for n in itens:
            if not n.get("id_akg") or not n.get("id_shinsei"):
                erros.append({"sku": n["sku"], "erro": "sem id em uma das empresas"})
                continue

            saldo = n["saldo_akg"]
            qtd = int(abs(saldo))
            if qtd == 0:
                continue

            # saldo < 0: AKG negativo → ENTRADA AKG + SAÍDA Shinsei (repor do pai)
            # saldo > 0: AKG positivo → SAÍDA AKG + ENTRADA Shinsei (devolver ao pai)
            if saldo < 0:
                # Limita pela disponibilidade no Shinsei
                shin_disp = max(0, n.get("saldo_shinsei") or 0)
                qtd = min(qtd, int(shin_disp))
                if qtd == 0:
                    erros.append({"sku": n["sku"], "nome": n["nome"],
                                  "saldo_akg": saldo,
                                  "erro": f"Shinsei insuficiente (saldo={n.get('saldo_shinsei')})"})
                    continue
                obs = f"{OBS_BASE}|negativo={saldo}"
                _t.sleep(0.35)
                r1 = _req.post(f"{BLING_API}/estoques", headers=hdrs_a, json={
                    "produto": {"id": n["id_akg"]}, "deposito": {"id": DEP_AKG},
                    "tipoOperacao": "E", "quantidade": qtd, "observacoes": obs,
                }, timeout=30)
                ok1 = r1.ok or r1.status_code == 504
                _t.sleep(0.35)
                r2 = _req.post(f"{BLING_API}/estoques", headers=hdrs_s, json={
                    "produto": {"id": n["id_shinsei"]}, "deposito": {"id": DEP_SHIN},
                    "tipoOperacao": "S", "quantidade": qtd, "observacoes": obs,
                }, timeout=30)
                ok2 = r2.ok or r2.status_code == 504
                entry = {"sku": n["sku"], "nome": n["nome"], "qtd": qtd,
                         "saldo_akg_antes": saldo, "direcao": "negativo→zero",
                         "entrada_akg": ok1, "saida_shinsei": ok2}
            else:
                # saldo > 0: AKG positivo → SAÍDA AKG + ENTRADA Shinsei
                obs = f"{OBS_BASE}|positivo={saldo}"
                _t.sleep(0.35)
                r1 = _req.post(f"{BLING_API}/estoques", headers=hdrs_a, json={
                    "produto": {"id": n["id_akg"]}, "deposito": {"id": DEP_AKG},
                    "tipoOperacao": "S", "quantidade": qtd, "observacoes": obs,
                }, timeout=30)
                ok1 = r1.ok or r1.status_code == 504
                _t.sleep(0.35)
                r2 = _req.post(f"{BLING_API}/estoques", headers=hdrs_s, json={
                    "produto": {"id": n["id_shinsei"]}, "deposito": {"id": DEP_SHIN},
                    "tipoOperacao": "E", "quantidade": qtd, "observacoes": obs,
                }, timeout=30)
                ok2 = r2.ok or r2.status_code == 504
                entry = {"sku": n["sku"], "nome": n["nome"], "qtd": qtd,
                         "saldo_akg_antes": saldo, "direcao": "positivo→zero",
                         "saida_akg": ok1, "entrada_shinsei": ok2}

            (corrigidos if ok1 else erros).append(entry)

        _negativos_akg_cache.update({
            "status": "concluido",
            "concluido_em": _agora(),
            "corrigidos": len(corrigidos),
            "erros_count": len(erros),
            "detalhes_corrigidos": corrigidos,
            "detalhes_erros": erros,
        })
    except Exception as exc:
        _negativos_akg_cache["status"] = "erro"
        _negativos_akg_cache["erro"] = str(exc)[:300]
        _negativos_akg_cache["concluido_em"] = _agora()


@router.post("/multiempresa/negativos-akg/iniciar")
def iniciar_negativos_akg(aplicar: bool = False, apenas_sku: str | None = None,
                          background_tasks=None):
    """
    Dispara varredura de negativos AKG em background.
    aplicar=false (padrão): só lista (dry_run).
    aplicar=true: aplica ENTRADA AKG + SAÍDA Shinsei para cada negativo.
    Verificar resultado: GET /multiempresa/negativos-akg/resultado
    """
    from fastapi import BackgroundTasks
    if background_tasks is None:
        background_tasks = BackgroundTasks()

    if _negativos_akg_cache.get("status") == "em_andamento":
        return {"ok": False, "msg": "Varredura já em andamento", "cache": _negativos_akg_cache}

    _negativos_akg_cache.clear()
    _negativos_akg_cache["status"] = "iniciando"

    import threading
    t = threading.Thread(target=_job_negativos_akg, args=(aplicar,),
                         kwargs={"apenas_sku": apenas_sku}, daemon=True)
    t.start()

    return {"ok": True, "msg": "Varredura iniciada em background", "aplicar": aplicar,
            "apenas_sku": apenas_sku,
            "resultado_em": "/multiempresa/negativos-akg/resultado"}


@router.get("/multiempresa/negativos-akg/resultado")
def resultado_negativos_akg():
    """Retorna o resultado da última varredura de negativos AKG."""
    if not _negativos_akg_cache:
        return {"ok": False, "msg": "Nenhuma varredura iniciada. Use POST /multiempresa/negativos-akg/iniciar"}
    return {"ok": True, **_negativos_akg_cache}


@router.post("/multiempresa/negativos-shinsei/iniciar")
def iniciar_negativos_shinsei(aplicar: bool = False):
    """
    Dispara varredura de negativos Shinsei em background.
    Detecta produtos físicos Shinsei com saldo negativo — causados por
    vendas na Shinsei cujos componentes estavam na AKG e nunca foram transferidos.
    aplicar=false (padrão): só lista (dry_run).
    aplicar=true: aplica ENTRADA Shinsei + SAÍDA AKG para cada negativo.
    Verificar resultado: GET /multiempresa/negativos-shinsei/resultado
    """
    if _negativos_shinsei_cache.get("status") == "em_andamento":
        return {"ok": False, "msg": "Varredura já em andamento", "cache": _negativos_shinsei_cache}

    _negativos_shinsei_cache.clear()
    _negativos_shinsei_cache["status"] = "iniciando"

    import threading
    t = threading.Thread(target=_job_negativos_shinsei, args=(aplicar,), daemon=True)
    t.start()

    return {"ok": True, "msg": "Varredura Shinsei iniciada em background", "aplicar": aplicar,
            "resultado_em": "/multiempresa/negativos-shinsei/resultado"}


@router.get("/multiempresa/negativos-shinsei/resultado")
def resultado_negativos_shinsei():
    """Retorna o resultado da última varredura de negativos Shinsei."""
    if not _negativos_shinsei_cache:
        return {"ok": False, "msg": "Nenhuma varredura iniciada. Use POST /multiempresa/negativos-shinsei/iniciar"}
    return {"ok": True, **_negativos_shinsei_cache}


@router.get("/multiempresa/status")
def get_status():
    init_db()
    conn = _db()

    def count(tabela, where=""):
        return conn.execute(f"SELECT COUNT(*) FROM {tabela} {where}").fetchone()[0]

    resumo = {
        "rotas_ativas": count("me_rotas", "WHERE ativo=1"),
        "vendas_concluidas": count("me_vendas", "WHERE status='concluido'"),
        "vendas_erro": count("me_vendas", "WHERE status='erro'"),
        "ajustes_concluidos": count("me_ajustes", "WHERE status='concluido'"),
        "ajustes_sem_rota": count("me_ajustes", "WHERE status IN ('pendente_configuracao_de_rota','sem_estoque_akg')"),
        "ajustes_erro": count("me_ajustes", "WHERE status='erro'"),
        "estornos_concluidos": count("me_estornos", "WHERE status='concluido'"),
    }
    conn.close()
    return resumo


# ─────────────────────────────────────────────────────────────────────────────
# Webhooks Bling (um endpoint por empresa — URLs distintas no Bling)
# ─────────────────────────────────────────────────────────────────────────────
#
#  Shinsei:  POST /multiempresa/webhook/bling/shinsei
#  AKG:      POST /multiempresa/webhook/bling/akg
#
# Configurar no Bling de cada conta:
#   Alias: shinsei-pricing   URL: https://shinsei-pricing.onrender.com/multiempresa/webhook/bling/<empresa>
#   Evento: Pedidos → Atualização (situação confirmada ou cancelada)
#
# Segurança: HMAC-SHA256 via header X-Bling-Signature-256 (mesmo secret das duas contas)
# Env var:   BLING_WEBHOOK_SECRET  (já existe no sistema)

_SITUACOES_CONFIRMADAS = {9, 12, 15}
_SITUACOES_CANCELADAS  = {11, 14, 76}


def _verificar_sig(raw: bytes, header: str) -> bool:
    secret = os.getenv("BLING_WEBHOOK_SECRET", "")
    if not secret or not header:
        return True  # sem secret configurado: aceita tudo (útil em dev)
    try:
        expected = "sha256=" + _hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
        return _hmac.compare_digest(expected, header)
    except Exception:
        return False


def _extrair_pedido_do_payload(body: dict) -> tuple[str | None, int | None, dict]:
    """
    Extrai (id_pedido, situacao_id, dados_pedido) do payload Bling.
    Suporta formato v3 (data.id / data.situacao) e legado (retorno.pedidos[]).
    """
    # Formato moderno Bling v3
    data = body.get("data") or {}
    if data.get("id"):
        sit = data.get("situacao") or {}
        sit_id = int(sit.get("id") or 0)
        return str(data["id"]), sit_id, data

    # Formato legado
    retorno = body.get("retorno") or {}
    pedidos = retorno.get("pedidos") or []
    if pedidos:
        ped = (pedidos[0].get("pedido") or pedidos[0])
        sit = ped.get("situacao") or {}
        sit_id = int(sit.get("id") or 0)
        return str(ped.get("id") or ""), sit_id, ped

    return None, None, {}


async def _handle_webhook(request: Request, background_tasks: BackgroundTasks,
                          empresa: str) -> dict:
    raw = await request.body()
    sig = request.headers.get("X-Bling-Signature-256", "")

    if not _verificar_sig(raw, sig):
        logger.warning("webhook [%s]: assinatura inválida", empresa)
        return {"ok": False, "erro": "assinatura_invalida"}

    try:
        body = await request.json() if not raw else __import__("json").loads(raw)
    except Exception:
        return {"ok": False, "erro": "json_invalido"}

    evento = (body.get("evento") or body.get("event") or "").lower()
    logger.info("webhook_bling [%s] evento=%s", empresa, evento)

    # Só processa eventos de pedido de venda
    if "pedido" not in evento and "venda" not in evento:
        return {"ok": True, "ignorado": True, "evento": evento}

    id_pedido, sit_id, dados_pedido = _extrair_pedido_do_payload(body)
    if not id_pedido:
        return {"ok": True, "ignorado": True, "motivo": "id_pedido_nao_encontrado"}

    init_db()

    if sit_id in _SITUACOES_CONFIRMADAS:
        # Se temos os dados do pedido no payload, processa direto
        # Se não (payload parcial), busca no Bling
        if not dados_pedido.get("itens"):
            try:
                dados_pedido = _fetch_pedido(empresa, id_pedido)
            except Exception as e:
                logger.error("webhook fetch pedido [%s/%s]: %s", empresa, id_pedido, e)
                return {"ok": False, "erro": str(e)}
        background_tasks.add_task(processar_pedido, empresa, dados_pedido)
        return {"ok": True, "acao": "processar_agendado", "pedido": id_pedido}

    elif sit_id in _SITUACOES_CANCELADAS:
        background_tasks.add_task(estornar_pedido, empresa, id_pedido)
        return {"ok": True, "acao": "estorno_agendado", "pedido": id_pedido}

    return {"ok": True, "ignorado": True, "situacao": sit_id}


@router.get("/multiempresa/webhook/bling/{empresa}")
def webhook_bling_verify(empresa: str):
    """Ping de verificação do Bling (GET) para manter o webhook ativo."""
    return {"ok": True, "empresa": empresa, "status": "ativo"}


@router.post("/multiempresa/webhook/bling/{empresa}")
async def webhook_bling(empresa: str, request: Request,
                        background_tasks: BackgroundTasks):
    if empresa not in (EMPRESA_SHINSEI, EMPRESA_AKG):
        return {"ok": False, "erro": f"empresa inválida: {empresa}"}
    return await _handle_webhook(request, background_tasks, empresa)


# ─────────────────────────────────────────────────────────────────────────────
# Reprocessar vendas travadas (total_itens=0 / status=concluido sem ajustes)
# ─────────────────────────────────────────────────────────────────────────────

@router.post("/multiempresa/normalizar-status")
def normalizar_status():
    """
    Atualiza me_vendas para 'sem_ajuste' quando todos os ajustes são 'sem_estoque_akg'
    (produto de estoque próprio Shinsei — não há ajuste AKG a fazer).
    """
    import sqlite3 as _sq
    conn = _sq.connect(str(DB_PATH))
    conn.row_factory = _sq.Row
    # 1. Reclassifica ajustes "produto nao encontrado" → sem_estoque_akg
    r1 = conn.execute(
        """UPDATE me_ajustes
           SET status = 'sem_estoque_akg'
           WHERE status = 'erro'
             AND erro_detalhe LIKE '%produto nao encontrado%'"""
    )
    ajustes_reclassificados = r1.rowcount

    # 2. Atualiza vendas onde agora todos os ajustes são sem_estoque_akg
    r2 = conn.execute(
        """UPDATE me_vendas
           SET status = 'sem_ajuste', atualizado_em = datetime('now')
           WHERE status IN ('erro', 'concluido')
             AND id IN (
               SELECT v.id FROM me_vendas v
               WHERE NOT EXISTS (
                 SELECT 1 FROM me_ajustes a
                 WHERE a.id_venda_ctrl = v.id
                   AND a.status NOT IN ('sem_estoque_akg')
               )
               AND EXISTS (
                 SELECT 1 FROM me_ajustes a
                 WHERE a.id_venda_ctrl = v.id
               )
             )"""
    )
    conn.commit()
    alterados = r2.rowcount
    conn.close()
    return {"ok": True, "ajustes_reclassificados": ajustes_reclassificados,
            "vendas_normalizadas": alterados}


@router.post("/multiempresa/reprocessar-zerados")
def reprocessar_zerados(background_tasks: BackgroundTasks, empresa: str = EMPRESA_SHINSEI,
                        limite: int = 100):
    """
    Localiza vendas com total_itens=0 e status=concluido (travadas pela idempotência)
    e força reprocessamento buscando os pedidos novamente no Bling.
    Útil para desbloquear o estado após o bug do job que passava itens=[].
    """
    import sqlite3 as _sq
    conn = _sq.connect(str(DB_PATH))
    conn.row_factory = _sq.Row
    # Vendas bloqueadas: concluído sem itens procesados e sem ajustes concluídos
    zerados = conn.execute(
        """SELECT DISTINCT v.id_pedido_bling, v.empresa_vendedora
           FROM me_vendas v
           WHERE v.empresa_vendedora = ?
             AND v.status IN ('concluido', 'erro', 'sem_ajuste')
             AND NOT EXISTS (
               SELECT 1 FROM me_ajustes a
               WHERE a.id_pedido_bling = v.id_pedido_bling
                 AND a.empresa_vendedora = v.empresa_vendedora
                 AND a.status IN ('concluido', 'sem_estoque_akg')
             )
           LIMIT ?""",
        (empresa, limite)
    ).fetchall()
    conn.close()

    if not zerados:
        return {"ok": True, "mensagem": "Nenhuma venda zerada encontrada", "total": 0}

    agendados = []
    for row in zerados:
        id_pedido = row["id_pedido_bling"]
        emp = row["empresa_vendedora"]
        try:
            pedido_det = _fetch_pedido(emp, id_pedido)
            background_tasks.add_task(processar_pedido, emp, pedido_det)
            agendados.append(id_pedido)
        except Exception as e:
            logger.error("reprocessar_zerados: pedido %s erro: %s", id_pedido, e)

    return {
        "ok": True,
        "total_zerados": len(zerados),
        "total_agendados": len(agendados),
        "pedidos": agendados,
    }


# ─────────────────────────────────────────────────────────────────────────────
# Diagnóstico: SKUs sem_estoque_akg — verificar se são kits com componentes na AKG
# ─────────────────────────────────────────────────────────────────────────────

BLING_API = "https://api.bling.com.br/Api/v3"


@router.post("/multiempresa/reprocessar-sem-estoque-akg")
def reprocessar_sem_estoque_akg(background_tasks: BackgroundTasks,
                                empresa: str = EMPRESA_SHINSEI,
                                limite: int = 200):
    """
    Reseta ajustes sem_estoque_akg para pendente e reprocessa vendas.
    Útil quando o token AKG estava quebrado durante o processamento original.
    """
    import traceback as _tb
    try:
        conn = _db()
        vendas = conn.execute(
            """SELECT DISTINCT v.id, v.id_pedido_bling, v.empresa_vendedora
               FROM me_vendas v
               WHERE v.empresa_vendedora = ?
                 AND EXISTS (
                   SELECT 1 FROM me_ajustes a
                   WHERE a.id_venda_ctrl = v.id
                     AND (a.status = 'sem_estoque_akg'
                          OR (a.status = 'pendente' AND a.empresa_fornecedora IS NULL))
                 )
                 AND NOT EXISTS (
                   SELECT 1 FROM me_ajustes a
                   WHERE a.id_venda_ctrl = v.id AND a.status = 'concluido'
                 )
               LIMIT ?""",
            (empresa, limite)
        ).fetchall()

        if not vendas:
            conn.close()
            return {"ok": True, "mensagem": "Nenhuma venda elegível", "total": 0}

        ids_venda = [v["id"] for v in vendas]
        pedidos = [(v["id_pedido_bling"], v["empresa_vendedora"]) for v in vendas]
        ph = ",".join("?" * len(ids_venda))

        conn.execute(
            f"UPDATE me_ajustes SET status='pendente' "
            f"WHERE id_venda_ctrl IN ({ph}) AND status='sem_estoque_akg'",
            ids_venda
        )
        conn.execute(
            f"UPDATE me_vendas SET status='pendente', atualizado_em=datetime('now') "
            f"WHERE id IN ({ph})",
            ids_venda
        )
        conn.commit()
        conn.close()

        for id_pedido, emp in pedidos:
            try:
                pedido_det = _fetch_pedido(emp, id_pedido)
                background_tasks.add_task(processar_pedido, emp, pedido_det)
            except Exception as e:
                logger.error("reprocessar_sem_estoque_akg: pedido %s erro: %s", id_pedido, e)

        return {
            "ok": True,
            "vendas_resetadas": len(vendas),
            "pedidos_agendados": [p[0] for p in pedidos],
        }
    except Exception as e:
        raise HTTPException(500, f"{type(e).__name__}: {e}\n{_tb.format_exc()}")


@router.post("/multiempresa/reprocessar-processando")
def endpoint_reprocessar_processando(empresa: str = EMPRESA_SHINSEI, limite: int = 200):
    """
    Reseta vendas presas em status='processando' para 'pendente' e reprocessa.
    Necessário quando o processo Render reinicia durante um background task.
    """
    import traceback as _tb
    try:
        pedidos, total = resetar_processando(empresa, limite)
        if not pedidos:
            return {"ok": True, "mensagem": "Nenhuma venda presa em processando", "total": 0}

        processados = 0
        for id_pedido, emp in pedidos:
            try:
                pedido_det = _fetch_pedido(emp, id_pedido)
                processar_pedido(emp, pedido_det)
                processados += 1
                import time; time.sleep(0.3)
            except Exception as e:
                logger.error("reprocessar_processando: pedido %s erro: %s", id_pedido, e)

        return {"ok": True, "vendas_resetadas": total, "processadas": processados}
    except Exception as e:
        raise HTTPException(500, f"{type(e).__name__}: {e}\n{_tb.format_exc()}")


@router.post("/multiempresa/reprocessar-pendentes")
def endpoint_reprocessar_pendentes(empresa: str = EMPRESA_SHINSEI, limite: int = 100):
    """
    Para cada me_venda em status=pendente: busca o pedido no Bling e processa
    se tiver nota fiscal (nota.id ou nota.numero). Vendas sem NF continuam pendentes.
    """
    import traceback as _tb, time as _time
    try:
        conn = _db()
        vendas = conn.execute(
            """SELECT DISTINCT v.id, v.id_pedido_bling, v.empresa_vendedora
               FROM me_vendas v
               WHERE v.empresa_vendedora = ?
                 AND v.status = 'pendente'
               ORDER BY v.criado_em ASC
               LIMIT ?""",
            (empresa, limite)
        ).fetchall()
        conn.close()

        if not vendas:
            return {"ok": True, "mensagem": "Nenhuma venda pendente", "total": 0}

        processados = 0
        sem_nf = 0
        erros = 0
        for v in vendas:
            try:
                pedido_det = _fetch_pedido(v["empresa_vendedora"], v["id_pedido_bling"])
                nota = pedido_det.get("nota") or pedido_det.get("notaFiscal") or {}
                if nota.get("id") or nota.get("numero"):
                    processar_pedido(v["empresa_vendedora"], pedido_det)
                    processados += 1
                else:
                    sem_nf += 1
                _time.sleep(0.3)
            except Exception as e:
                logger.error("reprocessar_pendentes: pedido %s erro: %s", v["id_pedido_bling"], e)
                erros += 1

        return {
            "ok": True,
            "total_pendentes": len(vendas),
            "processados": processados,
            "sem_nf": sem_nf,
            "erros": erros,
        }
    except Exception as e:
        raise HTTPException(500, f"{type(e).__name__}: {e}\n{_tb.format_exc()}")


def _run_reprocessar_erros(empresa: str, limite: int):
    """Lógica de reprocessamento executada em background."""
    import time as _time
    try:
        conn = _db()
        query = "SELECT * FROM me_ajustes WHERE status='erro'"
        params: list = []
        if empresa != "todas":
            query += " AND empresa_vendedora=?"
            params.append(empresa)
        query += " ORDER BY criado_em ASC LIMIT ?"
        params.append(limite)
        ajustes = conn.execute(query, params).fetchall()
        conn.close()

        if not ajustes:
            logger.info("reprocessar_erros: nenhum ajuste com erro")
            return

        so_saida = [a for a in ajustes if a["id_mov_entrada_bling"] and not a["id_mov_saida_bling"]]
        ambos_null = [a for a in ajustes if not a["id_mov_entrada_bling"] and not a["id_mov_saida_bling"]]
        ambos_ok = [a for a in ajustes if a["id_mov_entrada_bling"] and a["id_mov_saida_bling"]]
        logger.info("reprocessar_erros: total=%d so_saida=%d completo=%d inconsistente=%d",
                    len(ajustes), len(so_saida), len(ambos_null), len(ambos_ok))

        n_saida_ok = n_saida_err = n_completo = n_fetch_err = n_inconsistente = 0

        for aj in so_saida:
            emp_forn = aj["empresa_fornecedora"]
            sku = aj["sku"]
            dep_forn = aj["deposito_fornecedor_id"]
            qtd = aj["quantidade"]
            chave = aj["chave_idempotencia"] or f"VENDA:{aj['id_pedido_bling']}-SKU:{sku}"
            try:
                # Kit já processado pelos componentes (ajustes "-PAI:{sku}" do mesmo pedido):
                # a saída do kit duplicaria a transferência (Erro #28, ajuste 7157 em 28/11/2026).
                conn_k = _db()
                irmaos = conn_k.execute(
                    """SELECT id, sku, status FROM me_ajustes
                       WHERE id_pedido_bling=? AND empresa_vendedora=? AND id<>?
                         AND chave_idempotencia LIKE ?""",
                    (aj["id_pedido_bling"], aj["empresa_vendedora"], aj["id"],
                     f"VENDA:{aj['id_pedido_bling']}-SKU:%-PAI:{sku}")
                ).fetchall()
                if irmaos:
                    detalhe = ("kit já tratado pelos componentes (ajustes "
                               + ",".join(str(i["id"]) for i in irmaos) + ") — saída do kit ignorada")
                    conn_k.execute(
                        "UPDATE me_ajustes SET status='duplicata_componentes', erro_detalhe=?, aplicado_em=? WHERE id=?",
                        (detalhe, _agora(), aj["id"])
                    )
                    _recalcular_venda_ctrl(conn_k, aj["id_venda_ctrl"])
                    conn_k.commit(); conn_k.close()
                    n_inconsistente += 1
                    logger.warning("reprocessar_erros so_saida: ajuste %d %s", aj["id"], detalhe)
                    continue
                conn_k.close()

                id_prod_forn = _buscar_id_produto(emp_forn, sku)
                _time.sleep(0.2)
                if not id_prod_forn:
                    detalhe = f"produto nao encontrado na empresa {emp_forn}"
                    conn2 = _db()
                    conn2.execute("UPDATE me_ajustes SET erro_detalhe=? WHERE id=?", (detalhe, aj["id"]))
                    conn2.commit(); conn2.close()
                    n_saida_err += 1
                    logger.warning("reprocessar_erros so_saida: SKU %s not found in %s", sku, emp_forn)
                    continue

                obs_saida = f"{chave}|etapa=saida|forn={emp_forn}|retry=1"
                # Se produto virtual no fornecedor, mover componentes individualmente
                comps_forn = _expandir_componentes_fornecedor(emp_forn, id_prod_forn, qtd)
                _time.sleep(0.15)
                if comps_forn is None:
                    # Erro de API ao consultar produto — não fazer fallback (evita 504 em kit virtual)
                    id_mov_s = None
                    erro_s = f"expandir_componentes: GET /produtos/{id_prod_forn} falhou — reprocessar depois"
                elif comps_forn:
                    # Kit virtual: a "entrada" registrada foi no KIT do vendedor, que não movimenta
                    # componentes — dar só a saída dos componentes no fornecedor tiraria estoque sem
                    # contrapartida (Erro #28). Reprocessa o pedido pelo caminho de componentes
                    # (saída + entrada por componente, chaves "-PAI:") e encerra o ajuste do kit.
                    try:
                        processar_pedido(aj["empresa_vendedora"], _fetch_pedido(aj["empresa_vendedora"], aj["id_pedido_bling"]))
                    except Exception as exc_p:
                        logger.error("reprocessar_erros kit %s pedido %s: %s", sku, aj["id_pedido_bling"], exc_p)
                    conn_k = _db()
                    irmaos = conn_k.execute(
                        """SELECT id FROM me_ajustes WHERE id_pedido_bling=? AND empresa_vendedora=?
                             AND id<>? AND chave_idempotencia LIKE ?""",
                        (aj["id_pedido_bling"], aj["empresa_vendedora"], aj["id"],
                         f"VENDA:{aj['id_pedido_bling']}-SKU:%-PAI:{sku}")
                    ).fetchall()
                    if irmaos:
                        conn_k.execute(
                            "UPDATE me_ajustes SET status='duplicata_componentes', erro_detalhe=?, aplicado_em=? WHERE id=?",
                            ("kit reprocessado pelos componentes (ajustes "
                             + ",".join(str(i["id"]) for i in irmaos) + ")", _agora(), aj["id"])
                        )
                        _recalcular_venda_ctrl(conn_k, aj["id_venda_ctrl"])
                        n_completo += 1
                    else:
                        conn_k.execute("UPDATE me_ajustes SET erro_detalhe=? WHERE id=?",
                                       ("kit virtual: reprocesso por componentes não gerou ajustes — revisar manualmente", aj["id"]))
                        n_saida_err += 1
                    conn_k.commit(); conn_k.close()
                    _time.sleep(0.5)
                    continue
                else:
                    # Produto simples — movimentação direta
                    id_mov_s, erro_s = _movimentar(emp_forn, id_prod_forn, dep_forn, "S", qtd, obs_saida)
                _time.sleep(0.35)

                conn2 = _db()
                agora = _agora()
                if id_mov_s:
                    conn2.execute(
                        """UPDATE me_ajustes
                           SET status='concluido', id_mov_saida_bling=?, erro_detalhe=null, aplicado_em=?
                           WHERE id=?""",
                        (id_mov_s, agora, aj["id"])
                    )
                    _recalcular_venda_ctrl(conn2, aj["id_venda_ctrl"])
                    conn2.commit(); conn2.close()
                    n_saida_ok += 1
                    logger.info("reprocessar_erros so_saida OK: ajuste %d SKU %s mov_saida=%s", aj["id"], sku, id_mov_s)
                else:
                    conn2.execute("UPDATE me_ajustes SET erro_detalhe=? WHERE id=?", (erro_s, aj["id"]))
                    conn2.commit(); conn2.close()
                    n_saida_err += 1
                    logger.error("reprocessar_erros so_saida FAIL: ajuste %d SKU %s: %s", aj["id"], sku, erro_s)
            except Exception as exc:
                logger.error("reprocessar_erros so_saida exc [%s/%s]: %s", emp_forn, sku, exc)
                n_saida_err += 1
            _time.sleep(0.5)

        pedidos_feitos: set[tuple] = set()
        for aj in ambos_null:
            emp_vend = aj["empresa_vendedora"]
            id_ped = aj["id_pedido_bling"]
            chave_ped = (emp_vend, id_ped)
            if chave_ped in pedidos_feitos:
                continue
            pedidos_feitos.add(chave_ped)
            try:
                pedido_det = _fetch_pedido(emp_vend, id_ped)
                processar_pedido(emp_vend, pedido_det)
                n_completo += 1
                _time.sleep(0.3)
            except Exception as exc:
                logger.error("reprocessar_erros completo [%s/%s]: %s", emp_vend, id_ped, exc)
                n_fetch_err += 1

        for aj in ambos_ok:
            conn3 = _db()
            conn3.execute(
                "UPDATE me_ajustes SET status='concluido', aplicado_em=? WHERE id=?",
                (_agora(), aj["id"])
            )
            _recalcular_venda_ctrl(conn3, aj["id_venda_ctrl"])
            conn3.commit(); conn3.close()
            n_inconsistente += 1

        logger.info("reprocessar_erros fim: saida_ok=%d saida_err=%d completo=%d fetch_err=%d inconsistente=%d",
                    n_saida_ok, n_saida_err, n_completo, n_fetch_err, n_inconsistente)
    except Exception as e:
        logger.error("reprocessar_erros: erro inesperado: %s", e)


@router.post("/multiempresa/reprocessar-erros")
def endpoint_reprocessar_erros(background_tasks: BackgroundTasks,
                                empresa: str = "todas", limite: int = 100):
    """
    Reprocessa ajustes com status=erro de forma inteligente (roda em background):
    - id_mov_entrada preenchido + id_mov_saida null → tenta APENAS a saída (não duplica entrada)
    - Ambos null → reprocessa pedido completo via processar_pedido
    - Ambos preenchidos → corrige inconsistência: marca concluido
    empresa: 'shinsei' | 'akg' | 'todas' (padrão)
    """
    import traceback as _tb

    try:
        if empresa != "todas" and empresa not in (EMPRESA_SHINSEI, EMPRESA_AKG):
            raise HTTPException(400, "empresa deve ser 'shinsei', 'akg' ou 'todas'")

        conn = _db()
        query = "SELECT COUNT(*) AS total FROM me_ajustes WHERE status='erro'"
        params: list = []
        if empresa != "todas":
            query += " AND empresa_vendedora=?"
            params.append(empresa)
        total_pendente = conn.execute(query, params).fetchone()["total"]
        conn.close()

        background_tasks.add_task(_run_reprocessar_erros, empresa, limite)
        return {
            "ok": True,
            "mensagem": f"Reprocessamento iniciado em background ({total_pendente} ajustes com erro)",
            "total_erros": total_pendente,
        }

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500, f"{type(e).__name__}: {e}\n{_tb.format_exc()}")


@router.get("/multiempresa/diagnostico-skus")
def diagnostico_skus_sem_estoque_akg(limite: int = 200):
    """
    Para cada SKU classificado como sem_estoque_akg, busca no Bling Shinsei:
    - Nome do produto
    - Se é kit (tipoEstoque=V) → expande componentes
    - Verifica se componentes existem na AKG
    Retorna relatório completo para análise.
    """
    conn = _db()
    rows = conn.execute(
        """SELECT DISTINCT sku FROM me_ajustes
           WHERE status = 'sem_estoque_akg'
             AND empresa_vendedora = 'shinsei'
           LIMIT ?""",
        (limite,)
    ).fetchall()
    conn.close()

    skus = [r["sku"] for r in rows]
    if not skus:
        return {"total": 0, "skus": []}

    hdrs_sh = _hdrs("shinsei")
    hdrs_akg = _hdrs("akg")

    resultado = []

    for sku in skus:
        entry = {"sku": sku, "nome": None, "tipo_estoque": None,
                 "componentes": [], "componentes_na_akg": [], "status": None}
        try:
            r = _req.get(f"{BLING_API}/produtos",
                         params={"codigo": sku, "limite": 5},
                         headers=hdrs_sh, timeout=10)
            if r.status_code != 200:
                entry["status"] = f"erro_shinsei_{r.status_code}"
                resultado.append(entry)
                continue

            data = r.json().get("data", [])
            prod = next((p for p in data if p.get("codigo") == sku), None)
            if not prod:
                entry["status"] = "nao_encontrado_shinsei"
                resultado.append(entry)
                continue

            entry["nome"] = prod.get("nome")
            entry["tipo_estoque"] = prod.get("estoque", {}).get("tipoEstoque") or prod.get("estrutura", {}).get("tipoEstoque")

            # Verifica se é kit virtual
            estrutura = prod.get("estrutura", {})
            tipo = estrutura.get("tipoEstoque") or prod.get("estoque", {}).get("tipoEstoque", "")
            componentes_raw = estrutura.get("componentes") or prod.get("componentes", [])

            if tipo == "V" and componentes_raw:
                # Busca detalhes do produto completo para obter componentes
                prod_id = prod.get("id")
                r2 = _req.get(f"{BLING_API}/produtos/{prod_id}", headers=hdrs_sh, timeout=10)
                if r2.status_code == 200:
                    full = r2.json().get("data", {})
                    componentes_raw = full.get("estrutura", {}).get("componentes", [])

                for comp in componentes_raw:
                    comp_sku = comp.get("produto", {}).get("codigo") or comp.get("codigo")
                    comp_nome = comp.get("produto", {}).get("nome") or comp.get("descricao")
                    qtd = comp.get("quantidade", 1)

                    comp_entry = {"sku": comp_sku, "nome": comp_nome, "qtd": qtd, "na_akg": False, "id_akg": None}

                    if comp_sku:
                        ra = _req.get(f"{BLING_API}/produtos",
                                      params={"codigo": comp_sku, "limite": 5},
                                      headers=hdrs_akg, timeout=10)
                        if ra.status_code == 200:
                            da = ra.json().get("data", [])
                            match = next((p for p in da if p.get("codigo") == comp_sku), None)
                            if match:
                                comp_entry["na_akg"] = True
                                comp_entry["id_akg"] = match.get("id")
                                entry["componentes_na_akg"].append(comp_sku)

                    entry["componentes"].append(comp_entry)

                entry["status"] = "kit_componentes_verificados"
            else:
                # Produto simples — confirma que não existe na AKG
                ra = _req.get(f"{BLING_API}/produtos",
                              params={"codigo": sku, "limite": 5},
                              headers=hdrs_akg, timeout=10)
                if ra.status_code == 200:
                    da = ra.json().get("data", [])
                    match = next((p for p in da if p.get("codigo") == sku), None)
                    entry["status"] = "existe_na_akg_agora" if match else "nao_existe_na_akg_confirmado"
                else:
                    entry["status"] = f"erro_akg_{ra.status_code}"

        except Exception as e:
            entry["status"] = f"excecao_{e}"

        resultado.append(entry)

    kits_com_comps_na_akg = [e for e in resultado if e.get("componentes_na_akg")]
    simples_confirmados = [e for e in resultado if e["status"] == "nao_existe_na_akg_confirmado"]
    existem_akg_agora = [e for e in resultado if e["status"] == "existe_na_akg_agora"]

    return {
        "total_skus": len(skus),
        "kits_com_componentes_na_akg": len(kits_com_comps_na_akg),
        "simples_confirmados_sem_akg": len(simples_confirmados),
        "existem_na_akg_agora": len(existem_akg_agora),
        "kits_com_componentes_na_akg_detalhes": kits_com_comps_na_akg,
        "existem_na_akg_agora_detalhes": existem_akg_agora,
        "todos": resultado,
    }


# ─────────────────────────────────────────────────────────────────────────────
# Zeramento estoque AKG simples (inventário multiempresa)
# ─────────────────────────────────────────────────────────────────────────────

_zerar_cache: dict = {}


def _job_zerar_estoque_akg_simples(dry_run: bool):
    """
    Varre todos os produtos AKG formato=S no Depósito Geral AKG e zera os saldos.
    Lei 1: apenas formato=S (simples, sem composição) — kits (formato=E) são pulados.
    Lei 2: usa POST /estoques tipoOperacao=S (saldo>0) ou E (saldo<0) — nunca altera cadastro.
    Saldo positivo → saída para zerar. Saldo negativo → entrada para zerar.
    """
    import time as _t
    import requests as _req

    BLING_API_URL = "https://api.bling.com.br/Api/v3"
    DEP_AKG = 14889056234

    _zerar_cache.clear()
    _zerar_cache.update({
        "status": "em_andamento",
        "dry_run": dry_run,
        "total_scaneados": 0,
        "total_simples": 0,
        "total_com_saldo": 0,
        "total_zerados": 0,
        "total_erros": 0,
        "pulados_composicao": 0,
        "pulados_sem_saldo": 0,
        "pulados_formato_desconhecido": 0,
        "itens": [],
    })

    def _get(url, hdrs, params=None):
        for _ in range(4):
            r = _req.get(url, headers=hdrs, params=params, timeout=25)
            if r.status_code == 429:
                _t.sleep(3)
                continue
            return r
        return r

    pagina = 1
    item_count = 0
    while True:
        hdrs_a = _hdrs(EMPRESA_AKG)
        r = _get(f"{BLING_API_URL}/produtos", hdrs_a,
                 params={"pagina": pagina, "limite": 100, "situacao": "A", "tipo": "P"})
        if not r.ok:
            _zerar_cache["status"] = f"erro_listagem_pagina_{pagina}: HTTP {r.status_code}"
            break
        prods = r.json().get("data", [])
        if not prods:
            break

        _zerar_cache["total_scaneados"] += len(prods)

        for p in prods:
            item_count += 1
            # Renovar token a cada 80 itens
            if item_count % 80 == 0:
                hdrs_a = _hdrs(EMPRESA_AKG)

            formato = p.get("formato", "")

            # Lei 1: pular composições (formato=E) e formatos desconhecidos
            if formato == "E":
                _zerar_cache["pulados_composicao"] += 1
                continue
            if formato != "S":
                _zerar_cache["pulados_formato_desconhecido"] += 1
                continue

            _zerar_cache["total_simples"] += 1
            produto_id = p["id"]
            sku = p.get("codigo", "")
            nome = str(p.get("nome", ""))[:80]

            # Saldo total já vem no /produtos (mesmo campo que negativos-akg usa).
            # GET /estoques/saldos?deposito=X retorna [] se nunca houve movimento nesse depósito,
            # então usamos saldoVirtualTotal do /produtos como fonte primária.
            est = p.get("estoque") or {}
            saldo = float(est.get("saldoVirtualTotal", 0) or 0)

            # Pular apenas se saldo já é exatamente 0
            if saldo == 0.0:
                _zerar_cache["pulados_sem_saldo"] += 1
                continue

            _zerar_cache["total_com_saldo"] += 1
            # Determinar operação: saldo>0 → saída (S); saldo<0 → entrada (E) para corrigir negativo
            tipo_op = "S" if saldo > 0 else "E"
            quantidade = abs(saldo)
            item_entry = {
                "sku": sku, "nome": nome, "id": produto_id,
                "saldo": saldo, "operacao": tipo_op, "status": "pendente",
            }

            if dry_run:
                item_entry["status"] = "dry_run"
                _zerar_cache["itens"].append(item_entry)
                continue

            # POST estoque — Lei 2: apenas POST /estoques, nunca altera cadastro
            _t.sleep(0.2)
            hdrs_a2 = _hdrs(EMPRESA_AKG)
            payload = {
                "produto":      {"id": produto_id},
                "deposito":     {"id": DEP_AKG},
                "tipoOperacao": tipo_op,
                "quantidade":   quantidade,
                "observacoes":  "Zeramento inventario multiempresa 18/11/2026",
            }
            rp = _req.post(f"{BLING_API_URL}/estoques",
                           headers={**hdrs_a2, "Content-Type": "application/json"},
                           json=payload, timeout=30)

            if rp.ok or rp.status_code == 504:
                item_entry["status"] = "zerado"
                _zerar_cache["total_zerados"] += 1
            else:
                item_entry["status"] = f"erro_http_{rp.status_code}"
                item_entry["erro_detalhe"] = rp.text[:200]
                _zerar_cache["total_erros"] += 1

            _zerar_cache["itens"].append(item_entry)

        pagina += 1
        _t.sleep(0.5)

    if _zerar_cache.get("status") == "em_andamento":
        _zerar_cache["status"] = "concluido"


@router.post("/multiempresa/zerar-estoque-akg-simples")
def zerar_estoque_akg_simples(dry_run: bool = True):
    """
    Zera o saldo físico de todos os produtos SIMPLES (formato=S) no Depósito Geral AKG.
    Lei 1: apenas produtos sem composição (formato=S) — kits (formato=E) são pulados.
    Lei 2: usa POST /estoques tipoOperacao=S — nunca altera cadastro.
    dry_run=True (padrão): apenas lista o que seria zerado, sem executar.
    dry_run=False: executa as saídas de estoque.
    Verificar andamento: GET /multiempresa/zerar-estoque-akg-simples/resultado
    """
    if _zerar_cache.get("status") == "em_andamento":
        return {"ok": False, "msg": "Operação já em andamento", "cache": _zerar_cache}

    import threading
    t = threading.Thread(target=_job_zerar_estoque_akg_simples, args=(dry_run,), daemon=True)
    t.start()

    return {"ok": True, "msg": "Iniciado em background", "dry_run": dry_run,
            "resultado_em": "/multiempresa/zerar-estoque-akg-simples/resultado"}


@router.get("/multiempresa/zerar-estoque-akg-simples/resultado")
def resultado_zerar_estoque_akg():
    """Retorna o resultado/andamento do zeramento AKG simples."""
    if not _zerar_cache:
        return {"ok": False, "msg": "Nenhuma operação iniciada. Use POST /multiempresa/zerar-estoque-akg-simples"}
    return {"ok": True, **_zerar_cache}


# ─────────────────────────────────────────────────────────────────────────────
# Zeramento negativos AKG (formato S + E)
# ─────────────────────────────────────────────────────────────────────────────

_zerar_neg_cache: dict = {}


def _job_zerar_negativos_akg(dry_run: bool):
    """
    Varre todos os produtos AKG ativos e zera apenas os que têm saldo < 0.
    Inclui formato=S (simples) e formato=E (variação) — ambos podem ter saldo próprio.
    Pula formato=V (pai de variações, saldo é das variações) e formato=C (composição/kit).
    """
    import time as _t
    import requests as _req

    BLING_API_URL = "https://api.bling.com.br/Api/v3"
    DEP_AKG = 14889056234

    _zerar_neg_cache.clear()
    _zerar_neg_cache.update({
        "status": "em_andamento",
        "dry_run": dry_run,
        "total_scaneados": 0,
        "total_negativos": 0,
        "total_zerados": 0,
        "total_erros": 0,
        "pulados_sem_negativo": 0,
        "pulados_formato_V_ou_C": 0,
        "itens": [],
    })

    def _get(url, hdrs, params=None):
        for _ in range(4):
            r = _req.get(url, headers=hdrs, params=params, timeout=25)
            if r.status_code == 429:
                _t.sleep(3)
                continue
            return r
        return r

    pagina = 1
    item_count = 0
    while True:
        hdrs_a = _hdrs(EMPRESA_AKG)
        r = _get(f"{BLING_API_URL}/produtos", hdrs_a,
                 params={"pagina": pagina, "limite": 100, "situacao": "A", "tipo": "P"})
        if not r.ok:
            _zerar_neg_cache["status"] = f"erro_listagem_pagina_{pagina}: HTTP {r.status_code}"
            break
        prods = r.json().get("data", [])
        if not prods:
            break

        _zerar_neg_cache["total_scaneados"] += len(prods)

        for p in prods:
            item_count += 1
            if item_count % 80 == 0:
                hdrs_a = _hdrs(EMPRESA_AKG)

            formato = p.get("formato", "")

            # formato=V (pai de variações) não tem saldo próprio
            # formato=C (composição/kit) não deve ser zerado isoladamente
            if formato in ("V", "C"):
                _zerar_neg_cache["pulados_formato_V_ou_C"] += 1
                continue

            est = p.get("estoque") or {}
            saldo = float(est.get("saldoVirtualTotal", 0) or 0)

            # Apenas saldo negativo interessa
            if saldo >= 0.0:
                _zerar_neg_cache["pulados_sem_negativo"] += 1
                continue

            _zerar_neg_cache["total_negativos"] += 1
            produto_id = p["id"]
            sku = p.get("codigo", "")
            nome = str(p.get("nome", ""))[:80]
            quantidade = abs(saldo)

            item_entry = {
                "sku": sku, "nome": nome, "id": produto_id,
                "formato": formato, "saldo": saldo, "status": "pendente",
            }

            if dry_run:
                item_entry["status"] = "dry_run"
                _zerar_neg_cache["itens"].append(item_entry)
                continue

            _t.sleep(0.2)
            hdrs_a2 = _hdrs(EMPRESA_AKG)
            payload = {
                "produto":      {"id": produto_id},
                "deposito":     {"id": DEP_AKG},
                "tipoOperacao": "E",  # Entrada para corrigir negativo
                "quantidade":   quantidade,
                "observacoes":  "Zeramento negativos AKG 25/11/2026",
            }
            rp = _req.post(f"{BLING_API_URL}/estoques",
                           headers={**hdrs_a2, "Content-Type": "application/json"},
                           json=payload, timeout=30)

            if rp.ok or rp.status_code == 504:
                item_entry["status"] = "zerado"
                _zerar_neg_cache["total_zerados"] += 1
            else:
                item_entry["status"] = f"erro_http_{rp.status_code}"
                item_entry["erro_detalhe"] = rp.text[:200]
                _zerar_neg_cache["total_erros"] += 1

            _zerar_neg_cache["itens"].append(item_entry)

        pagina += 1
        _t.sleep(0.5)

    if _zerar_neg_cache.get("status") == "em_andamento":
        _zerar_neg_cache["status"] = "concluido"


@router.post("/multiempresa/zerar-negativos-akg")
def zerar_negativos_akg(dry_run: bool = True):
    """
    Zera o saldo de todos os produtos AKG com saldo < 0 no Depósito Geral AKG.
    Inclui formato=S e formato=E (variações). Pula formato=V e formato=C.
    dry_run=True (padrão): lista o que seria zerado sem executar.
    dry_run=False: executa as entradas de estoque.
    Verificar andamento: GET /multiempresa/zerar-negativos-akg/resultado
    """
    if _zerar_neg_cache.get("status") == "em_andamento":
        return {"ok": False, "msg": "Operação já em andamento", "cache": _zerar_neg_cache}

    import threading
    t = threading.Thread(target=_job_zerar_negativos_akg, args=(dry_run,), daemon=True)
    t.start()

    return {"ok": True, "msg": "Iniciado em background", "dry_run": dry_run,
            "resultado_em": "/multiempresa/zerar-negativos-akg/resultado"}


@router.get("/multiempresa/zerar-negativos-akg/resultado")
def resultado_zerar_negativos_akg():
    """Retorna o resultado/andamento do zeramento de negativos AKG."""
    if not _zerar_neg_cache:
        return {"ok": False, "msg": "Nenhuma operação iniciada. Use POST /multiempresa/zerar-negativos-akg"}
    return {"ok": True, **_zerar_neg_cache}


# ─────────────────────────────────────────────────────────────────────────────
# Monitoramento de negativos AKG: snapshot rápido do estado atual
# ─────────────────────────────────────────────────────────────────────────────

# Rastreia quando cada SKU ficou negativo pela primeira vez (desde o último deploy)
_negativos_akg_primeira_vez: dict = {}   # sku -> ISO timestamp


@router.get("/multiempresa/akg-negativos")
def monitorar_negativos_akg():
    """
    Snapshot rápido dos produtos AKG com saldo negativo.
    Mostra quanto tempo cada produto está negativo (desde o último registro).
    Negativo por <10 min = esperado (venda recente, motor vai corrigir).
    Negativo por >10 min = alerta (motor falhou ou causa inválida — rodar diagnóstico).
    """
    import requests as _req, time as _t, datetime

    BLING_URL = "https://api.bling.com.br/Api/v3"
    DEP_AKG = 14889056234
    ALERTA_MINUTOS = 10

    negativos = []
    agora = datetime.datetime.utcnow()

    pagina = 1
    while True:
        hdrs = _hdrs(EMPRESA_AKG)
        r = _req.get(f"{BLING_URL}/produtos", headers=hdrs,
                     params={"pagina": pagina, "limite": 100, "situacao": "A", "tipo": "P"}, timeout=20)
        if not r.ok:
            break
        prods = r.json().get("data", [])
        if not prods:
            break
        _t.sleep(0.2)
        for p in prods:
            fmt = (p.get("estoque") or {}).get("tipoEstoque") or ""
            if fmt in ("V", "C"):
                continue
            saldo = float((p.get("estoque") or {}).get("saldoVirtualTotal", 0) or 0)
            sku = p.get("codigo", "")
            if saldo < 0:
                # Registra primeira vez que vimos este SKU negativo
                if sku not in _negativos_akg_primeira_vez:
                    _negativos_akg_primeira_vez[sku] = agora.isoformat()
                primeira_vez = datetime.datetime.fromisoformat(_negativos_akg_primeira_vez[sku])
                minutos_negativo = round((agora - primeira_vez).total_seconds() / 60, 1)
                negativos.append({
                    "sku": sku,
                    "nome": p.get("nome", "")[:60],
                    "formato": fmt,
                    "saldo": saldo,
                    "negativo_desde": _negativos_akg_primeira_vez[sku],
                    "minutos_negativo": minutos_negativo,
                    "alerta": minutos_negativo >= ALERTA_MINUTOS,
                })
            else:
                # SKU voltou ao positivo — remove do rastreamento
                _negativos_akg_primeira_vez.pop(sku, None)
        pagina += 1

    alertas = [n for n in negativos if n["alerta"]]
    esperados = [n for n in negativos if not n["alerta"]]

    return {
        "ok": True,
        "timestamp": agora.isoformat(),
        "total_negativos": len(negativos),
        "alertas": len(alertas),
        "esperados_motor_corrigir": len(esperados),
        "motor_intervalo_min": 5,
        "alerta_apos_min": ALERTA_MINUTOS,
        "negativos": negativos,
    }


# ─────────────────────────────────────────────────────────────────────────────
# Diagnóstico de negativos AKG: identifica causa de cada baixa de estoque
# ─────────────────────────────────────────────────────────────────────────────

_diag_neg_cache: dict = {}


def _job_diagnostico_negativos_akg() -> None:
    """
    Para cada produto AKG com saldo < 0:
    1. Busca as últimas movimentações de estoque no Bling AKG
    2. Identifica a causa da baixa (venda com NF, venda sem NF, ajuste manual, desconhecido)
    3. Classifica como:
       - venda_com_nf    → motor multiempresa vai corrigir (ou já corrigiu e houve nova venda)
       - venda_sem_nf    → pedido em aberto aguardando faturamento (esperado)
       - ajuste_manual   → erro: ajuste feito manualmente sem pedido correspondente
       - sem_movimentacao → negativo sem movimentação registrada (erro de sistema)
       - indefinido      → não foi possível determinar a causa
    """
    import time as _t
    import requests as _req

    BLING_URL = "https://api.bling.com.br/Api/v3"
    DEP_AKG = 14889056234

    _diag_neg_cache.clear()
    _diag_neg_cache.update({"status": "em_andamento", "iniciado_em": _agora(), "itens": []})

    def _get(url, hdrs, params=None):
        for _ in range(3):
            r = _req.get(url, headers=hdrs, params=params, timeout=25)
            if r.status_code == 429:
                _t.sleep(3)
                continue
            return r
        return r

    hdrs_a = _hdrs(EMPRESA_AKG)
    negativos = []

    # Varre produtos AKG com saldo < 0
    pagina = 1
    while True:
        hdrs_a = _hdrs(EMPRESA_AKG)
        r = _get(f"{BLING_URL}/produtos", hdrs_a,
                 params={"pagina": pagina, "limite": 100, "situacao": "A", "tipo": "P"})
        if not r.ok:
            break
        prods = r.json().get("data", [])
        if not prods:
            break
        _t.sleep(0.25)
        for p in prods:
            fmt = (p.get("estoque") or {}).get("tipoEstoque") or ""
            if fmt in ("V", "C"):
                continue
            saldo = float((p.get("estoque") or {}).get("saldoVirtualTotal", 0) or 0)
            if saldo >= 0:
                continue
            negativos.append({
                "id": p["id"],
                "sku": p.get("codigo", ""),
                "nome": p.get("nome", ""),
                "formato": fmt,
                "saldo": saldo,
            })
        pagina += 1

    _diag_neg_cache["total_negativos"] = len(negativos)
    logger.info("[DIAG-NEG-AKG] %d produtos negativos encontrados", len(negativos))

    itens = []
    for neg in negativos:
        hdrs_a = _hdrs(EMPRESA_AKG)
        prod_id = neg["id"]
        item = {**neg, "causa": "indefinido", "detalhes": [], "pedidos_relacionados": []}

        # Busca últimas movimentações de estoque do produto no depósito AKG
        try:
            r_mov = _get(f"{BLING_URL}/estoques/movimentacoes", hdrs_a,
                         params={"idProduto": prod_id, "idDeposito": DEP_AKG, "limite": 20})
            _t.sleep(0.3)
            movs = r_mov.json().get("data", []) if r_mov.ok else []
        except Exception as e:
            movs = []
            item["detalhes"].append(f"erro ao buscar movimentações: {e}")

        if not movs:
            item["causa"] = "sem_movimentacao"
            item["detalhes"].append("Nenhuma movimentação encontrada — negativo de origem desconhecida")
            itens.append(item)
            continue

        # Analisa as últimas saídas (tipo S = saída)
        saidas = [m for m in movs if m.get("tipoOperacao") == "S"]
        if not saidas:
            item["causa"] = "sem_saida"
            item["detalhes"].append("Movimentações existem mas sem saídas registradas")
            itens.append(item)
            continue

        # Para cada saída, tenta identificar o pedido relacionado
        causas_encontradas = []
        for mov in saidas[:5]:  # analisa as 5 últimas saídas
            obs = mov.get("observacoes") or ""
            id_pedido_mov = mov.get("idPedidoCompra") or mov.get("idPedidoVenda") or None

            # Verifica se a observação referencia um pedido do motor multiempresa
            motor_ref = None
            if "VENDA:" in obs:
                # Formato do motor: VENDA:{id_pedido}-SKU:{sku}
                import re
                m = re.search(r'VENDA:(\d+)', obs)
                if m:
                    motor_ref = m.group(1)

            if motor_ref or id_pedido_mov:
                ped_id = motor_ref or str(id_pedido_mov)
                # Verifica se esse pedido tem NF no Bling AKG
                try:
                    r_ped = _get(f"{BLING_URL}/pedidos/vendas/{ped_id}", hdrs_a)
                    _t.sleep(0.2)
                    if r_ped.ok:
                        ped = r_ped.json().get("data", {})
                        sit = (ped.get("situacao") or {}).get("id", 0)
                        tem_nf = bool(ped.get("nota") and ped["nota"].get("numero"))
                        item["pedidos_relacionados"].append({
                            "id_pedido": ped_id,
                            "situacao": sit,
                            "tem_nf": tem_nf,
                            "numero_nf": (ped.get("nota") or {}).get("numero"),
                        })
                        if tem_nf:
                            causas_encontradas.append("venda_com_nf")
                        else:
                            causas_encontradas.append("venda_sem_nf")
                    else:
                        causas_encontradas.append("pedido_nao_encontrado")
                except Exception as e:
                    causas_encontradas.append("erro_consulta_pedido")
                    item["detalhes"].append(f"Erro ao consultar pedido {ped_id}: {e}")
            else:
                # Saída sem referência a pedido = ajuste manual
                causas_encontradas.append("ajuste_manual")
                item["detalhes"].append(f"Saída sem pedido vinculado — obs: {obs[:100]}")

            _t.sleep(0.15)

        # Classificação final: prioriza causas mais graves
        if "ajuste_manual" in causas_encontradas:
            item["causa"] = "ajuste_manual"
        elif "pedido_nao_encontrado" in causas_encontradas and "venda_com_nf" not in causas_encontradas:
            item["causa"] = "pedido_nao_encontrado"
        elif "venda_com_nf" in causas_encontradas:
            item["causa"] = "venda_com_nf"
        elif "venda_sem_nf" in causas_encontradas:
            item["causa"] = "venda_sem_nf"
        else:
            item["causa"] = "indefinido"

        itens.append(item)
        _t.sleep(0.2)

    # Resumo por causa
    from collections import Counter
    resumo = dict(Counter(i["causa"] for i in itens))

    _diag_neg_cache.update({
        "status": "concluido",
        "concluido_em": _agora(),
        "total_negativos": len(itens),
        "resumo_causas": resumo,
        "erros": [i for i in itens if i["causa"] in ("ajuste_manual", "sem_movimentacao", "indefinido")],
        "aguardando_nf": [i for i in itens if i["causa"] == "venda_sem_nf"],
        "motor_vai_corrigir": [i for i in itens if i["causa"] == "venda_com_nf"],
        "todos": itens,
    })
    logger.info("[DIAG-NEG-AKG] Concluído: %s", resumo)


@router.post("/multiempresa/diagnostico-negativos-akg")
def iniciar_diagnostico_negativos_akg():
    """
    Varre todos os produtos AKG com saldo negativo e identifica a causa de cada baixa.
    Classifica cada negativo em:
    - venda_com_nf    → venda legítima com NF — motor multiempresa corrigirá
    - venda_sem_nf    → pedido aguardando faturamento — será corrigido quando NF emitida
    - ajuste_manual   → ERRO: baixa sem venda correspondente
    - sem_movimentacao → ERRO: negativo sem histórico de movimentações
    - indefinido      → não foi possível determinar a causa
    Verificar resultado: GET /multiempresa/diagnostico-negativos-akg/resultado
    """
    if _diag_neg_cache.get("status") == "em_andamento":
        return {"ok": False, "msg": "Diagnóstico já em andamento", "cache": _diag_neg_cache}

    import threading
    t = threading.Thread(target=_job_diagnostico_negativos_akg, daemon=True, name="diag-neg-akg")
    t.start()

    return {"ok": True, "msg": "Diagnóstico iniciado em background",
            "resultado_em": "/multiempresa/diagnostico-negativos-akg/resultado"}


@router.get("/multiempresa/diagnostico-negativos-akg/resultado")
def resultado_diagnostico_negativos_akg():
    """Retorna o resultado/andamento do diagnóstico de negativos AKG."""
    if not _diag_neg_cache:
        return {"ok": False, "msg": "Nenhum diagnóstico iniciado. Use POST /multiempresa/diagnostico-negativos-akg"}
    # Retorna resumo sem o array 'todos' (pode ser grande)
    r = {k: v for k, v in _diag_neg_cache.items() if k != "todos"}
    r["total_erros"] = len(_diag_neg_cache.get("erros", []))
    r["total_aguardando_nf"] = len(_diag_neg_cache.get("aguardando_nf", []))
    r["total_motor_vai_corrigir"] = len(_diag_neg_cache.get("motor_vai_corrigir", []))
    return {"ok": True, **r}


@router.get("/multiempresa/diagnostico-negativos-akg/detalhes")
def detalhes_diagnostico_negativos_akg(causa: str | None = None):
    """
    Retorna lista detalhada de todos os negativos do último diagnóstico.
    causa: filtrar por 'ajuste_manual', 'venda_com_nf', 'venda_sem_nf', 'sem_movimentacao', 'indefinido'
    """
    if not _diag_neg_cache or _diag_neg_cache.get("status") != "concluido":
        return {"ok": False, "msg": "Diagnóstico não concluído. Execute POST primeiro."}
    todos = _diag_neg_cache.get("todos", [])
    if causa:
        todos = [i for i in todos if i["causa"] == causa]
    return {"ok": True, "total": len(todos), "itens": todos}


# ─────────────────────────────────────────────────────────────────────────────
# Painel HTML
# ─────────────────────────────────────────────────────────────────────────────

@router.get("/multiempresa", response_class=HTMLResponse)
def painel_multiempresa():
    p = PAGES_DIR / "multiempresa_correcao.html"
    if p.exists():
        return HTMLResponse(p.read_text(encoding="utf-8"))
    return HTMLResponse("<h2>Painel multiempresa — page não encontrada</h2>", 404)
