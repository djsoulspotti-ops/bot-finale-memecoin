"""Test della simulazione realistica (BOT_MODE=paper): nessuna chiamata di rete,
le quote di Jupiter sono finte."""
import asyncio
import os
import sys
from pathlib import Path

import pytest

os.environ["BOT_MODE"] = "paper"
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from config import CONFIG  # noqa: E402
from executor import LAMPORTS_PER_SOL, SOL_MINT, JupiterExecutor  # noqa: E402

MINT = "TokenFinto1111111111111111111111111111111111"


@pytest.fixture(autouse=True)
def in_tmp(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)                      # i file jsonl finiscono qui
    p = CONFIG.paper
    old = (p.latenza_s, p.prob_fallimento, p.costo_extra_bps, CONFIG.risk.usa_jito)
    p.latenza_s, p.prob_fallimento, p.costo_extra_bps = 0.0, 0.0, 100
    CONFIG.risk.usa_jito = True
    yield
    p.latenza_s, p.prob_fallimento, p.costo_extra_bps, CONFIG.risk.usa_jito = old


def _quote(inp, out, amount_in, amount_out, soglia=None):
    return {"inputMint": inp, "outputMint": out, "inAmount": str(amount_in),
            "outAmount": str(amount_out),
            "otherAmountThreshold": str(soglia if soglia is not None else int(amount_out * 0.97))}


def _executor(quotes):
    """Executor paper con quote() finta: restituisce le quote nell'ordine dato."""
    ex = JupiterExecutor(session=None)
    seq = list(quotes)

    async def finta(inp, out, amount):
        return seq.pop(0) if seq else None
    ex.quote = finta
    return ex


def _run(coro):
    return asyncio.run(coro)


def test_paper_non_carica_wallet():
    ex = JupiterExecutor(session=None)
    assert ex.paper_mode and ex.keypair is None


def test_acquisto_applica_costo_extra_fee_e_affitto():
    lam = int(0.1 * LAMPORTS_PER_SOL)
    q = _quote(SOL_MINT, MINT, lam, 1_000_000)
    ex = _executor([q, q])                            # quote iniziale + nuova quote
    res = _run(ex.compra(MINT, 0.1))
    assert res.ok and res.simulato
    assert res.output_amount == pytest.approx(1_000_000 * 0.99)          # −100 bps
    fee = (CONFIG.paper.fee_base_lamports + CONFIG.api.jito_tip_lamports) / LAMPORTS_PER_SOL
    assert res.costo_sol == pytest.approx(fee + CONFIG.paper.rent_ata_sol)
    # secondo acquisto dello stesso token: l'affitto non si ripaga
    ex2_q = _quote(SOL_MINT, MINT, lam, 1_000_000)
    ex._ata_pagati.add(MINT)
    async def finta(inp, out, amount):
        return ex2_q
    ex.quote = finta
    res2 = _run(ex.compra(MINT, 0.1))
    assert res2.costo_sol == pytest.approx(fee)


def test_slippage_oltre_soglia_fa_fallire():
    q0 = _quote(SOL_MINT, MINT, 10**8, 1_000_000, soglia=970_000)
    q1 = _quote(SOL_MINT, MINT, 10**8, 970_000)       # −3% + 1% di costo extra < soglia
    res = _run(_executor([q0, q1]).compra(MINT, 0.1))
    assert not res.ok and "slippage" in res.errore
    assert res.costo_sol == 0.0                        # Jito: bundle non incluso, nessuna fee


def test_fallimento_senza_jito_paga_la_fee():
    CONFIG.risk.usa_jito = False
    q0 = _quote(SOL_MINT, MINT, 10**8, 1_000_000, soglia=990_000)
    q1 = _quote(SOL_MINT, MINT, 10**8, 900_000)
    res = _run(_executor([q0, q1]).compra(MINT, 0.1))
    attesa = (CONFIG.paper.fee_base_lamports
              + CONFIG.risk.priority_fee_microlamports * CONFIG.paper.compute_units_stimate // 1_000_000)
    assert not res.ok and res.costo_sol == pytest.approx(attesa / LAMPORTS_PER_SOL)


def test_rotta_sparita_e_fallimento_casuale():
    q0 = _quote(SOL_MINT, MINT, 10**8, 1_000_000)
    res = _run(_executor([q0]).compra(MINT, 0.1))      # la nuova quote non arriva
    assert not res.ok and "rotta" in res.errore
    CONFIG.paper.prob_fallimento = 1.0
    res = _run(_executor([q0, q0]).compra(MINT, 0.1))
    assert not res.ok and "casuale" in res.errore


def test_vendita_restituisce_lordo_e_fee_separate():
    q = _quote(MINT, SOL_MINT, 1_000_000, int(0.2 * LAMPORTS_PER_SOL))
    res = _run(_executor([q, q]).vendi(MINT, 1_000_000))
    assert res.ok and res.unita_vendute_raw == 1_000_000
    assert res.output_amount == pytest.approx(0.2 * LAMPORTS_PER_SOL * 0.99)
    fee = (CONFIG.paper.fee_base_lamports + CONFIG.api.jito_tip_lamports) / LAMPORTS_PER_SOL
    assert res.costo_sol == pytest.approx(fee)        # niente affitto in vendita


def test_registra_costo_scala_capitale(tmp_path):
    from risk_manager import RiskManager
    rm = RiskManager()
    cap = rm.capitale_eur
    rm.registra_costo_eur(0.5, "test")
    assert rm.capitale_eur == pytest.approx(cap - 0.5)
    assert rm.pnl_giornaliero_eur == pytest.approx(-0.5)
    assert (tmp_path / "costi_paper.jsonl").exists()


def test_prezzo_effettivo_ricava_i_decimali():
    from main import MemecoinBot

    class Finto:
        prezzo_sol_eur = 100.0

        async def _cambio_usd_eur(self):
            return 1.0
    f = Finto()
    # 1 SOL = 100 USD; ricevuti 1000 token con 6 decimali (1e9 raw) → 0,1 USD per token
    eff = _run(MemecoinBot._prezzo_effettivo_usd(f, 0.098, 1.0, 1_000_000_000))
    assert eff == pytest.approx(0.1)
    # scarto assurdo rispetto a DexScreener → resta il prezzo di DexScreener
    eff2 = _run(MemecoinBot._prezzo_effettivo_usd(f, 0.098, 1.0, 1_000_000_000 * 3 // 10))
    assert eff2 == pytest.approx(0.098)
