import sys; import os; sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import router
o = router.E.options()
cases = {
 "Where can I earn the most on USDC?": ("best_rate", {"loan": "USDC"}),
 "where can i earn the most on usdc on base": ("best_rate_chain", {"loan": "USDC", "chain": "Base"}),
 "best USDT rate on Arbitrum": ("best_rate_chain", {"loan": "USDT", "chain": "Arbitrum One"}),
 "highest yield for PYUSD": ("best_rate", {"loan": "PYUSD"}),
 "Which USDC markets are safest?": ("safest", {"loan": "USDC"}),
 "safest place to lend usdt": ("safest", {"loan": "USDT"}),
 "Which markets should I avoid right now?": ("avoid", {}),
 "any rate spikes?": ("rate_spikes", {}),
 "which markets are full": ("full_now", {}),
 "new markets": ("new_markets", {}),
 "biggest markets": ("biggest_markets", {}),
 "Which chain has the most lending?": ("by_chain", {}),
 "biggest vaults": ("biggest_vaults", {}),
 "Best USDT vault?": ("best_vault", {"vault_asset": "USDT"}),
 "highest yield usdc vault": ("best_vault", {"vault_asset": "USDC"}),
 "Cheapest place to borrow USDC against WETH?": ("cheapest_borrow", {"loan": "USDC", "collateral": "WETH"}),
 "cheapest way to borrow usdc with cbbtc": ("cheapest_borrow", {"loan": "USDC", "collateral": "cbBTC"}),
 "What can I borrow against cbBTC?": ("borrow_against", {"collateral": "cbBTC"}),
 "where can i borrow against wstETH": ("borrow_against", {"collateral": "wstETH"}),
 "cheapest USDC borrow": ("cheapest_borrow", {"loan": "USDC"}),
 # must go to the AI
 "Which markets are above 92% utilization with over $1M supplied?": None,
 "Which chain pays the most on stablecoins on average?": None,
 "how much is borrowed against BTC vs ETH collateral": None,
 "Which vaults lend into the cbBTC/USDC market on Base?": None,
 "Is Steakhouse Prime USDC safe?": None,
 "What's my position in Morpho?": None,
 "What will USDC rates be next week?": None,
 "best usdc rate with lltv under 90": None,
 "biggest markets on Base": None,
 "rate spikes on ethereum": None,
 "best USDC rate on Base and Arbitrum": None,
 "Which vaults have had losses?": None,
 "Which curators manage the most money?": None,
 "usdc rate history": None,
 "best usdc rate excluding PT collateral": None,
 "Lending on Arbitrum?": None,
 "tell me about morpho": None,
 "where to earn on USDC and USDT": None,
 "best usdc or usdt rate": None,
 "best usdc rate on mainnet": ("best_rate_chain", {"loan": "USDC", "chain": "Ethereum"}),
 "best usdc rate arbitrum": ("best_rate_chain", {"loan": "USDC", "chain": "Arbitrum One"}),
 "best rate for usdc ethereum vs base": None,
 "what's the base rate for USDC": ("best_rate", {"loan": "USDC"}),
 "where to lend WETH": ("best_rate", {"loan": "WETH"}),
 "cheapest to borrow USDC against WETH on Base": None,
 "safest usdc on base": None,
}
bad = 0
for q, want in cases.items():
    got = router.match(q, o)
    ok = got == want
    bad += not ok
    print(("PASS " if ok else "FAIL ") + q + ("" if ok else f"   got {got}, want {want}"))
print(f"{len(cases)-bad}/{len(cases)} passed")
