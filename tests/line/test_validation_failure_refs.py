"""`diagnostics.validation_failure_refs`: what a failed validate run says on the live board (USR-62 pilot)."""

from __future__ import annotations

from core.line import diagnostics

_OUTPUT = """\
=========================== short test summary info ============================
SKIPPED [1] tests/test_a.py:1: opt-in
FAILED tests/test_run_ticket_routing.py::test_an_auto_routed_ticket_falls_back_to_the_next_healthy_harness
FAILED tests/test_executor_contract.py::test_process_sandbox_kills_descendant_after_leader_exits - OSError: [Errno 2]
ERROR tests/test_collect.py::test_import
FAILED tests/test_run_ticket_routing.py::test_an_auto_routed_ticket_falls_back_to_the_next_healthy_harness
2 failed, 3141 passed, 5 skipped in 450.79s (0:07:30)
"""


def test_failed_test_ids_are_distinct_ordered_and_skip_non_failures() -> None:
    assert diagnostics.failed_test_ids(_OUTPUT) == [
        "tests/test_run_ticket_routing.py::test_an_auto_routed_ticket_falls_back_to_the_next_healthy_harness",
        "tests/test_executor_contract.py::test_process_sandbox_kills_descendant_after_leader_exits",
        "tests/test_collect.py::test_import",
    ]


