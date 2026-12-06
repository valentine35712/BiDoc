import json

from django.core.management import BaseCommand,CommandError
from django.db import DatabaseError

from documents.storage_audit import audit_storage
from documents.worker import worker_lock


class Command(BaseCommand):
    help='Verify a stopped private workspace: database relationships and retained source/history/export/layout file hashes.'

    def add_arguments(self,parser):
        parser.add_argument('--json',action='store_true',help='Print bounded machine-readable counts and static problem codes.')

    def handle(self,*args,**options):
        try:
            with worker_lock():report=audit_storage()
        except RuntimeError as exc:
            raise CommandError('Stop the BiDoc launcher/worker before verifying a backup or restored workspace.') from exc
        except (DatabaseError,OSError):
            raise CommandError('Workspace verification could not complete. Check private storage and restore a consistent database before retrying.') from None
        if options['json']:self.stdout.write(json.dumps(report,sort_keys=True))
        else:
            self.stdout.write('Workspace integrity: '+report['status'])
            self.stdout.write(', '.join(f'{name}: {value}' for name,value in report['counts'].items()))
            for issue in report['issues']:self.stdout.write(issue['code']+((' · '+issue['id']) if issue['id'] else ''))
            self.stdout.write(report['scope'])
        if report['status']!='passed':raise CommandError('Workspace integrity needs attention. No files or saved financial records were repaired or removed.')
