"""firebase_liveness: a node newly added to the relay's stream list is not a relay lag until the source posts
something after it was added (2026-12-09, Vivid2 closed nodes). No network: only the pure functions are tested."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import firebase_liveness as L  # noqa: E402

NOW = 1_800_000_000.0
HOUR, DAY = 3600, 86400


def test_a_new_node_whose_newest_source_item_predates_it_is_not_a_lag():
    assert L.node_state(src=NOW - 30 * HOUR, rel=None, now=NOW, window_start=NOW - 5 * DAY, since=NOW - HOUR) == "OK"


def test_a_new_node_that_misses_an_item_posted_after_it_was_added_is_a_lag():
    assert L.node_state(src=NOW - 600, rel=None, now=NOW, window_start=NOW - 5 * DAY, since=NOW - HOUR) == "RELAY LAG"


def test_a_node_that_was_always_relayed_and_stored_nothing_is_still_a_lag():
    assert L.node_state(src=NOW - 30 * HOUR, rel=None, now=NOW, window_start=NOW - 5 * DAY, since=None) == "RELAY LAG"


def test_the_states_that_existed_before_are_unchanged():
    assert L.node_state(None, None, NOW, NOW - 5 * DAY) == "EMPTY"
    assert L.node_state(NOW - 8 * DAY, None, NOW, NOW - 5 * DAY) == "QUIET"
    assert L.node_state(NOW - 6 * DAY, None, NOW, NOW - 5 * DAY) == "OK"            # older than the store's window
    assert L.node_state(NOW - HOUR, NOW - HOUR, NOW, NOW - 5 * DAY) == "OK"
    assert L.node_state(NOW - HOUR, NOW - 3 * HOUR, NOW, NOW - 5 * DAY) == "RELAY LAG"
    assert L.node_state(NOW - HOUR, NOW - HOUR - 10 * 60, NOW, NOW - 5 * DAY) == "OK"   # inside the 15-minute allowance


def test_only_nodes_missing_from_the_previous_run_are_stamped_as_new():
    prev = {"nodes": [{"feed": "ts_option"}, {"feed": "v2_option"}]}
    since = L.relayed_since(prev, ["ts_option", "v2_option", "v2_closed_opt"], NOW)
    assert since == {"v2_closed_opt": NOW}


def test_the_stamp_is_kept_on_later_runs_and_dropped_when_the_node_leaves_the_list():
    prev = {"nodes": [{"feed": "ts_option"}, {"feed": "v2_closed_opt"}], "relayed_since": {"v2_closed_opt": NOW - DAY, "gone": NOW - DAY}}
    assert L.relayed_since(prev, ["ts_option", "v2_closed_opt"], NOW) == {"v2_closed_opt": NOW - DAY}


def test_with_no_previous_run_on_file_nothing_is_called_new():
    assert L.relayed_since({}, ["ts_option", "v2_closed_opt"], NOW) == {}
