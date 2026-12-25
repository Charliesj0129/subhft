# Reference version of the core calculations

Part of the [agent harness design](../README.md), which explains the marks (Fact, Earlier analysis, Talk, Inference, Proposal).

- An independent reference implementation of the core calculations is kept, positions and PnL first.
- **Correct PnL follows the broker statement's method** (owner): realized PnL is matched first in, first out, and night-session trades count to the next trading day. A Friday night session is read as counting to the next trading day after the weekend; to be confirmed on a statement.
- Rules:
  - Input is raw facts only: fills, quotes and contract specifications from an independent source. Missing data is an error, never a default.
  - The unit is account plus contract, because the statement knows accounts, not strategies; platform PnL per strategy is summed to account level before comparing.
  - The trading calendar comes from an independent source; a failed lookup is an error.
  - It compares after every fill. On a difference nobody is presumed right: approved examples or the broker account decide, and an agent may not adapt the reference to the platform.
  - It is written by another vendor's model that does not see the platform code, and is small enough to be read whole.
  - Its own exam: the 2026-12-22 error put back must be caught, and the correct version must raise no alarm. During replay, platform components are swapped in one at a time, then all together.
- **Two comparison layers,** so that a difference of method is never reported as an error:
  - independent of method, after every fill: quantity, total PnL at the same price, fees and tax. A mismatch here is always a real error.
  - dependent on method, separately: FIFO realized PnL against the statement only; the platform's average-cost numbers against the reference's own average-cost computation.
- At day end, open positions are valued at the exchange settlement price, from an independent source (to be confirmed on a statement).
- **Statement calibration:** the statement calibrates the reference every day, and the reference checks the platform before merge. When reference and statement disagree, every verdict since the last match returns to unverified.
- **Account data never reaches an agent.** The comparison runs as a program outside every agent workspace; agents see only match or mismatch and its type.
