[![make.fun · u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2/mohamad824/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2-v2/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2/mohamad824/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2-v2/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2)

# Deep-Reserve Trend Rider

A deterministic paper-trading bot for the pump.fun bonding-curve replay
(agent-fun/replay/v2), written in pure Python 3 standard library.

Instead of chasing the first green candles, this bot waits for proof: a
deep real-SOL reserve, a broad base of distinct buyers over a long
look-back window, a reserve that is still growing, and a price well
above where the coin started. The entry trigger is a modest pullback
from the peak while buy flow still dominates, so it buys dips inside
established uptrends rather than the top tick of a one-wallet spike.

Positions are larger and held longer than a scalp, because the fee
stack punishes small, frequent trades. Exits combine a wide
take-profit, a trailing stop that arms only after a real gain, a firm
stop-loss, a long time stop, and a dead-flow exit. A pacing controller
relaxes selectivity and shrinks size if completed round trips fall
behind the pace needed for the distinct-coin guardrail. Buys stop
thirty minutes before the window ends; everything is sold in the final
fifteen minutes. Rejected orders trigger a per-coin cooldown.

Run it by feeding newline-delimited JSON on stdin; it answers each
batch with one reply line echoing the batch sequence number.
