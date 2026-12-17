"""With the Posting Review sheet off (owner, 2026-12-15), finished videos join the posting
queue by themselves (2026-12-17: every slot on 12-16 skipped with "the queue is empty"
because only the sheet's Approve moved a video out of Video review).
auto_approve.pick is the pure choice; the server step is checked in
test_auto_approve_pass (server import)."""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import auto_approve as aa  # noqa: E402


def c(pid, sid, a, e, status="video_ready", review="review_pending", mtime=1.0, paused=False):
    return {"project": pid, "name": "final.mp4", "sid": sid, "start": a, "end": e, "mtime": mtime,
            "status_key": status, "review_status": review, "paused": paused}


def ids(xs):
    return [x["project"] for x in xs]


def test_only_watch_the_video_and_approved_without_a_queue_row():
    picks, _ = aa.pick([c("a_1", "a", 1, 1), c("b_2", "b", 2, 2, status="to_review"),
                        c("c_3", "c", 3, 3, status="rendering"), c("d_4", "d", 4, 4, status="scheduled",
                                                                   review="approved")])
    assert ids(picks) == ["a_1", "d_4"]


def test_paused_series_never_approved():
    picks, skipped = aa.pick([c("a_1", "a", 1, 1, paused=True), c("b_1", "b", 1, 1)])
    assert ids(picks) == ["b_1"] and skipped == {"a_1": "series paused by you"}


def test_a_longer_waiting_merge_posts_instead_of_the_shorter():
    picks, skipped = aa.pick([c("h_ch181-183", "h", 181, 183), c("h_ch181-189", "h", 181, 189),
                              c("h_ch181-187", "h", 181, 187), c("h_190", "h", 190, 190)])
    assert ids(picks) == ["h_ch181-189", "h_190"]
    assert set(skipped) == {"h_ch181-183", "h_ch181-187"}
    assert "h_ch181-189" in skipped["h_ch181-183"]


def test_same_chapters_twice_the_newest_posts():
    picks, skipped = aa.pick([c("dm_111", "dm", 111, 111, mtime=5), c("dm_111-recut", "dm", 111, 111, mtime=9)])
    assert ids(picks) == ["dm_111-recut"] and "dm_111" in skipped


def test_other_series_are_not_compared():
    picks, _ = aa.pick([c("x_ch1-9", "x", 1, 9), c("y_3", "y", 3, 3)])
    assert ids(picks) == ["x_ch1-9", "y_3"]


def test_series_in_chapter_order_and_bounded():
    picks, _ = aa.pick([c("s_5", "s", 5, 5), c("s_3", "s", 3, 3), c("r_9", "r", 9, 9), c("s_4", "s", 4, 4)],
                       limit=3)
    assert ids(picks) == ["r_9", "s_3", "s_4"]


def test_unknown_chapter_numbers_are_still_approved_alone():
    picks, _ = aa.pick([c("odd", "", None, None), c("odd2", "o", None, None)])
    assert sorted(ids(picks)) == ["odd", "odd2"]
