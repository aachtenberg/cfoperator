#!/usr/bin/env python3
"""A parked row is checked before it is filed (CFOP-845).

The re-verification pass used to see a row an hour after it had become an
issue, and over 30 days it closed 133 of 192 on its first look. These drive
the two ticks that now share the row, the tracker's and the re-verifier's,
against one in-memory queue, because the property worth guarding lives
between them: a row the check closes never reaches the tracker, a row it
leaves open arrives with the verifier's note, and a row nobody could check is
filed anyway.

The pieces each tick owns are pinned in test_tracker_sync and test_reverify.
"""

import copy
import os
import sys
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest
from prometheus_client import REGISTRY

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import reverify as rv  # noqa: E402
import tracker_sync as ts  # noqa: E402

CREATED = {"ref": "R1", "url": "https://plane/x/1", "key": "CFOP-1", "backend": "plane"}
MIN_AGE, MAX_HOLD = 3600, 7200


def _ago(seconds):
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat()


def _row(**over):
    row = {"id": 42, "status": "needs-human", "remediation_class": "node-action", "risk": "low",
           "confidence": 0.7, "host_id": "raspberrypi3", "investigation_id": 9, "attempts": 0,
           "pr_url": None, "named_pr_url": None, "last_error": None, "created_at": _ago(60),
           "result": {}, "payload": {"provider": "ollama/gemma4:26b",
                                     "recommendation": "Move etcd off the SD card"}}
    row.update(over)
    return row


class _Queue:
    """The four KB calls the two ticks make, over a dict of rows."""

    def __init__(self, *rows):
        self.rows = {r["id"]: copy.deepcopy(r) for r in rows}

    def list_remediations_for_tracker(self, limit=10):
        return [copy.deepcopy(r) for r in self.rows.values()][:limit]

    def list_remediations(self, status=None, limit=200):
        return [copy.deepcopy(r) for r in self.rows.values() if r["status"] == status]

    def merge_remediation_result(self, rid, patch_):
        self.rows[rid]["result"].update(copy.deepcopy(patch_))
        return True

    def update_remediation_status(self, rid, status, *, result=None, last_error=None, pr_url=None):
        row = self.rows[rid]
        row["status"] = status
        if result:
            row["result"].update(copy.deepcopy(result))
        if last_error is not None:
            row["last_error"] = last_error
        return True

    def store_learning(self, learning):
        return 4242


def _op(queue, *, response="", reverify=True, raises=None):
    op = MagicMock()
    op.kb = queue
    op.config = {"remediation": {"queue_tracker": True, "queue_reverify": reverify,
                                 "max_tracker_per_tick": 10, "max_reverify_per_tick": 2,
                                 "reverify": {"min_age_seconds": MIN_AGE,
                                              "recheck_after_seconds": 86400,
                                              "max_iterations": 10,
                                              "max_hold_seconds": MAX_HOLD}}}
    op._remediation_flag = lambda name: bool(op.config["remediation"].get(name))
    op._tracker_url = lambda: "http://tracker:8092"
    op._console_base_url = lambda: "http://c"
    op._tracker_url_warned = False
    op._judge_providers = lambda: ["deepseek"]
    op._judge_model = lambda backend: "deepseek-v4-pro"
    op._resolve_provider = lambda backend, m=None: (backend, f"https://{backend}/v1", m)
    if raises:
        op._chat_with_tools.side_effect = raises
    else:
        op._chat_with_tools.return_value = {"response": response}
    return op


def _age_the_row(queue, rid, seconds):
    queue.rows[rid]["created_at"] = _ago(seconds)


REJECT = """{"verdict": "rejected", "note": "etcd is already on nvme0n1p1.",
 "learning": {"title": "k3s --data-dir", "description": "The default tree is stale.",
              "applies_when": "an investigation says etcd on raspberrypi3 is on the SD card"}}"""


# ---- the property: what the check closes is never filed ----------------------

@pytest.mark.parametrize("response, status", [
    (REJECT, "rejected"),
    ('{"verdict": "resolved", "note": "the runner is back online"}', "resolved"),
])
def test_a_row_the_check_closes_never_becomes_an_issue(response, status):
    queue = _Queue(_row())
    op = _op(queue, response=response)
    with patch.object(ts, "tracker_create", return_value=CREATED) as create:
        ts.sync_tracker(op)                      # sees it: held, not filed
        assert queue.rows[42]["status"] == "needs-human"
        assert rv.reverify_filed_rows(op) == 0   # a minute old: not yet
        _age_the_row(queue, 42, MIN_AGE + 60)
        assert rv.reverify_filed_rows(op) == 1
        assert queue.rows[42]["status"] == status
        ts.sync_tracker(op)                      # and nothing is owed afterwards
        ts.sync_tracker(op)
    create.assert_not_called()
    assert "tracker" not in queue.rows[42]["result"]


def test_a_row_the_check_leaves_open_is_filed_with_what_the_check_found():
    queue = _Queue(_row(created_at=_ago(MIN_AGE + 60)))
    op = _op(queue, response='{"verdict": "open", "note": "df still shows / at 97%"}')
    with patch.object(ts, "tracker_create", return_value=CREATED) as create:
        ts.sync_tracker(op)
        create.assert_not_called()
        assert rv.reverify_filed_rows(op) == 1
        assert queue.rows[42]["status"] == "needs-human"
        ts.sync_tracker(op)
    create.assert_called_once()
    body = create.call_args.args[1]["body_markdown"]
    assert "## Checked before filing" in body
    assert "df still shows / at 97%" in body and "deepseek/deepseek-v4-pro" in body
    assert queue.rows[42]["status"] == "filed"
    # Filed, it is an ordinary filed row: not re-checked until its rotation.
    assert rv.reverify_filed_rows(op) == 0


# ---- and it fails open --------------------------------------------------------

@pytest.mark.parametrize("op_kwargs", [
    {"response": "I could not decide."},              # answered, no verdict
    {"raises": RuntimeError("deepseek unreachable")},  # nobody answered
])
def test_a_row_nobody_could_check_is_filed_anyway(op_kwargs):
    queue = _Queue(_row(created_at=_ago(MIN_AGE + 60)))
    op = _op(queue, **op_kwargs)
    with patch.object(ts, "tracker_create", return_value=CREATED) as create:
        ts.sync_tracker(op)
        assert rv.reverify_filed_rows(op) == 0
        ts.sync_tracker(op)
        create.assert_not_called()                # still inside the limit
        queue.rows[42]["result"]["prefile"]["held_since"] = _ago(MAX_HOLD + 1)
        ts.sync_tracker(op)
    create.assert_called_once()
    assert "filed unchecked" in create.call_args.args[1]["body_markdown"]
    assert queue.rows[42]["status"] == "filed"


def test_with_the_check_off_a_row_is_filed_on_sight():
    queue = _Queue(_row())
    op = _op(queue, reverify=False)
    with patch.object(ts, "tracker_create", return_value=CREATED) as create:
        ts.sync_tracker(op)
    create.assert_called_once()
    assert "Checked before filing" not in create.call_args.args[1]["body_markdown"]
    assert "prefile" not in queue.rows[42]["result"]


def test_a_row_with_a_pr_is_never_held():
    queue = _Queue(_row(status="pr-open", pr_url="https://x/pull/1"),
                   _row(id=43, pr_url="https://x/pull/2"))
    op = _op(queue)
    with patch.object(ts, "tracker_create", return_value=CREATED) as create:
        ts.sync_tracker(op)
    assert create.call_count == 2
    assert rv._held_rows(op) == []


# ---- the hold's own clock ----------------------------------------------------

def test_a_row_reparked_long_after_it_was_written_still_gets_its_check():
    """Timed from the row's age, a ten-day-old row would be past the limit the
    moment it parked and go out unchecked."""
    queue = _Queue(_row(created_at=_ago(10 * 86400)))
    op = _op(queue, response=REJECT)
    with patch.object(ts, "tracker_create", return_value=CREATED) as create:
        ts.sync_tracker(op)
        ts.sync_tracker(op)
        create.assert_not_called()
        assert rv.reverify_filed_rows(op) == 1
    assert queue.rows[42]["status"] == "rejected"
    create.assert_not_called()


def test_the_hold_is_stamped_once():
    """Restamped every tick, the limit would never be reached and a row nobody
    can check would wait for ever."""
    queue = _Queue(_row())
    op = _op(queue)
    ts.sync_tracker(op)
    queue.rows[42]["result"]["prefile"]["held_since"] = stamp = _ago(900)
    ts.sync_tracker(op)
    assert queue.rows[42]["result"]["prefile"]["held_since"] == stamp


# ---- held rows and the two budgets ------------------------------------------

def test_held_rows_do_not_use_up_the_tracker_ticks_budget():
    """Ten rows waiting an hour for their check must not stop the polls and
    transitions behind them."""
    held = [_row(id=i, result={"prefile": {"held_since": _ago(300)}}) for i in range(1, 13)]
    owed = _row(id=99, status="resolved",
                result={"tracker": {"ref": "R9", "key": "CFOP-9", "synced_status": "filed"}})
    queue = _Queue(*held, owed)
    op = _op(queue)
    op.config["remediation"]["max_tracker_per_tick"] = 2
    with patch.object(ts, "tracker_transition") as transition, \
            patch.object(ts, "tracker_create", return_value=CREATED) as create:
        ts.sync_tracker(op)
    transition.assert_called_once()
    create.assert_not_called()


def test_the_check_takes_held_rows_before_filed_ones():
    filed = _row(id=1, status="filed", created_at=_ago(9000),
                 result={"tracker": {"ref": "R1", "key": "CFOP-1"}})
    held = _row(id=2, created_at=_ago(MIN_AGE + 60), result={"prefile": {"held_since": _ago(3000)}})
    queue = _Queue(filed, held)
    op = _op(queue, response='{"verdict": "open", "note": "still there"}')
    op.config["remediation"]["max_reverify_per_tick"] = 1
    with patch.object(rv, "_comment_on_item"):
        assert rv.reverify_filed_rows(op) == 1
    assert queue.rows[2]["result"]["reverify"]["verdict"] == "open"
    assert "reverify" not in queue.rows[1]["result"]


def test_a_close_before_filing_is_counted_as_one():
    def count(outcome, stage):
        return REGISTRY.get_sample_value('cfoperator_remediation_reverify_total',
                                         {'outcome': outcome, 'stage': stage}) or 0.0

    queue = _Queue(_row(created_at=_ago(MIN_AGE + 60)))
    op = _op(queue, response=REJECT)
    ts.sync_tracker(op)
    before = count('rejected', 'prefile'), count('rejected', 'filed')
    rv.reverify_filed_rows(op)
    assert (count('rejected', 'prefile'), count('rejected', 'filed')) == (before[0] + 1, before[1])


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
