"""Direct-mode tests (gltest). Run: pytest tests/ -v"""

from pathlib import Path

import pytest

CONTRACT = str(Path(__file__).resolve().parent.parent / "contracts" / "tolerance_oracle.py")
URL = "https://example.org/reservoir"
PATTERN = r"Level:\s*([\d.,]+)\s*%"
T0 = "2026-12-10T12:00:00Z"
T1 = "2026-12-10T13:00:00Z"
T2 = "2026-12-10T14:00:00Z"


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
    set_page(direct_vm, "200")         # disagrees with the parked jump
    assert oracle.update("reservoir") == "jump_pending"
    assert oracle.get_value("reservoir")["pending_value"] == str(200 * 10**8)
    assert oracle.get_value("reservoir")["value"] == str(70 * 10**8)


# -------------------------------------------------------------- consensus

def test_validator_accepts_within_tolerance(direct_vm, oracle):
    set_page(direct_vm, "70.00")
    oracle.update("reservoir")
    set_page(direct_vm, "70.30")       # validator sees +0.43 %, tolerance 0.5 %
    assert direct_vm.run_validator() is True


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
