from datetime import datetime, timedelta
from decimal import Decimal
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.test import TestCase
from django.urls import reverse
from rest_framework.test import APIClient

from accounts.models import ClientDocument
from interventions.models import Intervention
from invoicing.models import Invoice
from payments.models import Deposit, Payment
from reservations.models import Reservation
from reservations.tests import ReservationTestDataMixin


class ManagerDashboardTests(ReservationTestDataMixin, TestCase):
    def setUp(self):
        self.api = APIClient()
        self.url = reverse("common:management-dashboard")
        self.now = datetime(2026, 11, 22, 12, tzinfo=ZoneInfo("Europe/Brussels"))

    def test_only_active_managers_and_administrators_can_access_dashboard(self):
        self.assertEqual(self.api.get(self.url).status_code, 401)
        for user, expected in (
            (self.manager_user, 200),
            (self.admin_user, 200),
            (self.client_user_1, 403),
            (self.mechanic_user, 403),
            (self.cleaner_user, 403),
        ):
            with self.subTest(role=user.role.code):
                self.api.force_authenticate(user)
                self.assertEqual(self.api.get(self.url).status_code, expected)
        self.admin_user.is_active = False
        self.api.force_authenticate(self.admin_user)
        self.assertEqual(self.api.get(self.url).status_code, 403)

    def test_returns_open_counts_and_invoice_revenue_excluding_vat(self):
        self.api.force_authenticate(self.manager_user)
        ClientDocument.objects.filter(
            client=self.client_profile_1, document_type=ClientDocument.DocumentType.CARTE_IDENTITE,
        ).update(status=ClientDocument.Status.EN_ATTENTE)
        ClientDocument.objects.filter(
            client=self.client_profile_2, document_type=ClientDocument.DocumentType.CARTE_IDENTITE,
        ).update(status=ClientDocument.Status.EN_ATTENTE, is_active=False)
        reservation = self._create_reservation(status=Reservation.Status.A_CONTROLER)
        today = self.now.date()
        month_start = today.replace(day=1)
        year_start = today.replace(month=1, day=1)
        for invoice_type, invoice_status, issue_date, subtotal, vat, currency in (
            (Invoice.InvoiceType.LOCATION, Invoice.Status.ISSUED, month_start, "120.10", "25.22", "EUR"),
            (Invoice.InvoiceType.COMPLEMENTAIRE, Invoice.Status.PAID, today, "24.25", "5.09", "EUR"),
            (Invoice.InvoiceType.LOCATION, Invoice.Status.PAID, month_start - timedelta(days=1), "100.00", "21.00", "EUR"),
            (Invoice.InvoiceType.LOCATION, Invoice.Status.ISSUED, year_start, "200.00", "42.00", "EUR"),
            (Invoice.InvoiceType.LOCATION, Invoice.Status.ISSUED, year_start - timedelta(days=1), "500.00", "105.00", "EUR"),
            (Invoice.InvoiceType.LOCATION, Invoice.Status.ISSUED, today + timedelta(days=1), "500.00", "105.00", "EUR"),
            (Invoice.InvoiceType.LOCATION, Invoice.Status.CANCELLED, today, "500.00", "105.00", "EUR"),
            (Invoice.InvoiceType.LOCATION, Invoice.Status.DRAFT, today, "500.00", "105.00", "EUR"),
            (Invoice.InvoiceType.LOCATION, Invoice.Status.PAID, today, "500.00", "105.00", "USD"),
            (Invoice.InvoiceType.ANNULATION, Invoice.Status.ISSUED, today, "15.00", "0.00", "EUR"),
        ):
            # La facture complémentaire appartient à la même location.
            billed = (
                reservation if (invoice_type == Invoice.InvoiceType.COMPLEMENTAIRE or issue_date == month_start)
                else self._create_reservation(status=Reservation.Status.ANNULEE if invoice_type == Invoice.InvoiceType.ANNULATION
                                              else Reservation.Status.TERMINEE)
            )
            Invoice.objects.create(
                reservation=billed, client=billed.client, issue_date=issue_date, invoice_type=invoice_type,
                status=invoice_status, subtotal=Decimal(subtotal), tax_amount=Decimal(vat),
                total_amount=Decimal(subtotal) + Decimal(vat), currency=currency,
                billing_name="Client démo", billing_address="Rue démo",
            )
        Payment.objects.create(
            reservation=reservation, status=Payment.Status.REUSSI,
            amount=Decimal("145.32"), currency="EUR", succeeded_at=self.now,
        )
        Deposit.objects.create(
            reservation=reservation, status=Deposit.Status.CAPTUREE,
            amount=Decimal("500.00"), captured_amount=Decimal("29.34"),
            authorized_at=self.now, captured_at=self.now,
        )
        with patch("common.manager_dashboard.timezone.now", return_value=self.now):
            response = self.api.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Cache-Control"], "private, no-store")
        self.assertEqual(response.json(), {
            "pending_documents": 1,
            "available_vehicles": 1,
            "reservations_to_check": 1,
            "active_users": 6,
            "open_interventions": 0,
            "revenue": {
                "amount": "159.35", "year_amount": "459.35", "currency": "EUR",
                "period_start": "2026-11-01", "year_period_start": "2026-01-01",
                "period_end": "2026-11-22",
            },
        })

    def test_counts_active_accounts_and_interventions_that_are_still_open(self):
        self.api.force_authenticate(self.manager_user)
        self.client_user_2.is_active = False
        self.client_user_2.save(update_fields=["is_active"])

        for intervention_status in (
            Intervention.Status.A_ATTRIBUER,
            Intervention.Status.EN_COURS,
            Intervention.Status.EN_PAUSE,
            Intervention.Status.TERMINEE,
            Intervention.Status.ANNULEE,
        ):
            Intervention.objects.create(
                vehicle=self.vehicle_available, created_by=self.manager_user,
                assigned_to=self.mechanic_user,
                reference=f"DASHBOARD-{intervention_status}", intervention_type=Intervention.Type.MECANIQUE,
                status=intervention_status,
                started_at=self.now if intervention_status in {
                    Intervention.Status.EN_COURS, Intervention.Status.EN_PAUSE, Intervention.Status.TERMINEE,
                } else None,
            )
        response = self.api.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["active_users"], 5)
        self.assertEqual(response.json()["open_interventions"], 3)

    def test_excludes_current_overlaps_and_ignores_future_interventions(self):
        self.api.force_authenticate(self.manager_user)
        reservation = self._create_reservation(
            status=Reservation.Status.CONFIRMEE, start_at=self.now, end_at=self.now + timedelta(hours=1),
        )
        intervention = Intervention.objects.create(
            vehicle=self.vehicle_available, created_by=self.manager_user,
            reference="DASHBOARD-TEST", intervention_type=Intervention.Type.MECANIQUE,
            planned_start_at=self.now + timedelta(hours=1), planned_end_at=self.now + timedelta(hours=2),
        )
        with patch("common.manager_dashboard.timezone.now", return_value=self.now):
            self.assertEqual(self.api.get(self.url).json()["available_vehicles"], 0)
            Reservation.objects.filter(pk=reservation.pk).update(
                start_at=self.now - timedelta(hours=1), end_at=self.now,
            )
            self.assertEqual(self.api.get(self.url).json()["available_vehicles"], 1)
            Intervention.objects.filter(pk=intervention.pk).update(planned_start_at=self.now)
            self.assertEqual(self.api.get(self.url).json()["available_vehicles"], 0)
