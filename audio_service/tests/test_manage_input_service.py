import importlib.util
from pathlib import Path
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "manage-input-service.py"
SPEC = importlib.util.spec_from_file_location("manage_input_service", SCRIPT)
MODULE = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(MODULE)


def completed(stdout="", stderr="", returncode=0):
    return MODULE.subprocess.CompletedProcess([], returncode, stdout, stderr)


def test_default_action_is_read_only_status():
    with patch.object(MODULE, "read_status", return_value="STOPPED"), patch.object(
        MODULE, "run_remote"
    ) as remote:
        assert MODULE.main(["--host", "192.168.137.169"]) == 0
    remote.assert_not_called()


def test_start_requires_exact_confirmation_before_remote_start():
    with patch.object(MODULE, "read_status", return_value="STOPPED"), patch.object(
        MODULE, "run_remote"
    ) as remote, patch("builtins.input", return_value="yes"):
        assert MODULE.main(["--start"]) == 1
    remote.assert_not_called()


def test_confirmed_start_verifies_final_status():
    with patch.object(MODULE, "read_status", side_effect=["STOPPED", "RUNNING"]), patch.object(
        MODULE, "run_remote", return_value=completed("started\n")
    ) as remote, patch("builtins.input", return_value="START"):
        assert MODULE.main(["--start"]) == 0
    assert remote.call_count == 1
    assert remote.call_args.args[2].endswith("/scripts/run-input.sh")


def test_stop_requires_confirmation_and_uses_validating_remote_script():
    with patch.object(MODULE, "read_status", side_effect=["RUNNING", "STOPPED"]), patch.object(
        MODULE, "run_remote", return_value=completed("stopped\n")
    ) as remote, patch("builtins.input", return_value="STOP"):
        assert MODULE.main(["--stop"]) == 0
    assert remote.call_args.args[2].endswith("/scripts/stop-input.sh")


def test_target_validation_rejects_shell_metacharacters():
    try:
        MODULE._validate_target("192.168.137.169;reboot", "root")
    except ValueError as error:
        assert str(error) == "invalid SSH host"
    else:
        raise AssertionError("invalid host was accepted")
