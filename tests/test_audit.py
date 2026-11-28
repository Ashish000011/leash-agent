import json

from leash.audit import AuditLog, verify


def _log(tmp_path, n=5):
    path = tmp_path / "trace.jsonl"
    log = AuditLog(path, "r-test")
    for i in range(n):
        log.write("event", f"step{i}", value=i, text="hello")
    return path


def test_chain_verifies(tmp_path):
    path = _log(tmp_path)
    ok, n, head = verify(path)
    assert ok and n == 5 and len(head) == 64


def test_edited_record_is_detected(tmp_path):
    path = _log(tmp_path)
    lines = path.read_text(encoding="utf-8").splitlines()
    rec = json.loads(lines[2])
    rec["data"]["value"] = 999  # someone "fixes" the log
    lines[2] = json.dumps(rec)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    ok, line, why = verify(path)
    assert not ok and line == 3 and "modified" in why


def test_deleted_record_is_detected(tmp_path):
    path = _log(tmp_path)
    lines = path.read_text(encoding="utf-8").splitlines()
    del lines[1]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    ok, line, why = verify(path)
    assert not ok and line == 2 and "chain broken" in why


def test_reordered_records_are_detected(tmp_path):
    path = _log(tmp_path)
    lines = path.read_text(encoding="utf-8").splitlines()
    lines[1], lines[2] = lines[2], lines[1]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    assert verify(path)[0] is False


def test_log_resumes_chain_after_reopen(tmp_path):
    path = _log(tmp_path, 3)
    AuditLog(path, "r-test").write("later", "", ok=True)
    ok, n, _ = verify(path)
    assert ok and n == 4
