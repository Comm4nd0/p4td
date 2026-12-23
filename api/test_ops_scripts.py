"""The shell around production: .env parsing and what happens when a job fails."""
import io
import os
import shutil
import subprocess
import tempfile
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth.models import User
from django.core import mail
from django.core.management import CommandError, call_command
from django.test import SimpleTestCase, TestCase

SCRIPTS = os.path.join(str(settings.BASE_DIR), 'scripts')


class LoadEnvTests(SimpleTestCase):
    def _load(self, text, show, env=None):
        with tempfile.NamedTemporaryFile('w', suffix='.env') as handle:
            handle.write(text)
            handle.flush()
            script = f'set -euo pipefail; . "{SCRIPTS}/load-env.sh"; load_env "{handle.name}"; ' + '; '.join(
                f'printf "%s\\n" "${{{key}-<unset>}}"' for key in show)
            result = subprocess.run(['bash', '-c', script], capture_output=True, text=True, timeout=20,
                                    env={'PATH': os.environ['PATH'], **(env or {})})
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.splitlines()

    def test_an_unquoted_value_with_a_space_is_a_value(self):
        """The line that stopped every backup for six weeks."""
        self.assertEqual(self._load('A=1\nPOSTCODE=AB1 2CD\nB=2\n', ['A', 'POSTCODE', 'B']), ['1', 'AB1 2CD', '2'])

    def test_quotes_comments_and_odd_characters(self):
        text = ('# a comment\n\nDOUBLE="two words"\nSINGLE=\'rclone "$X" && y\'\nKEY=a=b$c(d)\n'
                'NOTE=value # why\nHASH=a#b\nEMPTY=\nnot a line\nLAST=end')
        self.assertEqual(
            self._load(text, ['DOUBLE', 'SINGLE', 'KEY', 'NOTE', 'HASH', 'EMPTY', 'LAST']),
            ['two words', 'rclone "$X" && y', 'a=b$c(d)', 'value', 'a#b', '', 'end'])

    def test_nothing_in_the_file_is_executed_and_the_environment_wins(self):
        self.assertEqual(self._load('A=$(echo ran)\nB=file\n', ['A', 'B'], {'B': 'shell'}), ['$(echo ran)', 'shell'])


class RunCronAlertTests(SimpleTestCase):
    """run-cron.sh with a stand-in `docker` that records what it was asked."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        docker = os.path.join(self.dir, 'docker')
        with open(docker, 'w') as handle:
            handle.write('#!/bin/bash\n{ echo "$*"; cat; } >> "$CALLS"\n')
        os.chmod(docker, 0o755)
        self.calls = os.path.join(self.dir, 'calls')

    def _run(self, command):
        result = subprocess.run(
            ['bash', os.path.join(SCRIPTS, 'run-cron.sh'), 'testjob', 'host', 'bash', '-c', command, 'the-job'],
            capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL,
            env={'PATH': f'{self.dir}:{os.environ["PATH"]}', 'CALLS': self.calls,
                 'P4TD_CRON_LOG_DIR': self.dir, 'P4TD_ALERT_STATE_DIR': self.dir})
        calls = open(self.calls).read() if os.path.exists(self.calls) else ''
        return result.returncode, calls

    def test_a_failure_is_emailed_once_until_the_job_works_again(self):
        # The same command each time — the alert is remembered per job.
        flag = os.path.join(self.dir, 'broken')
        command = f'echo output-of-run; test ! -e {flag} || exit 7'
        open(flag, 'w').close()
        status, calls = self._run(command)
        self.assertEqual(status, 7)
        self.assertIn('send_ops_alert --job the-job --status 7', calls)
        self.assertIn('output-of-run', calls)

        status, calls = self._run(command)
        self.assertEqual((status, calls.count('send_ops_alert')), (7, 1))

        os.remove(flag)
        self.assertEqual(self._run(command)[0], 0)
        open(flag, 'w').close()
        status, calls = self._run(command)
        self.assertEqual((status, calls.count('send_ops_alert')), (7, 2))


class SendOpsAlertTests(TestCase):
    def _send(self, env):
        with patch.dict(os.environ, env), patch('sys.stdin', io.StringIO('it broke')):
            call_command('send_ops_alert', job='backup-db.sh', status='127', stdout=io.StringIO())

    def test_goes_to_the_named_address_else_the_superusers(self):
        User.objects.create_superuser('boss', email='boss@x.test', password='pw')
        User.objects.create_user('staff', email='staff@x.test', password='pw', is_staff=True)
        self._send({'OPS_ALERT_EMAIL': 'ops@x.test, two@x.test'})
        self._send({'OPS_ALERT_EMAIL': ''})
        self.assertEqual([m.to for m in mail.outbox], [['ops@x.test', 'two@x.test'], ['boss@x.test']])
        self.assertIn('it broke', mail.outbox[0].body)
        self.assertIn('backup-db.sh', mail.outbox[0].subject)

    def test_nobody_to_tell_is_an_error(self):
        with self.assertRaises(CommandError):
            self._send({'OPS_ALERT_EMAIL': ''})
