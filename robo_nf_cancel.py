"""
Robô local de cancelamento de NF-e no painel do Bling (Playwright).

Roda neste PC — a API v3 do Bling não cancela NF-e. Só cancela notas que o dono
APROVOU no link do WhatsApp (fila em shinsei-pricing /nf/cancelar/fila).

O Bling só aceita a sessão no mesmo navegador em que o login foi feito (cookies
restaurados num navegador reaberto voltam para /login). Por isso o robô fica
SEMPRE aberto: uma janela por empresa, login feito por você uma vez, e a sessão é
mantida viva recarregando o painel a cada 10 min. Se cair, o robô volta para a
tela de login e avisa no WhatsApp.

Também envia os dados fiscais (NF-e) para a loja virtual — hoje TikTok AKG, que só
libera a etiqueta de envio depois disso (fila em /nf/dados-fiscais/fila): Pedidos de
venda → selecionar → "Enviar dados para loja virtual" → loja → Enviar Dados NFe = Sim.

Uso:
  python robo_nf_cancel.py                       # Shinsei e AKG
  python robo_nf_cancel.py --empresas shinsei
  python robo_nf_cancel.py --empresas shinsei --ensaio shinsei:27644983608:037922
      (--ensaio abre o diálogo de cancelamento dessa NF e FECHA sem cancelar)

API key: variável SHINSEI_API_KEY ou arquivo %LOCALAPPDATA%\\ShinseiRobo\\api_key.txt
"""
from __future__ import annotations

import argparse
import re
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
URL_VENDAS = "https://www.bling.com.br/vendas.php#list"
INTERVALO = 60                 # consulta da fila
KEEPALIVE = 10 * 60            # recarrega o painel para manter a sessão
ALERTA_LOGIN_APOS = 3 * 60     # avisa no WhatsApp se ficar esperando login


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


def _alerta(msg: str) -> None:
    try:
        _api("POST", "/nf/cancelar/robo-alerta", json={"mensagem": msg})
    except Exception as exc:
        _log(f"alerta WhatsApp falhou: {exc}")


def _log(msg: str) -> None:
    linha = f"{time.strftime('%d/%m %H:%M:%S')} {msg}"
    print(linha, flush=True)
    BASE_DIR.mkdir(parents=True, exist_ok=True)
    with (BASE_DIR / "robo_nf_cancel.log").open("a", encoding="utf-8") as f:
        f.write(linha + "\n")


class Sessao:
    """Uma janela do navegador por empresa, aberta o tempo todo."""

    def __init__(self, pw, empresa: str):
        self.empresa = empresa
        perfil = BASE_DIR / f"bling_{empresa}"
        perfil.mkdir(parents=True, exist_ok=True)
        # Sem viewport fixo: a página acompanha a janela (telas pequenas / escala do Windows).
        self.ctx = pw.chromium.launch_persistent_context(
            str(perfil), headless=False, no_viewport=True, locale="pt-BR",
            args=["--start-maximized"])
        self.page = self.ctx.pages[0] if self.ctx.pages else self.ctx.new_page()
        self.ultimo_keepalive = 0.0
        self.alertou_login = False

    def _pagina(self):
        if self.page.is_closed():
            self.page = self.ctx.pages[-1] if self.ctx.pages else self.ctx.new_page()
        return self.page

    def esperar(self, ms: int) -> None:
        # time.sleep() trava a API sync do Playwright; wait_for_timeout processa eventos.
        self._pagina().wait_for_timeout(ms)

    def logado(self) -> bool:
        p = self._pagina()
        p.goto(URL_NOTAS, wait_until="domcontentloaded", timeout=60000)
        try:
            p.wait_for_selector("#pesquisa-mini", timeout=20000)
            self.ultimo_keepalive = time.time()
            return True
        except PwTimeout:
            return False

    def garantir_login(self) -> None:
        if self.logado():
            return
        p = self._pagina()
        if "/login" not in p.url:
            p.goto(URL_LOGIN)
        print(f"\n>>> Faca login no Bling {self.empresa.upper()} na janela do robo "
              f"(depois pode minimizar, NAO feche).\n", flush=True)
        inicio = time.time()
        while True:
            self.esperar(3000)
            url = self._pagina().url
            if url.startswith("https://www.bling.com.br") and "/login" not in url:
                self.esperar(3000)
                if self.logado():
                    _log(f"{self.empresa}: login OK")
                    self.alertou_login = False
                    return
            if not self.alertou_login and time.time() - inicio > ALERTA_LOGIN_APOS:
                _alerta(f"esperando login no Bling {self.empresa.upper()} na janela do robô (PC).")
                self.alertou_login = True

    def keepalive(self) -> None:
        if time.time() - self.ultimo_keepalive < KEEPALIVE:
            return
        if not self.logado():
            _log(f"{self.empresa}: sessão caiu")
            self.garantir_login()

    def abrir_dialogo(self, nf_id: int, nf_numero: str | None):
        """Abre o diálogo 'Cancelar NF-e' da nota e devolve o diálogo (validado)."""
        if not self.logado():
            self.garantir_login()
        p = self._pagina()
        if nf_numero:
            p.fill("#pesquisa-mini", str(nf_numero))
            p.press("#pesquisa-mini", "Enter")
        linha = p.locator(f'tr[id="{nf_id}"]')
        linha.wait_for(timeout=30000)
        num, sit = linha.get_attribute("numero"), (linha.get_attribute("strsituacao") or "")
        if nf_numero and str(num).lstrip("0") != str(nf_numero).lstrip("0"):
            raise RuntimeError(f"linha da NF {nf_id} tem número {num}, esperado {nf_numero}")
        if not any(s in sit for s in ("Autorizada", "Emitida")):
            raise RuntimeError(f"NF {num} com situação '{sit}' no painel")
        linha.locator("button.dropdown-toggle").click()
        linha.locator("ul.dropdown-menu li a", has_text="Cancelar NF-e").click()
        dlg = p.locator(".ui-dialog:visible", has=p.locator("#notaAcao"))
        dlg.wait_for(timeout=30000)
        alvo = dlg.locator("#idNota").input_value()
        if str(alvo) != str(nf_id):
            raise RuntimeError(f"diálogo aponta para idNota={alvo}, esperado {nf_id}")
        return dlg

    def ensaio(self, nf_id: int, nf_numero: str | None) -> None:
        dlg = self.abrir_dialogo(nf_id, nf_numero)
        dlg.locator("textarea#justificativa").wait_for(state="visible", timeout=90000)
        shot = BASE_DIR / f"ensaio_{self.empresa}_{nf_id}.png"
        self._pagina().screenshot(path=str(shot))
        dlg.locator(".ui-dialog-titlebar-close").click(timeout=5000)
        _log(f"ENSAIO OK {self.empresa}: diálogo da NF {nf_numero} (idNota={nf_id}) validado e "
             f"fechado SEM cancelar. Print: {shot}")

    def cancelar(self, item: dict, justificativa: str) -> None:
        dlg = self.abrir_dialogo(item["nf_id"], item["nf_numero"])
        # O diálogo mostra "Aguarde, acessando dispositivo" antes do formulário.
        ta = dlg.locator("textarea#justificativa")
        ta.wait_for(state="visible", timeout=90000)
        ta.fill(justificativa)
        dlg.locator("#notaAcao").click()
        p = self._pagina()
        p.get_by_text("Cancelamento Concluído").wait_for(timeout=120000)
        try:
            p.locator(".ui-dialog:visible button", has_text="Ok").first.click(timeout=10000)
        except Exception:
            pass

    # ─── Dados fiscais para a loja virtual ───────────────────────────────────
    def _linha_venda(self, pedido_id: int):
        return self._pagina().evaluate(
            """id => { const d = (window.datatable && datatable.getData && datatable.getData()) || [];
                       const r = d.find(x => String(x.id) === String(id));
                       return r ? {numero: String(r.numeroPedido), loja: String(r.loja), tipo: r.tipoIntegracao,
                                   enviado: r.enviadoDadosLoja, nota: !!r.existeNota} : null; }""", pedido_id)

    def _buscar_venda(self, item: dict) -> dict:
        p = self._pagina()
        p.goto(URL_VENDAS, wait_until="domcontentloaded", timeout=60000)
        p.wait_for_selector("#pesquisa-mini", timeout=30000)
        p.fill("#pesquisa-mini", str(item["pedido_num"]))
        p.press("#pesquisa-mini", "Enter")
        p.wait_for_selector(f'#marcado{item["pedido_id"]}', state="attached", timeout=30000)
        for _ in range(15):
            linha = self._linha_venda(item["pedido_id"])
            if linha:
                break
            self.esperar(1000)
        else:
            raise RuntimeError(f"pedido {item['pedido_num']} não apareceu na lista de vendas")
        if linha["numero"].lstrip("0") != str(item["pedido_num"]).lstrip("0"):
            raise RuntimeError(f"linha {item['pedido_id']} tem número {linha['numero']}, esperado {item['pedido_num']}")
        if linha["loja"] != str(item["loja"]):
            raise RuntimeError(f"pedido {item['pedido_num']} é da loja {linha['loja']}, esperado {item['loja']}")
        return linha

    @staticmethod
    def _ja_enviado(linha: dict) -> bool:
        return linha.get("enviado") not in (None, "", 0, "0", False)

    def enviar_dados_fiscais(self, item: dict) -> str:
        """Envia os dados da NF-e do pedido para a loja virtual. Devolve 'enviado' ou 'ja_enviado'."""
        if not self.logado():
            self.garantir_login()
        linha = self._buscar_venda(item)
        if not linha["nota"]:
            raise RuntimeError(f"pedido {item['pedido_num']} sem nota no painel")
        if self._ja_enviado(linha):
            return "ja_enviado"
        p = self._pagina()
        pid = str(item["pedido_id"])
        cb = p.locator(f"#marcado{pid}")
        try:
            cb.check(force=True, timeout=5000)
        except Exception:
            cb.locator("xpath=..").click(timeout=5000)
        self.esperar(500)
        sel = [str(x) for x in (p.evaluate("() => datatable.getSelectedsIds()") or [])]
        if sel != [pid]:
            raise RuntimeError(f"seleção inesperada na lista: {sel}")
        p.click("#enviarDadosLojaVirtual")
        lista = p.locator("#listaLojasAtivasGeneral")
        lista.wait_for(state="visible", timeout=30000)
        opcao = p.locator(f'#listaLojasAtivasGeneral option[idloja="{item["loja"]}"]')
        opcao.wait_for(state="attached", timeout=30000)
        lista.select_option(opcao.get_attribute("value"))
        nfe_sim = p.locator("#sp_enviar_nfe_loja_virtual_true")
        nfe_sim.wait_for(state="visible", timeout=15000)
        nfe_sim.check(force=True)
        status = p.locator("#enviar_status_loja_virtual")
        if status.is_visible():
            status.select_option("false")
        if not p.evaluate("() => document.getElementById('sp_enviar_nfe_loja_virtual_true').checked"):
            raise RuntimeError("opção 'Enviar Dados NFe = Sim' não ficou marcada")
        dlg = p.locator(".ui-dialog:visible").filter(has=lista)
        dlg.get_by_role("button", name=re.compile(r"^\s*Enviar\s*$")).click(timeout=10000)
        # o Bling mostra "Enviando dados..." e depois o retorno; guarda o texto para o log
        self.esperar(5000)
        textos = []
        for _ in range(18):
            textos = [t.strip() for t in p.locator(".ui-dialog:visible, .toast:visible").all_inner_texts() if t.strip()]
            if not any("Enviando" in t or "Aguarde" in t for t in textos):
                break
            self.esperar(5000)
        _log(f"{self.empresa}: retorno do envio pedido {item['pedido_num']}: {' | '.join(textos)[:300]}")
        for nome in ("Ok", "OK", "Fechar"):
            try:
                p.locator(".ui-dialog:visible").get_by_role("button", name=nome, exact=True).first.click(timeout=2000)
            except Exception:
                pass
        linha = self._buscar_venda(item)
        if self._ja_enviado(linha):
            return "enviado"
        raise RuntimeError("painel não marcou o envio; retorno: " + " | ".join(textos)[:250])


def processar_dados_fiscais(sessoes: dict[str, "Sessao"]) -> None:
    r = _api("GET", "/nf/dados-fiscais/fila", params={"status": "pendente"})
    r.raise_for_status()
    for it in r.json().get("itens", []):
        chave, s = it["chave"], sessoes.get(it["empresa"])
        if not s:
            continue
        p = _api("POST", f"/nf/dados-fiscais/pegar/{chave}")
        if p.status_code != 200:
            _log(f"{chave}: servidor não liberou dados fiscais ({p.status_code} {p.text[:150]})")
            continue
        item, corpo = p.json(), None
        try:
            st = s.enviar_dados_fiscais(item)
            corpo = {"status": st}
            _log(f"{chave}: dados fiscais pedido {item['pedido_num']} NF {item['nf_numero']} → {st}")
        except Exception as exc:
            corpo = {"status": "erro", "erro": str(exc)[:300]}
            _log(f"{chave}: ERRO dados fiscais {corpo['erro']}")
        res = _api("POST", f"/nf/dados-fiscais/resultado/{chave}", json=corpo)
        _log(f"{chave}: resultado servidor {res.status_code} {res.text[:200]}")


def processar_fila(sessoes: dict[str, Sessao]) -> None:
    r = _api("GET", "/nf/cancelar/fila", params={"status": "aprovado"})
    r.raise_for_status()
    for it in r.json().get("itens", []):
        chave, s = it["chave"], sessoes.get(it["empresa"])
        if not s:
            continue  # outra empresa: tratada por outro processo do robô
        p = _api("POST", f"/nf/cancelar/pegar/{chave}")
        if p.status_code != 200:
            _log(f"{chave}: servidor não liberou ({p.status_code} {p.text[:150]})")
            continue
        dados, erro = p.json(), None
        try:
            s.cancelar(dados, dados["justificativa"])
            _log(f"{chave}: NF {dados['nf_numero']} cancelada no painel")
        except Exception as exc:
            erro = str(exc)[:300]
            _log(f"{chave}: ERRO {erro}")
        s.esperar(5000)  # Bling atualizar antes da conferência via API
        res = _api("POST", f"/nf/cancelar/resultado/{chave}", json={"ok": erro is None, "erro": erro})
        _log(f"{chave}: resultado servidor {res.status_code} {res.text[:200]}")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--empresas", default="shinsei,akg")
    ap.add_argument("--ensaio", help="empresa:nf_id:nf_numero — abre e fecha o diálogo sem cancelar")
    a = ap.parse_args()
    _api_key()
    empresas = [e.strip() for e in a.empresas.split(",") if e.strip() in ("shinsei", "akg")]
    with sync_playwright() as pw:
        sessoes = {e: Sessao(pw, e) for e in empresas}
        for s in sessoes.values():
            s.garantir_login()
        if a.ensaio:
            emp, nf_id, numero = a.ensaio.split(":")
            try:
                sessoes[emp].ensaio(int(nf_id), numero)
            except Exception as exc:
                _log(f"ENSAIO FALHOU {emp}: {exc}")
        _log(f"robô ativo ({', '.join(empresas)}) — consulta a fila a cada {INTERVALO}s")
        principal = next(iter(sessoes.values()))
        while True:
            try:
                processar_fila(sessoes)
            except Exception as exc:
                _log(f"erro na passada: {exc}")
            try:
                processar_dados_fiscais(sessoes)
            except Exception as exc:
                _log(f"erro na passada (dados fiscais): {exc}")
            for s in sessoes.values():
                try:
                    s.keepalive()
                except Exception as exc:
                    _log(f"{s.empresa}: keepalive falhou: {exc}")
            principal.esperar(INTERVALO * 1000)


if __name__ == "__main__":
    main()
