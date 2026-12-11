from django.core.management import call_command
from django.core.management.base import BaseCommand

from reservations.services.expiration import (
    expire_missed_reservations,
    expire_stale_draft_reservations,
)


class Command(BaseCommand):
    help = (
        "Marque NON_UTILISEE les reservations CONFIRMEE dont la periode est terminee sans "
        "inspection INITIAL, et les reservations BROUILLON dont le delai de 15 minutes est depasse."
    )

    def handle(self, *args, **options):
        missed_stats = expire_missed_reservations()
        self.stdout.write(
            self.style.SUCCESS(
                f"Reservations manquees: analysees={missed_stats.analyzed} non_utilisees={missed_stats.non_utilized} ignorees={missed_stats.ignored} erreurs={missed_stats.errors}"
            )
        )

        draft_stats = expire_stale_draft_reservations()
        self.stdout.write(
            self.style.SUCCESS(
                f"Brouillons expires: analysees={draft_stats.analyzed} annulees={draft_stats.cancelled} ignorees={draft_stats.ignored} erreurs={draft_stats.errors}"
            )
        )
        call_command("reevaluate_account_erasures", stdout=self.stdout)
