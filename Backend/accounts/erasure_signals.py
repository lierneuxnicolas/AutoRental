from django.db import transaction
from django.db.models.signals import post_save
from django.dispatch import receiver

from accounts.models import AccountErasureRequest
from accounts.services.erasure_processing import resume_pending_account_erasure
from interventions.models import VehicleAccess
from payments.models import Deposit, Payment, Refund
from reservations.models import Reservation


_RECHECK_STATUSES = {
    Reservation: {Reservation.Status.TERMINEE, Reservation.Status.ANNULEE, Reservation.Status.NON_UTILISEE},
    Deposit: {Deposit.Status.LIBEREE, Deposit.Status.CAPTUREE, Deposit.Status.ANNULEE, Deposit.Status.EXPIREE, Deposit.Status.ECHOUEE},
    Payment: {Payment.Status.REUSSI, Payment.Status.ANNULE, Payment.Status.ECHOUE},
    Refund: {Refund.Status.REUSSI, Refund.Status.ANNULE},
}


@receiver(post_save, sender=Reservation)
@receiver(post_save, sender=Deposit)
@receiver(post_save, sender=Payment)
@receiver(post_save, sender=Refund)
@receiver(post_save, sender=VehicleAccess)
def recheck_erasure_after_obligation_change(sender, instance, created, raw, update_fields, **kwargs):
    if raw or created:
        return
    if sender is VehicleAccess:
        if instance.is_active and not instance.revoked_at:
            return
    elif instance.status not in _RECHECK_STATUSES[sender] or (update_fields and "status" not in update_fields):
        return

    reservation = instance if sender is Reservation else instance.reservation
    if reservation is None and sender is Refund:
        reservation = instance.payment.reservation
    if reservation is None:
        return
    user_id = reservation.client.user_id
    if AccountErasureRequest.objects.filter(user_id=user_id, status=AccountErasureRequest.Status.PENDING).exists():
        transaction.on_commit(lambda: resume_pending_account_erasure(user_id), robust=True)
