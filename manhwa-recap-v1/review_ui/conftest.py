"""pytest collection rules for review_ui.

Two kinds of test files live here: pytest suites (`def test_...`) and
script suites that run on import and end with sys.exit (`python3 test_x.py`,
see AGENTS.md). Collecting a script suite executes it and its SystemExit
aborts the whole session, so plain `pytest` only collects real pytest files.
"""
import os
import tempfile

# Tests never write the media digest memo into the real projects folder.
os.environ.setdefault("MEDIA_DIGEST_MEMO", os.path.join(tempfile.mkdtemp(prefix="digest_memo_"), "memo.json"))
# Tests change chapter files and read them back at once; the server's
# few-second shared chapter list (server._chapter_rows) is tested on its own
# in test_chapter_rows_memo.py.
os.environ.setdefault("CHAPTER_ROWS_TTL", "0")
# The Claude script read before each upload (posting_checks.py) would call Claude; the
# publish tests fake the upload only. test_sheet_replacement.py turns it on with a fake reply.
os.environ.setdefault("POST_SCRIPT_CHECK_OFF", "1")
# Fully automatic posting (owner 2026-12-16): first merges and automatic approval of merged
# videos. Off for the older suites, which pin the rules before it; test_auto_release.py
# turns them on.
os.environ.setdefault("AUTO_FIRST_MERGE_MIN", "0")
os.environ.setdefault("AUTO_RELEASE", "0")
# Owner, 2026-12-21: only merged videos go to Ready to post. The older suites approve and
# queue single chapters on purpose; test_merged_only.py pins the new rule.
os.environ.setdefault("SINGLES_TO_POST", "1")
# Owner, 2026-12-23: uploads start after Upload-Post's shared YouTube limit resets
# (midnight Pacific). The older schedule suites pin the plain upload lead;
# test_upload_window.py turns the reset window on.
os.environ.setdefault("UPLOAD_FROM_RESET", "0")


def pytest_ignore_collect(collection_path, config):
    name = os.path.basename(str(collection_path))
    if not (name.startswith("test_") and name.endswith(".py")):
        return None
    try:
        with open(collection_path, encoding="utf-8") as f:
            text = f.read()
    except OSError:
        return None
    return True if "\ndef test_" not in "\n" + text else None
