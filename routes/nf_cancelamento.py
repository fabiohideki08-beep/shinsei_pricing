"""
Cancelamento de NF-e de pedidos cancelados — com aprovação do dono.

A API v3 do Bling NÃO cancela NF-e (só NFS-e). O cancelamento é feito no painel
por um robô local (robo_nf_cancel.py, Playwright). Cancelar NF-e é irreversível na
SEFAZ, por isso nada é cancelado sem aprovação explícita.

Fluxo:
  1. Scheduler (detectar_e_alertar): pedidos com situação 12 (Cancelado) alterados
     nos últimos 2 dias → detalhe do pedido → notaFiscal.id → GET /nfe/{id}.
     NF com situação 5 (Autorizada) ou 6 (Emitida DANFE) e dentro do prazo de 24h
     da emissão vira item "pendente" na fila (data/nf_cancel_fila.json).
  2. WhatsApp (Z-API) avisa o dono com um link /nf/aprovar/{token}.
     GET mostra os detalhes; só o POST (botão) aprova. Prévias de link do WhatsApp
     fazem GET e nunca aprovam.
  3. Robô local: GET /nf/cancelar/fila → POST /nf/cancelar/pegar/{chave} (o servidor
     re-confere no Bling se a NF ainda está autorizada e no prazo) → cancela no painel →
     POST /nf/cancelar/resultado/{chave}. O servidor confirma pela API (situação 2)
     e avisa no WhatsApp.

Bling v3 (validado 07/12/2026):
  pedidos/vendas situação 12 = Cancelado; `dataInicial` com hora é ignorado,
  `dataAlteracaoInicial` funciona. NF-e em /nfe: 5 Autorizada, 6 Emitida DANFE,
  2 Cancelada. Detalhe do pedido traz notaFiscal.id.
"""

from __future__ import annotations

import html
import json
import logging
import os
import secrets
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qs
from zoneinfo import ZoneInfo

import requests as _req
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse

from auth import api_key_dep as verificar_api_key

logger = logging.getLogger(__name__)
router = APIRouter()

DATA_DIR = Path(__file__).parent.parent / "data"
DATA_DIR.mkdir(exist_ok=True)
LOG_PATH = DATA_DIR / "nf_cancelamentos_log.jsonl"
FILA_PATH = DATA_DIR / "nf_cancel_fila.json"

BLING_BASE = "https://api.bling.com.br/Api/v3"
SELF_URL = os.getenv("SELF_URL", "https://shinsei-pricing.onrender.com")
TZ = ZoneInfo("America/Sao_Paulo")

PEDIDO_CANCELADO = 12
NF_AUTORIZADA = {5, 6}          # 5 Autorizada, 6 Emitida DANFE
NF_CANCELADA = 2
# SEFAZ: cancelamento até 24h após a autorização. Margem de 30 min.
PRAZO_CANCELAMENTO = timedelta(hours=23, minutes=30)

JUSTIFICATIVA = "Pedido cancelado no marketplace pelo comprador"

_lock = threading.RLock()

# ─── Tokens / HTTP ───────────────────────────────────────────────────────────

def _get_token(empresa: str) -> str:
    try:
        if empresa == "akg":
            from routes.bling import _token_bling_akg
            return _token_bling_akg() or ""
        from bling_client import BlingClient
        return BlingClient()._get_headers()["Authorization"].replace("Bearer ", "")
    except Exception as exc:
        logger.warning("[NF-Cancel] %s: token indisponível: %s", empresa, exc)
        return ""


def _bling_get(empresa: str, path: str, params: Optional[dict] = None) -> Optional[dict]:
    token = _get_token(empresa)
    if not token:
        return None
    hdrs = {"Authorization": f"Bearer {token}", "Accept": "application/json", "enable-jwt": "1"}
    for tentativa in range(3):
        try:
            r = _req.get(f"{BLING_BASE}{path}", headers=hdrs, params=params, timeout=20)
        except Exception as exc:
            logger.warning("[NF-Cancel] %s GET %s: %s", empresa, path, exc)
            return None
        if r.status_code == 429:
            time.sleep(1.5 * (tentativa + 1))
            continue
        if not r.ok:
            logger.warning("[NF-Cancel] %s GET %s: HTTP %d", empresa, path, r.status_code)
            return None
        time.sleep(0.35)  # Bling: 3 req/s
        return r.json()
    return None


def _whatsapp(msg: str) -> bool:
    try:
        from monitoring import _whatsapp_alert
        return bool(_whatsapp_alert(msg).get("ok"))
    except Exception as exc:
        logger.warning("[NF-Cancel] WhatsApp falhou: %s", exc)
        return False

# ─── Fila ────────────────────────────────────────────────────────────────────

def _ler_fila() -> dict:
    with _lock:
        if not FILA_PATH.exists():
            return {}
        try:
            return json.loads(FILA_PATH.read_text("utf-8"))
        except Exception:
            return {}


def _gravar_fila(fila: dict) -> None:
    with _lock:
        tmp = FILA_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(fila, ensure_ascii=False, indent=1), "utf-8")
        tmp.replace(FILA_PATH)


def _log(entrada: dict) -> None:
    entrada = {"ts": datetime.now(TZ).isoformat(timespec="seconds"), **entrada}
    with _lock, LOG_PATH.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entrada, ensure_ascii=False) + "\n")


def _agora() -> datetime:
    return datetime.now(TZ)


def _parse_dt(s: str) -> Optional[datetime]:
    try:
        return datetime.strptime(s[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=TZ)
    except Exception:
        return None


def _prazo(item: dict) -> Optional[datetime]:
    emis = _parse_dt(item.get("nf_emissao", ""))
    return emis + PRAZO_CANCELAMENTO if emis else None


def _no_prazo(item: dict) -> bool:
    p = _prazo(item)
    return bool(p and _agora() < p)

# ─── Detecção ────────────────────────────────────────────────────────────────

def _pedidos_cancelados(empresa: str, dias: int) -> list[dict]:
    ini = (_agora() - timedelta(days=dias)).strftime("%Y-%m-%d %H:%M:%S")
    fim = _agora().strftime("%Y-%m-%d %H:%M:%S")
    out, pagina = [], 1
    while pagina <= 20:
        j = _bling_get(empresa, "/pedidos/vendas", {
            "pagina": pagina, "limite": 100,
            "idsSituacoes[]": PEDIDO_CANCELADO,
            "dataAlteracaoInicial": ini, "dataAlteracaoFinal": fim,
        })
        data = (j or {}).get("data") or []
        # Defesa: só aceita o que o Bling devolve como situação 12.
        out.extend(p for p in data if str((p.get("situacao") or {}).get("id")) == str(PEDIDO_CANCELADO))
        if len(data) < 100:
            break
        pagina += 1
    return out


def _nf_do_pedido(empresa: str, pedido_id: int) -> Optional[dict]:
    det = (_bling_get(empresa, f"/pedidos/vendas/{pedido_id}") or {}).get("data") or {}
    if str((det.get("situacao") or {}).get("id")) != str(PEDIDO_CANCELADO):
        return None
    nf_id = (det.get("notaFiscal") or {}).get("id")
    if not nf_id:
        return None
    nf = (_bling_get(empresa, f"/nfe/{nf_id}") or {}).get("data")
    if not nf:
        return None
    return {"pedido": det, "nf": nf}


def detectar_candidatas(dias: int = 2) -> list[dict]:
    """Lista NF autorizadas, no prazo, de pedidos cancelados (só leitura)."""
    achadas = []
    for empresa in ("shinsei", "akg"):
        for p in _pedidos_cancelados(empresa, dias):
            r = _nf_do_pedido(empresa, p.get("id"))
            if not r:
                continue
            nf, ped = r["nf"], r["pedido"]
            situacao = int(nf.get("situacao") or 0)
            item = {
                "chave": f"{empresa}:{nf.get('id')}",
                "empresa": empresa,
                "pedido_id": ped.get("id"),
                "pedido_num": ped.get("numero"),
                "pedido_loja": ped.get("numeroLoja") or "",
                "loja_id": (ped.get("loja") or {}).get("id"),
                "nf_id": nf.get("id"),
                "nf_numero": nf.get("numero"),
                "nf_serie": nf.get("serie"),
                "nf_situacao": situacao,
                "nf_emissao": nf.get("dataEmissao") or "",
                "cliente": (nf.get("contato") or {}).get("nome") or (ped.get("contato") or {}).get("nome") or "",
                "valor": nf.get("valorNota") or ped.get("total"),
            }
            if situacao in NF_AUTORIZADA and _no_prazo(item):
                achadas.append(item)
    return achadas


def _texto_alerta(item: dict) -> str:
    prazo = _prazo(item)
    return (
        "🧾 *NF de pedido CANCELADO — aprovar cancelamento?*\n"
        f"Empresa: {item['empresa'].upper()}\n"
        f"NF {item['nf_numero']} · Pedido {item['pedido_num']} · Loja {item['pedido_loja']}\n"
        f"Cliente: {item['cliente']}\n"
        f"Valor: R$ {item['valor']}\n"
        f"Emitida: {item['nf_emissao']}\n"
        f"Prazo SEFAZ: {prazo.strftime('%d/%m %H:%M') if prazo else '?'}\n\n"
        f"Revisar e aprovar: {SELF_URL}/nf/aprovar/{item['token']}"
    )


def detectar_e_alertar(dias: int = 2, alertar: bool = True) -> dict:
    """Ciclo do scheduler: detecta, enfileira itens novos, alerta e expira vencidos."""
    novos, expirados = [], []
    candidatas = detectar_candidatas(dias)
    with _lock:
        fila = _ler_fila()
        for c in candidatas:
            if c["chave"] in fila:
                continue
            c.update(status="pendente", token=secrets.token_urlsafe(24),
                     criado_em=_agora().isoformat(timespec="seconds"), alertado=False)
            fila[c["chave"]] = c
            novos.append(c)
            _log({"evento": "detectada", "chave": c["chave"], "nf": c["nf_numero"], "pedido": c["pedido_num"]})
        for it in fila.values():
            if it["status"] in ("pendente", "aprovado") and not _no_prazo(it):
                it["status"] = "expirado"
                expirados.append(it)
                _log({"evento": "expirada", "chave": it["chave"]})
        _gravar_fila(fila)

    if alertar:
        for it in novos:
            if _whatsapp(_texto_alerta(it)):
                with _lock:
                    fila = _ler_fila()
                    fila[it["chave"]]["alertado"] = True
                    _gravar_fila(fila)
        for it in expirados:
            _whatsapp(f"⚠️ NF {it['nf_numero']} ({it['empresa'].upper()}, pedido {it['pedido_num']}) "
                      "passou do prazo de 24h sem cancelamento. Agora só com NF de devolução.")
    return {"candidatas": len(candidatas), "novas": len(novos), "expiradas": len(expirados),
            "itens": [{k: v for k, v in c.items() if k != "token"} for c in candidatas]}

# ─── Aprovação (link do WhatsApp, público por token) ────────────────────────

def _item_por_token(token: str) -> Optional[dict]:
    for it in _ler_fila().values():
        if it.get("token") and secrets.compare_digest(it["token"], token):
            return it
    return None


def _pagina(item: dict, msg: str = "") -> str:
    e = lambda v: html.escape(str(v if v is not None else ""))
    prazo = _prazo(item)
    pode = item["status"] == "pendente" and _no_prazo(item)
    botoes = (
        '<form method="post" style="display:flex;gap:12px;margin-top:20px">'
        '<button name="acao" value="aprovar" style="flex:1;padding:16px;background:#c62828;color:#fff;border:0;border-radius:8px;font-size:17px">Aprovar cancelamento</button>'
        '<button name="acao" value="rejeitar" style="flex:1;padding:16px;background:#eee;border:0;border-radius:8px;font-size:17px">Não cancelar</button>'
        '</form>' if pode else ""
    )
    linhas = "".join(f"<tr><td style='color:#666;padding:4px 10px 4px 0'>{k}</td><td><b>{e(v)}</b></td></tr>" for k, v in [
        ("Empresa", str(item.get("empresa","")).upper()), ("NF-e", f"{item.get('nf_numero')} (série {item.get('nf_serie')})"),
        ("Pedido Bling", item.get("pedido_num")), ("Pedido loja", item.get("pedido_loja")),
        ("Cliente", item.get("cliente")), ("Valor", f"R$ {item.get('valor')}"),
        ("Emissão", item.get("nf_emissao")), ("Prazo SEFAZ", prazo.strftime("%d/%m/%Y %H:%M") if prazo else "?"),
        ("Status", item.get("status")),
    ])
    aviso = f"<p style='background:#fff3cd;padding:10px;border-radius:6px'>{e(msg)}</p>" if msg else ""
    return (
        "<!DOCTYPE html><html lang='pt-BR'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'><title>Cancelar NF-e</title></head>"
        "<body style='font-family:system-ui,sans-serif;max-width:520px;margin:24px auto;padding:0 16px'>"
        f"<h2>Cancelar NF-e {e(item.get('nf_numero'))}?</h2>{aviso}<table>{linhas}</table>"
        "<p style='color:#666;font-size:14px'>O pedido está <b>Cancelado</b> no Bling. Ao aprovar, o robô cancela "
        "a NF-e no painel do Bling (irreversível na SEFAZ) e você recebe a confirmação no WhatsApp.</p>"
        f"{botoes}</body></html>"
    )


@router.get("/nf/aprovar/{token}", response_class=HTMLResponse)
def pagina_aprovacao(token: str):
    item = _item_por_token(token)
    if not item:
        raise HTTPException(404, "Link inválido")
    return _pagina(item)


@router.post("/nf/aprovar/{token}", response_class=HTMLResponse)
async def decidir_aprovacao(token: str, request: Request):
    acao = (parse_qs((await request.body()).decode("utf-8", "ignore")).get("acao") or [""])[0]
    with _lock:
        fila = _ler_fila()
        item = _item_por_token(token)
        if not item:
            raise HTTPException(404, "Link inválido")
        item = fila[item["chave"]]
        if item["status"] != "pendente":
            return _pagina(item, f"Já decidido: {item['status']}.")
        if not _no_prazo(item):
            item["status"] = "expirado"
            _gravar_fila(fila)
            return _pagina(item, "Prazo de 24h vencido — agora só com NF de devolução.")
        if acao == "aprovar":
            item["status"], msg = "aprovado", "Aprovado. O robô vai cancelar a nota e avisar no WhatsApp."
        elif acao == "rejeitar":
            item["status"], msg = "rejeitado", "Ok, a nota NÃO será cancelada."
        else:
            return _pagina(item, "Ação inválida.")
        item["decidido_em"] = _agora().isoformat(timespec="seconds")
        _gravar_fila(fila)
    _log({"evento": item["status"], "chave": item["chave"]})
    return _pagina(item, msg)

# ─── Robô (API key) ──────────────────────────────────────────────────────────

@router.get("/nf/cancelar/fila")
def fila_robo(status: str = Query("aprovado"), _key: str = Depends(verificar_api_key)):
    itens = [{k: v for k, v in it.items() if k != "token"}
             for it in _ler_fila().values() if status == "todos" or it["status"] == status]
    return {"total": len(itens), "itens": itens, "justificativa": JUSTIFICATIVA}


@router.post("/nf/cancelar/pegar/{chave}")
def pegar_item(chave: str, _key: str = Depends(verificar_api_key)):
    """Robô reserva o item. Re-confere no Bling antes de liberar."""
    with _lock:
        fila = _ler_fila()
        it = fila.get(chave)
        if not it or it["status"] != "aprovado":
            raise HTTPException(409, f"Item não está aprovado ({it and it['status']})")
        if not _no_prazo(it):
            it["status"] = "expirado"
            _gravar_fila(fila)
            raise HTTPException(409, "Prazo vencido")
        it["status"] = "executando"
        it["pego_em"] = _agora().isoformat(timespec="seconds")
        _gravar_fila(fila)
    nf = (_bling_get(it["empresa"], f"/nfe/{it['nf_id']}") or {}).get("data") or {}
    sit = int(nf.get("situacao") or 0)
    if sit not in NF_AUTORIZADA:
        with _lock:
            fila = _ler_fila()
            fila[chave]["status"] = "cancelada" if sit == NF_CANCELADA else "erro"
            fila[chave]["erro"] = f"NF com situação {sit} no Bling"
            _gravar_fila(fila)
        raise HTTPException(409, f"NF não está autorizada no Bling (situação {sit})")
    return {k: v for k, v in it.items() if k != "token"} | {"justificativa": JUSTIFICATIVA}


@router.post("/nf/cancelar/resultado/{chave}")
async def resultado_robo(chave: str, request: Request, _key: str = Depends(verificar_api_key)):
    corpo = await request.json()
    fila = _ler_fila()
    it = fila.get(chave)
    if not it or it["status"] != "executando":
        raise HTTPException(409, "Item não está em execução")
    nf = (_bling_get(it["empresa"], f"/nfe/{it['nf_id']}") or {}).get("data") or {}
    sit = int(nf.get("situacao") or 0)
    with _lock:
        fila = _ler_fila()
        it = fila[chave]
        if sit == NF_CANCELADA:
            it["status"] = "cancelada"
        else:
            it["status"] = "erro"
            it["erro"] = (corpo.get("erro") or "robô não confirmou") + f" | situação Bling {sit}"
        it["finalizado_em"] = _agora().isoformat(timespec="seconds")
        _gravar_fila(fila)
    _log({"evento": it["status"], "chave": chave, "erro": it.get("erro")})
    if it["status"] == "cancelada":
        _whatsapp(f"✅ NF {it['nf_numero']} ({it['empresa'].upper()}, pedido {it['pedido_num']}) cancelada no Bling.")
    else:
        _whatsapp(f"❌ Robô NÃO conseguiu cancelar a NF {it['nf_numero']} ({it['empresa'].upper()}): {it['erro']}")
    return {"chave": chave, "status": it["status"], "situacao_bling": sit}


@router.post("/nf/cancelar/robo-alerta")
async def alerta_robo(request: Request, _key: str = Depends(verificar_api_key)):
    """Robô avisa problema próprio (ex.: sessão do Bling expirou)."""
    msg = (await request.json()).get("mensagem", "")[:500]
    _whatsapp(f"🤖 Robô NF-e: {msg}")
    return {"ok": True}

# ─── Manual / histórico ──────────────────────────────────────────────────────

@router.post("/nf/cancelar-automatico")
def detectar_endpoint(
    dias: int = Query(2, ge=1, le=7),
    alertar: bool = Query(False, description="Enfileirar e enviar WhatsApp (false = só listar)"),
    _key: str = Depends(verificar_api_key),
):
    """Detecta NF autorizadas de pedidos cancelados. Nunca cancela nada."""
    if not alertar:
        c = detectar_candidatas(dias)
        return {"candidatas": len(c), "itens": c}
    return detectar_e_alertar(dias=dias, alertar=True)


@router.get("/nf/cancelamentos")
def historico_cancelamentos(limite: int = Query(100), _key: str = Depends(verificar_api_key)):
    linhas = LOG_PATH.read_text("utf-8").splitlines() if LOG_PATH.exists() else []
    entradas = []
    for linha in reversed(linhas):
        try:
            entradas.append(json.loads(linha))
        except Exception:
            continue
        if len(entradas) >= limite:
            break
    fila = _ler_fila()
    resumo: dict = {}
    for it in fila.values():
        resumo[it["status"]] = resumo.get(it["status"], 0) + 1
    return {"fila": resumo, "entradas": entradas}
