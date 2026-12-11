from datetime import timedelta

import stripe
from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from payments.models import Deposit, Payment, Refund
from reservations.models import Reservation


_UNPAID = {
    Reservation.Status.BROUILLON, Reservation.Status.EN_ATTENTE_CAUTION,
    Reservation.Status.EN_ATTENTE_PAIEMENT, Reservation.Status.PAIEMENT_ECHOUE,
}
_PAYMENT_DONE = {Payment.Status.ANNULE, Payment.Status.ECHOUE}
_DEPOSIT_DONE = {Deposit.Status.ANNULEE, Deposit.Status.ECHOUEE, Deposit.Status.EXPIREE, Deposit.Status.LIBEREE}
_IDLE_STRIPE = {"requires_payment_method", "requires_confirmation", "canceled"}


def _is_unused_intent(intent, reservation, item, purpose):
    charge = intent.latest_charge
    return (
        intent.livemode is False
        and intent.status in _IDLE_STRIPE
        and intent.amount_received == 0
        and intent.amount_capturable == 0
        and (charge is None or (
            getattr(charge, "paid", None) is False and getattr(charge, "captured", None) is False
        ))
        and getattr(intent.metadata, "reservation_id", None) == str(reservation.pk)
        and getattr(intent.metadata, "purpose", None) == purpose
        and (purpose != "deposit" or getattr(intent.metadata, "deposit_id", None) == str(item.pk))
    )


@transaction.atomic
def cancel_abandoned_checkout(*, reservation_id, reference_time=None):
    now = reference_time or timezone.now()
    cutoff = now - timedelta(minutes=Reservation.DRAFT_HOLD_MINUTES)
    reservation = Reservation.objects.select_for_update().get(pk=reservation_id)
    already_cancelled = (
        reservation.status == Reservation.Status.ANNULEE
        and reservation.cancellation_source == Reservation.CancellationSource.SYSTEM
    )
    if (
        (reservation.status not in _UNPAID and not already_cancelled)
        or reservation.confirmed_at or reservation.updated_at > cutoff
        or reservation.inspections.exists()
        or Refund.objects.filter(Q(reservation=reservation) | Q(payment__reservation=reservation)).exists()
    ):
        return False

    payments = list(reservation.payments.select_for_update())
    deposits = list(reservation.deposits.select_for_update())
    if any(p.status == Payment.Status.REUSSI or p.updated_at > cutoff for p in payments):
        return False
    if any(d.status in {Deposit.Status.CAPTUREE, Deposit.Status.A_VERIFIER} or d.updated_at > cutoff for d in deposits):
        return False
    if already_cancelled and all(p.status in _PAYMENT_DONE for p in payments) and all(d.status in _DEPOSIT_DONE for d in deposits):
        return False

    references = []
    for payment in payments:
        if payment.stripe_payment_intent_id:
            if payment.provider != Payment.Provider.STRIPE:
                return False
            references.append((payment, "rental_payment"))
        elif payment.status not in {Payment.Status.CREE, Payment.Status.EN_ATTENTE, *_PAYMENT_DONE}:
            return False
    for deposit in deposits:
        if deposit.stripe_payment_intent_id:
            if deposit.mode != Deposit.Mode.STRIPE_TEST:
                return False
            references.append((deposit, "deposit"))
        elif deposit.status not in {Deposit.Status.CREE, Deposit.Status.EN_ATTENTE, *_DEPOSIT_DONE}:
            return False

    if references:
        key = settings.STRIPE_SECRET_KEY
        if not key.startswith("sk_test_"):
            return False
        client = stripe.StripeClient(key, http_client=stripe.RequestsClient(timeout=8))
        intents = []
        for item, purpose in references:
            intent = client.v1.payment_intents.retrieve(item.stripe_payment_intent_id, {"expand": ["latest_charge"]})
            if not _is_unused_intent(intent, reservation, item, purpose):
                return False
            intents.append((item, purpose, intent))
        for item, purpose, intent in intents:
            if intent.status != "canceled":
                intent = client.v1.payment_intents.cancel(
                    intent.id, {"cancellation_reason": "abandoned", "expand": ["latest_charge"]},
                    {"idempotency_key": f"abandoned-checkout:{reservation.pk}:{intent.id}"},
                )
            if intent.status != "canceled" or not _is_unused_intent(intent, reservation, item, purpose):
                return False

    # Bulk changes keep the local reconciliation atomic and avoid intermediate callbacks.
    reservation.payments.exclude(status=Payment.Status.ANNULE).exclude(
        status=Payment.Status.ECHOUE, stripe_payment_intent_id__isnull=True,
    ).update(
        status=Payment.Status.ANNULE, cancelled_at=now, updated_at=now,
    )
    reservation.deposits.exclude(status__in=_DEPOSIT_DONE).update(
        status=Deposit.Status.ANNULEE, authorization_expires_at=None, authorized_at=None, updated_at=now,
    )
    if not already_cancelled:
        Reservation.objects.filter(pk=reservation.pk).update(
            status=Reservation.Status.ANNULEE, cancelled_at=now,
            cancellation_reason="Paiement abandonné avant confirmation",
            cancellation_source=Reservation.CancellationSource.SYSTEM, updated_at=now,
        )
    return True


def reconcile_abandoned_checkouts(user_id, *, reference_time=None):
    now = reference_time or timezone.now()
    cutoff = now - timedelta(minutes=Reservation.DRAFT_HOLD_MINUTES)
    candidates = Reservation.objects.filter(
        client__user_id=user_id, confirmed_at__isnull=True, updated_at__lte=cutoff,
    ).filter(
        Q(status__in=_UNPAID) | Q(status=Reservation.Status.ANNULEE, cancellation_source=Reservation.CancellationSource.SYSTEM),
    ).order_by("pk")
    for reservation_id in candidates.values_list("pk", flat=True):
        try:
            cancel_abandoned_checkout(reservation_id=reservation_id, reference_time=now)
        except stripe.error.StripeError:
            # Keep the obligation open when Stripe cannot confirm a cancellation.
            continue
