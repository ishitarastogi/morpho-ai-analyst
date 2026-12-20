"""Answer common typed questions with a preset, without calling the AI.

Only clear questions are matched: a known token/collateral/chain name plus a clear intent ("earn", "borrow
against", "avoid"...). Anything with numbers, comparisons, history or extra filters goes to the AI instead,
because a preset would silently ignore that part of the question.
"""
import re

import engine as E

CHAIN_ALIASES = {
    "ethereum": "Ethereum", "mainnet": "Ethereum", "eth mainnet": "Ethereum",
    "base": "Base", "arbitrum": "Arbitrum One", "arb": "Arbitrum One",
    "optimism": "OP Mainnet", "op mainnet": "OP Mainnet", "polygon": "Polygon", "monad": "Monad",
    "katana": "Katana", "unichain": "Unichain", "hyperevm": "HyperEVM", "hyperliquid": "HyperEVM",
    "robinhood": "Robinhood Chain", "robinhood chain": "Robinhood Chain", "x layer": "X Layer", "xlayer": "X Layer",
    "arc": "Arc", "tempo": "Tempo Mainnet", "stable chain": "Stable",
}
# Anything here means the question asks for more than a preset gives: let the AI handle it.
TOO_SPECIFIC = re.compile(
    r"\d|\b(above|below|over|under|between|more than|less than|at least|history|historical|trend|week|month|year|"
    r"yesterday|today's change|average|avg|median|vs|versus|compare|comparison|per chain|each chain|by chain|ratio|"
    r"lltv|oracle|curator|timelock|cap|fee|loss|losses|pending|allocation|allocat|liquidat|bad debt|exclude|except|"
    r"without|only|not|excluding|ignore|ignoring|and|or)\b", re.I)


def _find(question, names):
    """Known names that appear in the question as whole words, longest first (so 'USDC.e' beats 'USDC')."""
    found = []
    for n in sorted(set(map(str, names)), key=len, reverse=True):
        if len(n) < 2:
            continue
        if re.search(r"(?<![\w.\-])" + re.escape(n) + r"(?![\w\-])", question, re.I):
            if not any(n.lower() in f.lower() for f in found):
                found.append(n)
    return found


def _chain(question):
    """Chains asked for ("on Base"). Returns every chain named, so 'Base and Arbitrum' gives two and is refused."""
    q = question.lower()
    hits = {c for a, c in CHAIN_ALIASES.items() if re.search(r"\b(on|in|at)\s+" + re.escape(a) + r"\b", q)}
    hits |= {c for a, c in CHAIN_ALIASES.items() if a not in ("base", "arc", "stable chain") and re.search(r"\b" + re.escape(a) + r"\b", q)}
    return sorted(hits)


def match(question, opts=None):
    """Return (preset_name, kwargs) or None."""
    q = " ".join(question.lower().split())
    if TOO_SPECIFIC.search(q):
        return None
    o = opts or E.options()
    loans = _find(q, o["loan"])
    colls = _find(q, o["collateral"])
    vault_assets = _find(q, o["vault_asset"])
    chains = _chain(q)
    if len(chains) > 1:
        return None
    chain = chains[0] if chains else None
    has = lambda *w: any(re.search(r"\b" + x + r"\b", q) for x in w)

    # whole-market lists (no token or chain filter allowed: the preset can't filter)
    if not loans and not colls and not chain:
        if has("avoid", "stay away", "dangerous", "red flags?"):
            return "avoid", {}
        if has("spike", "spikes", "spiking", "jumped"):
            return "rate_spikes", {}
        if has("full", "stuck") and has("market", "markets"):
            return "full_now", {}
        if has("new") and has("market", "markets"):
            return "new_markets", {}
        if has("biggest", "largest", "top") and has("vault", "vaults", "curators?"):
            return "biggest_vaults", {}
        if has("biggest", "largest") and has("market", "markets"):
            return "biggest_markets", {}
        if has("which chain", "what chain") and has("most", "biggest", "largest"):
            return "by_chain", {}
        return None

    # vaults
    if has("vault", "vaults"):
        if chain or len(vault_assets) != 1:
            return None
        if has("best", "highest", "top", "most", "earn", "yield"):
            return "best_vault", {"vault_asset": vault_assets[0]}
        return None

    # borrowing: "<loan> ... against/with/using <collateral>"
    if has("borrow", "borrowing", "leverage"):
        if chain:
            return None
        m = re.search(r"\b(against|with|using|backed by|on top of)\b", q)
        if m:
            loan_b = _find(q[:m.start()], o["loan"])
            coll_a = _find(q[m.end():], o["collateral"])
            if len(coll_a) != 1 or len(loan_b) > 1:
                return None
            if loan_b and has("cheap", "cheapest", "cheaper", "lowest", "best"):
                return "cheapest_borrow", {"loan": loan_b[0], "collateral": coll_a[0]}
            if not loan_b and has("what", "which", "can i", "where"):
                return "borrow_against", {"collateral": coll_a[0]}
            return None
        if len(loans) == 1 and has("cheap", "cheapest", "lowest"):
            return "cheapest_borrow", {"loan": loans[0]}
        return None

    # lending (a collateral filter isn't something the lending presets take)
    if has("collateral", "against", "backed"):
        return None
    if len(loans) != 1 or colls and [c for c in colls if c.lower() != loans[0].lower()]:
        return None
    loan = loans[0]
    if has("safe", "safest", "safer", "low risk", "lowest risk"):
        return (None if chain else ("safest", {"loan": loan}))
    if has("earn", "best", "highest", "most", "top", "yield", "apy", "rate", "rates", "lend", "lending", "supply", "deposit"):
        return ("best_rate_chain", {"loan": loan, "chain": chain}) if chain else ("best_rate", {"loan": loan})
    return None


def quick_answer(question):
    """A preset answer for a clear question, or None to use the AI."""
    try:
        hit = match(question)
    except Exception:
        return None
    if not hit:
        return None
    name, kw = hit
    try:
        ans = E.run_preset(name, **kw)
    except E.Budget as e:
        return E.cant(str(e))
    ans.source = "preset"
    return ans
