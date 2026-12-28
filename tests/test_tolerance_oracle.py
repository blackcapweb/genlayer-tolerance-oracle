"""Direct-mode tests (gltest). Run: pytest tests/ -v"""

from pathlib import Path

import pytest

CONTRACT = str(Path(__file__).resolve().parent.parent / "contracts" / "tolerance_oracle.py")
URL = "https://example.org/reservoir"
PATTERN = r"Level:\s*([\d.,]+)\s*%"
T0 = "2026-12-10T12:00:00Z"
T1 = "2026-12-10T13:00:00Z"
T2 = "2026-12-10T14:00:00Z"
T3 = "2026-12-10T15:00:00Z"


def page(level: str) -> dict:
    return {"method": "GET", "status": 200, "body": f"<h1>City reservoir</h1> Level: {level} % today"}


@pytest.fixture
def oracle(direct_vm, direct_deploy):
    direct_vm.warp(T0)
    c = direct_deploy(CONTRACT)
    c.create_feed("reservoir", URL, "reservoir level in percent", "regex", PATTERN, 50, 1000, 600)
    return c


def set_page(vm, level):
    vm.clear_mocks()
    vm.mock_web(r"example\.org/reservoir", page(level))


# --------------------------------------------------------------- creation

def test_create_feed_and_read_empty(oracle):
    f = oracle.get_feed("reservoir")
    assert f["mode"] == "regex" and f["round"] == 0 and f["value"] == ""
    assert f["tolerance_bps"] == 50 and f["max_jump_bps"] == 1000


@pytest.mark.parametrize(
    "args, msg",
    [
        (("Bad ID", URL, "d", "regex", PATTERN, 50, 1000, 0), "feed_id"),
        (("x", "http://plain.org", "d", "regex", PATTERN, 50, 1000, 0), "https"),
        (("x", URL, "d", "magic", PATTERN, 50, 1000, 0), "mode"),
        (("x", URL, "d", "regex", r"no group", 50, 1000, 0), "capture group"),
        (("x", URL, "d", "regex", r"(", 50, 1000, 0), "compile"),
        (("x", URL, "d", "llm", PATTERN, 50, 1000, 0), "empty pattern"),
        (("x", URL, "d", "regex", PATTERN, 0, 1000, 0), "tolerance_bps"),
        (("x", URL, "d", "regex", PATTERN, 50, 10, 0), "max_jump_bps"),
    ],
)
def test_create_feed_rejects_bad_params(direct_vm, direct_deploy, args, msg):
    c = direct_deploy(CONTRACT)
    with direct_vm.expect_revert(msg):
        c.create_feed(*args)


def test_duplicate_feed_rejected(direct_vm, oracle):
    with direct_vm.expect_revert("already exists"):
        oracle.create_feed("reservoir", URL, "d", "regex", PATTERN, 50, 1000, 0)


# ----------------------------------------------------------------- update

def test_first_update_accepted(direct_vm, oracle):
    set_page(direct_vm, "71.25")
    assert oracle.update("reservoir") == "accepted"
    v = oracle.get_value("reservoir")
    assert v["value"] == str(7125 * 10**6) and v["round"] == 1 and v["decimals"] == 8
    assert oracle.get_round("reservoir", 1)["value"] == v["value"]


def test_rate_limit(direct_vm, oracle):
    set_page(direct_vm, "71.25")
    oracle.update("reservoir")
    with direct_vm.expect_revert("too soon"):
        oracle.update("reservoir")
    direct_vm.warp(T1)
    assert oracle.update("reservoir") == "accepted"


def test_jump_cannot_be_confirmed_before_the_interval(direct_vm, oracle):
    set_page(direct_vm, "70")
    oracle.update("reservoir")
    direct_vm.warp(T1)
    set_page(direct_vm, "35")          # bad render: parked
    assert oracle.update("reservoir") == "jump_pending"
    direct_vm.warp("2026-12-10T13:00:05Z")   # same bad render five seconds later
    with direct_vm.expect_revert("too soon"):
        oracle.update("reservoir")
    assert oracle.get_value("reservoir")["value"] == str(70 * 10**8)
    direct_vm.warp("2026-12-10T13:10:00Z")   # min_interval_s = 600 has passed
    assert oracle.update("reservoir") == "jump_confirmed"

def test_metric_missing_reverts(direct_vm, oracle):
    direct_vm.mock_web(r"example\.org/reservoir", {"method": "GET", "status": 200, "body": "maintenance"})
    with direct_vm.expect_revert("not found"):
        oracle.update("reservoir")


def test_small_move_accepted_large_move_parked_then_confirmed(direct_vm, oracle):
    set_page(direct_vm, "70")
    oracle.update("reservoir")

    direct_vm.warp(T1)
    set_page(direct_vm, "72")          # +2.9 %, below the 10 % jump guard
    assert oracle.update("reservoir") == "accepted"

    direct_vm.warp(T2)
    set_page(direct_vm, "35")          # -51 %: parked, value unchanged
    assert oracle.update("reservoir") == "jump_pending"
    v = oracle.get_value("reservoir")
    assert v["value"] == str(72 * 10**8) and v["pending_value"] == str(35 * 10**8)

    direct_vm.warp(T3)
    set_page(direct_vm, "35.1")        # independent confirmation within tolerance
    assert oracle.update("reservoir") == "jump_confirmed"
    v = oracle.get_value("reservoir")
    assert v["value"] == str(3510 * 10**6) and v["round"] == 3 and v["pending_value"] == ""


def test_unconfirmed_jump_is_replaced(direct_vm, oracle):
    set_page(direct_vm, "70")
    oracle.update("reservoir")
    direct_vm.warp(T1)
    set_page(direct_vm, "10")
    assert oracle.update("reservoir") == "jump_pending"
    direct_vm.warp(T2)
    set_page(direct_vm, "200")         # disagrees with the parked jump
    assert oracle.update("reservoir") == "jump_pending"
    assert oracle.get_value("reservoir")["pending_value"] == str(200 * 10**8)
    assert oracle.get_value("reservoir")["value"] == str(70 * 10**8)


# -------------------------------------------------------------- consensus

def test_validator_accepts_within_tolerance(direct_vm, oracle):
    set_page(direct_vm, "70.00")
    oracle.update("reservoir")
    set_page(direct_vm, "70.20")       # validator sees +0.29 %, tolerance 0.5 %, same baseline 70
    assert direct_vm.run_validator() is True
    set_page(direct_vm, "70.30")       # within tolerance, but its baseline would be 70.5
    assert direct_vm.run_validator() is False


def test_validator_rejects_outside_tolerance(direct_vm, oracle):
    set_page(direct_vm, "70.00")
    oracle.update("reservoir")
    set_page(direct_vm, "71.00")       # +1.4 %
    assert direct_vm.run_validator() is False


def test_validator_rejects_forged_leader_result(direct_vm, oracle):
    set_page(direct_vm, "70.00")
    oracle.update("reservoir")
    assert direct_vm.run_validator(leader_result={"ok": True, "value": str(99 * 10**8)}) is False
    assert direct_vm.run_validator(leader_result={"ok": True, "value": "7000000000", "x": 1}) is False
    assert direct_vm.run_validator(leader_result={"ok": False, "value": ""}) is False


def test_validator_rejects_leader_error(direct_vm, oracle):
    set_page(direct_vm, "70.00")
    oracle.update("reservoir")
    assert direct_vm.run_validator(leader_error=Exception("boom")) is False


# -------------------------------------------------------------- llm mode

def test_llm_mode(direct_vm, direct_deploy):
    direct_vm.warp(T0)
    c = direct_deploy(CONTRACT)
    c.create_feed("gen-holders", "https://example.org/stats", "number of GEN holders", "llm", "", 100, 2000, 0)
    direct_vm.mock_web(r"example\.org/stats", {"method": "GET", "status": 200, "body": "Holders: 12,345"})
    direct_vm.mock_llm(r"GEN holders", '{"found": true, "value": "12,345"}')
    assert c.update("gen-holders") == "accepted"
    assert c.get_value("gen-holders")["value"] == str(12345 * 10**8)


def test_llm_mode_not_found(direct_vm, direct_deploy):
    direct_vm.warp(T0)
    c = direct_deploy(CONTRACT)
    c.create_feed("gen-holders", "https://example.org/stats", "number of GEN holders", "llm", "", 100, 2000, 0)
    direct_vm.mock_web(r"example\.org/stats", {"method": "GET", "status": 200, "body": "nothing here"})
    direct_vm.mock_llm(r"GEN holders", '{"found": false, "value": ""}')
    with direct_vm.expect_revert("not found"):
        c.update("gen-holders")


# ------------------------------------------------------------------ admin

def test_only_owner_updates_params(direct_vm, oracle, direct_bob):
    direct_vm.sender = direct_bob
    with direct_vm.expect_revert("only the feed owner"):
        oracle.update_params("reservoir", URL, "d", "regex", PATTERN, 50, 1000, 600)


def test_param_change_clears_pending_jump(direct_vm, oracle):
    set_page(direct_vm, "70")
    oracle.update("reservoir")
    direct_vm.warp(T1)
    set_page(direct_vm, "10")
    oracle.update("reservoir")
    oracle.update_params("reservoir", URL, "level", "regex", PATTERN, 50, 1000, 600)
    assert oracle.get_value("reservoir")["pending_value"] == ""


def test_unknown_feed(direct_vm, oracle):
    with direct_vm.expect_revert("unknown feed"):
        oracle.get_value("nope")


# ------------------------------------------------ decision binding (review fix)

@pytest.fixture
def edge(direct_vm, direct_deploy):
    """last value 100, tolerance 100 bps (1 %), jump limit 1000 bps (10 %)."""
    direct_vm.warp(T0)
    c = direct_deploy(CONTRACT)
    c.create_feed("edge", URL, "level", "regex", PATTERN, 100, 1000, 0)
    set_page(direct_vm, "100")
    c.update("edge")
    return c


def test_validator_rejects_leader_on_other_side_of_jump_limit(direct_vm, edge):
    # Steward's case: validator reads 111 (accepted: +9.9 %), leader reports
    # 112 (+10.7 %: parked). The values are within 1 % of each other, but they
    # lead to different transitions, so the validator must disagree.
    set_page(direct_vm, "111")
    edge.update("edge")             # captures the validator against last = 100
    assert direct_vm.run_validator(leader_result={"ok": True, "value": str(112 * 10**8)}) is False
    assert direct_vm.run_validator(leader_result={"ok": True, "value": str(111 * 10**8)}) is True


def test_validator_rejects_leader_that_would_skip_the_jump_guard(direct_vm, edge):
    set_page(direct_vm, "112")      # validator would park
    edge.update("edge")
    assert direct_vm.run_validator(leader_result={"ok": True, "value": str(111 * 10**8)}) is False
    # Both would park, but a parked value must match exactly (it is the next baseline).
    assert direct_vm.run_validator(leader_result={"ok": True, "value": str(int(112.5 * 10**8))}) is False
    assert direct_vm.run_validator(leader_result={"ok": True, "value": str(112 * 10**8)}) is True


def test_validator_requires_exact_parked_value(direct_vm, edge):
    # Steward's case: last 100, 1 % tolerance, 10 % jump limit. The validator
    # reads 120; a leader parking 121 would make a later 122 confirm, while
    # parking 120 would leave 122 pending. Only the exact value is accepted.
    set_page(direct_vm, "120")
    assert edge.update("edge") == "jump_pending"
    assert direct_vm.run_validator(leader_result={"ok": True, "value": str(121 * 10**8)}) is False
    assert direct_vm.run_validator(leader_result={"ok": True, "value": str(120 * 10**8)}) is True
    assert edge.get_value("edge")["pending_value"] == str(120 * 10**8)
    set_page(direct_vm, "122")      # 122 is 1.67 % from the parked 120: not a confirmation
    assert edge.update("edge") == "jump_pending"
    assert edge.get_value("edge")["value"] == str(100 * 10**8)


def test_tolerance_still_applies_outside_parking(direct_vm, edge):
    set_page(direct_vm, "105")      # accepted (+5 %): tolerance applies as before
    edge.update("edge")
    assert direct_vm.run_validator(leader_result={"ok": True, "value": str(int(105.5 * 10**8))}) is True


def test_validator_binds_confirm_vs_replace(direct_vm, edge):
    set_page(direct_vm, "200")
    assert edge.update("edge") == "jump_pending"
    # Pending is 200. Validator reads 201.9 (within 1 % of 200: confirm);
    # leader 202.1 is within 1 % of the validator but more than 1 % from the
    # pending value (replace), so the transitions differ.
    set_page(direct_vm, "201.9")
    edge.update("edge")             # captured against pending = 200
    assert direct_vm.run_validator(leader_result={"ok": True, "value": str(int(202.1 * 10**8))}) is False
    assert direct_vm.run_validator(leader_result={"ok": True, "value": str(int(201.5 * 10**8))}) is True


def test_update_returns_decision_and_state_matches(direct_vm, edge):
    set_page(direct_vm, "111")
    assert edge.update("edge") == "accepted"
    set_page(direct_vm, "150")
    assert edge.update("edge") == "jump_pending"
    set_page(direct_vm, "150.5")
    assert edge.update("edge") == "jump_confirmed"
    v = edge.get_value("edge")
    assert v["value"] == str(int(150.5 * 10**8)) and v["pending_value"] == "" and v["round"] == 3


# The baseline of the next jump check is agreed exactly.

@pytest.fixture
def one_percent(direct_vm, direct_deploy):
    direct_vm.warp(T0)
    c = direct_deploy(CONTRACT)
    c.create_feed("f", URL, "reservoir level in percent", "regex", PATTERN, 100, 1000, 0)
    return c


def test_leader_cannot_shift_the_next_baseline(direct_vm, one_percent):
    set_page(direct_vm, "100")
    one_percent.update("f")
    # 101 is within the 1 % tolerance of 100, but 112 is a jump from 100 and not from 101.
    assert direct_vm.run_validator(leader_result={"ok": True, "value": str(101 * 10**8)}) is False
    assert direct_vm.run_validator(leader_result={"ok": True, "value": str(100 * 10**8)}) is True


def test_published_reading_does_not_decide_the_next_round(direct_vm, one_percent):
    set_page(direct_vm, "100.9")       # a reading validators at 100 accept
    one_percent.update("f")
    assert one_percent.get_feed("f")["baseline"] == str(100 * 10**8)
    direct_vm.warp(T1)
    set_page(direct_vm, "111.8")       # within 10 % of 100.9, a jump from the baseline 100
    assert one_percent.update("f") == "jump_pending"


def test_confirmed_jump_sets_an_agreed_baseline(direct_vm, one_percent):
    for t, level in ((T0, "100"), (T1, "150"), (T2, "150")):
        direct_vm.warp(t)
        set_page(direct_vm, level)
        one_percent.update("f")
    assert one_percent.get_feed("f")["baseline"] == str(150 * 10**8)
    assert direct_vm.run_validator(leader_result={"ok": True, "value": str(int(151.4 * 10**8))}) is False
