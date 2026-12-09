from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import stripe
from accounts.models import Role
from accounts.services import (
    check_vehicle_compatibility_for_client,
    validate_client_for_reservation,
)
from django.conf import settings
from django.db import transaction
from django.utils import timezone
from reservations.models import Reservation
from reservations.services.pricing import PricingError, calculate_price_simulation
from vehicles.models import Vehicle
from vehicles.services import AvailabilityValidationError, is_vehicle_available

from payments.models import Deposit, Payment
from payments.services.deposits import DepositAuthorizationError, assert_stripe_deposit_authorized

ALLOWED_PAYMENT_METHOD_TYPES = ["card", "bancontact"]
# La version permet de changer de clé d’idempotence si la configuration évolue.
PAYMENT_INTENT_CONFIGURATION_VERSION = "v2"


@dataclass
class PaymentIntentError(ValueError):
    code: str
    message: str
    details: dict[str, Any] | None = None

    def __str__(self) -> str:
        return self.message


def _raise_payment_intent_error(code: str, message: str, *, details: dict[str, Any] | None = None) -> None:
    raise PaymentIntentError(code=code, message=message, details=details)


def _amount_to_minor_units(amount: Decimal) -> int:
    return int((amount * Decimal(100)).quantize(Decimal(1)))


def _status_from_stripe(stripe_status: str) -> str:
    status_map = {
        "requires_payment_method": Payment.Status.EN_ATTENTE,
        "requires_confirmation": Payment.Status.EN_ATTENTE,
        "requires_action": Payment.Status.ACTION_REQUISE,
        "processing": Payment.Status.TRAITEMENT,
        "requires_capture": Payment.Status.TRAITEMENT,
        "succeeded": Payment.Status.REUSSI,
        "canceled": Payment.Status.ANNULE,
    }
    return status_map.get(stripe_status, Payment.Status.EN_ATTENTE)


def _is_reusable_stripe_status(stripe_status: str) -> bool:
    return stripe_status in {
        "requires_payment_method",
        "requires_confirmation",
        "requires_action",
        "processing",
        "requires_capture",
    }


def _assert_owner_and_role(*, reservation: Reservation, requested_by) -> None:
    if not requested_by or not getattr(requested_by, "is_authenticated", False):
        _raise_payment_intent_error("AUTH_REQUIRED", "Authentification requise.")

    role = getattr(requested_by, "role", None)
    role_code = getattr(role, "code", None)
    if role_code != Role.Code.CLIENT:
        _raise_payment_intent_error("INVALID_ROLE", "Le role CLIENT est requis.")

    owner = getattr(getattr(reservation, "client", None), "user", None)
    if owner is None or owner != requested_by:
        _raise_payment_intent_error("FORBIDDEN", "Vous ne pouvez payer que vos propres reservations.")


def _assert_profile_still_valid(reservation: Reservation) -> None:
    eligibility = validate_client_for_reservation(
        client=reservation.client,
        reservation_start_date=timezone.localtime(reservation.start_at).date(),
        reservation_end_date=timezone.localtime(reservation.end_at).date(),
    )
    if eligibility.is_eligible:
        return

    if "IDENTITY_CARD_BIRTH_DATE_UNVERIFIED" in eligibility.errors:
        _raise_payment_intent_error("PROFILE_NOT_ELIGIBLE", "Faites vérifier votre date de naissance par un gestionnaire.", details={"eligibility_errors": list(eligibility.errors)})
    if "IDENTITY_CARD_BIRTH_DATE_MISMATCH" in eligibility.errors:
        _raise_payment_intent_error("PROFILE_NOT_ELIGIBLE", "La date de naissance du profil diffère de celle vérifiée. Corrigez votre profil et contactez le gestionnaire.", details={"eligibility_errors": list(eligibility.errors)})
    if "UNDER_MINIMUM_AGE" in eligibility.errors:
        _raise_payment_intent_error("PROFILE_NOT_ELIGIBLE", "Vous devez avoir au moins 21 ans au début de la location.", details={"eligibility_errors": list(eligibility.errors)})

    if {"IDENTITY_CARD_EXPIRED", "DRIVING_LICENSE_EXPIRED"} & set(eligibility.errors):
        _raise_payment_intent_error(
            "PROFILE_NOT_ELIGIBLE",
            "Votre carte d'identité ou votre permis de conduire est expiré. "
            "Veuillez remplacer ce document pour réserver.",
            details={"eligibility_errors": list(eligibility.errors)},
        )

    _raise_payment_intent_error(
        "PROFILE_NOT_ELIGIBLE",
        "Le profil client n'est plus valide pour cette reservation.",
        details={"eligibility_errors": list(eligibility.errors)},
    )


def _assert_vehicle_compatible_with_license(reservation: Reservation) -> None:
    compatibility = check_vehicle_compatibility_for_client(
        client=reservation.client,
        vehicle=reservation.vehicle,
    )
    if not compatibility.is_compatible:
        _raise_payment_intent_error(
            compatibility.code or "VEHICLE_INCOMPATIBLE_WITH_LICENSE",
            compatibility.message or "Le vehicule est incompatible avec le permis du client.",
        )


def _assert_vehicle_still_available(reservation: Reservation) -> None:
    try:
        available = is_vehicle_available(
            vehicle=reservation.vehicle,
            start=reservation.start_at,
            end=reservation.end_at,
            reservation_queryset=Reservation.objects.exclude(pk=reservation.pk),
        )
    except AvailabilityValidationError as exc:
        _raise_payment_intent_error("RESERVATION_UNAVAILABLE", str(exc))
    if not available:
        _raise_payment_intent_error(
            "RESERVATION_UNAVAILABLE",
            "Le vehicule n'est plus disponible pour cette reservation.",
        )


def _assert_deposit_authorized(reservation: Reservation) -> None:
    now = timezone.now()
    deposit = (
        Deposit.objects.select_for_update()
        .filter(reservation=reservation, status=Deposit.Status.AUTORISEE, mode=Deposit.Mode.STRIPE_TEST)
        .order_by("-authorized_at", "-created_at")
        .first()
    )

    if deposit is None or deposit.amount != reservation.deposit_amount or deposit.currency != "EUR":
        _raise_payment_intent_error(
            "DEPOSIT_NOT_AUTHORIZED",
            "Une caution AUTORISEE est requise avant le paiement.",
        )

    if deposit.authorization_expires_at is not None and deposit.authorization_expires_at <= now:
        _raise_payment_intent_error(
            "DEPOSIT_AUTHORIZATION_EXPIRED",
            "La preautorisation de caution a expire.",
        )
    try:
        assert_stripe_deposit_authorized(deposit)
    except DepositAuthorizationError as exc:
        _raise_payment_intent_error(exc.code, exc.message)


def _recalculate_payable_amount(reservation: Reservation) -> Decimal:
    try:
        pricing = calculate_price_simulation(
            vehicle=reservation.vehicle,
            start_at=reservation.start_at,
            end_at=reservation.end_at,
            insurance_type=reservation.insurance_type,
            is_daily_rate_booking=reservation.is_daily_rate_booking,
        )
    except PricingError as exc:
        _raise_payment_intent_error(
            "PRICING_ERROR",
            "Impossible de recalculer le montant a payer.",
            details={"pricing_error": exc.code},
        )

    if pricing.total_amount < 0:
        _raise_payment_intent_error("INCONSISTENT_AMOUNT", "Le montant recalcule est incoherent.")

    return pricing.total_amount


def _build_idempotency_key(*, reservation_id: int, amount: Decimal) -> str:
    amount_version = _amount_to_minor_units(amount)
    return f"reservation-payment-{PAYMENT_INTENT_CONFIGURATION_VERSION}-{reservation_id}-{amount_version}"


def _matches_allowed_payment_method_types(payment_intent) -> bool:
    payment_method_types = list(getattr(payment_intent, "payment_method_types", []) or [])
    return payment_method_types == ALLOWED_PAYMENT_METHOD_TYPES


def _find_reusable_payment(*, reservation: Reservation, amount: Decimal) -> Payment | None:
    return (
        Payment.objects.select_for_update()
        .filter(
            reservation=reservation,
            provider=Payment.Provider.STRIPE,
            amount=amount,
            currency="EUR",
            status__in=[
                Payment.Status.EN_ATTENTE,
                Payment.Status.ACTION_REQUISE,
                Payment.Status.TRAITEMENT,
                Payment.Status.ECHOUE,
                Payment.Status.ANNULE,
            ],
            stripe_payment_intent_id__isnull=False,
        )
        .order_by("-created_at")
        .first()
    )


def _configure_stripe() -> None:
    stripe_secret_key = getattr(settings, "STRIPE_SECRET_KEY", "")
    if not stripe_secret_key:
        _raise_payment_intent_error(
            "STRIPE_NOT_CONFIGURED",
            "STRIPE_SECRET_KEY est requis pour creer un PaymentIntent.",
        )
    if not stripe_secret_key.startswith("sk_test_"):
        _raise_payment_intent_error(
            "STRIPE_TEST_ONLY",
            "Seules les cles Stripe Test (sk_test_) sont autorisees pour ce flux.",
        )
    stripe.api_key = stripe_secret_key


def _create_payment_intent(*, reservation: Reservation, payment: Payment, amount: Decimal, replaces=None):
    client_user = getattr(getattr(reservation, "client", None), "user", None)
    metadata = {
        "reservation_id": str(reservation.id),
        "user_id": str(getattr(client_user, "id", "")),
        "vehicle_id": str(reservation.vehicle_id),
        "insurance_type": str(reservation.insurance_type),
        "reservation_reference": reservation.reference,
        "payment_id": str(payment.id),
        "purpose": "rental_payment",
    }

    idempotency_key = _build_idempotency_key(reservation_id=reservation.id, amount=amount)
    if replaces is not None:
        idempotency_key = f"{idempotency_key}-replace-{replaces.pk}"
    try:
        return stripe.PaymentIntent.create(
            amount=_amount_to_minor_units(amount),
            currency="eur",
            payment_method_types=ALLOWED_PAYMENT_METHOD_TYPES,
            metadata=metadata,
            idempotency_key=idempotency_key,
        )
    except stripe.error.APIConnectionError:
        _raise_payment_intent_error(
            "STRIPE_UNAVAILABLE",
            "Stripe est temporairement indisponible.",
        )
    except stripe.error.StripeError as exc:
        _raise_payment_intent_error(
            "STRIPE_ERROR",
            "Erreur Stripe lors de la creation du PaymentIntent.",
            details={"stripe_error": str(exc)},
        )


CURRENT_RENTAL_TERMS_VERSION = "1.1"


def create_or_reuse_payment_intent(
    *,
    reservation,
    requested_by,
    rental_terms_accepted=False,
    rental_terms_version="",
):
    _configure_stripe()

    with transaction.atomic():
        reservation_locked = (
            Reservation.objects.select_for_update()
            .select_related("client", "client__user", "vehicle", "vehicle__brand", "vehicle__category")
            .get(pk=reservation.pk)
        )
        Vehicle.objects.select_for_update().get(pk=reservation_locked.vehicle_id)

        draft_expired = False
        if reservation_locked.status == Reservation.Status.BROUILLON:
            from reservations.services.expiration import (
                expire_draft_reservation_if_stale,
            )

            draft_expired = expire_draft_reservation_if_stale(reservation=reservation_locked, reference_time=timezone.now())

    # The expiration transition above must be committed on its own: raising inside the
    # same atomic block would roll back the cancellation together with the error.
    if draft_expired:
        _raise_payment_intent_error(
            "DRAFT_EXPIRED",
            "Le brouillon de reservation a expire (delai de 15 minutes depasse). Veuillez creer une nouvelle reservation.",
        )

    with transaction.atomic():
        reservation_locked = (
            Reservation.objects.select_for_update()
            .select_related("client", "client__user", "vehicle", "vehicle__brand", "vehicle__category")
            .get(pk=reservation.pk)
        )
        Vehicle.objects.select_for_update().get(pk=reservation_locked.vehicle_id)

        _assert_owner_and_role(reservation=reservation_locked, requested_by=requested_by)
        if reservation_locked.status not in {
            Reservation.Status.BROUILLON,
            Reservation.Status.EN_ATTENTE_CAUTION,
            Reservation.Status.EN_ATTENTE_PAIEMENT,
            Reservation.Status.PAIEMENT_ECHOUE,
        }:
            _raise_payment_intent_error(
                "RESERVATION_STATUS_NOT_COMPATIBLE",
                "Le statut de cette réservation ne permet pas de préparer un paiement.",
            )
        _assert_profile_still_valid(reservation_locked)
        _assert_vehicle_compatible_with_license(reservation_locked)
        _assert_vehicle_still_available(reservation_locked)
        _assert_deposit_authorized(reservation_locked)

        if rental_terms_accepted is not True or rental_terms_version != CURRENT_RENTAL_TERMS_VERSION:
            _raise_payment_intent_error(
                "RENTAL_TERMS_REQUIRED",
                "Acceptez la version actuelle des conditions générales de location avant de payer.",
            )
        if (
            not reservation_locked.rental_terms_accepted_at
            or reservation_locked.rental_terms_version != CURRENT_RENTAL_TERMS_VERSION
        ):
            reservation_locked.rental_terms_accepted_at = timezone.now()
            reservation_locked.rental_terms_version = CURRENT_RENTAL_TERMS_VERSION
            reservation_locked.save(update_fields=["rental_terms_accepted_at", "rental_terms_version"])

        payable_amount = _recalculate_payable_amount(reservation_locked)
        if reservation_locked.rental_amount != payable_amount:
            reservation_locked.rental_amount = payable_amount
            reservation_locked.save(update_fields=["rental_amount", "updated_at"])

        reusable_payment = _find_reusable_payment(reservation=reservation_locked, amount=payable_amount)
        if reusable_payment is not None:
            try:
                existing_pi = stripe.PaymentIntent.retrieve(reusable_payment.stripe_payment_intent_id)
            except stripe.error.APIConnectionError:
                _raise_payment_intent_error("STRIPE_UNAVAILABLE", "Stripe est temporairement indisponible.")
            except stripe.error.StripeError as exc:
                _raise_payment_intent_error(
                    "STRIPE_ERROR",
                    "Impossible de verifier le PaymentIntent existant.",
                    details={"stripe_error": str(exc)},
                )

            if existing_pi.status == "succeeded":
                return {"client_secret": existing_pi.client_secret, "payment_id": reusable_payment.id}
            if _is_reusable_stripe_status(existing_pi.status):
                if _matches_allowed_payment_method_types(existing_pi):
                    reusable_payment.status = _status_from_stripe(existing_pi.status)
                    reusable_payment.amount = payable_amount
                    reusable_payment.currency = "EUR"
                    reusable_payment.save(update_fields=["status", "amount", "currency", "updated_at"])

                    reservation_locked.status = Reservation.Status.EN_ATTENTE_PAIEMENT
                    reservation_locked.save(update_fields=["status", "updated_at"])

                    return {
                        "client_secret": getattr(existing_pi, "client_secret", None),
                        "payment_id": reusable_payment.id,
                    }

        payment = Payment.objects.create(
            reservation=reservation_locked,
            provider=Payment.Provider.STRIPE,
            amount=payable_amount,
            currency="EUR",
            status=Payment.Status.CREE,
        )

        payment_intent = _create_payment_intent(
            reservation=reservation_locked,
            payment=payment,
            amount=payable_amount,
            replaces=reusable_payment,
        )

        payment.status = _status_from_stripe(payment_intent.status)
        payment.amount = payable_amount
        payment.currency = "EUR"
        payment.stripe_payment_intent_id = payment_intent.id
        payment.failed_at = None
        payment.failure_code = None
        payment.failure_message = None
        payment.save(
            update_fields=[
                "status",
                "amount",
                "currency",
                "stripe_payment_intent_id",
                "failed_at",
                "failure_code",
                "failure_message",
                "updated_at",
            ]
        )

        reservation_locked.status = Reservation.Status.EN_ATTENTE_PAIEMENT
        reservation_locked.save(update_fields=["status", "updated_at"])

        return {
            "client_secret": getattr(payment_intent, "client_secret", None),
            "payment_id": payment.id,
        }
