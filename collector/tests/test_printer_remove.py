"""Tests for the _remove_printer fallback ladder.

Each rung's PowerShell is driven by a scripted mock of _ps / _ps_checked that
decides what each step returns from a tag inside the script body ("Remove-Printer"
for rung 1, "printui.dll" for rung 2, "Stop-Service -Name Spooler" for rung 3,
"Where-Object { $_.Name -eq" for the verifies). Keeps the tests independent of
the exact wording of each PS line.
"""

from __future__ import annotations

import install_printer


def _mk_responder(port: str, present_after: set[str]):
    """Return a `_ps` stand-in that classifies each script by a marker and
    answers with the stubbed stdout.

    port: the PortName the up-front probe should return.
    present_after: set of rung tags after which the printer still verifies
      present. e.g. {"rung1"} = rung 1 doesn't work, rung 2 does.
    """
    state = {"last_rung": None}

    def _ps(_session, script: str) -> dict:
        s = script
        # Up-front port probe: no 'Remove-Printer' and no 'if ... else "absent"'.
        if ".PortName" in s and "Remove-Printer" not in s and "if (Get-Printer" not in s:
            return {"exitCode": 0, "stdout": port, "stderr": ""}
        # Verify step: `if (Get-Printer ... ) { 'present' } else { 'absent' }`.
        if "'present'" in s and "'absent'" in s:
            still = state["last_rung"] in present_after
            return {"exitCode": 0, "stdout": "present" if still else "absent", "stderr": ""}
        # Rung 3: spooler reset.
        if "Stop-Service -Name Spooler" in s:
            state["last_rung"] = "rung3"
            return {"exitCode": 0, "stdout": "", "stderr": ""}
        # Rung 2: printui.dll.
        if "printui.dll" in s:
            state["last_rung"] = "rung2"
            return {"exitCode": 0, "stdout": "", "stderr": ""}
        # Rung 1: Remove-Printer.
        if "Remove-Printer" in s:
            state["last_rung"] = "rung1"
            return {"exitCode": 0, "stdout": "", "stderr": ""}
        # Port cleanup.
        if "Remove-PrinterPort" in s:
            return {"exitCode": 0, "stdout": "", "stderr": ""}
        return {"exitCode": 0, "stdout": "", "stderr": ""}

    return _ps


def _patch(monkeypatch, responder):
    monkeypatch.setattr(install_printer, "_ps", responder)
    # _ps_checked wraps _ps; stub it identically for the test (the try/catch/exit 1
    # wrapper is PS-only and isn't exercised by the mock).
    monkeypatch.setattr(install_printer, "_ps_checked", responder)


def _step(steps, name):
    return next((s for s in steps if s["name"] == name), None)


def test_rung1_succeeds_stops_ladder(monkeypatch):
    _patch(monkeypatch, _mk_responder(port="IP_192.168.70.165", present_after=set()))
    steps = install_printer._remove_printer(object(), "HP LaserJet")
    names = [s["name"] for s in steps]
    assert names == ["probe-port", "remove-printer", "verify-removed", "remove-port"]
    assert _step(steps, "verify-removed")["stdout"] == "absent"


def test_rung1_fails_rung2_succeeds(monkeypatch):
    _patch(monkeypatch, _mk_responder(port="IP_x", present_after={"rung1"}))
    steps = install_printer._remove_printer(object(), "HP LaserJet (Copy 2)")
    names = [s["name"] for s in steps]
    assert names == [
        "probe-port",
        "remove-printer",
        "verify-removed",
        "remove-printer-printui",
        "verify-removed-printui",
        "remove-port",
    ]
    assert _step(steps, "verify-removed")["stdout"] == "present"
    assert _step(steps, "verify-removed-printui")["stdout"] == "absent"


def test_rung1_and_rung2_fail_rung3_runs(monkeypatch):
    _patch(monkeypatch, _mk_responder(port="IP_x", present_after={"rung1", "rung2"}))
    steps = install_printer._remove_printer(object(), "Stubborn Printer")
    names = [s["name"] for s in steps]
    assert "remove-printer-spooler-reset" in names
    assert "verify-removed-spooler-reset" in names
    assert _step(steps, "verify-removed-spooler-reset")["stdout"] == "absent"


def test_all_rungs_fail_verify_failed(monkeypatch):
    _patch(
        monkeypatch,
        _mk_responder(port="IP_x", present_after={"rung1", "rung2", "rung3"}),
    )
    steps = install_printer._remove_printer(object(), "Immortal Printer")
    # Every verify should report present when every rung fails.
    for name in ("verify-removed", "verify-removed-printui", "verify-removed-spooler-reset"):
        assert _step(steps, name)["stdout"] == "present"
    # run_install's `gone` check should treat this as verify-failed.
    gone = any(
        s.get("name", "").startswith("verify-removed")
        and install_printer._step_absent(s)
        for s in steps
    )
    assert not gone


def test_port_cleanup_skipped_when_no_port_captured(monkeypatch):
    _patch(monkeypatch, _mk_responder(port="", present_after=set()))
    steps = install_printer._remove_printer(object(), "Missing Printer")
    assert _step(steps, "remove-port") is None


def test_port_cleanup_uses_captured_port_name(monkeypatch):
    seen: list[str] = []
    base = _mk_responder(port="IP_10.1.2.3", present_after=set())

    def _ps(session, script):
        if "Remove-PrinterPort" in script:
            seen.append(script)
        return base(session, script)

    _patch(monkeypatch, _ps)
    install_printer._remove_printer(object(), "HP LaserJet")
    assert len(seen) == 1
    assert "'IP_10.1.2.3'" in seen[0]
