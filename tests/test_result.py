from __future__ import annotations

from jarvis.core.result import ToolResult, coerce_result


def test_required_keys_are_always_present():
    keys = set(ToolResult.ok("open_app", "done").to_dict())
    assert {"success", "action", "message", "data", "error"} <= keys
    assert {"verified", "attempts", "duration_ms", "error_code"} <= keys


def test_ok_envelope():
    result = ToolResult.ok("open_app", "opened", data={"pid": 5}, verified=True)
    assert result.success is True
    assert result.error is None
    assert result.verified is True
    assert result.data == {"pid": 5}


def test_fail_envelope_always_carries_an_error():
    result = ToolResult.fail("open_app", "not found", error_code="app_not_found")
    assert result.success is False
    assert result.error == "not found"
    assert result.error_code == "app_not_found"
    assert result.verified is False


def test_json_is_not_ascii_escaped():
    assert "سلام" in ToolResult.ok("type_text", "سلام").to_json()


def test_coerce_legacy_dict_with_success():
    result = coerce_result("open_app", {"success": True, "message": "ok", "path": "C:/x.exe"})
    assert result.success is True
    assert result.data == {"path": "C:/x.exe"}


def test_coerce_legacy_failure_dict():
    result = coerce_result("open_app", {"success": False, "message": "boom"})
    assert result.success is False
    assert result.error == "boom"


def test_coerce_payload_only_dict_is_a_verified_read():
    result = coerce_result("get_mouse_position", {"x": 10, "y": 20})
    assert result.success is True
    assert result.verified is True
    assert result.data == {"x": 10, "y": 20}


def test_coerce_list_reports_count():
    result = coerce_result("get_processes", [{"pid": 1}, {"pid": 2}])
    assert result.data == {"items": [{"pid": 1}, {"pid": 2}], "count": 2}


def test_coerce_none_is_a_failure_not_a_success():
    result = coerce_result("type_text", None)
    assert result.success is False
    assert result.error_code == "empty_result"


def test_from_exception_uses_the_error_code():
    from jarvis.core.errors import ToolTimeout

    result = ToolResult.from_exception("open_app", ToolTimeout("too slow"))
    assert result.success is False
    assert result.error_code == "timeout"
    assert "too slow" in result.message
