"""
Emissão automática de NF-e dos pedidos de marketplace (Shinsei e AKG) via API Bling.

Regra (Fabio, 08/12/2026): automática, só marketplaces, a cada 10 min.

Ciclo (scheduler, só com NF_EMISSAO_AUTO_ATIVO=1):
  1. Lojas de marketplace ativas de cada empresa via /canais-venda (tipos abaixo),
     menos as de NF_EMISSAO_LOJAS_EXCLUIR (padrão: ML Full Shinsei 205259849).
  2. Pedidos situação 6 (Em aberto) dos últimos 3 dias nessas lojas, criados há
     ≥ 10 min, sem notaFiscal no detalhe, total > 0.
  3. Mercado Livre: confere no ML que o pedido (ou todos do pack) está `paid` e o
     envio não está cancelado. Falha na conferência → não emite.
  4. POST /pedidos/vendas/{id}/gerar-nfe → POST /nfe/{id}/enviar → GET /nfe/{id}
     (5/6 = autorizada). Erro → WhatsApp na hora; pedido não é tentado de novo
     sozinho (a NF pendente aparece no pedido e o Bling mostra o motivo).
  5. Resumo diário no WhatsApp às 19h.

Endpoints (API key):
  POST /nf/emitir?dry_run=true         lista candidatos (não emite)
  POST /nf/emitir/pedido/{empresa}/{id} emite um pedido (teste unitário)
  GET  /nf/emissoes                     log
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

import requests as _req
from fastapi import APIRouter, Depends, HTTPException, Query

from auth import api_key_dep as verificar_api_key

logger = logging.getLogger(__name__)
router = APIRouter()

DATA_DIR = Path(__file__).parent.parent / "data"
DATA_DIR.mkdir(exist_ok=True)
LOG_PATH = DATA_DIR / "nf_emissao_log.jsonl"
ESTADO_PATH = DATA_DIR / "nf_emissao_estado.json"

BLING = "https://api.bling.com.br/Api/v3"
TZ = ZoneInfo("America/Sao_Paulo")

PEDIDO_EM_ABERTO = 6
TIPOS_MARKETPLACE = {"MercadoLivre", "Shopee", "Amazon", "TikTok", "Shein", "IntegraCommerce"}
NF_OK = {5, 6}
IDADE_MINIMA = timedelta(minutes=10)
MAX_POR_CICLO = 30

_lock = threading.RLock()
_cache_lojas: dict[str, tuple[float, dict]] = {}


def _unidades_bloqueadas() -> set[int]:
    """Unidades de negócio cujo cadastro gera NF rejeitada. 2534438 "Osasco Avenida
    Padre Vicente M" põe IEST 50848236119 (inválida) → SEFAZ 211 em vendas SP/ST
    (08/12/2026); a NF precisa da unidade Matriz (1054199)."""
    raw = os.getenv("NF_EMISSAO_UNIDADES_BLOQUEADAS", "2534438")
    return {int(x) for x in raw.replace(" ", "").split(",") if x.isdigit()}


def _excluir() -> set[int]:
    raw = os.getenv("NF_EMISSAO_LOJAS_EXCLUIR", "205259849")
    return {int(x) for x in raw.replace(" ", "").split(",") if x.isdigit()}

# ─── HTTP ────────────────────────────────────────────────────────────────────

def _token(empresa: str) -> str:
    from routes.nf_cancelamento import _get_token
    return _get_token(empresa)


def _bling(empresa: str, metodo: str, path: str, **kw) -> tuple[int, dict]:
    tok = _token(empresa)
    if not tok:
        return 0, {"erro": "sem token Bling"}
    hdrs = {"Authorization": f"Bearer {tok}", "Accept": "application/json", "enable-jwt": "1"}
    for tentativa in range(3):
        try:
            r = _req.request(metodo, f"{BLING}{path}", headers=hdrs, timeout=60, **kw)
        except Exception as exc:
            return 0, {"erro": str(exc)}
        if r.status_code == 429:
            time.sleep(1.5 * (tentativa + 1))
            continue
        time.sleep(0.35)
        try:
            return r.status_code, r.json() if r.text else {}
        except Exception:
            return r.status_code, {"texto": r.text[:300]}
    return 429, {"erro": "rate limit"}


def _whatsapp(msg: str) -> None:
    try:
        from monitoring import _whatsapp_alert
        _whatsapp_alert(msg)
    except Exception as exc:
        logger.warning("[NF-Emissão] WhatsApp falhou: %s", exc)


def _log(entrada: dict) -> None:
    entrada = {"ts": datetime.now(TZ).isoformat(timespec="seconds"), **entrada}
    with _lock, LOG_PATH.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entrada, ensure_ascii=False) + "\n")


def _estado() -> dict:
    try:
        return json.loads(ESTADO_PATH.read_text("utf-8"))
    except Exception:
        return {"tentados": {}, "resumo_dia": ""}


def _gravar_estado(e: dict) -> None:
    with _lock:
        ESTADO_PATH.write_text(json.dumps(e, ensure_ascii=False), "utf-8")

# ─── Lojas / pedidos ─────────────────────────────────────────────────────────

def lojas_marketplace(empresa: str) -> dict[int, str]:
    hit = _cache_lojas.get(empresa)
    if hit and time.time() - hit[0] < 6 * 3600:
        return hit[1]
    st, j = _bling(empresa, "GET", "/canais-venda", params={"limite": 100})
    lojas = {
        int(c["id"]): f"{c.get('tipo')} · {c.get('descricao')}"
        for c in (j.get("data") or [])
        if c.get("tipo") in TIPOS_MARKETPLACE and int(c.get("situacao") or 0) == 1
        and int(c["id"]) not in _excluir()
    }
    if lojas:
        _cache_lojas[empresa] = (time.time(), lojas)
    return lojas


def _ml_pedido_ok(empresa: str, numero_loja: str) -> tuple[bool, str]:
    """Confere no ML: pedido (ou todos do pack) pago e envio não cancelado."""
    try:
        from routes.mercado_livre import _ml_token_pair
        tok, _ = _ml_token_pair(empresa)
    except Exception as exc:
        return False, f"token ML: {exc}"
    h = {"Authorization": f"Bearer {tok}"}
    r = _req.get(f"https://api.mercadolibre.com/orders/{numero_loja}", headers=h, timeout=20)
    if r.status_code == 200:
        pedidos = [r.json()]
    else:
        p = _req.get(f"https://api.mercadolibre.com/packs/{numero_loja}", headers=h, timeout=20)
        if p.status_code != 200:
            return False, f"ML orders {r.status_code} / packs {p.status_code}"
        ids = [o.get("id") for o in (p.json().get("orders") or [])]
        pedidos = []
        for oid in ids:
            o = _req.get(f"https://api.mercadolibre.com/orders/{oid}", headers=h, timeout=20)
            if o.status_code != 200:
                return False, f"ML order {oid}: {o.status_code}"
            pedidos.append(o.json())
        if not pedidos:
            return False, "pack sem pedidos"
    for o in pedidos:
        if o.get("status") != "paid":
            return False, f"ML pedido {o.get('id')} status {o.get('status')}"
        sid = (o.get("shipping") or {}).get("id")
        if sid:
            s = _req.get(f"https://api.mercadolibre.com/shipments/{sid}", headers=h, timeout=20)
            if s.status_code == 200 and s.json().get("status") in ("cancelled", "not_delivered"):
                return False, f"ML envio {sid} {s.json().get('status')}"
    return True, "ML pago"


def candidatos(empresa: str, dias: int = 3) -> list[dict]:
    lojas = lojas_marketplace(empresa)
    if not lojas:
        return []
    hoje = datetime.now(TZ)
    ini = (hoje - timedelta(days=dias)).strftime("%Y-%m-%d")
    out, pagina = [], 1
    while pagina <= 10:
        st, j = _bling(empresa, "GET", "/pedidos/vendas", params={
            "pagina": pagina, "limite": 100, "idsSituacoes[]": PEDIDO_EM_ABERTO,
            "dataInicial": ini, "dataFinal": hoje.strftime("%Y-%m-%d")})
        data = j.get("data") or []
        out.extend(p for p in data
                   if str((p.get("situacao") or {}).get("id")) == str(PEDIDO_EM_ABERTO)
                   and int((p.get("loja") or {}).get("id") or 0) in lojas
                   and float(p.get("total") or 0) > 0)
        if len(data) < 100:
            break
        pagina += 1
    for p in out:
        p["_loja_nome"] = lojas[int(p["loja"]["id"])]
    return out


def _detalhe_apto(empresa: str, pedido_id: int) -> tuple[Optional[dict], str]:
    st, j = _bling(empresa, "GET", f"/pedidos/vendas/{pedido_id}")
    d = j.get("data") or {}
    if st != 200 or not d:
        return None, f"detalhe HTTP {st}"
    if str((d.get("situacao") or {}).get("id")) != str(PEDIDO_EM_ABERTO):
        return None, "situação mudou"
    if (d.get("notaFiscal") or {}).get("id"):
        return None, "já tem NF"
    # Shopee só manda o CPF depois de validar o pagamento: sem CPF o pedido ainda
    # não está liberado para NF (Fabio, 08/12/2026). Fica para o próximo ciclo.
    doc = "".join(ch for ch in str((d.get("contato") or {}).get("numeroDocumento") or "") if ch.isdigit())
    if not doc:
        return None, "sem CPF/CNPJ (aguardando liberação do pagamento)"
    criado = None
    for campo in ("dataCriacao", "data"):
        try:
            criado = datetime.fromisoformat(str(d.get(campo))[:19]).replace(tzinfo=TZ)
            break
        except Exception:
            continue
    if criado and campo == "dataCriacao" and datetime.now(TZ) - criado < IDADE_MINIMA:
        return None, "pedido muito recente"
    return d, "ok"

# ─── Emissão ─────────────────────────────────────────────────────────────────

def emitir_pedido(empresa: str, pedido_id: int, conferir_ml: bool = True) -> dict:
    res = {"empresa": empresa, "pedido_id": pedido_id}
    d, motivo = _detalhe_apto(empresa, pedido_id)
    if not d:
        return res | {"status": "pulado", "motivo": motivo}
    res.update(pedido_num=d.get("numero"), numero_loja=d.get("numeroLoja"),
               loja=(d.get("loja") or {}).get("id"), total=d.get("total"))
    lojas = lojas_marketplace(empresa)
    if int(res["loja"] or 0) not in lojas:
        return res | {"status": "pulado", "motivo": "loja fora dos marketplaces"}
    unidade = int(((d.get("loja") or {}).get("unidadeNegocio") or {}).get("id") or 0)
    if empresa == "shinsei" and unidade in _unidades_bloqueadas():
        return res | {"status": "bloqueado",
                      "motivo": f"unidade de negócio {unidade} (Osasco) gera IE do substituto inválida; "
                                "emitir no painel com unidade Matriz"}
    if conferir_ml and "MercadoLivre" in lojas.get(int(res["loja"]), ""):
        ok, motivo = _ml_pedido_ok(empresa, str(d.get("numeroLoja")))
        if not ok:
            return res | {"status": "pulado", "motivo": motivo}

    st, j = _bling(empresa, "POST", f"/pedidos/vendas/{pedido_id}/gerar-nfe")
    # Bling devolve {"data": {"idNotaFiscal": ...}} (validado 08/12/2026)
    nf_id = (j.get("data") or {}).get("idNotaFiscal") or (j.get("data") or {}).get("id")
    if st not in (200, 201) or not nf_id:
        return res | {"status": "erro", "etapa": "gerar-nfe", "http": st, "resposta": json.dumps(j)[:400]}
    res["nf_id"] = nf_id
    st, j = _bling(empresa, "POST", f"/nfe/{nf_id}/enviar")
    envio = {"http": st, "resposta": json.dumps(j, ensure_ascii=False)[:400]}
    sit = 0
    for _ in range(4):
        time.sleep(3)
        _, n = _bling(empresa, "GET", f"/nfe/{nf_id}")
        nd = n.get("data") or {}
        sit = int(nd.get("situacao") or 0)
        res["nf_numero"] = nd.get("numero")
        if sit in NF_OK:
            break
    res["nf_situacao"] = sit
    if sit in NF_OK:
        return res | {"status": "emitida"}
    return res | {"status": "erro", "etapa": "enviar", **envio}


def ciclo(dry_run: bool = False) -> dict:
    estado = _estado()
    tentados = estado.setdefault("tentados", {})
    resumo = {"dry_run": dry_run, "candidatos": 0, "emitidas": 0, "erros": 0, "pulados": 0, "itens": []}
    for empresa in ("shinsei", "akg"):
        for p in candidatos(empresa):
            chave = f"{empresa}:{p['id']}"
            if chave in tentados:
                continue
            resumo["candidatos"] += 1
            if dry_run:
                resumo["itens"].append({"empresa": empresa, "pedido": p.get("numero"), "loja": p["_loja_nome"],
                                        "numero_loja": p.get("numeroLoja"), "total": p.get("total"), "data": p.get("data")})
                continue
            if resumo["emitidas"] + resumo["erros"] >= MAX_POR_CICLO:
                break
            r = emitir_pedido(empresa, p["id"])
            r["loja_nome"] = p["_loja_nome"]
            resumo["itens"].append(r)
            if r["status"] == "pulado":
                resumo["pulados"] += 1
                continue  # tenta de novo no próximo ciclo
            tentados[chave] = {"status": r["status"], "ts": datetime.now(TZ).isoformat(timespec="seconds"),
                               "nf": r.get("nf_numero")}
            _gravar_estado(estado)
            _log({"evento": r["status"], **{k: v for k, v in r.items() if k != "status"}})
            if r["status"] == "bloqueado":
                resumo["pulados"] += 1
                _whatsapp(f"⚠️ NF NÃO emitida automaticamente — {empresa.upper()} pedido {r.get('pedido_num')} "
                          f"({p['_loja_nome']}, {r.get('numero_loja')}): pedido na unidade Osasco. "
                          "Emitir no Bling escolhendo a unidade de negócio *Matriz*.")
                continue
            if r["status"] == "emitida":
                resumo["emitidas"] += 1
            else:
                resumo["erros"] += 1
                _whatsapp(f"❌ NF NÃO emitida — {empresa.upper()} pedido {r.get('pedido_num')} "
                          f"({p['_loja_nome']}, {r.get('numero_loja')}). Etapa {r.get('etapa')}: "
                          f"{str(r.get('resposta'))[:250]}\nVerifique no Bling (o robô não tenta de novo).")
    # limpa tentados > 7 dias
    limite = (datetime.now(TZ) - timedelta(days=7)).isoformat()
    estado["tentados"] = {k: v for k, v in tentados.items() if v.get("ts", "") >= limite}
    if not dry_run:
        _resumo_diario(estado)
        _gravar_estado(estado)
    return resumo


def _resumo_diario(estado: dict) -> None:
    agora = datetime.now(TZ)
    hoje = agora.strftime("%Y-%m-%d")
    if agora.hour < 19 or estado.get("resumo_dia") == hoje:
        return
    emit = [v for v in estado.get("tentados", {}).values() if v["ts"].startswith(hoje)]
    ok = sum(1 for v in emit if v["status"] == "emitida")
    _whatsapp(f"🧾 Resumo NF-e automáticas de hoje: {ok} emitidas, {len(emit) - ok} com erro.")
    estado["resumo_dia"] = hoje

# ─── Endpoints ───────────────────────────────────────────────────────────────

@router.post("/nf/emitir")
def emitir_endpoint(dry_run: bool = Query(True), _key: str = Depends(verificar_api_key)):
    return ciclo(dry_run=dry_run)


@router.post("/nf/emitir/pedido/{empresa}/{pedido_id}")
def emitir_um(empresa: str, pedido_id: int, _key: str = Depends(verificar_api_key)):
    if empresa not in ("shinsei", "akg"):
        raise HTTPException(400, "empresa inválida")
    r = emitir_pedido(empresa, pedido_id)
    if r["status"] != "pulado":
        estado = _estado()
        estado.setdefault("tentados", {})[f"{empresa}:{pedido_id}"] = {
            "status": r["status"], "ts": datetime.now(TZ).isoformat(timespec="seconds"), "nf": r.get("nf_numero")}
        _gravar_estado(estado)
        _log({"evento": r["status"], "manual": True, **{k: v for k, v in r.items() if k != "status"}})
    return r


@router.post("/nf/emitir/liberar/{empresa}/{pedido_id}")
def liberar(empresa: str, pedido_id: int, _key: str = Depends(verificar_api_key)):
    """Tira o pedido da lista de já tentados, para o ciclo tentar de novo."""
    estado = _estado()
    removido = estado.setdefault("tentados", {}).pop(f"{empresa}:{pedido_id}", None)
    _gravar_estado(estado)
    return {"removido": removido}


@router.get("/nf/emissoes")
def emissoes(limite: int = Query(100), _key: str = Depends(verificar_api_key)):
    linhas = LOG_PATH.read_text("utf-8").splitlines() if LOG_PATH.exists() else []
    out = []
    for l in reversed(linhas[-limite:]):
        try:
            out.append(json.loads(l))
        except Exception:
            pass
    return {"total": len(linhas), "entradas": out}
