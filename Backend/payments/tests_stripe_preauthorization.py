from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from inspections.services.departure import DepartureInspectionError, _assert_reservation_is_ready
from notifications.models import Notification
from reservations.models import Reservation
from reservations.serializers.management import ReservationManagementDetailSerializer
from reservations.tests import ReservationTestDataMixin
from rest_framework.test import APIClient

from payments.models import Deposit, Payment, StripeEvent
from payments.services.webhooks import process_stripe_event


@override_settings(STRIPE_SECRET_KEY="sk_test_mocked")
class StripePreauthorizationTests(ReservationTestDataMixin, TestCase):
    def setUp(self):
        self.reservation = self._create_reservation(status=Reservation.Status.EN_ATTENTE_CAUTION)
        self.reservation.deposit_amount = Decimal("500.00")
        self.reservation.save(update_fields=["deposit_amount"])
        self.api = APIClient()
        self.api.force_authenticate(self.client_user_1)
        self.url = reverse("reservations:reservation-deposit-authorize", kwargs={"pk": self.reservation.pk})

    def _deposit(self, status=Deposit.Status.EN_ATTENTE, **kwargs):
        return Deposit.objects.create(
            reservation=self.reservation, status=status, mode=Deposit.Mode.STRIPE_TEST,
            amount=self.reservation.deposit_amount, stripe_payment_intent_id="pi_hold", **kwargs,
        )

    def _rental_payment(self, status=Payment.Status.EN_ATTENTE):
        return Payment.objects.create(
            reservation=self.reservation, provider=Payment.Provider.STRIPE, amount=Decimal("80.00"),
            status=status, stripe_payment_intent_id="pi_rental",
        )

    def _rental_event(self, payment, outcome):
        return {
            "id": f"evt_{outcome}", "type": f"payment_intent.{outcome}", "data": {"object": {
                "id": payment.stripe_payment_intent_id, "amount": 8000, "amount_received": 8000,
                "currency": "eur", "metadata": {"reservation_id": str(self.reservation.pk)},
            }},
        }

    @staticmethod
    def _hold(amount=50000, *, status="requires_capture"):
        return SimpleNamespace(
            id="pi_hold", client_secret="mock_secret", status=status, livemode=False,
            currency="eur", capture_method="manual", amount_capturable=amount,
            latest_charge=SimpleNamespace(payment_method_details=SimpleNamespace(
                card=SimpleNamespace(capture_before=int((timezone.now() + timedelta(days=2)).timestamp())),
            )),
        )

    def test_stripe_hold_is_validated_once_then_rental_confirms(self):
        deposit = self._deposit()
        payment = self._rental_payment()
        with patch("payments.services.deposits.stripe.PaymentIntent.retrieve", return_value=self._hold()):
            for _ in range(2):
                response = self.api.post(self.url, {"mode": "STRIPE_TEST"}, format="json")
                self.assertEqual(response.status_code, 200, response.data)
                self.assertEqual(response.data["deposit_status"], Deposit.Status.AUTORISEE)
            for _ in range(2):
                process_stripe_event(self._rental_event(payment, "succeeded"))

        deposit.refresh_from_db()
        payment.refresh_from_db()
        self.reservation.refresh_from_db()
        self.assertIsNotNone(deposit.authorized_at)
        self.assertIsNotNone(deposit.authorization_expires_at)
        self.assertEqual(self.reservation.status, Reservation.Status.CONFIRMEE)
        self.assertEqual(payment.status, Payment.Status.REUSSI)
        self.assertEqual(Notification.objects.filter(
            notification_type="DEPOSIT_AUTHORIZED", related_object_type="deposit", related_object_id=deposit.pk,
        ).count(), 1)

    def test_refused_or_incomplete_hold_never_becomes_authorized(self):
        deposit = self._deposit()
        with patch("payments.services.deposits.stripe.PaymentIntent.retrieve") as retrieve:
            retrieve.return_value = self._hold(0, status="requires_payment_method")
            response = self.api.post(self.url, {"mode": "STRIPE_TEST"}, format="json")
            self.assertEqual(response.data["deposit_status"], Deposit.Status.EN_ATTENTE)
            retrieve.return_value = self._hold(49999)
            response = self.api.post(self.url, {"mode": "STRIPE_TEST"}, format="json")
            self.assertEqual(response.data["code"], "DEPOSIT_NOT_AUTHORIZED")
        deposit.refresh_from_db()
        self.assertIsNone(deposit.authorized_at)
        self.assertFalse(Notification.objects.filter(notification_type="DEPOSIT_AUTHORIZED").exists())

    def test_create_response_alone_cannot_mark_a_hold_authorized(self):
        with patch("payments.services.deposits.stripe.PaymentIntent.create", return_value=self._hold()):
            response = self.api.post(self.url, {"mode": "STRIPE_TEST"}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["deposit_status"], Deposit.Status.EN_ATTENTE)
        self.assertIsNone(response.data["authorized_at"])
        self.assertFalse(Notification.objects.filter(notification_type="DEPOSIT_AUTHORIZED").exists())

    def test_expired_hold_blocks_departure(self):
        self.reservation.status = Reservation.Status.CONFIRMEE
        self.reservation.confirmed_at = timezone.now()
        self.reservation.save(update_fields=["status", "confirmed_at"])
        self._rental_payment(Payment.Status.REUSSI)
        self._deposit(Deposit.Status.AUTORISEE, authorized_at=timezone.now() - timedelta(days=3),
                      authorization_expires_at=timezone.now() - timedelta(hours=1))
        with self.assertRaises(DepartureInspectionError) as error:
            _assert_reservation_is_ready(self.reservation)
        self.assertEqual(error.exception.code, "DEPOSIT_AUTHORIZATION_EXPIRED")

    def test_rental_refusal_cancels_hold_once_and_keeps_reservation_unconfirmed(self):
        deposit = self._deposit(Deposit.Status.AUTORISEE, authorized_at=timezone.now())
        payment = self._rental_payment()
        with patch("payments.services.deposits.stripe.PaymentIntent.retrieve",
                   side_effect=[SimpleNamespace(status="requires_payment_method"), self._hold()]), patch(
            "payments.services.deposits.stripe.PaymentIntent.cancel", return_value=SimpleNamespace(status="canceled"),
        ) as cancel:
            event = self._rental_event(payment, "payment_failed")
            process_stripe_event(event)
            process_stripe_event(event)
        cancel.assert_called_once()
        deposit.refresh_from_db()
        self.reservation.refresh_from_db()
        self.assertEqual(self.reservation.status, Reservation.Status.PAIEMENT_ECHOUE)
        self.assertEqual(deposit.status, Deposit.Status.ANNULEE)
        self.assertIsNone(deposit.released_at)

    def test_rental_success_without_authorization_is_refunded_and_never_confirms(self):
        self._deposit()
        payment = self._rental_payment()
        with patch("payments.services.webhooks.stripe.Refund.create",
                   return_value=SimpleNamespace(id="re_mock", status="succeeded")) as refund:
            process_stripe_event(self._rental_event(payment, "succeeded"))
        refund.assert_called_once()
        self.reservation.refresh_from_db()
        self.assertEqual(self.reservation.status, Reservation.Status.PAIEMENT_ECHOUE)
        self.assertIsNone(self.reservation.confirmed_at)

    def test_legacy_released_status_is_not_shown_as_release_without_stripe_charge(self):
        deposit = self._deposit(Deposit.Status.LIBEREE)
        StripeEvent.objects.create(
            stripe_event_id="evt_canceled_legacy", event_type="payment_intent.canceled",
            payload={"data": {"object": {"id": "pi_hold", "status": "canceled", "latest_charge": None}}},
        )
        self.assertEqual(
            ReservationManagementDetailSerializer().get_deposit_status(self.reservation), Deposit.Status.ANNULEE,
        )
        deposit.refresh_from_db()
        self.assertEqual(deposit.status, Deposit.Status.LIBEREE)

    def test_canceled_authorization_can_be_renewed_without_repaying(self):
        self.reservation.status = Reservation.Status.CONFIRMEE
        self.reservation.confirmed_at = timezone.now()
        self.reservation.save(update_fields=["status", "confirmed_at"])
        self._rental_payment(Payment.Status.REUSSI)
        deposit = self._deposit(Deposit.Status.AUTORISEE, authorized_at=timezone.now() - timedelta(days=8))
        with patch("payments.services.deposits.stripe.PaymentIntent.retrieve", return_value=self._hold(status="canceled")), patch(
            "payments.services.deposits.stripe.PaymentIntent.create",
            return_value=SimpleNamespace(id="pi_replacement_hold", status="requires_payment_method", client_secret="mock_secret"),
        ) as create:
            response = self.api.post(self.url, {"mode": "STRIPE_TEST"}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["deposit_status"], Deposit.Status.EN_ATTENTE)
        self.assertEqual(create.call_args.kwargs["amount"], 50000)
        deposit.refresh_from_db()
        self.reservation.refresh_from_db()
        self.assertEqual(deposit.status, Deposit.Status.EXPIREE)
        self.assertEqual(self.reservation.status, Reservation.Status.CONFIRMEE)
        self.assertEqual(self.reservation.payments.count(), 1)
