# ToleranceOracle

A GenLayer Intelligent Contract for **numeric web feeds that validators agree on within a tolerance**.

Anyone can create a feed that reads one number from a public web page: a price, an exchange rate, a reservoir level, a population figure, a score. Anyone can trigger an update. Other contracts and apps read the latest value, or any past round, from the contract.

Live on GenLayer Studio: [`0x6Cb429987e39b3C84b6965c07caecbd033f95018`](https://explorer-studio.genlayer.com/address/0x6Cb429987e39b3C84b6965c07caecbd033f95018). Two feeds read the height of Mount Everest from Wikipedia, one in `regex` mode and one in `llm` mode. All transactions (deploy, two `create_feed`, three `update`) reached `MAJORITY_AGREE`; both feeds store `8848.86` with baseline `8850`.

## The problem it solves

Reading numbers from the web is the most common thing people try to do with GenLayer, and the hardest to get right:

* **Strict equality breaks.** Two honest validators that render the same page a few seconds apart often see slightly different numbers, such as a price that ticked or a counter that moved. Requiring identical outputs makes honest updates fail.
* **"Ask an LLM if they're similar" is weak.** It is slow, non-deterministic and can be argued with.
* **One observation can be wrong.** A broken render, a maintenance page or a malicious leader can push a feed to a nonsense value in one transaction.

ToleranceOracle handles all three in one primitive.

## How consensus is used

`update(feed_id)` runs one non-deterministic block through `gl.vm.run_nondet_unsafe` with a custom validator:

1. **Leader**: renders the page (`gl.nondet.web.render`, text mode) and extracts the number. It returns `{"ok": bool, "value": "<int scaled by 1e8>"}`.
2. **Each validator** renders the page itself, extracts its own value, and accepts the leader's result only if:
   * the result has exactly the expected shape (`ok` is a bool, `value` is a string), and
   * both sides agree on found or not found, and
   * when found, `|leader - mine| * 10000 <= tolerance_bps * max(|leader|, |mine|)`, and
   * **both values lead to the same state transition.** The validator runs `decide()` on the leader's value and on its own, against the same pre-update state (baseline, parked value), and requires the same result: `accepted`, `jump_pending` or `jump_confirmed`.
   * **a parked value matches exactly.** When the transition is `jump_pending`, the leader's value becomes the baseline that the next update is confirmed against, so it is state, not a reading: the validator must have observed exactly the same value. Tolerance does not apply there. If the values differ the round fails and the jump is simply observed again by a later update.

Why the last rule matters: tolerance alone does not bind the outcome. With the last value at 100, tolerance 100 bps and jump limit 1000 bps, a validator reading 111 (+9.9 %, accepted) would also accept a leader reporting 112 (within 1 % of 111), yet 112 is +10.7 % and would be parked. Binding the decision makes such a round fail consensus instead of letting the leader choose between "accept" and "park". The same applies to confirming versus replacing a parked jump.

Binding the decision is still not enough for parking. With the last value at 100, 1 % tolerance and a 10 % jump limit, a validator reading 120 would accept a leader parking either 120 or 121 (same decision, within 1 %). The next update reads 122: against a parked 121 it confirms (122 is within 1 %) and becomes the feed value; against a parked 120 it does not (1.67 %) and stays pending. The leader would be choosing the future. Requiring the exact parked value removes that choice. The contract applies the agreed leader value with the same `decide()` function, so what validators checked is exactly what is written.

Accepted values had the same gap one step later. With 1 % tolerance and a 10 % jump limit, validators reading 100 accept 100 or 101. If the next jump were measured from that published value, a unanimous 112 would be parked after 100 and published after 101. So the jump guard measures from a separate `baseline`: the reading rounded to a grid step (1, 2 or 5 times a power of ten, at most twice the tolerance). A validator agrees only if its own reading gives **exactly the same baseline**. In the example 101 is refused, because its baseline is 102, not 100. The cost is liveness, not safety: two honest readings on different sides of a grid line fail the round, and the update is tried again.

The comparison is plain integer arithmetic. It is deterministic for each validator and cannot be talked around. A forged leader value, a leader that claims "not found" when the number is on the page, or a leader error all lead to disagreement and rotation.

### Two extraction modes, one rule

| Mode | Extraction | When to use |
|---|---|---|
| `regex` | First capture group of a pattern over the rendered text. **No LLM at all.** | Pages with stable wording, e.g. `Level:\s*([\d.,]+)\s*%` |
| `llm` | `gl.nondet.exec_prompt` with a JSON answer. The page is passed JSON-encoded as untrusted data, so it cannot close the data block or pose as instructions. | Pages whose layout moves around |

Both modes return the same observation shape and go through the same tolerance check, so an LLM never decides consensus on its own: validators still have to land within the numeric tolerance.

Numbers are parsed with `Decimal` into fixed-point integers (8 decimals). Currency signs, `%`, the Unicode minus and thousands separators that group digits in threes are handled. Other notations (`0,85`, `1.234,56`, `1.5e10`) count as "not found" instead of being read as a number that is wrong by orders of magnitude. Values are stored and returned as strings so they survive JSON calldata without precision loss.

## Jump guard (state design)

A move larger than `max_jump_bps` from the feed's baseline is **not** accepted on one observation:

```
accepted value 72  --update sees 35-->  pending_value = 35, value stays 72   ("jump_pending")
                   --update sees 35.1-> value = 35.1, round + 1              ("jump_confirmed")
                   --update sees 200--> pending_value = 200 (replaces 35)    ("jump_pending")
```

A large move needs two independent consensus rounds that agree with each other, at least `min_interval_s` apart: the rate limit counts from the last parked jump as well as from the last accepted round, so a second transaction sent right behind the first cannot confirm the same bad render. For a feed with a jump guard, set `min_interval_s` above 0. Changing a feed's source clears any pending jump, because the evidence came from the old source.

## Contract API

| Method | Kind | Description |
|---|---|---|
| `create_feed(feed_id, url, description, mode, pattern, tolerance_bps, max_jump_bps, min_interval_s)` | write | Anyone. The caller becomes the feed owner. Parameters are validated: https only, the regex must compile and have exactly one group, `1 <= tolerance_bps <= 1000`, `max_jump_bps >= tolerance_bps`. |
| `update_params(...)` | write | Feed owner only. Clears a pending jump. |
| `update(feed_id)` | write | Anyone, at most once per `min_interval_s` (counted from the last accepted round or parked jump). Returns `accepted`, `jump_pending` or `jump_confirmed`. Reverts if the metric is not on the page. |
| `get_value(feed_id)` | view | `value`, `decimals`, `round`, `updated_at`, `pending_value` |
| `get_feed(feed_id)` | view | Full configuration and state |
| `get_round(feed_id, n)` | view | `{value, at}` for any accepted round |

Example: a 0.5 % tolerance, a 10 % jump guard and at most one update per 10 minutes:

```python
create_feed("reservoir", "https://example.org/reservoir", "reservoir level in percent",
            "regex", r"Level:\s*([\d.,]+)\s*%", 50, 1000, 600)
```

## Tests

44 tests: 34 run the contract in [gltest](https://pypi.org/project/genlayer-test/) direct mode, and 10 cover the pure parsing, tolerance and decision rules.

```bash
python -m venv .venv && .venv/bin/pip install -r requirements.txt   # Windows: .venv\Scripts\pip
.venv/bin/python -m pytest tests/ -v
```

The contract tests cover:
* parameter validation (8 rejection cases), duplicate feeds, unknown feeds
* first update, rate limiting, metric missing
* small move accepted, large move parked then confirmed, an unconfirmed jump replaced by a new one, a jump that cannot be confirmed before the interval has passed
* **consensus**: the validator accepts within tolerance, rejects outside tolerance, rejects forged leader values, extra fields, a false "not found" and leader errors, and rejects a leader whose value is within tolerance but on the other side of the jump limit or of the confirm/replace line, or that parks a value other than the one the validator observed (the 120 / 121 / 122 case above), while tolerance still applies to accepted values (`vm.run_validator`)
* **baseline**: a leader reading within tolerance but with another baseline is rejected, and the next jump check starts from the agreed baseline, not from the published value
* LLM mode, found and not found
* owner-only parameter changes, and a pending jump cleared by a source change

`tests/conftest.py` contains small shims so that genlayer-test 0.30 runs the SDK runner this contract pins (`py-genlayer:1jb45…`, the one Studio uses today), including on Windows. They are test-only and do not affect the contract.

## Design notes and limits

* Feeds are public infrastructure. Anyone can pay for an update, and the rate limit protects the feed from spam.
* Validators may read a slightly different value than the published one (within the tolerance), but never a different baseline (`baseline` in `get_feed`).
* `tolerance_bps` should be several times larger than the source's normal movement between two renders, and smaller than a meaningful change. For slow pages (statistics, levels), 10–50 bps is a good range. For live prices, 50–200 bps.
* The jump guard trades latency for safety. A real crash needs a second update to show up. Consumers that need the raw latest observation can read `pending_value`.
* `min_interval_s` uses the transaction's datetime from `gl.message_raw`.

## License

MIT
