import json

from django.core.management.base import BaseCommand

from hub.quarantine_lifecycle import process_quarantine


class Command(BaseCommand):
    help = 'Report quarantine health. No scanner is configured; --apply only reconciles files and events.'

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true', help='Remove eligible private files and expired metadata.')

    def handle(self, *args, **options):
        report = process_quarantine(apply=options['apply'])
        self.stdout.write(json.dumps(report, sort_keys=True))
