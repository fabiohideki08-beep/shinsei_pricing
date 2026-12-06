"""
ml_multiget.py — Shinsei Pricing
Leitura de vários anúncios do Mercado Livre com proteção contra o fim do multiget.

O ML está descontinuando GET /items?ids= para o nosso app: desde 12/2026 parte dos
lotes volta 403 "Resource deprecated - client no longer allowed to consume this
resource", embora cada anúncio responda 200 em GET /items/{id}. Quem tratava o 403
como "lote vazio" perdia anúncios em silêncio.

`get_items()` tenta o lote e, se o ML recusar, lê anúncio por anúncio (em paralelo)
e devolve uma resposta no MESMO formato do multiget — lista de {"code", "body"} —
para que os chamadores continuem usando `r.status_code` e `r.json()` sem mudança.
"""
from __future__ import annotations

import concurrent.futures as _cf
import logging
import time

import requests

logger = logging.getLogger(__name__)

ML_API = "https://api.mercadolibre.com"
_RETENTAVEIS = (429, 500, 502, 503, 504)


class _RespostaLote:
    """Imita o requests.Response do multiget (status 200 + lista de {code, body})."""

    def __init__(self, entradas: list[dict]):
        self._entradas = entradas
        self.status_code = 200
        self.ok = True
        self.text = ""

    def json(self) -> list[dict]:
        return self._entradas


def _um_item(item_id: str, params: dict, headers: dict | None, timeout: float) -> dict:
    r = None
    for tentativa in range(3):
        try:
            r = requests.get(f"{ML_API}/items/{item_id}", params=params, headers=headers, timeout=timeout)
        except requests.RequestException as e:
            logger.warning("ML item %s: %s", item_id, e)
            time.sleep(1 + tentativa)
            continue
        if r.status_code not in _RETENTAVEIS:
            break
        time.sleep(1 + tentativa)
    # Falha volta sem "id" no body (como no multiget) — os chamadores ignoram entradas sem id
    if r is None:
        return {"code": 0, "body": {"error": "sem resposta", "item_id": item_id}}
    try:
        body = r.json()
    except ValueError:
        body = {}
    if r.status_code != 200:
        body = {"error": body, "item_id": item_id}
    return {"code": r.status_code, "body": body}


def get_items(ids: list[str], params: dict | None = None, headers: dict | None = None,
              timeout: float = 20, workers: int = 5):
    """
    Equivalente a requests.get(f"{ML_API}/items", params={"ids": ",".join(ids), **params}).
    ids: até 20 IDs (limite do ML para o lote).
    params: os demais parâmetros (ex.: {"attributes": "id,title"} ou {"include_attributes": "all"}).
    Retorna a resposta do ML quando o lote funciona; senão uma resposta equivalente montada
    item a item. Erro de autenticação (401) volta como veio, para o chamador tratar.
    """
    ids = [str(i) for i in ids if i]
    params = {k: v for k, v in (params or {}).items() if k != "ids"}
    if not ids:
        return _RespostaLote([])
    try:
        r = requests.get(f"{ML_API}/items", params={**params, "ids": ",".join(ids)},
                         headers=headers, timeout=timeout)
        if r.status_code == 200 and isinstance(r.json(), list):
            return r
        if r.status_code == 401:
            return r
        logger.info("ML multiget HTTP %s (%s) — lendo %d anúncios um a um",
                    r.status_code, r.text[:80], len(ids))
    except (requests.RequestException, ValueError) as e:
        logger.info("ML multiget falhou (%s) — lendo %d anúncios um a um", e, len(ids))
    with _cf.ThreadPoolExecutor(max_workers=min(workers, len(ids))) as pool:
        entradas = list(pool.map(lambda i: _um_item(i, params, headers, timeout), ids))
    return _RespostaLote(entradas)
