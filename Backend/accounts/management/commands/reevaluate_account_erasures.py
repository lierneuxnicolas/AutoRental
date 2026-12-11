from django.core.management.base import BaseCommand

from accounts.models import AccountErasureRequest
from accounts.services.erasure_processing import resume_pending_account_erasure
from reservations.services.abandoned_checkout import reconcile_abandoned_checkouts


class Command(BaseCommand):
    help = "Réévalue les demandes différées et régularise les paiements de test abandonnés."

    def handle(self, *args, **options):
        requests = AccountErasureRequest.objects.filter(status=AccountErasureRequest.Status.PENDING)
        closed = 0
        for user_id in list(requests.order_by("pk").values_list("user_id", flat=True)):
            reconcile_abandoned_checkouts(user_id)
            request = resume_pending_account_erasure(user_id)
            if request and request.status == AccountErasureRequest.Status.CLOSED:
                closed += 1
        self.stdout.write(f"Demandes différées clôturées : {closed}.")
