"""Local signal generation for the user-started geometry calibration wizard."""
import importlib.util
import subprocess
import tempfile
import unittest
import wave
from pathlib import Path
from unittest.mock import Mock, patch


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "calibrate-localization-geometry.py"
SPEC = importlib.util.spec_from_file_location("geometry_calibration_cli", SCRIPT)
CLI = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(CLI)


class GeometryCalibrationCliTest(unittest.TestCase):
    def test_generated_signal_is_finite_mono_pcm16_and_long_enough(self):
        with tempfile.TemporaryDirectory() as root:
            path = CLI.generate_calibration_signal(Path(root) / "noise.wav", 1.25)
            with wave.open(str(path), "rb") as source:
                self.assertEqual(source.getnchannels(), 1)
                self.assertEqual(source.getsampwidth(), 2)
                self.assertEqual(source.getframerate(), 48000)
                self.assertEqual(source.getnframes(), 60000)
            self.assertEqual(CLI.validate_signal_file(path, 1.2), path.resolve())

    def test_short_custom_signal_is_rejected_before_capture(self):
        with tempfile.TemporaryDirectory() as root:
            path = CLI.generate_calibration_signal(Path(root) / "short.wav", 0.2)
            with self.assertRaisesRegex(CLI.CLI.CalibrationError, "至少需要"):
                CLI.validate_signal_file(path, 1.0)

    def test_windows_player_uses_default_output_without_shell_interpolation(self):
        player = CLI.SignalPlayer(Path("D:/calibration/noise.wav"))
        with patch.object(CLI.platform, "system", return_value="Windows"):
            command = player._command()
        self.assertEqual(command[:4], ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command"])
        self.assertIn("System.Media.SoundPlayer", command[4])
        self.assertIn("PlaySync", command[4])
        self.assertIn("$ErrorActionPreference='Stop'", command[4])
        self.assertIn("exit 1", command[4])
        self.assertLess(command[4].index("M1_PLAYBACK_READY"), command[4].index("$p.PlaySync"))

    def test_windows_start_waits_for_readiness_even_when_startup_exceeds_signal_length(self):
        elapsed, streams = [0.0], {}
        process = Mock()
        ready_written = [False]

        def poll():
            if elapsed[0] >= 4 and not ready_written[0]:
                streams["stdout"].write(b"M1_PLAYBACK_READY\n")
                streams["stdout"].flush()
                ready_written[0] = True
            return None

        process.poll.side_effect = poll
        process.wait.return_value = 0

        def popen(command, **kwargs):
            streams.update(kwargs)
            return process

        def sleep(seconds):
            elapsed[0] += seconds

        with tempfile.TemporaryDirectory() as root:
            path = CLI.generate_calibration_signal(Path(root) / "test.wav", 3)
            player = CLI.SignalPlayer(path, popen=popen)
            with patch.object(CLI.platform, "system", return_value="Windows"), \
                    patch.object(CLI.time, "monotonic", side_effect=lambda: elapsed[0]), \
                    patch.object(CLI.time, "sleep", side_effect=sleep):
                player.start()
                self.assertGreaterEqual(elapsed[0], 4)
                process.terminate.assert_not_called()
                player.wait()
                process.wait.assert_called_once_with(timeout=13)
                process.poll.side_effect = None
                process.poll.return_value = 0
                player.stop()
            self.assertTrue(streams["stderr"].closed)
            self.assertTrue(streams["stdout"].closed)
            process.terminate.assert_not_called()

    def test_failed_windows_start_preserves_actual_device_error(self):
        streams = {}
        process = Mock()
        process.poll.return_value = 1

        def popen(command, **kwargs):
            streams.update(kwargs)
            kwargs["stderr"].write("Audio device unavailable: 输出设备失败".encode("utf-8"))
            kwargs["stderr"].flush()
            return process

        player = CLI.SignalPlayer("unused.wav", popen=popen)
        with patch.object(CLI.platform, "system", return_value="Windows"):
            with self.assertRaisesRegex(CLI.CLI.CalibrationError, "输出设备失败"):
                player.start()
        self.assertIsNone(player.process)
        self.assertTrue(streams["stderr"].closed)
        self.assertTrue(streams["stdout"].closed)

    def test_wait_reports_late_nonzero_exit_and_releases_resources(self):
        streams = {}
        process = Mock()
        process.poll.return_value = None

        def popen(command, **kwargs):
            streams.update(kwargs)
            return process

        def wait(timeout):
            streams["stderr"].write(b"device disconnected during playback")
            streams["stderr"].flush()
            process.poll.return_value = 7
            return 7

        process.wait.side_effect = wait
        player = CLI.SignalPlayer("unused.wav", popen=popen)
        with patch.object(CLI.platform, "system", return_value="Linux"), \
                patch.object(player, "_command", return_value=["fake-player"]), \
                patch.object(CLI.time, "sleep"):
            player.start()
            with self.assertRaisesRegex(CLI.CLI.CalibrationError, "退出码 7.*device disconnected"):
                player.wait(timeout=5)
        self.assertIsNone(player.process)
        self.assertTrue(streams["stderr"].closed)
        process.terminate.assert_not_called()

    def test_timeout_and_interrupt_stop_the_player(self):
        for failure, expected in ((subprocess.TimeoutExpired("fake-player", .1), CLI.CLI.CalibrationError),
                                  (KeyboardInterrupt(), KeyboardInterrupt)):
            with self.subTest(failure=type(failure).__name__):
                process = Mock()
                process.poll.return_value = None
                process.wait.side_effect = [failure, 0]
                player = CLI.SignalPlayer("unused.wav", popen=lambda *args, **kwargs: process)
                with patch.object(CLI.platform, "system", return_value="Linux"), \
                        patch.object(player, "_command", return_value=["fake-player"]), \
                        patch.object(CLI.time, "sleep"):
                    player.start()
                    with self.assertRaises(expected):
                        player.wait(timeout=.1)
                process.terminate.assert_called_once()
                self.assertIsNone(player.process)
                self.assertIsNone(player._stderr)
                self.assertIsNone(player._stdout)

    def test_missing_windows_readiness_marker_has_bounded_startup_and_stops(self):
        elapsed = [0.0]
        process = Mock()
        process.poll.return_value = None
        process.wait.return_value = 0
        player = CLI.SignalPlayer("unused.wav", popen=lambda *args, **kwargs: process)

        def sleep(seconds):
            elapsed[0] += seconds

        with patch.object(CLI.platform, "system", return_value="Windows"), \
                patch.object(CLI.time, "monotonic", side_effect=lambda: elapsed[0]), \
                patch.object(CLI.time, "sleep", side_effect=sleep):
            with self.assertRaisesRegex(CLI.CLI.CalibrationError, "15 秒内未就绪"):
                player.start()
        process.terminate.assert_called_once()
        self.assertIsNone(player.process)
        self.assertLess(elapsed[0], 15.1)

    def test_angle_descriptions_are_robot_relative(self):
        self.assertEqual(CLI.angle_description(0), "机器人正前方")
        self.assertEqual(CLI.angle_description(30), "机器人左前方")
        self.assertEqual(CLI.angle_description(-30), "机器人右前方")
        self.assertEqual(CLI.angle_description(120), "机器人左后方")
        self.assertEqual(CLI.angle_description(-120), "机器人右后方")
        self.assertEqual(CLI.angle_description(180), "机器人正后方")


if __name__ == "__main__":
    unittest.main()
