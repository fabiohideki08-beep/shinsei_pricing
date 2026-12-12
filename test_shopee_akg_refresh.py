"""
Renovação automática do token Shopee AKG — sem rede e sem tokens reais.
Roda: python -m pytest -q test_shopee_akg_refresh.py
"""
import json
import time

import render_persistence
import token_autorefresh as ta
from services import shopee


def _token(tmp_path, exp_em_seg):
    p = tmp_path / "shopee_tokens_akg.json"
    p.write_text(json.dumps({"access_token": "A1", "refresh_token": "R1", "shop_id": 1893574647,
                             "expires_at": time.time() + exp_em_seg}), encoding="utf-8")
    return p


def test_expiry_e_persistencia_inicial(tmp_path, monkeypatch):
    monkeypatch.setattr(ta, "DATA_DIR", tmp_path)
    assert ta._checar_expiry_shopee_akg() == -1            # sem arquivo
    _token(tmp_path, 1800)
    assert 1700 < ta._checar_expiry_shopee_akg() <= 1800   # < LIMITE_SHOPEE → renova

    gravados = []
    monkeypatch.setattr(render_persistence, "save_shopee_tokens_akg",
                        lambda a, r, s, e: gravados.append((a, r, s)) or True)
    monkeypatch.delenv("SHOPEE_AKG_REFRESH_TOKEN", raising=False)
    ta._persistir_shopee_akg_se_preciso()
    assert gravados == [("A1", "R1", 1893574647)]
    ta._persistir_shopee_akg_se_preciso()                   # já persistido: não regrava
    assert len(gravados) == 1


def test_salvar_tokens_akg_persiste_no_render(tmp_path, monkeypatch):
    monkeypatch.setattr(shopee, "_TOKENS_PATH_AKG", tmp_path / "shopee_tokens_akg.json")
    monkeypatch.setattr(shopee, "_DATA_DIR", tmp_path)
    gravados = []
    monkeypatch.setattr(render_persistence, "save_shopee_tokens_akg",
                        lambda a, r, s, e: gravados.append((a, r, s, int(e))) or True)
    shopee._salvar_tokens({"access_token": "A2", "refresh_token": "R2", "shop_id": 1893574647,
                           "expires_at": 2000000000}, akg=True)
    assert gravados == [("A2", "R2", 1893574647, 2000000000)]
    assert json.loads((tmp_path / "shopee_tokens_akg.json").read_text())["refresh_token"] == "R2"


def test_renovar_akg_usa_conta_akg(monkeypatch):
    chamados = []

    class Fake:
        def __init__(self, akg=False):
            chamados.append(akg)

        def renovar_token(self):
            return {"success": True, "data": {"expires_at": time.time() + 14400}}

    monkeypatch.setattr(shopee, "ShopeeOAuthService", Fake)
    assert ta._renovar_shopee_akg() is True
    assert chamados == [True]
