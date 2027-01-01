"""A spawned runner must expose the freeze-gate fallback it takes."""

from collections import Counter
import multiprocessing
from multiprocessing.connection import wait
from unittest.mock import patch


def _run_lunar_with_unavailable_gate_engine(sender):
    from simulator.chemistry.kernel import ProviderUnavailableError
    from simulator.core import PyrolysisSimulator
    from tests.test_runner_smoke import SCENARIOS, _flux_ledger_pins, _run_scenario

    try:
        with patch.object(
            PyrolysisSimulator,
            "_freeze_gate_curve_record",
            side_effect=ProviderUnavailableError("test gate engine unavailable"),
        ):
            payload, capture = _run_scenario(SCENARIOS[0], capture=True)
        result = {
            "status": payload["status"],
            "gate_fallback": payload["melt_redox_gate_floor_fallback_engagement"],
            "flux_count": len(capture["flux_maps"]),
            "flux_pins": _flux_ledger_pins(payload, capture),
            "active_hour_temperatures": [
                float(row["T_C"])
                for row in payload["per_hour_summary"]
                if int(
                    ((row.get("vapour_batch_summary") or {}).get("n_flux_active", 0))
                    or 0
                )
                > 0
            ],
            "dispatch_temperatures": capture["flux_dispatch_temperatures"],
        }
        sender.send(result)
    except BaseException as exc:  # send child failures back to the test process
        sender.send({"error": repr(exc)})


def _run_lunar_in_daemonic_process(sender):
    from tests.test_runner_smoke import SCENARIOS, _run_scenario

    try:
        payload, capture = _run_scenario(SCENARIOS[0], capture=True)
        sender.send({
            "status": payload.get("status"),
            "reason": payload.get("reason"),
            "error_message": payload.get("error_message"),
            "n_hours": len(payload.get("per_hour_summary") or []),
            "flux_count": len(capture["flux_maps"]),
        })
    except BaseException as exc:  # relay child-side errors to the test process
        sender.send({"error": repr(exc)})


def _spawned_result(target, *, daemon=False):
    context = multiprocessing.get_context("spawn")
    reader, sender = context.Pipe(duplex=False)
    process = context.Process(target=target, args=(sender,), daemon=daemon)
    process.start()
    sender.close()
    try:
        if reader not in wait((reader, process.sentinel)):
            raise EOFError
        result = reader.recv()
    except EOFError as exc:
        process.join()
        raise AssertionError(f"runner exited without a result (exit code {process.exitcode})") from exc
    except BaseException:
        process.terminate()
        raise
    finally:
        reader.close()
        process.join()
    assert process.exitcode == 0
    return result


def test_spawned_runner_flags_unavailable_gate_fallback_and_keeps_flux_capture():
    result = _spawned_result(_run_lunar_with_unavailable_gate_engine)
    assert "error" not in result, result.get("error")
    assert result["status"] == "ok"
    assert result["flux_count"] > 0

    fallback = result["gate_fallback"]
    assert fallback["engaged"] is True
    assert fallback["total_count"] > 0
    assert fallback["by_hour"]
    assert sum(int(row["count"]) for row in fallback["by_hour"]) == (
        fallback["total_count"]
    )
    assert all(
        {"campaign", "hour", "campaign_hour", "count"}.issubset(row)
        for row in fallback["by_hour"]
    )

    dispatches = Counter(result["dispatch_temperatures"])
    assert all(
        dispatches[temperature] >= count
        for temperature, count in Counter(
            result["active_hour_temperatures"]
        ).items()
    )


def test_flux_pin_helper_rejects_refused_envelope_before_hashing():
    from tests.test_runner_smoke import _flux_ledger_pins

    payload = {
        "status": "refused",
        "reason": "daemon_child_process_unavailable",
        "error_message": "daemonic process cannot launch child workers",
    }
    capture = {"flux_maps": [{"must_not_be_hashed": True}], "ledger_output": {}}

    try:
        _flux_ledger_pins(payload, capture)
    except AssertionError as exc:
        message = str(exc)
        assert payload["status"] in message
        assert payload["reason"] in message
        assert payload["error_message"] in message
    else:
        raise AssertionError("refused runner envelope was accepted for hashing")


def test_daemonic_runner_refusal_names_child_process_limit():
    result = _spawned_result(_run_lunar_in_daemonic_process, daemon=True)
    assert "error" not in result, result.get("error")
    assert result["status"] == "refused"
    assert result["n_hours"] == 0
    assert result["flux_count"] == 0
    refusal = f"{result.get('reason') or ''} {result.get('error_message') or ''}".casefold()
    assert "daemon" in refusal and "child" in refusal, refusal
