"""
Envio dos dados fiscais (NF-e) para a loja virtual — fila para o robô local.

Regra (Fabio, 08/12/2026): na AKG, depois da NF emitida, o robô precisa enviar os
dados fiscais para o TikTok; só então o TikTok libera a etiqueta de envio.

A API v3 do Bling não tem esse envio: no painel é "Pedidos de venda → selecionar →
Enviar dados para loja virtual → loja TikTok → Enviar Dados NFe = Sim". Quem clica é
o robô local (robo_nf_cancel.py), que consome esta fila.

Ciclo (scheduler, só com NF_DADOS_FISCAIS_AUTO=1):
  pedidos dos últimos 3 dias das lojas de NF_DADOS_FISCAIS_LOJAS (padrão
  "akg:206316394" = TikTok AKG) com NF autorizada (5/6) entram na fila como
  "pendente". O robô pega (executando), confere no painel e envia; devolve
  enviado / ja_enviado / erro. Erro volta para pendente até 3 tentativas, depois
  WhatsApp. Pendente há mais de 30 min = robô parado → WhatsApp (uma vez).

Endpoints (API key):
  GET  /nf/dados-fiscais/fila?status=pendente
  POST /nf/dados-fiscais/enfileirar/{empresa}/{pedido_id}   (teste unitário)
  POST /nf/dados-fiscais/pegar/{chave}
  POST /nf/dados-fiscais/resultado/{chave}   {"status": "enviado|ja_enviado|erro", "erro": ...}
  POST /nf/dados-fiscais/ciclo               roda a varredura agora
"""
from __future__ import annotations

import json
import logging
import os
import threading
from datetime import datetime, timedelta
from typing import Optional

from fastapi import APIRouter, Body, Depends, HTTPException, Query

from auth import api_key_dep as verificar_api_key
from routes.nf_emissao import DATA_DIR, NF_OK, TZ, _bling, _whatsapp

logger = logging.getLogger(__name__)
router = APIRouter()

FILA_PATH = DATA_DIR / "nf_dados_fiscais_fila.json"
MAX_TENTATIVAS = 3
EXECUTANDO_EXPIRA = timedelta(minutes=15)
ALERTA_PARADO = timedelta(minutes=30)

_lock = threading.RLock()


def lojas_config() -> dict[str, set[int]]:
    """NF_DADOS_FISCAIS_LOJAS="akg:206316394,shinsei:206293681" → {empresa: {lojas}}."""
    raw = os.getenv("NF_DADOS_FISCAIS_LOJAS", "akg:206316394")
    out: dict[str, set[int]] = {}
    for parte in raw.replace(" ", "").split(","):
        if ":" in parte:
            emp, loja = parte.split(":", 1)
            if emp in ("shinsei", "akg") and loja.isdigit():
                out.setdefault(emp, set()).add(int(loja))
    return out


def _agora() -> str:
    return datetime.now(TZ).isoformat(timespec="seconds")


def _ler() -> dict:
    try:
        return json.loads(FILA_PATH.read_text("utf-8"))
    except Exception:
        return {"itens": {}}


def _gravar(f: dict) -> None:
    with _lock:
        FILA_PATH.write_text(json.dumps(f, ensure_ascii=False), "utf-8")


def _nf_autorizada(empresa: str, pedido_id: int) -> tuple[Optional[dict], Optional[dict], str]:
    st, j = _bling(empresa, "GET", f"/pedidos/vendas/{pedido_id}")
    d = j.get("data") or {}
    if st != 200 or not d:
        return None, None, f"detalhe HTTP {st}"
    nf_id = (d.get("notaFiscal") or {}).get("id")
    if not nf_id:
        return d, None, "sem NF"
    _, n = _bling(empresa, "GET", f"/nfe/{nf_id}")
    nd = n.get("data") or {}
    if int(nd.get("situacao") or 0) not in NF_OK:
        return d, None, f"NF situação {nd.get('situacao')}"
    return d, nd, "ok"


def enfileirar(empresa: str, pedido_id: int) -> dict:
    d, nf, motivo = _nf_autorizada(empresa, pedido_id)
    if not nf:
        return {"status": "nao_enfileirado", "motivo": motivo}
    chave = f"{empresa}:{pedido_id}"
    with _lock:
        fila = _ler()
        if chave in fila["itens"]:
            return {"status": "ja_na_fila", "item": fila["itens"][chave]}
        item = {
            "chave": chave, "empresa": empresa, "pedido_id": pedido_id,
            "pedido_num": d.get("numero"), "numero_loja": d.get("numeroLoja"),
            "loja": int((d.get("loja") or {}).get("id") or 0),
            "nf_id": nf.get("id"), "nf_numero": nf.get("numero"),
            "status": "pendente", "tentativas": 0, "criado_em": _agora(), "atualizado_em": _agora(),
        }
        fila["itens"][chave] = item
        _gravar(fila)
    logger.info("[NF-DadosFiscais] enfileirado %s pedido %s NF %s", chave, item["pedido_num"], item["nf_numero"])
    return {"status": "enfileirado", "item": item}


def ciclo() -> dict:
    """Varre os pedidos recentes das lojas configuradas e enfileira os com NF autorizada."""
    res = {"verificados": 0, "enfileirados": 0, "alertas": 0}
    hoje = datetime.now(TZ)
    ini = (hoje - timedelta(days=3)).strftime("%Y-%m-%d")
    fila = _ler()
    for empresa, lojas in lojas_config().items():
        for loja in lojas:
            pagina = 1
            while pagina <= 5:
                st, j = _bling(empresa, "GET", "/pedidos/vendas", params={
                    "pagina": pagina, "limite": 100, "idLoja": loja,
                    "dataInicial": ini, "dataFinal": hoje.strftime("%Y-%m-%d")})
                data = j.get("data") or []
                for p in data:
                    if int((p.get("loja") or {}).get("id") or 0) != loja:
                        continue
                    if f"{empresa}:{p['id']}" in fila["itens"]:
                        continue
                    if str((p.get("situacao") or {}).get("id")) == "12":  # cancelado
                        continue
                    res["verificados"] += 1
                    if enfileirar(empresa, int(p["id"]))["status"] == "enfileirado":
                        res["enfileirados"] += 1
                if len(data) < 100:
                    break
                pagina += 1
    # manutenção: executando travado volta a pendente; pendente velho = robô parado
    with _lock:
        fila = _ler()
        agora = datetime.now(TZ)
        for it in fila["itens"].values():
            atual = datetime.fromisoformat(it["atualizado_em"])
            if it["status"] == "executando" and agora - atual > EXECUTANDO_EXPIRA:
                it["status"], it["atualizado_em"] = "pendente", _agora()
            if (it["status"] == "pendente" and not it.get("alertou_parado")
                    and agora - datetime.fromisoformat(it["criado_em"]) > ALERTA_PARADO):
                it["alertou_parado"] = True
                res["alertas"] += 1
                _whatsapp(f"⚠️ Dados fiscais NÃO enviados há +30 min — {it['empresa'].upper()} pedido "
                          f"{it['pedido_num']} (NF {it['nf_numero']}). O robô do PC está rodando e logado?")
        limite = (agora - timedelta(days=10)).isoformat()
        fila["itens"] = {k: v for k, v in fila["itens"].items()
                         if v["status"] in ("pendente", "executando") or v["atualizado_em"] >= limite}
        _gravar(fila)
    return res

# ─── Endpoints ───────────────────────────────────────────────────────────────

@router.get("/nf/dados-fiscais/fila")
def fila_endpoint(status: Optional[str] = Query(None), _key: str = Depends(verificar_api_key)):
    itens = list(_ler()["itens"].values())
    resumo: dict[str, int] = {}
    for it in itens:
        resumo[it["status"]] = resumo.get(it["status"], 0) + 1
    if status:
        itens = [i for i in itens if i["status"] == status]
    itens.sort(key=lambda i: i["criado_em"])
    return {"resumo": resumo, "itens": itens}


@router.post("/nf/dados-fiscais/enfileirar/{empresa}/{pedido_id}")
def enfileirar_endpoint(empresa: str, pedido_id: int, _key: str = Depends(verificar_api_key)):
    if empresa not in ("shinsei", "akg"):
        raise HTTPException(400, "empresa inválida")
    return enfileirar(empresa, pedido_id)


@router.post("/nf/dados-fiscais/ciclo")
def ciclo_endpoint(_key: str = Depends(verificar_api_key)):
    return ciclo()


@router.post("/nf/dados-fiscais/pegar/{chave}")
def pegar(chave: str, _key: str = Depends(verificar_api_key)):
    with _lock:
        fila = _ler()
        it = fila["itens"].get(chave)
        if not it:
            raise HTTPException(404, "não está na fila")
        if it["status"] != "pendente":
            raise HTTPException(409, f"status {it['status']}")
        it.update(status="executando", atualizado_em=_agora())
        _gravar(fila)
        return it


@router.post("/nf/dados-fiscais/resultado/{chave}")
def resultado(chave: str, body: dict = Body(...), _key: str = Depends(verificar_api_key)):
    st = body.get("status")
    if st not in ("enviado", "ja_enviado", "erro"):
        raise HTTPException(400, "status inválido")
    with _lock:
        fila = _ler()
        it = fila["itens"].get(chave)
        if not it:
            raise HTTPException(404, "não está na fila")
        it["atualizado_em"] = _agora()
        if st == "erro":
            it["tentativas"] = int(it.get("tentativas") or 0) + 1
            it["erro"] = str(body.get("erro") or "")[:300]
            it["status"] = "erro" if it["tentativas"] >= MAX_TENTATIVAS else "pendente"
        else:
            it["status"] = st
            it.pop("erro", None)
        _gravar(fila)
    if it["status"] == "erro":
        _whatsapp(f"❌ Dados fiscais NÃO enviados — {it['empresa'].upper()} pedido {it['pedido_num']} "
                  f"(NF {it['nf_numero']}) após {it['tentativas']} tentativas: {it.get('erro')}\n"
                  "Enviar no Bling: Pedidos de venda → Enviar dados para loja virtual → Enviar Dados NFe = Sim.")
    logger.info("[NF-DadosFiscais] %s → %s", chave, it["status"])
    return it
