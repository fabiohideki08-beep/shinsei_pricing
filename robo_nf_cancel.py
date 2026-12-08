"""
Robô local de cancelamento de NF-e no painel do Bling (Playwright).

Roda neste PC — a API v3 do Bling não cancela NF-e. Só cancela notas que o dono
APROVOU no link do WhatsApp (fila em shinsei-pricing /nf/cancelar/fila).

Uso:
  1) Login (uma vez por empresa; você digita usuário/senha na janela que abrir):
       python robo_nf_cancel.py --login shinsei
       python robo_nf_cancel.py --login akg
  2) Ensaio (abre o diálogo de cancelamento e FECHA sem cancelar):
       python robo_nf_cancel.py --ensaio shinsei <nf_id>
  3) Execução contínua (consulta a fila a cada 60 s):
       python robo_nf_cancel.py --loop
     ou uma passada só:  python robo_nf_cancel.py --uma-vez

API key: variável SHINSEI_API_KEY ou arquivo %LOCALAPPDATA%\\ShinseiRobo\\api_key.txt
Perfis do navegador (sessão Bling de cada empresa): %LOCALAPPDATA%\\ShinseiRobo\\bling_<empresa>
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

import requests
from playwright.sync_api import TimeoutError as PwTimeout, sync_playwright

SERVIDOR = os.getenv("SHINSEI_URL", "https://shinsei-pricing.onrender.com")
BASE_DIR = Path(os.getenv("LOCALAPPDATA", Path.home())) / "ShinseiRobo"
URL_NOTAS = "https://www.bling.com.br/notas.fiscais.php#list"
URL_LOGIN = "https://www.bling.com.br/login"
INTERVALO = 60
HEADLESS = os.getenv("ROBO_HEADLESS", "0") == "1"


def _api_key() -> str:
    k = os.getenv("SHINSEI_API_KEY", "").strip()
    if not k:
        f = BASE_DIR / "api_key.txt"
        k = f.read_text("utf-8").strip() if f.exists() else ""
    if not k:
        sys.exit("Defina SHINSEI_API_KEY ou crie %LOCALAPPDATA%\\ShinseiRobo\\api_key.txt")
    return k


def _api(metodo: str, caminho: str, **kw) -> requests.Response:
    return requests.request(metodo, f"{SERVIDOR}{caminho}", headers={"X-API-Key": _api_key()}, timeout=60, **kw)


def _log(msg: str) -> None:
    linha = f"{time.strftime('%d/%m %H:%M:%S')} {msg}"
    print(linha, flush=True)
    BASE_DIR.mkdir(parents=True, exist_ok=True)
    with (BASE_DIR / "robo_nf_cancel.log").open("a", encoding="utf-8") as f:
        f.write(linha + "\n")


def _contexto(pw, empresa: str, headless: bool = HEADLESS):
    perfil = BASE_DIR / f"bling_{empresa}"
    perfil.mkdir(parents=True, exist_ok=True)
    return pw.chromium.launch_persistent_context(
        str(perfil), headless=headless, viewport={"width": 1400, "height": 900}, locale="pt-BR")


def _logado(page) -> bool:
    page.goto(URL_NOTAS, wait_until="domcontentloaded", timeout=60000)
    try:
        page.wait_for_selector("#pesquisa-mini", timeout=20000)
        return True
    except PwTimeout:
        return False


def login(empresa: str) -> None:
    with sync_playwright() as pw:
        ctx = _contexto(pw, empresa, headless=False)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto(URL_LOGIN)
        print(f"Faça login no Bling {empresa.upper()} na janela aberta (o robô espera até 10 min)...")
        fim = time.time() + 600
        while time.time() < fim:
            try:
                if "login" not in page.url and page.url.startswith("https://www.bling.com.br"):
                    if _logado(page):
                        print(f"OK — sessão {empresa.upper()} salva no perfil do robô.")
                        break
            except Exception:
                pass
            time.sleep(3)
        else:
            print("Tempo esgotado sem login.")
        ctx.close()


def _abrir_dialogo(page, nf_id: int, nf_numero: str | None):
    """Abre o diálogo 'Cancelar NF-e' da nota e devolve o locator do diálogo (validado)."""
    if not _logado(page):
        raise RuntimeError("SESSAO_EXPIRADA")
    if nf_numero:
        page.fill("#pesquisa-mini", str(nf_numero))
        page.press("#pesquisa-mini", "Enter")
    linha = page.locator(f'tr[id="{nf_id}"]')
    linha.wait_for(timeout=30000)
    num, sit = linha.get_attribute("numero"), (linha.get_attribute("strsituacao") or "")
    if nf_numero and str(num).lstrip("0") != str(nf_numero).lstrip("0"):
        raise RuntimeError(f"linha da NF {nf_id} tem número {num}, esperado {nf_numero}")
    if not any(s in sit for s in ("Autorizada", "Emitida")):
        raise RuntimeError(f"NF {num} com situação '{sit}' no painel")
    linha.locator("button.dropdown-toggle").click()
    linha.locator("ul.dropdown-menu li a", has_text="Cancelar NF-e").click()
    dlg = page.locator(".ui-dialog:visible", has=page.locator("#notaAcao"))
    dlg.wait_for(timeout=30000)
    alvo = dlg.locator("#idNota").input_value()
    if str(alvo) != str(nf_id):
        raise RuntimeError(f"diálogo aponta para idNota={alvo}, esperado {nf_id}")
    return dlg


def _fechar(dlg) -> None:
    try:
        dlg.locator(".ui-dialog-titlebar-close").click(timeout=5000)
    except Exception:
        pass


def ensaio(empresa: str, nf_id: int, nf_numero: str | None) -> None:
    with sync_playwright() as pw:
        ctx = _contexto(pw, empresa)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        try:
            dlg = _abrir_dialogo(page, nf_id, nf_numero)
            BASE_DIR.mkdir(parents=True, exist_ok=True)
            shot = BASE_DIR / f"ensaio_{empresa}_{nf_id}.png"
            page.screenshot(path=str(shot))
            _fechar(dlg)
            print(f"ENSAIO OK — diálogo validado (idNota={nf_id}) e fechado SEM cancelar. Print: {shot}")
        finally:
            ctx.close()


def cancelar(page, item: dict, justificativa: str) -> None:
    dlg = _abrir_dialogo(page, item["nf_id"], item["nf_numero"])
    dlg.locator("textarea#justificativa").fill(justificativa)
    dlg.locator("#notaAcao").click()
    page.get_by_text("Cancelamento Concluído").wait_for(timeout=120000)
    try:
        page.locator(".ui-dialog:visible button", has_text="Ok").first.click(timeout=10000)
    except Exception:
        pass


_ultimo_alerta_sessao: dict[str, float] = {}


def uma_passada(pw) -> None:
    r = _api("GET", "/nf/cancelar/fila", params={"status": "aprovado"})
    r.raise_for_status()
    itens = r.json().get("itens", [])
    if not itens:
        return
    por_empresa: dict[str, list] = {}
    for it in itens:
        por_empresa.setdefault(it["empresa"], []).append(it)
    for empresa, lista in por_empresa.items():
        ctx = _contexto(pw, empresa)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        try:
            if not _logado(page):
                _log(f"{empresa}: sessão Bling expirada — rode: python robo_nf_cancel.py --login {empresa}")
                if time.time() - _ultimo_alerta_sessao.get(empresa, 0) > 3600:
                    _api("POST", "/nf/cancelar/robo-alerta", json={"mensagem":
                         f"sessão do Bling {empresa.upper()} expirou; {len(lista)} NF aprovada(s) aguardando. "
                         f"No PC: python robo_nf_cancel.py --login {empresa}"})
                    _ultimo_alerta_sessao[empresa] = time.time()
                continue
            for it in lista:
                chave = it["chave"]
                p = _api("POST", f"/nf/cancelar/pegar/{chave}")
                if p.status_code != 200:
                    _log(f"{chave}: servidor não liberou ({p.status_code} {p.text[:150]})")
                    continue
                dados = p.json()
                erro = None
                try:
                    cancelar(page, dados, dados["justificativa"])
                    _log(f"{chave}: NF {dados['nf_numero']} cancelada no painel")
                except Exception as exc:
                    erro = str(exc)[:300]
                    _log(f"{chave}: ERRO {erro}")
                time.sleep(5)  # SEFAZ/Bling atualizar antes da conferência via API
                res = _api("POST", f"/nf/cancelar/resultado/{chave}", json={"ok": erro is None, "erro": erro})
                _log(f"{chave}: resultado servidor {res.status_code} {res.text[:200]}")
        finally:
            ctx.close()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--login", choices=["shinsei", "akg"])
    ap.add_argument("--ensaio", nargs="+", metavar=("EMPRESA", "NF_ID"))
    ap.add_argument("--loop", action="store_true")
    ap.add_argument("--uma-vez", action="store_true")
    a = ap.parse_args()
    if a.login:
        return login(a.login)
    if a.ensaio:
        empresa, nf_id = a.ensaio[0], int(a.ensaio[1])
        numero = a.ensaio[2] if len(a.ensaio) > 2 else None
        return ensaio(empresa, nf_id, numero)
    if not (a.loop or a.uma_vez):
        ap.print_help()
        return
    with sync_playwright() as pw:
        while True:
            try:
                uma_passada(pw)
            except Exception as exc:
                _log(f"erro na passada: {exc}")
            if a.uma_vez:
                break
            time.sleep(INTERVALO)


if __name__ == "__main__":
    main()
