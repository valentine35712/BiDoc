import signal
import subprocess
from unittest.mock import patch

from django.core.management import CommandError
from django.test import SimpleTestCase

from documents.management.commands.doctor import check_layout_dependencies


class StartupPreflightTests(SimpleTestCase):
    @patch('documents.management.commands.doctor.subprocess.run')
    def test_success_keeps_bounded_probe_and_minimal_environment(self,run):
        run.return_value.returncode=0
        check_layout_dependencies()
        self.assertEqual(run.call_args.kwargs['timeout'],12)
        self.assertEqual(run.call_args.kwargs['env'],{'PATH':'/usr/bin:/bin','LANG':'C.UTF-8','OMP_NUM_THREADS':'1','OPENBLAS_NUM_THREADS':'1'})

    @patch('documents.management.commands.doctor.subprocess.run')
    def test_child_alarm_and_cpu_limit_are_not_reported_as_missing_packages(self,run):
        for code in (-signal.SIGALRM,-signal.SIGXCPU):
            run.return_value.returncode=code
            with self.subTest(code=code),self.assertRaisesMessage(CommandError,'startup check timed out'):
                check_layout_dependencies()

    @patch('documents.management.commands.doctor.subprocess.run')
    def test_parent_timeout_has_the_same_actionable_diagnostic(self,run):
        run.side_effect=subprocess.TimeoutExpired(['preflight'],12)
        with self.assertRaisesMessage(CommandError,'startup check timed out'):check_layout_dependencies()

    @patch('documents.management.commands.doctor.subprocess.run')
    def test_launch_failure_points_to_python_environment(self,run):
        run.side_effect=OSError('fixture launch failure')
        with self.assertRaisesMessage(CommandError,'could not start'):check_layout_dependencies()

    @patch('documents.management.commands.doctor.subprocess.run')
    def test_failed_import_check_retains_locked_dependency_guidance(self,run):
        run.return_value.returncode=1
        with self.assertRaisesMessage(CommandError,'layout dependency check failed'):check_layout_dependencies()
