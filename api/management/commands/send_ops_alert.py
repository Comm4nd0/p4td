import os
import sys

from django.conf import settings
from django.contrib.auth.models import User
from django.core.mail import send_mail
from django.core.management.base import BaseCommand, CommandError


class Command(BaseCommand):
    help = (
        'Email whoever looks after the server that a scheduled job failed. '
        'scripts/run-cron.sh calls this with the end of the job\'s output on stdin.'
    )

    def add_arguments(self, parser):
        parser.add_argument('--job', required=True)
        parser.add_argument('--status', default='?')

    def handle(self, *args, **options):
        recipients = [
            address.strip() for address in os.environ.get('OPS_ALERT_EMAIL', '').split(',')
            if address.strip()
        ] or list(
            User.objects.filter(is_superuser=True, is_active=True)
            .exclude(email='').values_list('email', flat=True)
        )
        if not recipients:
            raise CommandError('Nobody to tell: set OPS_ALERT_EMAIL.')

        output = '' if sys.stdin is None or sys.stdin.isatty() else sys.stdin.read()[-4000:].strip()
        job = options['job']
        send_mail(
            subject=f'p4td: {job} failed on the server',
            message=(
                f'The scheduled job "{job}" failed with exit status {options["status"]}.\n\n'
                f'The end of its output:\n\n{output or "(it printed nothing)"}\n\n'
                'The full log is in /var/log/p4td-*.log on the server. You will be told '
                'again tomorrow if it is still failing.'
            ),
            from_email=settings.DEFAULT_FROM_EMAIL,
            recipient_list=recipients,
        )
        self.stdout.write(f'Failure of {job} emailed to {len(recipients)} address(es).')
