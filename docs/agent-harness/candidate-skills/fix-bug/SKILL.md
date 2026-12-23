---
name: fix-bug
description: Fix a defect in src/ so that every place with the same fault is fixed. Use for a bug report, an incident, a failing or flaky test, or a wrong value, before the first edit.
---

Most wrong fixes in this repository repaired the reported place and left the same fault in its siblings.
Do the steps in order. No edit to `src/` before step 3.

1. **Name the broken rule.** One sentence: what must always hold, not what was seen. "Every path that ends an
   order releases its pending slot", not "slot leaks after a timeout". If you cannot write it, keep reading.
   `docs/feature-map.md` has the entry and tests of each stage.

2. **List every place the rule touches.** Search, do not recall. Three lists, each from a command you ran:
   - callers of the function, and of any helper you will change;
   - writers of the state involved, tests' fakes included;
   - exits of the path: return, raise, except, timeout, cancel, HALT, restart, replay.
   Add the twins from `docs/feature-map.md` (other broker, compiled copy, gateway path, WAL).
   Write it as a table: place, does the rule hold there, how you know.

3. **Show it failing.** One test per broken row, run before the fix, output kept. For the order path,
   `make replay` shows an order from creation to its end. A test that passes before the fix proves nothing.

4. **Fix it where the rule belongs.** If several rows are broken, prefer one owner they all go through over the
   same patch in each. Risk and order code rejects when it does not know.

5. **Check the table again.** Every row holds, or says why it is left. Run the new tests, `make test-changed`,
   and `make diff`; a line in the diff that no row explains should go.

Finish with: the rule, the table, the failing output before, the passing output after, and what you did not check.
