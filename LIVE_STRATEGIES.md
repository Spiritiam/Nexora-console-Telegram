# What the live signals really use (checked in trading_bot.py, 11 Dec 2026)

Read this BEFORE any strategy test or answer about strategies.

## Trending market (and any market whose mood is not reversing/choppy)
Scheduled and manual Forex/crypto signals, first one that fires wins (build_signal_response, zone gate tiers):
1. ML + 5-minute demand/supply zone + 50 EMA + 4-hour manipulation
2. 4-hour manipulation alone
3. ML + zone + 50 EMA + 1-hour manipulation
4. ML + zone + 50 EMA
5. ML + zone + 50 EMA + 30-minute manipulation
6. 3 EMA
7. ML alone
(Manual requests run the same strategies pair by pair.)

## Reversing market (mood_router.py, from 11 Dec 2026)
Own entries first: sell the bounce / buy the dip, failed breakout, pivot reversal. Then fallbacks:
3 EMA + ML agree (same direction) -> 3 EMA alone -> ML alone. Zone/manipulation tiers are not used here. Never skipped.

## Choppy market
First structure break first, then the same fallbacks.

## NOT LIVE (never use for tests unless asked)
- strategy_bank.py (8-strategy bank) and price_action_bank.py: only reachable if the zone gate returns nothing; the zone tiers always end in the 3 EMA, so they do not decide live signals.
- Everything in not_live/ (studies built on that bank).
Exception: mood_router.idea_pivot() borrows the 'pivotrev' idea from strategy_bank.
