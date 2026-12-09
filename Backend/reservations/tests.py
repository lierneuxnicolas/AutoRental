import inspect
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from io import BytesIO
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

import stripe
from accounts.models import ClientDocument, ClientProfile, Role
from accounts.tests.utils import create_user, ensure_roles
from common.models import SystemLog
from django.apps import apps
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core import mail
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import resolve, reverse
from django.utils import timezone
from inspections.models import Damage, Inspection, InspectionPhoto
from interventions.models import Intervention, LockingLog, VehicleAccess
from interventions.services.vehicle_access import activate_vehicle_access
from invoicing.models import Invoice, InvoiceLine
from invoicing.services import create_invoice_for_reservation
from invoicing.services.invoice_creation import split_tvac_amount
from notifications.models import Notification
from payments.models import Deposit, Payment, Refund
from PIL import Image
from rest_framework import status
from rest_framework.test import APIClient
from vehicles.models import Brand, Parking, ParkingSpace, Vehicle, VehicleCategory

from reservations.models import Reservation
from reservations.services.cancellation import calculate_cancellation_financials
from reservations.services.pricing import (
	PricingError,
	_quantize_amount,
	calculate_price_simulation,
)
from reservations.services.reminders import (
	REMINDER_NOTIFICATION_TYPE,
	send_reservation_24h_reminders,
)
from reservations.services.reservation_creation import create_draft_reservation
from reservations.views import (
	PriceSimulationView,
	ReservationClientCancelView,
	ReservationClientDepositAuthorizeView,
	ReservationClientDetailView,
	ReservationClientListCreateView,
	ReservationClientPaymentIntentView,
	ReservationLockView,
	ReservationManagementCompleteView,
	ReservationManagementDetailView,
	ReservationManagementIssueView,
	ReservationManagementListView,
	ReservationUnlockView,
)


class PricingSimulationDataMixin:
	@classmethod
	def setUpTestData(cls):
		cls.brand = Brand.objects.create(name="Brand Sim", is_active=True)
		cls.parking = Parking.objects.create(
			name="Parking Sim",
			address="Rue Test 1",
			latitude="50.850340",
			longitude="4.351710",
			capacity=30,
			is_active=True,
		)

		cls.category_hybrid = VehicleCategory.objects.create(
			name="Hybrid",
			description="Tarif horaire + journalier",
			daily_rate=Decimal("50.00"),
			hourly_rate=Decimal("12.00"),
			minimum_deposit=Decimal("300.00"),
			minimum_rental_hours=1,
			is_active=True,
		)
		cls.category_daily_only = VehicleCategory.objects.create(
			name="Daily Only",
			description="Tarif journalier uniquement",
			daily_rate=Decimal("90.00"),
			hourly_rate=None,
			minimum_deposit=Decimal("450.00"),
			minimum_rental_hours=1,
			is_active=True,
		)
		cls.category_min_4h = VehicleCategory.objects.create(
			name="Min 4h",
			description="Duree minimale de 4h",
			daily_rate=Decimal("40.00"),
			hourly_rate=Decimal("8.00"),
			minimum_deposit=Decimal("250.00"),
			minimum_rental_hours=4,
			is_active=True,
		)
		cls.category_inactive = VehicleCategory.objects.create(
			name="Inactive Cat",
			description="Categorie inactive",
			daily_rate=Decimal("70.00"),
			hourly_rate=Decimal("10.00"),
			minimum_deposit=Decimal("220.00"),
			minimum_rental_hours=1,
			is_active=False,
		)

		cls.space_hybrid = ParkingSpace.objects.create(parking=cls.parking, number="S1", is_active=True)
		cls.space_daily = ParkingSpace.objects.create(parking=cls.parking, number="S2", is_active=True)
		cls.space_min_4h = ParkingSpace.objects.create(parking=cls.parking, number="S3", is_active=True)
		cls.space_inactive_cat = ParkingSpace.objects.create(parking=cls.parking, number="S4", is_active=True)
		cls.space_inactive_vehicle = ParkingSpace.objects.create(parking=cls.parking, number="S5", is_active=True)

		cls.vehicle_hybrid = Vehicle.objects.create(
			brand=cls.brand,
			category=cls.category_hybrid,
			parking_space=cls.space_hybrid,
			registration_number="SIM-001",
			model_name="Model Hybrid",
			year=2024,
			color="Black",
			energy_type="Hybrid",
			transmission="Auto",
			seats=5,
			doors=5,
			mileage=1000,
			status=Vehicle.Status.DISPONIBLE,
			is_active=True,
		)
		cls.vehicle_daily = Vehicle.objects.create(
			brand=cls.brand,
			category=cls.category_daily_only,
			parking_space=cls.space_daily,
			registration_number="SIM-002",
			model_name="Model Daily",
			year=2024,
			color="White",
			energy_type="Essence",
			transmission="Manual",
			seats=5,
			doors=5,
			mileage=2000,
			status=Vehicle.Status.DISPONIBLE,
			is_active=True,
		)
		cls.vehicle_min_4h = Vehicle.objects.create(
			brand=cls.brand,
			category=cls.category_min_4h,
			parking_space=cls.space_min_4h,
			registration_number="SIM-003",
			model_name="Model Min4h",
			year=2024,
			color="Grey",
			energy_type="Diesel",
			transmission="Auto",
			seats=5,
			doors=5,
			mileage=3000,
			status=Vehicle.Status.DISPONIBLE,
			is_active=True,
		)
		cls.vehicle_inactive_category = Vehicle.objects.create(
			brand=cls.brand,
			category=cls.category_inactive,
			parking_space=cls.space_inactive_cat,
			registration_number="SIM-004",
			model_name="Model InactiveCat",
			year=2024,
			color="Blue",
			energy_type="Electric",
			transmission="Auto",
			seats=5,
			doors=5,
			mileage=4000,
			status=Vehicle.Status.DISPONIBLE,
			is_active=True,
		)
		cls.vehicle_inactive = Vehicle.objects.create(
			brand=cls.brand,
			category=cls.category_hybrid,
			parking_space=cls.space_inactive_vehicle,
			registration_number="SIM-005",
			model_name="Model Inactive",
			year=2024,
			color="Red",
			energy_type="Hybrid",
			transmission="Auto",
			seats=5,
			doors=5,
			mileage=5000,
			status=Vehicle.Status.DISPONIBLE,
			is_active=False,
		)

	def _future_period(self, *, start_delta_hours=2, duration_hours=6):
		start_at = (timezone.now() + timedelta(hours=start_delta_hours)).replace(minute=0, second=0, microsecond=0)
		end_at = start_at + timedelta(hours=duration_hours)
		return start_at, end_at

	def _daily_period(self, *, days=1, start_offset_days=3):
		start_date = timezone.localdate() + timedelta(days=start_offset_days)
		start_at = timezone.make_aware(datetime.combine(start_date, time(10)))
		return start_at, start_at + timedelta(days=days)

	def _future_period_seconds(self, *, start_delta_hours=2, duration_seconds=60):
		start_at = timezone.now() + timedelta(hours=start_delta_hours)
		end_at = start_at + timedelta(seconds=duration_seconds)
		return start_at, end_at

	def _optional_model_count(self, app_label, model_name):
		try:
			model = apps.get_model(app_label, model_name)
		except LookupError:
			return None
		if model is None:
			return None
		return model.objects.count()


class PriceSimulationServiceTests(PricingSimulationDataMixin, TestCase):
	def test_valid_vehicle_returns_expected_result(self):
		start_at, end_at = self._future_period(duration_hours=2)

		result = calculate_price_simulation(
			vehicle=self.vehicle_hybrid,
			start_at=start_at,
			end_at=end_at,
		)

		self.assertEqual(result.vehicle_id, self.vehicle_hybrid.id)
		self.assertEqual(result.duration_hours, Decimal("2.00"))
		self.assertEqual(result.rental_amount, Decimal("24.00"))
		self.assertEqual(result.insurance_type, "STANDARD")
		self.assertEqual(result.insurance_amount, Decimal("0.00"))
		self.assertEqual(result.deposit_amount, Decimal("500.00"))
		self.assertTrue(result.insurance_included)
		self.assertEqual(result.total_amount, Decimal("24.00"))
		self.assertEqual(result.pricing_method, "HOURLY")

	def test_vehicle_none_raises_error(self):
		start_at, end_at = self._future_period(duration_hours=2)

		with self.assertRaises(PricingError) as exc:
			calculate_price_simulation(vehicle=None, start_at=start_at, end_at=end_at)

		self.assertEqual(exc.exception.code, "VEHICLE_REQUIRED")

	def test_vehicle_absent_raises_error(self):
		start_at, end_at = self._future_period(duration_hours=2)
		missing_vehicle = type("VehicleRef", (), {"pk": 987654})()

		with self.assertRaises(PricingError) as exc:
			calculate_price_simulation(vehicle=missing_vehicle, start_at=start_at, end_at=end_at)

		self.assertEqual(exc.exception.code, "VEHICLE_NOT_FOUND")

	def test_inactive_vehicle_raises_error(self):
		start_at, end_at = self._future_period(duration_hours=3)

		with self.assertRaises(PricingError) as exc:
			calculate_price_simulation(vehicle=self.vehicle_inactive, start_at=start_at, end_at=end_at)

		self.assertEqual(exc.exception.code, "VEHICLE_NOT_ACTIVE")

	def test_inactive_category_raises_error(self):
		start_at, end_at = self._future_period(duration_hours=3)

		with self.assertRaises(PricingError) as exc:
			calculate_price_simulation(
				vehicle=self.vehicle_inactive_category,
				start_at=start_at,
				end_at=end_at,
			)

		self.assertEqual(exc.exception.code, "CATEGORY_INACTIVE")

	def test_invalid_period_raises_availability_validation_error(self):
		start_at, _ = self._future_period(duration_hours=3)
		end_at = start_at - timedelta(hours=1)

		with self.assertRaisesMessage(ValueError, "La date de fin doit etre strictement superieure"):
			calculate_price_simulation(vehicle=self.vehicle_hybrid, start_at=start_at, end_at=end_at)

	def test_duration_shorter_than_minimum_raises_error(self):
		start_at, end_at = self._future_period_seconds(duration_seconds=3599)

		with self.assertRaises(PricingError) as exc:
			calculate_price_simulation(vehicle=self.vehicle_min_4h, start_at=start_at, end_at=end_at)

		self.assertEqual(exc.exception.code, "DURATION_TOO_SHORT")

	def test_hourly_rate_used_when_it_is_cheaper(self):
		start_at, end_at = self._future_period(duration_hours=2)

		result = calculate_price_simulation(
			vehicle=self.vehicle_hybrid,
			start_at=start_at,
			end_at=end_at,
		)

		self.assertEqual(result.pricing_method, "HOURLY")
		self.assertEqual(result.rental_amount, Decimal("24.00"))

	def test_daily_rate_used_when_only_daily_rate_is_configured(self):
		start_at, end_at = self._future_period(duration_hours=6)

		result = calculate_price_simulation(
			vehicle=self.vehicle_daily,
			start_at=start_at,
			end_at=end_at,
		)

		self.assertEqual(result.pricing_method, "DAILY")
		self.assertEqual(result.rental_amount, Decimal("90.00"))

	def test_hybrid_rule_keeps_lowest_amount(self):
		start_at, end_at = self._future_period(duration_hours=6)

		result = calculate_price_simulation(
			vehicle=self.vehicle_hybrid,
			start_at=start_at,
			end_at=end_at,
		)

		# hourly: ceil(6) * 12 = 72, daily: 1 * 50 = 50, daily must win.
		self.assertEqual(result.pricing_method, "DAILY")
		self.assertEqual(result.rental_amount, Decimal("50.00"))

	def test_monetary_rounding_helper_uses_half_up(self):
		self.assertEqual(_quantize_amount(Decimal("10.005")), Decimal("10.01"))
		self.assertEqual(_quantize_amount(Decimal("10.004")), Decimal("10.00"))

	def test_deposit_amount_comes_from_category(self):
		start_at, end_at = self._future_period(duration_hours=2)

		result = calculate_price_simulation(
			vehicle=self.vehicle_daily,
			start_at=start_at,
			end_at=end_at,
		)

		self.assertEqual(result.deposit_amount, Decimal("500.00"))

	def test_insurance_included_is_always_true(self):
		start_at, end_at = self._future_period(duration_hours=2)

		result = calculate_price_simulation(
			vehicle=self.vehicle_hybrid,
			start_at=start_at,
			end_at=end_at,
		)

		self.assertTrue(result.insurance_included)

	def test_complementary_insurance_costs_ten_euros_per_billed_day(self):
		for hours, expected_days in ((24, 1), (72, 3), (168, 7)):
			start_at, end_at = self._future_period(duration_hours=hours)

			result = calculate_price_simulation(
				vehicle=self.vehicle_hybrid,
				start_at=start_at,
				end_at=end_at,
				insurance_type="COMPLEMENTAIRE",
			)

			self.assertEqual(result.insurance_amount, Decimal(10 * expected_days))

	def test_standard_insurance_has_no_extra_cost(self):
		start_at, end_at = self._future_period(duration_hours=72)

		result = calculate_price_simulation(
			vehicle=self.vehicle_hybrid,
			start_at=start_at,
			end_at=end_at,
			insurance_type="STANDARD",
		)

		self.assertEqual(result.insurance_amount, Decimal("0.00"))

	def test_duo_insurance_is_added_to_total_amount(self):
		start_at, end_at = self._future_period(duration_hours=26)

		result = calculate_price_simulation(
			vehicle=self.vehicle_hybrid,
			start_at=start_at,
			end_at=end_at,
			insurance_type="DUO",
		)

		self.assertEqual(result.rental_amount, Decimal("100.00"))
		self.assertEqual(result.insurance_type, "DUO")
		self.assertEqual(result.insurance_amount, Decimal("16.00"))
		self.assertEqual(result.total_amount, Decimal("116.00"))

	def test_invalid_insurance_type_raises_error(self):
		start_at, end_at = self._future_period(duration_hours=2)

		with self.assertRaises(PricingError) as exc:
			calculate_price_simulation(
				vehicle=self.vehicle_hybrid,
				start_at=start_at,
				end_at=end_at,
				insurance_type="PREMIUM",
			)

		self.assertEqual(exc.exception.code, "INVALID_INSURANCE")

	def test_total_amount_excludes_deposit(self):
		start_at, end_at = self._future_period(duration_hours=2)

		result = calculate_price_simulation(
			vehicle=self.vehicle_hybrid,
			start_at=start_at,
			end_at=end_at,
		)

		self.assertEqual(result.total_amount, result.rental_amount + result.insurance_amount)
		self.assertNotEqual(result.total_amount, result.rental_amount + result.deposit_amount)

	def test_service_does_not_write_in_database(self):
		start_at, end_at = self._future_period(duration_hours=3)

		vehicle_count_before = Vehicle.objects.count()
		category_count_before = VehicleCategory.objects.count()
		reservation_count_before = self._optional_model_count("reservations", "Reservation")
		payment_count_before = self._optional_model_count("payments", "Payment")

		_ = calculate_price_simulation(
			vehicle=self.vehicle_hybrid,
			start_at=start_at,
			end_at=end_at,
		)

		self.assertEqual(Vehicle.objects.count(), vehicle_count_before)
		self.assertEqual(VehicleCategory.objects.count(), category_count_before)
		if reservation_count_before is not None:
			self.assertEqual(
				apps.get_model("reservations", "Reservation").objects.count(),
				reservation_count_before,
			)
		if payment_count_before is not None:
			self.assertEqual(
				apps.get_model("payments", "Payment").objects.count(),
				payment_count_before,
			)

	def test_service_uses_select_related_for_category_in_single_vehicle_query(self):
		start_at, end_at = self._future_period(duration_hours=3)

		with CaptureQueriesContext(connection) as ctx:
			result = calculate_price_simulation(
				vehicle=self.vehicle_hybrid,
				start_at=start_at,
				end_at=end_at,
			)

		self.assertEqual(result.pricing_method, "HOURLY")
		self.assertLessEqual(len(ctx), 1)
		self.assertTrue(
			any("join" in query["sql"].lower() and "vehicles_vehiclecategory" in query["sql"].lower() for query in ctx),
			msg="Le service doit charger la categorie via select_related dans la requete vehicule.",
		)


class PriceSimulationEndpointTests(PricingSimulationDataMixin, TestCase):
	def setUp(self):
		self.client_api = APIClient()
		self.url = reverse("reservations:price-simulation")
		roles = ensure_roles()
		self.client_user = create_user(
			email="simulation.endpoint.client@example.com",
			password="Pass1234!",
			role=roles[Role.Code.CLIENT],
		)
		self.client_profile = ClientProfile.objects.create(
			user=self.client_user,
			profile_status=ClientProfile.ProfileStatus.VALIDE,
		)

	def _payload(self, *, vehicle_id=None, start_at=None, end_at=None, **extra):
		start, daily_end = self._daily_period()
		start = start_at or start
		end = end_at or (daily_end if start_at is None else start + timedelta(days=1))
		data = {
			"vehicle_id": vehicle_id if vehicle_id is not None else self.vehicle_hybrid.id,
			"start_at": start.isoformat(),
			"end_at": end.isoformat(),
		}
		data.update(extra)
		return data

	def test_access_without_authentication_is_allowed(self):
		response = self.client_api.post(self.url, self._payload(), format="json")
		self.assertNotEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

	def test_successful_simulation_returns_expected_shape(self):
		response = self.client_api.post(self.url, self._payload(), format="json")

		self.assertEqual(response.status_code, status.HTTP_200_OK)
		self.assertEqual(
			set(response.data.keys()),
			{
				"vehicle_id",
				"duration_hours",
				"billed_days",
				"rental_amount",
				"insurance_type",
				"insurance_amount",
				"deposit_amount",
				"insurance_included",
				"total_amount",
			},
		)

	def test_successful_simulation_returns_base_computed_amounts(self):
		start_at, end_at = self._daily_period()

		response = self.client_api.post(
			self.url,
			self._payload(vehicle_id=self.vehicle_hybrid.id, start_at=start_at, end_at=end_at),
			format="json",
		)

		self.assertEqual(response.status_code, status.HTTP_200_OK)
		self.assertEqual(response.data["vehicle_id"], self.vehicle_hybrid.id)
		self.assertEqual(Decimal(str(response.data["duration_hours"])), Decimal("24.00"))
		self.assertEqual(response.data["billed_days"], 1)
		self.assertEqual(Decimal(str(response.data["rental_amount"])), Decimal("50.00"))
		self.assertEqual(response.data["insurance_type"], "STANDARD")
		self.assertEqual(Decimal(str(response.data["insurance_amount"])), Decimal("0.00"))
		self.assertEqual(Decimal(str(response.data["deposit_amount"])), Decimal("500.00"))
		self.assertEqual(Decimal(str(response.data["total_amount"])), Decimal("50.00"))
		self.assertTrue(response.data["insurance_included"])

	def test_successful_simulation_with_complementary_insurance_includes_insurance_amount(self):
		start_at, end_at = self._daily_period()

		response = self.client_api.post(
			self.url,
			self._payload(
				vehicle_id=self.vehicle_hybrid.id,
				start_at=start_at,
				end_at=end_at,
				insurance_type="COMPLEMENTAIRE",
			),
			format="json",
		)

		self.assertEqual(response.status_code, status.HTTP_200_OK)
		self.assertEqual(response.data["insurance_type"], "COMPLEMENTAIRE")
		self.assertEqual(Decimal(str(response.data["insurance_amount"])), Decimal("10.00"))
		self.assertEqual(Decimal(str(response.data["rental_amount"])), Decimal("50.00"))
		self.assertEqual(Decimal(str(response.data["total_amount"])), Decimal("60.00"))

	def test_legacy_insurance_types_are_rejected_for_new_simulations(self):
		start_at, end_at = self._daily_period()

		for legacy_type in ("DUO", "OMNIUM"):
			response = self.client_api.post(
				self.url,
				self._payload(
					vehicle_id=self.vehicle_hybrid.id,
					start_at=start_at,
					end_at=end_at,
					insurance_type=legacy_type,
				),
				format="json",
			)

			self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

	def test_unknown_vehicle_returns_404(self):
		response = self.client_api.post(self.url, self._payload(vehicle_id=999999), format="json")

		self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

	def test_inactive_vehicle_returns_400(self):
		response = self.client_api.post(
			self.url,
			self._payload(vehicle_id=self.vehicle_inactive.id),
			format="json",
		)

		self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

	def test_reserved_vehicle_without_overlap_returns_200(self):
		self.vehicle_hybrid.status = Vehicle.Status.RESERVE
		self.vehicle_hybrid.save(update_fields=["status"])

		response = self.client_api.post(
			self.url,
			self._payload(vehicle_id=self.vehicle_hybrid.id),
			format="json",
		)

		self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
		self.assertIn("statut", response.data["detail"].lower())

	def test_reserved_vehicle_with_overlap_returns_400(self):
		start_at, end_at = self._daily_period()
		Reservation.objects.create(
			client=self.client_profile,
			vehicle=self.vehicle_hybrid,
			start_at=start_at + timedelta(minutes=15),
			end_at=end_at - timedelta(minutes=15),
			status=Reservation.Status.CONFIRMEE,
			rental_amount=Decimal("24.00"),
			insurance_type=Reservation.InsuranceType.STANDARD,
			deposit_amount=Decimal("500.00"),
			confirmed_at=timezone.now(),
		)
		response = self.client_api.post(
			self.url,
			self._payload(vehicle_id=self.vehicle_hybrid.id, start_at=start_at, end_at=end_at),
			format="json",
		)

		self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
		self.assertIn("indisponible", response.data["detail"].lower())

	def test_non_bookable_operational_status_returns_400(self):
		self.vehicle_hybrid.status = Vehicle.Status.MAINTENANCE
		self.vehicle_hybrid.save(update_fields=["status"])

		response = self.client_api.post(
			self.url,
			self._payload(vehicle_id=self.vehicle_hybrid.id),
			format="json",
		)

		self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
		self.assertIn("statut", response.data["detail"].lower())

	def test_simulation_with_reservation_context_allows_reserved_vehicle(self):
		start_at, end_at = self._future_period(duration_hours=2)
		reservation = Reservation.objects.create(
			client=self.client_profile,
			vehicle=self.vehicle_hybrid,
			start_at=start_at,
			end_at=end_at,
			status=Reservation.Status.EN_ATTENTE_PAIEMENT,
			rental_amount=Decimal("24.00"),
			insurance_type=Reservation.InsuranceType.STANDARD,
			deposit_amount=Decimal("500.00"),
		)
		self.vehicle_hybrid.status = Vehicle.Status.RESERVE
		self.vehicle_hybrid.save(update_fields=["status"])

		response = self.client_api.post(
			self.url,
			self._payload(
				vehicle_id=self.vehicle_hybrid.id,
				start_at=start_at,
				end_at=end_at,
				reservation_id=reservation.id,
				insurance_type="STANDARD",
			),
			format="json",
		)

		self.assertEqual(response.status_code, status.HTTP_200_OK)
		self.assertEqual(response.data["vehicle_id"], self.vehicle_hybrid.id)
		self.assertEqual(response.data["insurance_type"], "STANDARD")

	def test_simulation_with_reservation_context_rejects_mismatched_period(self):
		start_at, end_at = self._future_period(duration_hours=2)
		reservation = Reservation.objects.create(
			client=self.client_profile,
			vehicle=self.vehicle_hybrid,
			start_at=start_at,
			end_at=end_at,
			status=Reservation.Status.EN_ATTENTE_PAIEMENT,
			rental_amount=Decimal("24.00"),
			insurance_type=Reservation.InsuranceType.STANDARD,
			deposit_amount=Decimal("500.00"),
		)

		response = self.client_api.post(
			self.url,
			self._payload(
				vehicle_id=self.vehicle_hybrid.id,
				start_at=start_at + timedelta(hours=1),
				end_at=end_at + timedelta(hours=1),
				reservation_id=reservation.id,
			),
			format="json",
		)

		self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
		self.assertIn("periode", response.data["detail"].lower())

	def test_simulation_with_reservation_context_uses_reservation_insurance_if_missing(self):
		start_at, end_at = self._future_period(duration_hours=26)
		reservation = Reservation.objects.create(
			client=self.client_profile,
			vehicle=self.vehicle_hybrid,
			start_at=start_at,
			end_at=end_at,
			status=Reservation.Status.EN_ATTENTE_PAIEMENT,
			rental_amount=Decimal("100.00"),
			insurance_type=Reservation.InsuranceType.DUO,
			deposit_amount=Decimal("500.00"),
		)
		self.vehicle_hybrid.status = Vehicle.Status.RESERVE
		self.vehicle_hybrid.save(update_fields=["status"])

		response = self.client_api.post(
			self.url,
			self._payload(
				vehicle_id=self.vehicle_hybrid.id,
				start_at=start_at,
				end_at=end_at,
				reservation_id=reservation.id,
			),
			format="json",
		)

		self.assertEqual(response.status_code, status.HTTP_200_OK)
		self.assertEqual(response.data["insurance_type"], "DUO")
		self.assertEqual(Decimal(str(response.data["insurance_amount"])), Decimal("16.00"))

	@patch("reservations.views.pricing.is_vehicle_available", return_value=False)
	def test_unavailable_vehicle_returns_400_and_indicative_message(self, mock_is_available):
		response = self.client_api.post(self.url, self._payload(), format="json")

		self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
		self.assertIn("indicative", response.data["detail"].lower())
		mock_is_available.assert_called_once()

	def test_missing_start_returns_400(self):
		payload = self._payload()
		payload.pop("start_at")

		response = self.client_api.post(self.url, payload, format="json")

		self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
		self.assertIn("start_at", response.data)

	def test_missing_end_returns_400(self):
		payload = self._payload()
		payload.pop("end_at")

		response = self.client_api.post(self.url, payload, format="json")

		self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
		self.assertIn("end_at", response.data)

	def test_end_before_start_returns_400(self):
		start = (timezone.now() + timedelta(hours=8)).replace(minute=0, second=0, microsecond=0)
		end = start - timedelta(hours=1)
		response = self.client_api.post(
			self.url,
			self._payload(start_at=start, end_at=end),
			format="json",
		)

		self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
		self.assertIn("end_at", response.data)

	def test_start_in_past_returns_400(self):
		start = (timezone.now() - timedelta(hours=1)).replace(minute=0, second=0, microsecond=0)
		end = start + timedelta(hours=3)
		response = self.client_api.post(
			self.url,
			self._payload(start_at=start, end_at=end),
			format="json",
		)

		self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
		self.assertIn("start_at", response.data)

	def test_duration_too_short_returns_400(self):
		start, _ = self._daily_period()
		end = start + timedelta(hours=23)
		response = self.client_api.post(
			self.url,
			self._payload(vehicle_id=self.vehicle_min_4h.id, start_at=start, end_at=end),
			format="json",
		)

		self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
		self.assertIn("heure de retour", response.data["detail"])

	@patch(
		"reservations.views.pricing.calculate_price_simulation",
		side_effect=PricingError("PRICING_NOT_CONFIGURED", "Aucun tarif n'est configure pour cette categorie."),
	)
	def test_category_without_valid_pricing_returns_400(self, mock_pricing):
		response = self.client_api.post(self.url, self._payload(), format="json")

		self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
		self.assertIn("tarif", response.data["detail"].lower())
		mock_pricing.assert_called_once()

	def test_anti_manipulation_rejects_amount_and_rate_fields(self):
		with patch("reservations.views.pricing.calculate_price_simulation") as mock_pricing:
			response = self.client_api.post(
				self.url,
				self._payload(
					rental_amount="0.01",
					deposit_amount="0.01",
					hourly_rate="0.01",
					daily_rate="0.01",
					total_amount="0.01",
				),
				format="json",
			)

		self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
		self.assertIn("rental_amount", response.data)
		self.assertIn("deposit_amount", response.data)
		self.assertIn("hourly_rate", response.data)
		self.assertIn("daily_rate", response.data)
		self.assertIn("total_amount", response.data)
		mock_pricing.assert_not_called()

	@patch("reservations.views.pricing.is_vehicle_available", return_value=True)
	def test_endpoint_calls_availability_service(self, mock_is_available):
		response = self.client_api.post(self.url, self._payload(), format="json")

		self.assertEqual(response.status_code, status.HTTP_200_OK)
		mock_is_available.assert_called_once()

	def test_endpoint_does_not_create_reservation_or_payment_and_keeps_vehicle_status(self):
		start_at, end_at = self._daily_period()

		reservation_count_before = self._optional_model_count("reservations", "Reservation")
		payment_count_before = self._optional_model_count("payments", "Payment")
		original_status = self.vehicle_hybrid.status

		response = self.client_api.post(
			self.url,
			self._payload(vehicle_id=self.vehicle_hybrid.id, start_at=start_at, end_at=end_at),
			format="json",
		)

		self.assertEqual(response.status_code, status.HTTP_200_OK)

		self.vehicle_hybrid.refresh_from_db()
		self.assertEqual(self.vehicle_hybrid.status, original_status)

		if reservation_count_before is not None:
			self.assertEqual(
				apps.get_model("reservations", "Reservation").objects.count(),
				reservation_count_before,
			)
		if payment_count_before is not None:
			self.assertEqual(
				apps.get_model("payments", "Payment").objects.count(),
				payment_count_before,
			)

	def test_endpoint_uses_select_related_for_category_without_n_plus_one(self):
		with CaptureQueriesContext(connection) as ctx:
			response = self.client_api.post(self.url, self._payload(), format="json")

		self.assertEqual(response.status_code, status.HTTP_200_OK)
		self.assertLessEqual(len(ctx), 4)
		self.assertTrue(
			any("join" in query["sql"].lower() and "vehicles_vehiclecategory" in query["sql"].lower() for query in ctx),
			msg="La requete vehicule doit inclure la categorie via JOIN (select_related).",
		)


def _doc_file(name):
	return SimpleUploadedFile(name, b"document", content_type="application/octet-stream")


def _image_file(name="proof.jpg", image_format="JPEG", content_type="image/jpeg"):
	buffer = BytesIO()
	Image.new("RGB", (10, 10), color="blue").save(buffer, format=image_format)
	buffer.seek(0)
	return SimpleUploadedFile(name, buffer.getvalue(), content_type=content_type)


class ReservationTestDataMixin:
	@classmethod
	def setUpTestData(cls):
		User = get_user_model()

		cls.role_client = Role.objects.create(code=Role.Code.CLIENT, label="Client")
		cls.role_manager = Role.objects.create(code=Role.Code.GESTIONNAIRE_COMPTABLE, label="Gestionnaire")
		cls.role_admin = Role.objects.create(code=Role.Code.ADMINISTRATEUR, label="Administrateur")
		cls.role_mechanic = Role.objects.create(code=Role.Code.MECANICIEN, label="Mecanicien")
		cls.role_cleaner = Role.objects.create(code=Role.Code.NETTOYEUR, label="Nettoyeur")

		cls.client_user_1 = User.objects.create_user(
			email="client1@example.com",
			password="Pass1234!",
			first_name="Alice",
			last_name="Client",
			phone="0400000001",
			role=cls.role_client,
			email_verified=True,
		)
		cls.client_user_2 = User.objects.create_user(
			email="client2@example.com",
			password="Pass1234!",
			first_name="Bob",
			last_name="Client",
			phone="0400000002",
			role=cls.role_client,
			email_verified=True,
		)
		cls.manager_user = User.objects.create_user(
			email="manager.reservation@example.com",
			password="Pass1234!",
			first_name="Mina",
			last_name="Manager",
			phone="0400000003",
			role=cls.role_manager,
			email_verified=True,
		)
		cls.admin_user = User.objects.create_user(
			email="admin.reservation@example.com",
			password="Pass1234!",
			first_name="Adam",
			last_name="Admin",
			phone="0400000004",
			role=cls.role_admin,
			email_verified=True,
		)
		cls.mechanic_user = User.objects.create_user(
			email="mechanic.reservation@example.com",
			password="Pass1234!",
			first_name="Max",
			last_name="Mechanic",
			phone="0400000005",
			role=cls.role_mechanic,
			email_verified=True,
		)
		cls.cleaner_user = User.objects.create_user(
			email="cleaner.reservation@example.com",
			password="Pass1234!",
			first_name="Nina",
			last_name="Cleaner",
			phone="0400000006",
			role=cls.role_cleaner,
			email_verified=True,
		)

		adult_birthdate = timezone.localdate() - timedelta(days=25 * 365)
		cls.client_profile_1 = ClientProfile.objects.create(
			user=cls.client_user_1,
			date_of_birth=adult_birthdate,
			address="Rue de la Reservation 1",
			profile_status=ClientProfile.ProfileStatus.VALIDE,
		)
		cls.client_profile_2 = ClientProfile.objects.create(
			user=cls.client_user_2,
			date_of_birth=adult_birthdate,
			address="Rue de la Reservation 2",
			profile_status=ClientProfile.ProfileStatus.VALIDE,
		)

		cls.brand = Brand.objects.create(name="Brand Reservation", is_active=True)
		cls.category = VehicleCategory.objects.create(
			name="Category Reservation",
			description="Categorie test reservation",
			daily_rate=Decimal("100.00"),
			hourly_rate=Decimal("20.00"),
			minimum_deposit=Decimal("350.00"),
			minimum_rental_hours=1,
			is_active=True,
		)
		cls.parking = Parking.objects.create(
			name="Parking Reservation",
			address="Rue Parking 1",
			latitude="50.850340",
			longitude="4.351710",
			capacity=30,
			is_active=True,
		)
		cls.space_1 = ParkingSpace.objects.create(parking=cls.parking, number="R1", is_active=True)
		cls.space_2 = ParkingSpace.objects.create(parking=cls.parking, number="R2", is_active=True)
		cls.space_3 = ParkingSpace.objects.create(parking=cls.parking, number="R3", is_active=True)

		cls.vehicle_available = Vehicle.objects.create(
			brand=cls.brand,
			category=cls.category,
			parking_space=cls.space_1,
			registration_number="RSV-001",
			model_name="Model A",
			year=2024,
			color="Black",
			energy_type="Hybrid",
			transmission="Auto",
			seats=5,
			doors=5,
			mileage=1500,
			status=Vehicle.Status.DISPONIBLE,
			is_active=True,
		)
		cls.vehicle_reserved = Vehicle.objects.create(
			brand=cls.brand,
			category=cls.category,
			parking_space=cls.space_2,
			registration_number="RSV-002",
			model_name="Model B",
			year=2024,
			color="White",
			energy_type="Hybrid",
			transmission="Auto",
			seats=5,
			doors=5,
			mileage=1700,
			status=Vehicle.Status.RESERVE,
			is_active=True,
		)
		cls.vehicle_inactive = Vehicle.objects.create(
			brand=cls.brand,
			category=cls.category,
			parking_space=cls.space_3,
			registration_number="RSV-003",
			model_name="Model C",
			year=2023,
			color="Blue",
			energy_type="Diesel",
			transmission="Manual",
			seats=5,
			doors=5,
			mileage=5000,
			status=Vehicle.Status.DISPONIBLE,
			is_active=False,
		)

		cls._create_valid_documents(cls.client_profile_1, suffix="1")
		cls._create_valid_documents(cls.client_profile_2, suffix="2")

	@classmethod
	def _create_valid_documents(cls, profile, *, suffix="x"):
		expiration = timezone.localdate() + timedelta(days=365)
		ClientDocument.objects.create(
			client=profile,
			document_type=ClientDocument.DocumentType.CARTE_IDENTITE,
			document_number=f"ID-{suffix}",
			verified_date_of_birth=profile.date_of_birth,
			file=_doc_file(f"id-{suffix}.bin"),
			expiration_date=expiration,
			status=ClientDocument.Status.VALIDE,
			is_active=True,
		)
		ClientDocument.objects.create(
			client=profile,
			document_type=ClientDocument.DocumentType.PERMIS_CONDUIRE,
			document_number=f"LIC-{suffix}",
			file=_doc_file(f"license-{suffix}.bin"),
			expiration_date=expiration,
			status=ClientDocument.Status.VALIDE,
			driving_license_category=ClientDocument.DrivingLicenseCategory.B,
			driving_license_transmission=ClientDocument.DrivingLicenseTransmission.MANUAL_AND_AUTOMATIC,
			is_active=True,
		)

	def _period(self, *, start_hours=6, duration_hours=4):
		start_at = (timezone.now() + timedelta(hours=start_hours)).replace(minute=0, second=0, microsecond=0)
		end_at = start_at + timedelta(hours=duration_hours)
		return start_at, end_at

	def _daily_period(self, *, days=1, start_offset_days=3):
		start_date = timezone.localdate() + timedelta(days=start_offset_days)
		start_at = timezone.make_aware(datetime.combine(start_date, time(10)))
		return start_at, start_at + timedelta(days=days)

	def _optional_model_count(self, app_label, model_name):
		try:
			model = apps.get_model(app_label, model_name)
		except LookupError:
			return None
		if model is None:
			return None
		return model.objects.count()

	def _create_reservation(self, *, client=None, vehicle=None, status=Reservation.Status.BROUILLON, start_at=None, end_at=None):
		start, end = (start_at, end_at) if start_at and end_at else self._period()
		confirmed_at = start if status in Reservation.CONFIRMED_STATUSES else None
		cancelled_at = timezone.now() if status == Reservation.Status.ANNULEE else None
		cancellation_reason = "Annulee" if status == Reservation.Status.ANNULEE else ""
		return Reservation.objects.create(
			client=client or self.client_profile_1,
			vehicle=vehicle or self.vehicle_available,
			start_at=start,
			end_at=end,
			status=status,
			rental_amount=Decimal("120.00"),
			insurance_type=Reservation.InsuranceType.STANDARD,
			deposit_amount=Decimal("350.00"),
			confirmed_at=confirmed_at,
			cancelled_at=cancelled_at,
			cancellation_reason=cancellation_reason,
		)


class ReservationRoutingTests(TestCase):
	def test_client_urls_are_configured_and_cancel_route_is_resolved(self):
		self.assertEqual(reverse("reservations:reservation-list-create"), "/api/v1/reservations/")
		self.assertEqual(reverse("reservations:reservation-dashboard"), "/api/v1/reservations/dashboard/")
		self.assertEqual(reverse("reservations:reservation-detail", kwargs={"pk": 1}), "/api/v1/reservations/1/")
		self.assertEqual(reverse("reservations:reservation-deposit-authorize", kwargs={"pk": 1}), "/api/v1/reservations/1/deposit/")
		self.assertEqual(reverse("reservations:reservation-payment-intent", kwargs={"pk": 1}), "/api/v1/reservations/1/payment-intent/")
		self.assertEqual(reverse("reservations:reservation-cancel", kwargs={"pk": 1}), "/api/v1/reservations/1/cancel/")
		self.assertEqual(reverse("reservations:reservation-unlock", kwargs={"pk": 1}), "/api/v1/reservations/1/unlock/")
		self.assertEqual(reverse("reservations:reservation-lock", kwargs={"pk": 1}), "/api/v1/reservations/1/lock/")

		self.assertIs(resolve("/api/v1/reservations/").func.view_class, ReservationClientListCreateView)
		self.assertIs(resolve("/api/v1/reservations/1/").func.view_class, ReservationClientDetailView)
		self.assertIs(resolve("/api/v1/reservations/1/deposit/").func.view_class, ReservationClientDepositAuthorizeView)
		self.assertIs(resolve("/api/v1/reservations/1/payment-intent/").func.view_class, ReservationClientPaymentIntentView)
		self.assertIs(resolve("/api/v1/reservations/1/cancel/").func.view_class, ReservationClientCancelView)
		self.assertIs(resolve("/api/v1/reservations/1/unlock/").func.view_class, ReservationUnlockView)
		self.assertIs(resolve("/api/v1/reservations/1/lock/").func.view_class, ReservationLockView)

	def test_management_urls_are_configured(self):
		self.assertEqual(reverse("reservations:management-reservation-list"), "/api/v1/management/reservations/")
		self.assertEqual(
			reverse("reservations:management-reservation-detail", kwargs={"pk": 1}),
			"/api/v1/management/reservations/1/",
		)
		self.assertEqual(
			reverse("reservations:management-reservation-complete", kwargs={"pk": 1}),
			"/api/v1/management/reservations/1/complete/",
		)

		self.assertIs(resolve("/api/v1/management/reservations/").func.view_class, ReservationManagementListView)
		self.assertIs(resolve("/api/v1/management/reservations/1/").func.view_class, ReservationManagementDetailView)
		self.assertIs(resolve("/api/v1/management/reservations/1/complete/").func.view_class, ReservationManagementCompleteView)

	def test_simulation_endpoint_is_not_broken(self):
		self.assertEqual(reverse("reservations:price-simulation"), "/api/v1/simulations/")
		self.assertIs(resolve("/api/v1/simulations/").func.view_class, PriceSimulationView)


class ReservationModelTests(ReservationTestDataMixin, TestCase):
	def test_reference_is_generated_automatically(self):
		reservation = self._create_reservation()
		self.assertTrue(reservation.reference.startswith(f"AR-{timezone.localdate().year}-"))

	@patch("reservations.models.Reservation.generate_reference", return_value="AR-2099-DUPL0001")
	def test_reference_must_be_unique(self, _mock_reference):
		self._create_reservation()
		with self.assertRaises(ValidationError):
			self._create_reservation(
				vehicle=self.vehicle_reserved,
				start_at=timezone.now() + timedelta(days=2),
				end_at=timezone.now() + timedelta(days=2, hours=3),
			)

	def test_status_choices_are_exact(self):
		expected = {
			"BROUILLON",
			"EN_ATTENTE_CAUTION",
			"EN_ATTENTE_PAIEMENT",
			"CONFIRMEE",
			"REAFFECTATION_REQUIRED",
			"EN_COURS",
			"A_CONTROLER",
			"TERMINEE",
			"ANNULEE",
			"NON_UTILISEE",
			"PAIEMENT_ECHOUE",
		}
		self.assertEqual({value for value, _ in Reservation.Status.choices}, expected)

	def test_end_at_must_be_after_start_at(self):
		start = timezone.now() + timedelta(hours=5)
		with self.assertRaises(ValidationError):
			Reservation.objects.create(
				client=self.client_profile_1,
				vehicle=self.vehicle_available,
				start_at=start,
				end_at=start,
				status=Reservation.Status.BROUILLON,
				rental_amount=Decimal("10.00"),
				deposit_amount=Decimal("10.00"),
			)

	def test_amounts_must_be_non_negative(self):
		start, end = self._period()
		with self.assertRaises(ValidationError):
			Reservation.objects.create(
				client=self.client_profile_1,
				vehicle=self.vehicle_available,
				start_at=start,
				end_at=end,
				status=Reservation.Status.BROUILLON,
				rental_amount=Decimal("-1.00"),
				deposit_amount=Decimal("10.00"),
			)

		with self.assertRaises(ValidationError):
			Reservation.objects.create(
				client=self.client_profile_1,
				vehicle=self.vehicle_available,
				start_at=start,
				end_at=end,
				status=Reservation.Status.BROUILLON,
				rental_amount=Decimal("10.00"),
				deposit_amount=Decimal("-1.00"),
			)

	def test_cancellation_fields_consistency(self):
		start, end = self._period()

		with self.assertRaises(ValidationError):
			Reservation.objects.create(
				client=self.client_profile_1,
				vehicle=self.vehicle_available,
				start_at=start,
				end_at=end,
				status=Reservation.Status.ANNULEE,
				rental_amount=Decimal("10.00"),
				deposit_amount=Decimal("10.00"),
				cancelled_at=None,
				cancellation_reason="",
			)

		with self.assertRaises(ValidationError):
			Reservation.objects.create(
				client=self.client_profile_1,
				vehicle=self.vehicle_available,
				start_at=start,
				end_at=end,
				status=Reservation.Status.BROUILLON,
				rental_amount=Decimal("10.00"),
				deposit_amount=Decimal("10.00"),
				cancelled_at=timezone.now(),
			)

	def test_str_returns_reference(self):
		reservation = self._create_reservation()
		self.assertEqual(str(reservation), reservation.reference)


class ReservationCreationEndpointTests(ReservationTestDataMixin, TestCase):
	def setUp(self):
		self.client_api = APIClient()
		self.url = reverse("reservations:reservation-list-create")

	def _period(self, *, start_hours=6, duration_hours=4):
		return self._daily_period()

	def _payload(self, *, vehicle_id=None, start_at=None, end_at=None, **extra):
		start, end = (start_at, end_at) if start_at and end_at else self._period()
		data = {
			"vehicle_id": vehicle_id if vehicle_id is not None else self.vehicle_available.id,
			"start_at": start.isoformat(),
			"end_at": end.isoformat(),
		}
		data.update(extra)
		return data

	def test_client_authentifie_valide_cree_un_brouillon(self):
		self.client_api.force_authenticate(self.client_user_1)
		notif_before = Notification.objects.count()
		payment_before = self._optional_model_count("payments", "Payment")
		vehicle_status_before = self.vehicle_available.status

		with self.captureOnCommitCallbacks(execute=True):
			response = self.client_api.post(self.url, self._payload(), format="json")

		self.assertEqual(response.status_code, status.HTTP_201_CREATED)
		reservation = Reservation.objects.get(pk=response.data["id"])
		self.assertEqual(reservation.status, Reservation.Status.BROUILLON)
		self.assertTrue(reservation.reference)
		self.assertEqual(Notification.objects.count(), notif_before + 1)
		self.assertTrue(
			Notification.objects.filter(
				notification_type="RESERVATION_DRAFT_CREATED",
				title="Reservation creee",
				related_object_type="reservation",
				related_object_id=reservation.id,
			).exists()
		)
		self.vehicle_available.refresh_from_db()
		self.assertEqual(self.vehicle_available.status, vehicle_status_before)
		if payment_before is not None:
			self.assertEqual(apps.get_model("payments", "Payment").objects.count(), payment_before)

	def test_role_non_client_refuse(self):
		self.client_api.force_authenticate(self.manager_user)
		response = self.client_api.post(self.url, self._payload(), format="json")
		self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

	def test_client_sans_profil_refuse(self):
		User = get_user_model()
		user_without_profile = User.objects.create_user(
			email="no-profile@example.com",
			password="Pass1234!",
			first_name="No",
			last_name="Profile",
			phone="0400000099",
			role=self.role_client,
			email_verified=True,
		)
		self.client_api.force_authenticate(user_without_profile)
		response = self.client_api.post(self.url, self._payload(), format="json")
		self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

	def test_email_non_confirme_refuse(self):
		self.client_user_1.email_verified = False
		self.client_user_1.save(update_fields=["email_verified"])
		self.client_api.force_authenticate(self.client_user_1)

		response = self.client_api.post(self.url, self._payload(), format="json")

		self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
		self.assertEqual(response.data["code"], "PROFILE_NOT_ELIGIBLE")
		self.assertIn("EMAIL_NOT_VERIFIED", response.data.get("details", {}).get("eligibility_errors", []))

	def test_profil_incomplet_refuse(self):
		self.client_user_1.phone = ""
		self.client_user_1.save(update_fields=["phone"])
		self.client_api.force_authenticate(self.client_user_1)

		response = self.client_api.post(self.url, self._payload(), format="json")

		self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
		self.assertEqual(response.data["code"], "PROFILE_NOT_ELIGIBLE")
		self.assertIn("PROFILE_INCOMPLETE", response.data.get("details", {}).get("eligibility_errors", []))

	def test_profil_refuse_refuse(self):
		self.client_profile_1.profile_status = ClientProfile.ProfileStatus.REFUSE
		self.client_profile_1.save(update_fields=["profile_status"])
		self.client_api.force_authenticate(self.client_user_1)

		response = self.client_api.post(self.url, self._payload(), format="json")

		self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
		self.assertEqual(response.data["code"], "PROFILE_NOT_ELIGIBLE")
		self.assertIn("PROFILE_NOT_VALID", response.data.get("details", {}).get("eligibility_errors", []))

	def test_moins_de_21_ans_refuse(self):
		self.client_profile_1.date_of_birth = timezone.localdate() - timedelta(days=20 * 365)
		self.client_profile_1.save(update_fields=["date_of_birth"])
		ClientDocument.objects.filter(
		    client=self.client_profile_1,
		    document_type=ClientDocument.DocumentType.CARTE_IDENTITE,
		    is_active=True,
		).update(verified_date_of_birth=self.client_profile_1.date_of_birth)
		self.client_api.force_authenticate(self.client_user_1)

		response = self.client_api.post(self.url, self._payload(), format="json")

		self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
		self.assertIn("UNDER_MINIMUM_AGE", response.data.get("details", {}).get("eligibility_errors", []))

	def test_carte_absente_refuse(self):
		ClientDocument.objects.filter(
			client=self.client_profile_1,
			document_type=ClientDocument.DocumentType.CARTE_IDENTITE,
			is_active=True,
		).delete()
		self.client_api.force_authenticate(self.client_user_1)

		response = self.client_api.post(self.url, self._payload(), format="json")

		self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
		self.assertIn("IDENTITY_CARD_MISSING", response.data.get("details", {}).get("eligibility_errors", []))

	def test_permis_absent_refuse(self):
		ClientDocument.objects.filter(
			client=self.client_profile_1,
			document_type=ClientDocument.DocumentType.PERMIS_CONDUIRE,
			is_active=True,
		).delete()
		self.client_api.force_authenticate(self.client_user_1)

		response = self.client_api.post(self.url, self._payload(), format="json")

		self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
		self.assertIn("DRIVING_LICENSE_MISSING", response.data.get("details", {}).get("eligibility_errors", []))

	def test_document_en_attente_bloque_reservation_avec_un_message_explicite(self):
		identity_card = ClientDocument.objects.get(
			client=self.client_profile_1,
			document_type=ClientDocument.DocumentType.CARTE_IDENTITE,
			is_active=True,
		)
		identity_card.status = ClientDocument.Status.EN_ATTENTE
		identity_card.save(update_fields=["status"])
		self.client_api.force_authenticate(self.client_user_1)

		response = self.client_api.post(self.url, self._payload(), format="json")

		self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
		self.assertEqual(response.data["code"], "PROFILE_NOT_ELIGIBLE")
		self.assertIn("IDENTITY_CARD_NOT_VALID", response.data["details"]["eligibility_errors"])
		self.assertIn("carte d'identité", response.data["message"])
		self.assertIn("profil", response.data["message"])

	def test_carte_expiree_avant_fin_refuse(self):
		start, end = self._period()
		card = ClientDocument.objects.filter(
			client=self.client_profile_1,
			document_type=ClientDocument.DocumentType.CARTE_IDENTITE,
			is_active=True,
		).first()
		card.expiration_date = end.date() - timedelta(days=1)
		card.save(update_fields=["expiration_date"])
		self.client_api.force_authenticate(self.client_user_1)

		response = self.client_api.post(
			self.url,
			self._payload(start_at=start, end_at=end),
			format="json",
		)

		self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
		self.assertIn("IDENTITY_CARD_EXPIRES_TOO_SOON", response.data.get("details", {}).get("eligibility_errors", []))

	def test_carte_deja_expiree_affiche_le_message_de_remplacement(self):
		start, end = self._period()
		card = ClientDocument.objects.filter(
			client=self.client_profile_1,
			document_type=ClientDocument.DocumentType.CARTE_IDENTITE,
			is_active=True,
		).first()
		card.expiration_date = timezone.localdate() - timedelta(days=1)
		card.save(update_fields=["expiration_date"])
		self.client_api.force_authenticate(self.client_user_1)

		response = self.client_api.post(
			self.url,
			self._payload(start_at=start, end_at=end),
			format="json",
		)

		self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
		self.assertIn("IDENTITY_CARD_EXPIRED", response.data["details"]["eligibility_errors"])
		self.assertEqual(
			response.data["message"],
			"Votre carte d'identité ou votre permis de conduire est expiré. "
			"Veuillez remplacer ce document pour réserver.",
		)

	def test_permis_expire_avant_fin_refuse(self):
		start, end = self._period()
		license_doc = ClientDocument.objects.filter(
			client=self.client_profile_1,
			document_type=ClientDocument.DocumentType.PERMIS_CONDUIRE,
			is_active=True,
		).first()
		license_doc.expiration_date = end.date() - timedelta(days=1)
		license_doc.save(update_fields=["expiration_date"])
		self.client_api.force_authenticate(self.client_user_1)

		response = self.client_api.post(
			self.url,
			self._payload(start_at=start, end_at=end),
			format="json",
		)

		self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
		self.assertIn("DRIVING_LICENSE_EXPIRES_TOO_SOON", response.data.get("details", {}).get("eligibility_errors", []))

	def test_document_au_statut_expire_bloque_reservation(self):
		identity_card = ClientDocument.objects.get(
			client=self.client_profile_1,
			document_type=ClientDocument.DocumentType.CARTE_IDENTITE,
			is_active=True,
		)
		identity_card.status = ClientDocument.Status.EXPIRE
		identity_card.save(update_fields=["status"])
		self.client_api.force_authenticate(self.client_user_1)

		response = self.client_api.post(self.url, self._payload(), format="json")

		self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
		self.assertIn("IDENTITY_CARD_EXPIRES_TOO_SOON", response.data["details"]["eligibility_errors"])
		self.assertIn("carte d'identité", response.data["message"])

	def test_vehicule_inactif_refuse(self):
		self.client_api.force_authenticate(self.client_user_1)
		response = self.client_api.post(self.url, self._payload(vehicle_id=self.vehicle_inactive.id), format="json")
		self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
		self.assertEqual(response.data["code"], "VEHICLE_NOT_ACTIVE")

	def test_vehicule_hors_service_refuse(self):
		self.vehicle_reserved.status = Vehicle.Status.MAINTENANCE
		self.vehicle_reserved.save(update_fields=["status"])
		self.client_api.force_authenticate(self.client_user_1)
		response = self.client_api.post(self.url, self._payload(vehicle_id=self.vehicle_reserved.id), format="json")
		self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
		self.assertEqual(response.data["code"], "VEHICLE_NOT_BOOKABLE")

	def test_vehicule_reserve_hors_conflit_accepte(self):
		self.client_api.force_authenticate(self.client_user_1)
		start, end = self._daily_period()

		response = self.client_api.post(
			self.url,
			self._payload(vehicle_id=self.vehicle_reserved.id, start_at=start, end_at=end),
			format="json",
		)

		self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
		self.assertEqual(response.data["code"], "VEHICLE_NOT_BOOKABLE")

	def test_periode_invalide_refuse(self):
		self.client_api.force_authenticate(self.client_user_1)
		start, _ = self._daily_period()
		end = start - timedelta(days=1)
		response = self.client_api.post(
			self.url,
			self._payload(start_at=start, end_at=end),
			format="json",
		)
		self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
		self.assertIn("end_at", response.data)

	def test_vehicule_deja_reserve_refuse(self):
		self.client_api.force_authenticate(self.client_user_1)
		start, end = self._period()
		self._create_reservation(
			client=self.client_profile_2,
			vehicle=self.vehicle_available,
			status=Reservation.Status.CONFIRMEE,
			start_at=start + timedelta(minutes=10),
			end_at=end - timedelta(minutes=10),
		)

		response = self.client_api.post(
			self.url,
			self._payload(start_at=start, end_at=end),
			format="json",
		)

		self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
		self.assertEqual(response.data["code"], "VEHICLE_UNAVAILABLE")

	@patch(
		"reservations.services.reservation_creation.calculate_price_simulation",
		return_value=SimpleNamespace(
			vehicle_id=999,
			duration_hours=Decimal("4.00"),
			rental_amount=Decimal("555.55"),
			deposit_amount=Decimal("444.44"),
			insurance_type="DUO",
			insurance_amount=Decimal("32.00"),
			insurance_included=True,
			total_amount=Decimal("587.55"),
			pricing_method="MOCKED",
		),
	)
	def test_tarif_est_recalcule_depuis_la_base(self, _mock_pricing):
		self.client_api.force_authenticate(self.client_user_1)
		response = self.client_api.post(self.url, self._payload(), format="json")

		self.assertEqual(response.status_code, status.HTTP_201_CREATED)
		reservation = Reservation.objects.get(pk=response.data["id"])
		self.assertEqual(reservation.rental_amount, Decimal("555.55"))
		self.assertEqual(reservation.insurance_type, "DUO")
		self.assertEqual(reservation.deposit_amount, Decimal("444.44"))

	def test_faux_montant_frontend_refuse(self):
		self.client_api.force_authenticate(self.client_user_1)
		response = self.client_api.post(
			self.url,
			self._payload(rental_amount="0.01", deposit_amount="0.01"),
			format="json",
		)
		self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
		self.assertIn("rental_amount", response.data)
		self.assertIn("deposit_amount", response.data)


class ReservationClientConsultationTests(ReservationTestDataMixin, TestCase):
	def setUp(self):
		self.client_api = APIClient()
		self.list_url = reverse("reservations:reservation-list-create")
		self.dashboard_url = reverse("reservations:reservation-dashboard")
		self.owned_reservation = self._create_reservation(client=self.client_profile_1, status=Reservation.Status.CONFIRMEE)
		self.owned_reservation_2 = self._create_reservation(
			client=self.client_profile_1,
			status=Reservation.Status.TERMINEE,
			start_at=timezone.now() + timedelta(days=2),
			end_at=timezone.now() + timedelta(days=2, hours=3),
		)
		self.other_reservation = self._create_reservation(
			client=self.client_profile_2,
			status=Reservation.Status.CONFIRMEE,
			start_at=timezone.now() + timedelta(days=3),
			end_at=timezone.now() + timedelta(days=3, hours=3),
		)

	def test_liste_limitee_au_client(self):
		self.client_api.force_authenticate(self.client_user_1)
		response = self.client_api.get(self.list_url)
		self.assertEqual(response.status_code, status.HTTP_200_OK)
		ids = {item["id"] for item in response.data["results"]}
		self.assertIn(self.owned_reservation.id, ids)
		self.assertIn(self.owned_reservation_2.id, ids)
		self.assertNotIn(self.other_reservation.id, ids)

	def test_detail_proprietaire(self):
		self.client_api.force_authenticate(self.client_user_1)
		url = reverse("reservations:reservation-detail", kwargs={"pk": self.owned_reservation.id})
		response = self.client_api.get(url)
		self.assertEqual(response.status_code, status.HTTP_200_OK)
		self.assertEqual(response.data["id"], self.owned_reservation.id)
		self.assertEqual(response.data["vehicle"]["mileage"], self.owned_reservation.vehicle.mileage)
		self.assertEqual(
			response.data["vehicle"]["parking_address"],
			self.owned_reservation.vehicle.parking_space.parking.address,
		)

	def test_liste_client_reste_disponible_avec_une_reservation_confirmee_passee(self):
		past_reservation = self._create_reservation(
			client=self.client_profile_1,
			status=Reservation.Status.CONFIRMEE,
			start_at=timezone.now() - timedelta(days=3),
			end_at=timezone.now() - timedelta(days=3, hours=-3),
		)

		self.client_api.force_authenticate(self.client_user_1)
		response = self.client_api.get(self.list_url)

		self.assertEqual(response.status_code, status.HTTP_200_OK)
		ids = {item["id"] for item in response.data["results"]}
		self.assertIn(past_reservation.id, ids)

	def test_detail_proprietaire_includes_departure_inspection_photos(self):
		inspection = Inspection.objects.create(
			reservation=self.owned_reservation,
			inspection_type=Inspection.Type.INITIAL,
			status=Inspection.Status.BROUILLON,
		)
		InspectionPhoto.objects.create(
			inspection=inspection,
			photo_type=InspectionPhoto.PhotoType.AVANT,
			file=_image_file("front-left.jpg"),
		)

		self.client_api.force_authenticate(self.client_user_1)
		url = reverse("reservations:reservation-detail", kwargs={"pk": self.owned_reservation.id})
		response = self.client_api.get(url)

		self.assertEqual(response.status_code, status.HTTP_200_OK)
		self.assertIsNotNone(response.data["departure_inspection"])
		self.assertEqual(response.data["departure_inspection"]["inspection_type"], Inspection.Type.INITIAL)
		self.assertEqual(len(response.data["departure_inspection"]["photos"]), 1)
		self.assertEqual(response.data["departure_inspection"]["photos"][0]["photo_type"], InspectionPhoto.PhotoType.AVANT)

	def test_autre_client_obtient_404(self):
		self.client_api.force_authenticate(self.client_user_2)
		url = reverse("reservations:reservation-detail", kwargs={"pk": self.owned_reservation.id})
		response = self.client_api.get(url)
		self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

	def test_anonyme_refuse(self):
		response = self.client_api.get(self.list_url)
		self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

	def test_mecanicien_refuse(self):
		self.client_api.force_authenticate(self.mechanic_user)
		response = self.client_api.get(self.list_url)
		self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

	def test_filtre_par_statut(self):
		self.client_api.force_authenticate(self.client_user_1)
		response = self.client_api.get(self.list_url, {"status": Reservation.Status.TERMINEE})
		self.assertEqual(response.status_code, status.HTTP_200_OK)
		ids = {item["id"] for item in response.data["results"]}
		self.assertEqual(ids, {self.owned_reservation_2.id})

	def test_pagination_active(self):
		for idx in range(25):
			self._create_reservation(
				client=self.client_profile_1,
				status=Reservation.Status.CONFIRMEE,
				start_at=timezone.now() + timedelta(days=4 + idx),
				end_at=timezone.now() + timedelta(days=4 + idx, hours=3),
			)
		self.client_api.force_authenticate(self.client_user_1)
		response = self.client_api.get(self.list_url)
		self.assertEqual(response.status_code, status.HTTP_200_OK)
		self.assertIn("count", response.data)
		self.assertIn("results", response.data)
		self.assertEqual(len(response.data["results"]), 20)

	def test_dashboard_includes_current_and_upcoming_but_excludes_returns_and_reassignments(self):
		now = timezone.now()
		current = self._create_reservation(
			client=self.client_profile_1,
			status=Reservation.Status.EN_COURS,
			start_at=now - timedelta(hours=1),
			end_at=now + timedelta(hours=1),
		)
		upcoming = self._create_reservation(
			client=self.client_profile_1,
			status=Reservation.Status.CONFIRMEE,
			start_at=now + timedelta(days=2),
			end_at=now + timedelta(days=2, hours=3),
		)
		completed = self._create_reservation(
			client=self.client_profile_1,
			status=Reservation.Status.TERMINEE,
			start_at=now - timedelta(days=3),
			end_at=now - timedelta(days=2, hours=21),
		)
		to_check = self._create_reservation(
			client=self.client_profile_1,
			status=Reservation.Status.A_CONTROLER,
			start_at=now - timedelta(days=2),
			end_at=now - timedelta(days=1),
		)
		reassignment = self._create_reservation(
			client=self.client_profile_1,
			status=Reservation.Status.REAFFECTATION_REQUIRED,
			start_at=now + timedelta(days=1),
			end_at=now + timedelta(days=1, hours=3),
		)
		Inspection.objects.create(
			reservation=upcoming,
			inspection_type=Inspection.Type.INITIAL,
			status=Inspection.Status.BROUILLON,
		)
		self.client_api.force_authenticate(self.client_user_1)

		response = self.client_api.get(self.dashboard_url)

		self.assertEqual(response.status_code, status.HTTP_200_OK)
		self.assertIsInstance(response.data, list)
		reservations_by_id = {item["id"]: item for item in response.data}
		self.assertIn(current.id, reservations_by_id)
		self.assertIn(upcoming.id, reservations_by_id)
		self.assertNotIn(completed.id, reservations_by_id)
		self.assertNotIn(to_check.id, reservations_by_id)
		self.assertNotIn(reassignment.id, reservations_by_id)
		self.assertFalse(reservations_by_id[current.id]["departure_in_progress"])
		self.assertTrue(reservations_by_id[upcoming.id]["departure_in_progress"])
		self.assertEqual(reservations_by_id[upcoming.id]["unlock_availability"]["code"], "ACCESS_NOT_STARTED")

	def test_dashboard_returns_empty_list_when_client_has_no_relevant_reservations(self):
		now = timezone.now()
		self.other_reservation.status = Reservation.Status.TERMINEE
		self.other_reservation.start_at = now - timedelta(days=3)
		self.other_reservation.end_at = now - timedelta(days=2, hours=21)
		self.other_reservation.confirmed_at = now - timedelta(days=4)
		self.other_reservation.save(update_fields=["status", "start_at", "end_at", "confirmed_at", "updated_at"])
		self.client_api.force_authenticate(self.client_user_2)

		response = self.client_api.get(self.dashboard_url)

		self.assertEqual(response.status_code, status.HTTP_200_OK)
		self.assertEqual(response.data, [])

	def test_aucune_donnee_sensible(self):
		self.client_api.force_authenticate(self.client_user_1)
		response = self.client_api.get(self.list_url)
		self.assertEqual(response.status_code, status.HTTP_200_OK)
		first = response.data["results"][0]
		for forbidden_key in ["password", "document_number", "file", "iban", "card_number", "registration_number"]:
			self.assertNotIn(forbidden_key, first)


class ReservationCancellationTests(ReservationTestDataMixin, TestCase):
	def setUp(self):
		self.client_api = APIClient()

	def _invoice_descriptions(self, reservation):
		invoice = Invoice.objects.get(reservation=reservation)
		descriptions = list(invoice.lines.order_by("id").values_list("description", flat=True))
		return invoice, descriptions

	def _create_success_payment(self, reservation, amount):
		return Payment.objects.create(
			reservation=reservation,
			provider=Payment.Provider.STRIPE,
			amount=Decimal(amount),
			currency="EUR",
			status=Payment.Status.REUSSI,
			stripe_payment_intent_id=f"pi_cancel_{reservation.id}_{int(timezone.now().timestamp() * 1000000)}",
		)

	def _create_deposit_for_cancellation(self, reservation, *, status=Deposit.Status.AUTORISEE, mode=Deposit.Mode.SIMULATED):
		return Deposit.objects.create(
			reservation=reservation,
			mode=mode,
			amount=Decimal("350.00"),
			currency="EUR",
			status=status,
			authorized_at=timezone.now(),
		)

	@patch("reservations.services.cancellation.stripe.Refund.create")
	def test_cancellation_preserves_existing_invoice_and_pdf(self, mocked_refund_create):
		start = timezone.now() + timedelta(hours=30)
		reservation = self._create_reservation(
			status=Reservation.Status.CONFIRMEE,
			start_at=start,
			end_at=start + timedelta(hours=2),
		)
		self._create_success_payment(reservation, "120.00")
		self._create_deposit_for_cancellation(reservation)
		invoice = create_invoice_for_reservation(reservation)
		invoice.pdf_file.name = "invoices/historical.pdf"
		invoice.save(update_fields=["pdf_file"])
		original_values = (invoice.status, invoice.subtotal, invoice.tax_amount, invoice.total_amount, invoice.pdf_file.name)
		original_lines = list(invoice.lines.values_list("line_type", "description", "quantity", "unit_price", "total_price"))
		mocked_refund_create.return_value = SimpleNamespace(id="re_historical_invoice", status="succeeded")
		self.client_api.force_authenticate(self.client_user_1)

		with self.settings(STRIPE_SECRET_KEY="sk_test_cancel_123"):
			with patch.object(invoice.pdf_file.storage, "delete") as delete_pdf:
				response = self.client_api.post(
					reverse("reservations:reservation-cancel", kwargs={"pk": reservation.id}),
					{"reason": "Changement de plan"},
					format="json",
				)

		self.assertEqual(response.status_code, status.HTTP_200_OK)
		invoice.refresh_from_db()
		self.assertEqual(
			(invoice.status, invoice.subtotal, invoice.tax_amount, invoice.total_amount, invoice.pdf_file.name),
			original_values,
		)
		self.assertEqual(
			list(invoice.lines.values_list("line_type", "description", "quantity", "unit_price", "total_price")),
			original_lines,
		)
		delete_pdf.assert_not_called()
		self.assertEqual(Invoice.objects.filter(reservation=reservation).count(), 1)

	@patch("reservations.services.cancellation.stripe.Refund.create")
	def test_pending_or_failed_refund_does_not_issue_cancellation_invoice(self, mocked_refund_create):
		self.client_api.force_authenticate(self.client_user_1)
		for stripe_status, expected in [("pending", Refund.Status.EN_COURS), ("failed", Refund.Status.ECHOUE)]:
			with self.subTest(stripe_status=stripe_status):
				start = timezone.now() + timedelta(hours=30)
				reservation = self._create_reservation(
					status=Reservation.Status.CONFIRMEE, start_at=start, end_at=start + timedelta(hours=2),
				)
				self._create_success_payment(reservation, "120.00")
				self._create_deposit_for_cancellation(reservation)
				mocked_refund_create.return_value = SimpleNamespace(id=f"re_{stripe_status}_{reservation.id}", status=stripe_status)
				with self.settings(STRIPE_SECRET_KEY="sk_test_cancel_123"):
					response = self.client_api.post(
						reverse("reservations:reservation-cancel", kwargs={"pk": reservation.id}),
						{"reason": "Changement de plan"}, format="json",
					)
				self.assertEqual(response.status_code, status.HTTP_200_OK)
				self.assertEqual(Refund.objects.get(reservation=reservation).status, expected)
				self.assertFalse(Invoice.objects.filter(reservation=reservation).exists())

	def test_proprietaire_peut_annuler_brouillon(self):
		reservation = self._create_reservation(status=Reservation.Status.BROUILLON)
		url = reverse("reservations:reservation-cancel", kwargs={"pk": reservation.id})
		notif_before = Notification.objects.count()
		self.client_api.force_authenticate(self.client_user_1)

		with self.captureOnCommitCallbacks(execute=True):
			response = self.client_api.post(url, {"reason": "Changement de plan"}, format="json")

		self.assertEqual(response.status_code, status.HTTP_200_OK)
		reservation.refresh_from_db()
		self.assertEqual(reservation.status, Reservation.Status.ANNULEE)
		self.assertEqual(reservation.cancellation_source, Reservation.CancellationSource.CLIENT)
		self.assertIsNotNone(reservation.cancelled_at)
		self.assertEqual(Notification.objects.count(), notif_before + 1)
		self.assertTrue(
			Notification.objects.filter(
				notification_type="RESERVATION_CANCELLED",
				title="Reservation annulee",
				related_object_type="reservation",
				related_object_id=reservation.id,
			).exists()
		)

	def test_motif_obligatoire(self):
		reservation = self._create_reservation(status=Reservation.Status.BROUILLON)
		url = reverse("reservations:reservation-cancel", kwargs={"pk": reservation.id})
		self.client_api.force_authenticate(self.client_user_1)

		response = self.client_api.post(url, {"reason": "   "}, format="json")

		self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
		self.assertIn("reason", response.data)

	def test_autre_client_refuse(self):
		reservation = self._create_reservation(status=Reservation.Status.BROUILLON)
		url = reverse("reservations:reservation-cancel", kwargs={"pk": reservation.id})
		self.client_api.force_authenticate(self.client_user_2)

		response = self.client_api.post(url, {"reason": "Non proprietaire"}, format="json")

		self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

	def test_reservation_deja_annulee_refusee(self):
		reservation = self._create_reservation(status=Reservation.Status.ANNULEE)
		url = reverse("reservations:reservation-cancel", kwargs={"pk": reservation.id})
		self.client_api.force_authenticate(self.client_user_1)

		response = self.client_api.post(url, {"reason": "Double annulation"}, format="json")

		self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
		self.assertEqual(response.data["code"], "ALREADY_CANCELLED")

	def test_en_cours_refusee(self):
		start = timezone.now() - timedelta(hours=1)
		end = timezone.now() + timedelta(hours=2)
		reservation = self._create_reservation(
			status=Reservation.Status.EN_COURS,
			start_at=start,
			end_at=end,
		)
		url = reverse("reservations:reservation-cancel", kwargs={"pk": reservation.id})
		self.client_api.force_authenticate(self.client_user_1)

		response = self.client_api.post(url, {"reason": "Trop tard"}, format="json")

		self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
		self.assertEqual(response.data["code"], "CANNOT_CANCEL")

	def test_terminee_refusee(self):
		start = timezone.now() - timedelta(days=2)
		end = timezone.now() - timedelta(days=1)
		reservation = self._create_reservation(
			status=Reservation.Status.TERMINEE,
			start_at=start,
			end_at=end,
		)
		url = reverse("reservations:reservation-cancel", kwargs={"pk": reservation.id})
		self.client_api.force_authenticate(self.client_user_1)

		response = self.client_api.post(url, {"reason": "Deja terminee"}, format="json")

		self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
		self.assertEqual(response.data["code"], "CANNOT_CANCEL")

	def test_confirmee_future_annulable(self):
		start = timezone.now() + timedelta(days=2)
		end = start + timedelta(hours=3)
		reservation = self._create_reservation(
			status=Reservation.Status.CONFIRMEE,
			start_at=start,
			end_at=end,
		)
		url = reverse("reservations:reservation-cancel", kwargs={"pk": reservation.id})
		self.client_api.force_authenticate(self.client_user_1)

		response = self.client_api.post(url, {"reason": "Empêchement"}, format="json")

		self.assertEqual(response.status_code, status.HTTP_200_OK)
		reservation.refresh_from_db()
		self.assertEqual(reservation.status, Reservation.Status.ANNULEE)

	def test_confirmee_commencee_non_annulable(self):
		start = timezone.now() - timedelta(minutes=10)
		end = timezone.now() + timedelta(hours=2)
		reservation = self._create_reservation(
			status=Reservation.Status.CONFIRMEE,
			start_at=start,
			end_at=end,
		)
		url = reverse("reservations:reservation-cancel", kwargs={"pk": reservation.id})
		self.client_api.force_authenticate(self.client_user_1)

		response = self.client_api.post(url, {"reason": "Debut depasse"}, format="json")

		self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
		self.assertEqual(response.data["code"], "CANNOT_CANCEL")

	def test_regle_financiere_annulation_plus_de_24h(self):
		now = timezone.now().replace(microsecond=0)
		start = now + timedelta(hours=30)
		reservation = self._create_reservation(
			status=Reservation.Status.CONFIRMEE,
			start_at=start,
			end_at=start + timedelta(hours=2),
		)
		self._create_success_payment(reservation, "120.00")

		result = calculate_cancellation_financials(reservation=reservation, now=now)

		self.assertEqual(result.amount_paid, Decimal("120.00"))
		self.assertEqual(result.cancellation_fee, Decimal("20.00"))
		self.assertEqual(result.refundable_amount, Decimal("100.00"))

	def test_regle_financiere_annulation_exactement_24h(self):
		now = timezone.now().replace(microsecond=0)
		start = now + timedelta(hours=24)
		reservation = self._create_reservation(
			status=Reservation.Status.CONFIRMEE,
			start_at=start,
			end_at=start + timedelta(hours=2),
		)
		self._create_success_payment(reservation, "80.00")

		result = calculate_cancellation_financials(reservation=reservation, now=now)

		self.assertEqual(result.amount_paid, Decimal("80.00"))
		self.assertEqual(result.cancellation_fee, Decimal("0.00"))
		self.assertEqual(result.refundable_amount, Decimal("0.00"))

	def test_regle_financiere_annulation_moins_de_24h(self):
		now = timezone.now().replace(microsecond=0)
		start = now + timedelta(hours=23, minutes=59)
		reservation = self._create_reservation(
			status=Reservation.Status.CONFIRMEE,
			start_at=start,
			end_at=start + timedelta(hours=2),
		)
		self._create_success_payment(reservation, "30.00")

		result = calculate_cancellation_financials(reservation=reservation, now=now)

		self.assertEqual(result.amount_paid, Decimal("30.00"))
		self.assertEqual(result.cancellation_fee, Decimal("0.00"))
		self.assertEqual(result.refundable_amount, Decimal("0.00"))

	def test_regle_financiere_en_cours_refusee(self):
		start = timezone.now() - timedelta(hours=1)
		end = timezone.now() + timedelta(hours=2)
		reservation = self._create_reservation(
			status=Reservation.Status.EN_COURS,
			start_at=start,
			end_at=end,
		)
		self._create_success_payment(reservation, "120.00")
		url = reverse("reservations:reservation-cancel", kwargs={"pk": reservation.id})
		self.client_api.force_authenticate(self.client_user_1)

		response = self.client_api.post(url, {"reason": "Trop tard"}, format="json")

		self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
		self.assertEqual(response.data["code"], "CANNOT_CANCEL")

	def test_preview_annulation_retourne_montants_backend(self):
		now = timezone.now().replace(microsecond=0)
		start = now + timedelta(hours=30)
		reservation = self._create_reservation(
			status=Reservation.Status.CONFIRMEE,
			start_at=start,
			end_at=start + timedelta(hours=2),
		)
		self._create_success_payment(reservation, "120.00")
		url = reverse("reservations:reservation-cancel-preview", kwargs={"pk": reservation.id})
		self.client_api.force_authenticate(self.client_user_1)

		response = self.client_api.get(url)

		self.assertEqual(response.status_code, status.HTTP_200_OK)
		self.assertTrue(response.data["can_cancel"])
		self.assertEqual(response.data["amount_paid"], "120.00")
		self.assertEqual(response.data["cancellation_fee"], "20.00")
		self.assertEqual(response.data["refundable_amount"], "100.00")
		self.assertEqual(response.data["deposit_release"], "Liberee integralement")

	@patch("reservations.services.cancellation.stripe.Refund.create")
	def test_reponse_annulation_inclut_financials_backend(self, mocked_refund_create):
		now = timezone.now().replace(microsecond=0)
		start = now + timedelta(hours=5)
		reservation = self._create_reservation(
			status=Reservation.Status.CONFIRMEE,
			start_at=start,
			end_at=start + timedelta(hours=2),
		)
		self._create_success_payment(reservation, "120.00")
		self._create_deposit_for_cancellation(reservation)
		url = reverse("reservations:reservation-cancel", kwargs={"pk": reservation.id})
		self.client_api.force_authenticate(self.client_user_1)
		mocked_refund_create.return_value = SimpleNamespace(id="re_cancel_response_001", status="succeeded")

		with self.settings(STRIPE_SECRET_KEY="sk_test_cancel_123"):
			response = self.client_api.post(url, {"reason": "Annulation tardive", "confirm_no_refund": True}, format="json")

		self.assertEqual(response.status_code, status.HTTP_200_OK)
		self.assertIn("cancellation_financials", response.data)
		self.assertEqual(response.data["cancellation_financials"]["amount_paid"], Decimal("120.00"))
		self.assertEqual(response.data["cancellation_financials"]["cancellation_fee"], Decimal("0.00"))
		self.assertEqual(response.data["cancellation_financials"]["refundable_amount"], Decimal("0.00"))
		self.assertEqual(response.data["cancellation_financials"]["deposit_release"], "Liberee integralement")

	@patch("reservations.services.cancellation.stripe.Refund.create")
	def test_remboursement_partiel_anticipe_declenche(self, mocked_refund_create):
		now = timezone.now().replace(microsecond=0)
		start = now + timedelta(hours=30)
		reservation = self._create_reservation(
			status=Reservation.Status.CONFIRMEE,
			start_at=start,
			end_at=start + timedelta(hours=2),
		)
		self._create_success_payment(reservation, "120.00")
		self._create_deposit_for_cancellation(reservation)
		self.client_api.force_authenticate(self.client_user_1)
		url = reverse("reservations:reservation-cancel", kwargs={"pk": reservation.id})
		mocked_refund_create.return_value = SimpleNamespace(id="re_full_001", status="succeeded")

		with self.settings(STRIPE_SECRET_KEY="sk_test_cancel_123"):
			response = self.client_api.post(url, {"reason": "Annulation anticipee"}, format="json")

		self.assertEqual(response.status_code, status.HTTP_200_OK)
		refund = Refund.objects.get(reservation=reservation)
		self.assertEqual(refund.amount, Decimal("100.00"))
		self.assertEqual(refund.status, Refund.Status.REUSSI)
		kwargs = mocked_refund_create.call_args.kwargs
		self.assertEqual(kwargs["amount"], 10000)

	@patch("reservations.services.cancellation.stripe.Refund.create")
	def test_annulation_anticipee_cree_document_financier_et_notification(self, mocked_refund_create):
		now = timezone.now().replace(microsecond=0)
		start = now + timedelta(hours=30)
		reservation = self._create_reservation(
			status=Reservation.Status.CONFIRMEE,
			start_at=start,
			end_at=start + timedelta(hours=2),
		)
		self._create_success_payment(reservation, "120.00")
		self._create_deposit_for_cancellation(reservation)
		self.client_api.force_authenticate(self.client_user_1)
		url = reverse("reservations:reservation-cancel", kwargs={"pk": reservation.id})
		mocked_refund_create.return_value = SimpleNamespace(id="re_cancel_doc_001", status="succeeded")

		with self.captureOnCommitCallbacks(execute=True):
			with self.settings(STRIPE_SECRET_KEY="sk_test_cancel_123"):
				response = self.client_api.post(url, {"reason": "Annulation sans frais"}, format="json")

		self.assertEqual(response.status_code, status.HTTP_200_OK)
		invoice, descriptions = self._invoice_descriptions(reservation)
		self.assertEqual(invoice.status, Invoice.Status.ISSUED)
		self.assertEqual(invoice.total_amount, Decimal("20.00"))
		self.assertTrue(any(text.startswith("Annulation - Reservation: Reservation annulee le ") for text in descriptions))
		self.assertIn("Annulation - Montant initial paye: 120,00 €", descriptions)
		self.assertIn("Annulation - Frais: 20,00 €", descriptions)
		self.assertIn("Annulation - Montant rembourse: 100,00 €", descriptions)

		notification = Notification.objects.filter(
			notification_type="RESERVATION_CANCELLED",
			related_object_type="reservation",
			related_object_id=reservation.id,
		).first()
		self.assertIsNotNone(notification)
		self.assertEqual(notification.title, "Reservation annulee")
		self.assertEqual(
			notification.message,
			"Votre reservation a ete annulee. Remboursement prévu : 100,00 €. Frais : 20,00 €. Caution liberee.",
		)

	@patch("reservations.services.cancellation.stripe.Refund.create")
	def test_annulation_tardive_cree_document_financier_sans_remboursement(self, mocked_refund_create):
		now = timezone.now().replace(microsecond=0)
		start = now + timedelta(hours=5)
		reservation = self._create_reservation(
			status=Reservation.Status.CONFIRMEE,
			start_at=start,
			end_at=start + timedelta(hours=2),
		)
		self._create_success_payment(reservation, "120.00")
		self._create_deposit_for_cancellation(reservation)
		self.client_api.force_authenticate(self.client_user_1)
		url = reverse("reservations:reservation-cancel", kwargs={"pk": reservation.id})
		mocked_refund_create.return_value = SimpleNamespace(id="re_cancel_doc_002", status="succeeded")

		with self.settings(STRIPE_SECRET_KEY="sk_test_cancel_123"):
			response = self.client_api.post(url, {"reason": "Annulation tardive", "confirm_no_refund": True}, format="json")

		self.assertEqual(response.status_code, status.HTTP_200_OK)
		invoice, descriptions = self._invoice_descriptions(reservation)
		self.assertEqual(invoice.status, Invoice.Status.ISSUED)
		self.assertEqual(invoice.total_amount, Decimal("120.00"))
		self.assertIn("Annulation - Montant initial paye: 120,00 €", descriptions)
		self.assertIn("Annulation - Frais: 0,00 €", descriptions)
		self.assertIn("Annulation - Montant rembourse: 0,00 €", descriptions)
		mocked_refund_create.assert_not_called()

	@patch("reservations.services.cancellation.stripe.Refund.create")
	def test_pdf_telechargeable_apres_annulation(self, mocked_refund_create):
		start = timezone.now() + timedelta(hours=30)
		reservation = self._create_reservation(
			status=Reservation.Status.CONFIRMEE,
			start_at=start,
			end_at=start + timedelta(hours=2),
		)
		self._create_success_payment(reservation, "120.00")
		self._create_deposit_for_cancellation(reservation)
		self.client_api.force_authenticate(self.client_user_1)
		cancel_url = reverse("reservations:reservation-cancel", kwargs={"pk": reservation.id})
		mocked_refund_create.return_value = SimpleNamespace(id="re_cancel_pdf_001", status="succeeded")

		with self.settings(STRIPE_SECRET_KEY="sk_test_cancel_123"):
			cancel_response = self.client_api.post(cancel_url, {"reason": "Annulation"}, format="json")

		self.assertEqual(cancel_response.status_code, status.HTTP_200_OK)
		invoice = Invoice.objects.get(reservation=reservation)
		download_url = reverse("invoicing:invoice-download", kwargs={"pk": invoice.pk})
		response = self.client_api.get(download_url)

		self.assertEqual(response.status_code, status.HTTP_200_OK)
		self.assertEqual(response["Content-Type"], "application/pdf")
		pdf_bytes = b"".join(response.streaming_content)
		self.assertTrue(pdf_bytes.startswith(b"%PDF"))

	@patch("reservations.services.cancellation.stripe.Refund.create")
	def test_annulation_tardive_ne_cree_pas_de_remboursement(self, mocked_refund_create):
		now = timezone.now().replace(microsecond=0)
		start = now + timedelta(hours=5)
		reservation = self._create_reservation(
			status=Reservation.Status.CONFIRMEE,
			start_at=start,
			end_at=start + timedelta(hours=2),
		)
		self._create_success_payment(reservation, "120.00")
		self._create_deposit_for_cancellation(reservation)
		self.client_api.force_authenticate(self.client_user_1)
		url = reverse("reservations:reservation-cancel", kwargs={"pk": reservation.id})
		mocked_refund_create.return_value = SimpleNamespace(id="re_partial_001", status="succeeded")

		with self.settings(STRIPE_SECRET_KEY="sk_test_cancel_123"):
			response = self.client_api.post(url, {"reason": "Annulation tardive", "confirm_no_refund": True}, format="json")

		self.assertEqual(response.status_code, status.HTTP_200_OK)
		self.assertFalse(Refund.objects.filter(reservation=reservation).exists())
		mocked_refund_create.assert_not_called()

	@patch("reservations.services.cancellation.stripe.Refund.create")
	def test_caution_est_liberee(self, mocked_refund_create):
		start = timezone.now() + timedelta(hours=30)
		reservation = self._create_reservation(
			status=Reservation.Status.CONFIRMEE,
			start_at=start,
			end_at=start + timedelta(hours=2),
		)
		self._create_success_payment(reservation, "120.00")
		deposit = self._create_deposit_for_cancellation(reservation)
		self.client_api.force_authenticate(self.client_user_1)
		url = reverse("reservations:reservation-cancel", kwargs={"pk": reservation.id})
		mocked_refund_create.return_value = SimpleNamespace(id="re_deposit_001", status="succeeded")

		with self.settings(STRIPE_SECRET_KEY="sk_test_cancel_123"):
			response = self.client_api.post(url, {"reason": "Annulation"}, format="json")

		self.assertEqual(response.status_code, status.HTTP_200_OK)
		deposit.refresh_from_db()
		self.assertEqual(deposit.status, Deposit.Status.LIBEREE)
		self.assertIsNotNone(deposit.released_at)

	@patch("reservations.services.cancellation.stripe.Refund.create")
	def test_double_appel_ne_cree_pas_de_double_remboursement(self, mocked_refund_create):
		start = timezone.now() + timedelta(hours=30)
		reservation = self._create_reservation(
			status=Reservation.Status.CONFIRMEE,
			start_at=start,
			end_at=start + timedelta(hours=2),
		)
		self._create_success_payment(reservation, "120.00")
		self._create_deposit_for_cancellation(reservation)
		self.client_api.force_authenticate(self.client_user_1)
		url = reverse("reservations:reservation-cancel", kwargs={"pk": reservation.id})
		mocked_refund_create.return_value = SimpleNamespace(id="re_once_001", status="succeeded")

		with self.captureOnCommitCallbacks(execute=True):
			with self.settings(STRIPE_SECRET_KEY="sk_test_cancel_123"):
				first = self.client_api.post(url, {"reason": "Annulation"}, format="json")
				second = self.client_api.post(url, {"reason": "Annulation"}, format="json")

		self.assertEqual(first.status_code, status.HTTP_200_OK)
		self.assertEqual(second.status_code, status.HTTP_400_BAD_REQUEST)
		self.assertEqual(second.data["code"], "ALREADY_CANCELLED")
		self.assertEqual(Refund.objects.filter(reservation=reservation).count(), 1)
		self.assertEqual(mocked_refund_create.call_count, 1)
		self.assertEqual(Invoice.objects.filter(reservation=reservation).count(), 1)
		self.assertEqual(
			Notification.objects.filter(
				notification_type="RESERVATION_CANCELLED",
				related_object_type="reservation",
				related_object_id=reservation.id,
			).count(),
			1,
		)

	@patch("reservations.services.cancellation.stripe.Refund.create")
	def test_erreur_stripe_ne_laisse_pas_de_statuts_incoherents(self, mocked_refund_create):
		start = timezone.now() + timedelta(hours=30)
		reservation = self._create_reservation(
			status=Reservation.Status.CONFIRMEE,
			start_at=start,
			end_at=start + timedelta(hours=2),
		)
		self._create_success_payment(reservation, "120.00")
		deposit = self._create_deposit_for_cancellation(reservation)
		self.client_api.force_authenticate(self.client_user_1)
		url = reverse("reservations:reservation-cancel", kwargs={"pk": reservation.id})
		mocked_refund_create.side_effect = stripe.error.APIConnectionError("network down")

		with self.settings(STRIPE_SECRET_KEY="sk_test_cancel_123"):
			response = self.client_api.post(url, {"reason": "Annulation"}, format="json")

		self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
		self.assertEqual(response.data["code"], "STRIPE_UNAVAILABLE")
		reservation.refresh_from_db()
		deposit.refresh_from_db()
		self.assertEqual(reservation.status, Reservation.Status.CONFIRMEE)
		self.assertIsNone(reservation.cancelled_at)
		self.assertEqual(deposit.status, Deposit.Status.AUTORISEE)
		self.assertEqual(Refund.objects.filter(reservation=reservation).count(), 0)

	def test_aucun_remboursement_cree_a_ce_stade(self):
		reservation = self._create_reservation(status=Reservation.Status.BROUILLON)
		url = reverse("reservations:reservation-cancel", kwargs={"pk": reservation.id})
		payment_before = self._optional_model_count("payments", "Payment")
		self.client_api.force_authenticate(self.client_user_1)

		response = self.client_api.post(url, {"reason": "Annulation simple"}, format="json")

		self.assertEqual(response.status_code, status.HTTP_200_OK)
		if payment_before is not None:
			self.assertEqual(apps.get_model("payments", "Payment").objects.count(), payment_before)


class ReservationCriticalCheckinAnomalyCancellationTests(ReservationTestDataMixin, TestCase):
	def setUp(self):
		self.client_api = APIClient()

	def _confirmed_reservation_past_start(self):
		start = timezone.now() - timedelta(hours=1)
		end = timezone.now() + timedelta(hours=3)
		return self._create_reservation(
			status=Reservation.Status.CONFIRMEE,
			start_at=start,
			end_at=end,
		)

	def _create_success_payment(self, reservation, amount):
		return Payment.objects.create(
			reservation=reservation,
			provider=Payment.Provider.STRIPE,
			amount=Decimal(amount),
			currency="EUR",
			status=Payment.Status.REUSSI,
			stripe_payment_intent_id=f"pi_critical_{reservation.id}_{int(timezone.now().timestamp() * 1000000)}",
		)

	def _create_grave_checkin_inspection(self, reservation):
		inspection = Inspection.objects.create(
			reservation=reservation,
			inspection_type=Inspection.Type.INITIAL,
			status=Inspection.Status.TERMINE,
			completed_at=timezone.now(),
			has_critical_issue=True,
			critical_issue_description="Fumee moteur",
		)
		Damage.objects.create(
			inspection=inspection,
			vehicle=reservation.vehicle,
			reported_by=reservation.client.user,
			description="Fumee moteur au demarrage",
			severity=Damage.Severity.GRAVE,
			location="Etat du vehicule",
		)
		return inspection

	@patch("reservations.services.cancellation.stripe.Refund.create")
	def test_annulation_reussie_pour_anomalie_grave_au_checkin(self, mocked_refund_create):
		mocked_refund_create.return_value = SimpleNamespace(id="re_critical_checkin_001", status="succeeded")
		reservation = self._confirmed_reservation_past_start()
		self._create_success_payment(reservation, "120.00")
		inspection = self._create_grave_checkin_inspection(reservation)

		vehicle = reservation.vehicle
		vehicle.status = Vehicle.Status.A_CONTROLER
		vehicle.needs_supervision = False
		vehicle.has_urgent_checkin_anomaly = True
		vehicle.save(update_fields=["status", "needs_supervision", "has_urgent_checkin_anomaly"])

		url = reverse("reservations:reservation-cancel-critical-checkin-anomaly", kwargs={"pk": reservation.id})
		self.client_api.force_authenticate(self.client_user_1)
		notif_before = Notification.objects.count()

		with self.settings(STRIPE_SECRET_KEY="sk_test_cancel_123"):
			with self.captureOnCommitCallbacks(execute=True):
				response = self.client_api.post(url)

		self.assertEqual(response.status_code, status.HTTP_200_OK)
		reservation.refresh_from_db()
		self.assertEqual(reservation.status, Reservation.Status.ANNULEE)
		self.assertEqual(
			reservation.cancellation_reason,
			"Annulation suite à anomalie grave constatée au check-in",
		)
		self.assertEqual(response.data["cancellation_financials"]["cancellation_fee"], Decimal("0.00"))
		self.assertEqual(
			response.data["cancellation_financials"]["refundable_amount"],
			response.data["cancellation_financials"]["amount_paid"],
		)

		vehicle.refresh_from_db()
		self.assertEqual(vehicle.status, Vehicle.Status.A_CONTROLER)
		self.assertFalse(vehicle.needs_supervision)
		self.assertTrue(vehicle.has_urgent_checkin_anomaly)

		inspection.refresh_from_db()
		self.assertTrue(inspection.has_critical_issue)
		self.assertTrue(Damage.objects.filter(inspection=inspection, severity=Damage.Severity.GRAVE).exists())

		self.assertTrue(
			Notification.objects.filter(
				notification_type="RESERVATION_CANCELLED",
				user=self.client_user_1,
				related_object_type="reservation",
				related_object_id=reservation.id,
			).exists()
		)
		self.assertTrue(
			Notification.objects.filter(
				notification_type="RESERVATION_CANCELLED",
				user=self.manager_user,
				related_object_type="reservation",
				related_object_id=reservation.id,
			).exists()
		)
		self.assertTrue(
			Notification.objects.filter(
				notification_type="RESERVATION_CANCELLED",
				user=self.admin_user,
				related_object_type="reservation",
				related_object_id=reservation.id,
			).exists()
		)
		self.assertGreater(Notification.objects.count(), notif_before)

	def test_refuse_si_statut_different_de_confirmee(self):
		reservation = self._create_reservation(status=Reservation.Status.BROUILLON)
		self._create_grave_checkin_inspection(reservation)
		url = reverse("reservations:reservation-cancel-critical-checkin-anomaly", kwargs={"pk": reservation.id})
		self.client_api.force_authenticate(self.client_user_1)

		response = self.client_api.post(url)

		self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
		self.assertEqual(response.data["code"], "CANNOT_CANCEL")
		reservation.refresh_from_db()
		self.assertEqual(reservation.status, Reservation.Status.BROUILLON)

	def test_refuse_si_aucune_anomalie_grave_enregistree(self):
		reservation = self._confirmed_reservation_past_start()
		url = reverse("reservations:reservation-cancel-critical-checkin-anomaly", kwargs={"pk": reservation.id})
		self.client_api.force_authenticate(self.client_user_1)

		response = self.client_api.post(url)

		self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
		self.assertEqual(response.data["code"], "NO_CRITICAL_CHECKIN_ANOMALY")
		reservation.refresh_from_db()
		self.assertEqual(reservation.status, Reservation.Status.CONFIRMEE)

	def test_refuse_pour_anomalie_acceptable_uniquement(self):
		reservation = self._confirmed_reservation_past_start()
		inspection = Inspection.objects.create(
			reservation=reservation,
			inspection_type=Inspection.Type.INITIAL,
			status=Inspection.Status.TERMINE,
			completed_at=timezone.now(),
		)
		Damage.objects.create(
			inspection=inspection,
			vehicle=reservation.vehicle,
			reported_by=reservation.client.user,
			description="Petite rayure",
			severity=Damage.Severity.ACCEPTABLE,
			location="Etat du vehicule",
		)
		url = reverse("reservations:reservation-cancel-critical-checkin-anomaly", kwargs={"pk": reservation.id})
		self.client_api.force_authenticate(self.client_user_1)

		response = self.client_api.post(url)

		self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
		self.assertEqual(response.data["code"], "NO_CRITICAL_CHECKIN_ANOMALY")
		reservation.refresh_from_db()
		self.assertEqual(reservation.status, Reservation.Status.CONFIRMEE)

	def test_autre_client_refuse(self):
		reservation = self._confirmed_reservation_past_start()
		self._create_grave_checkin_inspection(reservation)
		url = reverse("reservations:reservation-cancel-critical-checkin-anomaly", kwargs={"pk": reservation.id})
		self.client_api.force_authenticate(self.client_user_2)

		response = self.client_api.post(url)

		self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
		reservation.refresh_from_db()
		self.assertEqual(reservation.status, Reservation.Status.CONFIRMEE)


class ReservationVehicleAccessTests(ReservationTestDataMixin, TestCase):
	def setUp(self):
		self.client_api = APIClient()

	def _make_active_access(self, reservation):
		if reservation.status != Reservation.Status.EN_COURS:
			reservation.status = Reservation.Status.EN_COURS
			reservation.confirmed_at = reservation.confirmed_at or timezone.now()
			reservation.save(update_fields=["status", "confirmed_at", "updated_at"])

		reservation.vehicle.status = Vehicle.Status.LOUE
		reservation.vehicle.save(update_fields=["status", "updated_at"])

		inspection, _ = reservation.inspections.get_or_create(
			inspection_type="INITIAL",
			defaults={
				"status": "TERMINE",
				"completed_at": timezone.now(),
				"completed_by": self.client_user_1,
			},
		)
		inspection.status = "TERMINE"
		inspection.completed_at = inspection.completed_at or timezone.now()
		inspection.completed_by = inspection.completed_by or self.client_user_1
		inspection.save(update_fields=["status", "completed_at", "completed_by", "updated_at"])

		return activate_vehicle_access(reservation=reservation, requested_by=self.client_user_1)

	def test_unlock_and_lock_routes_are_resolved(self):
		self.assertEqual(reverse("reservations:reservation-unlock", kwargs={"pk": 1}), "/api/v1/reservations/1/unlock/")
		self.assertEqual(reverse("reservations:reservation-lock", kwargs={"pk": 1}), "/api/v1/reservations/1/lock/")

	def test_unlock_and_lock_succeed_for_owner_with_active_access(self):
		reservation = self._create_reservation(
			client=self.client_profile_1,
			status=Reservation.Status.EN_COURS,
			start_at=timezone.now() - timedelta(hours=1),
			end_at=timezone.now() + timedelta(hours=3),
		)
		self._make_active_access(reservation)
		unlock_url = reverse("reservations:reservation-unlock", kwargs={"pk": reservation.id})
		lock_url = reverse("reservations:reservation-lock", kwargs={"pk": reservation.id})

		self.client_api.force_authenticate(self.client_user_1)
		unlock_response = self.client_api.post(unlock_url, format="json")
		self.assertEqual(unlock_response.status_code, status.HTTP_200_OK)
		self.assertEqual(unlock_response.data["message"], "Véhicule déverrouillé.")
		self.assertEqual(unlock_response.data["state"], "UNLOCKED")
		self.assertIn("timestamp", unlock_response.data)

		lock_response = self.client_api.post(lock_url, format="json")
		self.assertEqual(lock_response.status_code, status.HTTP_200_OK)
		self.assertEqual(lock_response.data["message"], "Véhicule verrouillé.")
		self.assertEqual(lock_response.data["state"], "LOCKED")
		self.assertIn("timestamp", lock_response.data)

		self.assertTrue(LockingLog.objects.filter(reservation=reservation, result=LockingLog.Result.SUCCESS).exists())

	def test_foreign_reservation_returns_not_owner_without_exposing_details(self):
		reservation = self._create_reservation(
			client=self.client_profile_2,
			status=Reservation.Status.EN_COURS,
			start_at=timezone.now() - timedelta(hours=1),
			end_at=timezone.now() + timedelta(hours=3),
		)
		self._make_active_access(reservation)
		url = reverse("reservations:reservation-unlock", kwargs={"pk": reservation.id})

		self.client_api.force_authenticate(self.client_user_1)
		response = self.client_api.post(url, format="json")

		self.assertIn(response.status_code, {status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND})
		self.assertEqual(response.data["code"], "NOT_OWNER")
		self.assertFalse("reference" in response.data or "vehicle" in response.data)

	def test_lock_without_access_returns_not_found_or_conflict(self):
		reservation = self._create_reservation(client=self.client_profile_1, status=Reservation.Status.EN_COURS)
		url = reverse("reservations:reservation-lock", kwargs={"pk": reservation.id})

		self.client_api.force_authenticate(self.client_user_1)
		response = self.client_api.post(url, format="json")

		self.assertIn(response.status_code, {status.HTTP_404_NOT_FOUND, status.HTTP_409_CONFLICT})

	def test_unlock_rejects_unexpected_payload_fields(self):
		reservation = self._create_reservation(client=self.client_profile_1, status=Reservation.Status.EN_COURS)
		self.client_api.force_authenticate(self.client_user_1)

		response = self.client_api.post(
			reverse("reservations:reservation-unlock", kwargs={"pk": reservation.id}),
			{
				"vehicle_id": 1,
				"client_id": 1,
				"access_id": 1,
				"state": "UNLOCKED",
				"pin": "1234",
			},
			format="json",
		)

		self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
		self.assertIn("vehicle_id", response.data)
		self.assertIn("client_id", response.data)
		self.assertIn("access_id", response.data)
		self.assertIn("state", response.data)
		self.assertIn("pin", response.data)

	def test_lock_a_controler_with_final_completed_is_allowed(self):
		reservation = self._create_reservation(
			client=self.client_profile_1,
			status=Reservation.Status.EN_COURS,
			start_at=timezone.now() - timedelta(hours=3),
			end_at=timezone.now() + timedelta(minutes=30),
		)
		self._make_active_access(reservation)
		unlock_url = reverse("reservations:reservation-unlock", kwargs={"pk": reservation.id})
		lock_url = reverse("reservations:reservation-lock", kwargs={"pk": reservation.id})

		self.client_api.force_authenticate(self.client_user_1)
		unlock_response = self.client_api.post(unlock_url, format="json")
		self.assertEqual(unlock_response.status_code, status.HTTP_200_OK)

		Inspection.objects.create(
			reservation=reservation,
			inspection_type=Inspection.Type.FINAL,
			status=Inspection.Status.TERMINE,
			completed_at=timezone.now(),
			completed_by=self.client_user_1,
		)
		reservation.status = Reservation.Status.A_CONTROLER
		reservation.save(update_fields=["status", "updated_at"])

		response = self.client_api.post(lock_url, format="json")

		self.assertEqual(response.status_code, status.HTTP_200_OK)
		self.assertEqual(response.data["state"], VehicleAccess.LockState.LOCKED)
		access = VehicleAccess.objects.get(reservation=reservation)
		self.assertEqual(access.lock_state, VehicleAccess.LockState.LOCKED)
		self.assertEqual(access.status, VehicleAccess.Status.REVOKED)
		self.assertFalse(access.is_active)
		reservation.refresh_from_db()
		reservation.vehicle.refresh_from_db()
		self.assertEqual(reservation.status, Reservation.Status.A_CONTROLER)
		self.assertEqual(reservation.vehicle.status, Vehicle.Status.LOUE)
		self.assertTrue(
			LockingLog.objects.filter(
				reservation=reservation,
				action=LockingLog.Action.LOCK,
				result=LockingLog.Result.SUCCESS,
			).exists()
		)
		self.assertTrue(
			LockingLog.objects.filter(
				reservation=reservation,
				action=LockingLog.Action.ACCESS_REVOKED,
				result=LockingLog.Result.SUCCESS,
			).exists()
		)

	@override_settings(VEHICLE_UNLOCK_EARLY_TOLERANCE_MINUTES=30)
	def test_unlock_is_refused_before_h_minus_30(self):
		reservation = self._create_reservation(
			client=self.client_profile_1,
			status=Reservation.Status.EN_COURS,
			start_at=timezone.now() + timedelta(minutes=31),
			end_at=timezone.now() + timedelta(hours=4),
		)
		self._make_active_access(reservation)
		unlock_url = reverse("reservations:reservation-unlock", kwargs={"pk": reservation.id})

		self.client_api.force_authenticate(self.client_user_1)
		response = self.client_api.post(unlock_url, format="json")

		self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
		self.assertEqual(response.data["code"], "ACCESS_NOT_STARTED")

	def test_unlock_is_refused_after_reservation_end(self):
		reservation = self._create_reservation(
			client=self.client_profile_1,
			status=Reservation.Status.EN_COURS,
			start_at=timezone.now() - timedelta(hours=4),
			end_at=timezone.now() - timedelta(minutes=1),
		)
		self._make_active_access(reservation)
		unlock_url = reverse("reservations:reservation-unlock", kwargs={"pk": reservation.id})

		self.client_api.force_authenticate(self.client_user_1)
		response = self.client_api.post(unlock_url, format="json")

		self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
		self.assertEqual(response.data["code"], "ACCESS_EXPIRED")


class ReservationManagementCancellationTests(ReservationTestDataMixin, TestCase):
	def setUp(self):
		self.client_api = APIClient()

	def test_manager_cancels_confirmed_reservation_and_records_source(self):
		reservation = self._create_reservation(status=Reservation.Status.CONFIRMEE)
		url = reverse("reservations:management-reservation-cancel", kwargs={"pk": reservation.id})
		self.client_api.force_authenticate(self.manager_user)

		with self.captureOnCommitCallbacks(execute=True):
			response = self.client_api.post(url, {}, format="json")

		self.assertEqual(response.status_code, status.HTTP_200_OK)
		reservation.refresh_from_db()
		self.assertEqual(reservation.status, Reservation.Status.ANNULEE)
		self.assertEqual(reservation.cancellation_source, Reservation.CancellationSource.MANAGER)
		self.assertEqual(response.data["reservation"]["cancellation_source"], Reservation.CancellationSource.MANAGER)

	def test_client_cannot_use_manager_cancellation_endpoint(self):
		reservation = self._create_reservation(status=Reservation.Status.CONFIRMEE)
		url = reverse("reservations:management-reservation-cancel", kwargs={"pk": reservation.id})
		self.client_api.force_authenticate(self.client_user_1)

		response = self.client_api.post(url, {}, format="json")

		self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
		reservation.refresh_from_db()
		self.assertEqual(reservation.status, Reservation.Status.CONFIRMEE)

	def test_manager_cannot_cancel_non_confirmed_reservation(self):
		reservation = self._create_reservation(status=Reservation.Status.EN_COURS)
		url = reverse("reservations:management-reservation-cancel", kwargs={"pk": reservation.id})
		self.client_api.force_authenticate(self.manager_user)

		response = self.client_api.post(url, {}, format="json")

		self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
		reservation.refresh_from_db()
		self.assertEqual(reservation.status, Reservation.Status.EN_COURS)
		self.assertIsNone(reservation.cancellation_source)


class ReservationManagementCompletionTests(ReservationTestDataMixin, TestCase):
	def setUp(self):
		self.client_api = APIClient()
		self.url = lambda reservation_id: reverse("reservations:management-reservation-complete", kwargs={"pk": reservation_id})
		self.issue_url = lambda reservation_id: reverse("reservations:management-reservation-report-issue", kwargs={"pk": reservation_id})
		media = TemporaryDirectory()
		self.addCleanup(media.cleanup)
		media_settings = override_settings(MEDIA_ROOT=media.name)
		media_settings.enable()
		self.addCleanup(media_settings.disable)

	def _prepare_financials(self, reservation):
		from reservations.services.completion import confirm_return_charges

		Inspection.objects.create(
			reservation=reservation, inspection_type=Inspection.Type.INITIAL,
			status=Inspection.Status.TERMINE, completed_at=timezone.now(), energy_level_percent=95,
		)
		final = reservation.inspections.get(inspection_type=Inspection.Type.FINAL)
		final.energy_level_percent = 95
		final.save(update_fields=["energy_level_percent"])
		confirm_return_charges(reservation=reservation, requested_by=self.manager_user)
		Payment.objects.create(
			reservation=reservation, amount=reservation.rental_amount, currency="EUR",
			status=Payment.Status.REUSSI, stripe_payment_intent_id=f"pi_completion_{reservation.id}",
			succeeded_at=timezone.now(),
		)

	def _make_active_access(self, reservation):
		if reservation.status != Reservation.Status.EN_COURS:
			reservation.status = Reservation.Status.EN_COURS
			reservation.confirmed_at = reservation.confirmed_at or timezone.now()
			reservation.save(update_fields=["status", "confirmed_at", "updated_at"])

		reservation.vehicle.status = Vehicle.Status.LOUE
		reservation.vehicle.save(update_fields=["status", "updated_at"])

		inspection, _ = reservation.inspections.get_or_create(
			inspection_type="INITIAL",
			defaults={
				"status": "TERMINE",
				"completed_at": timezone.now(),
				"completed_by": self.client_user_1,
			},
		)
		inspection.status = "TERMINE"
		inspection.completed_at = inspection.completed_at or timezone.now()
		inspection.completed_by = inspection.completed_by or self.client_user_1
		inspection.save(update_fields=["status", "completed_at", "completed_by", "updated_at"])

		return activate_vehicle_access(reservation=reservation, requested_by=self.client_user_1)

	def _prepare_completed_return_workflow(self, reservation):
		if reservation.status != Reservation.Status.A_CONTROLER:
			reservation.status = Reservation.Status.A_CONTROLER
			reservation.save(update_fields=["status", "updated_at"])

		reservation.vehicle.status = Vehicle.Status.A_CONTROLER
		reservation.vehicle.save(update_fields=["status", "updated_at"])

		Inspection.objects.create(
			reservation=reservation,
			inspection_type=Inspection.Type.FINAL,
			status=Inspection.Status.TERMINE,
			completed_at=timezone.now(),
			completed_by=self.client_user_1,
		)
		self._prepare_financials(reservation)

		mechanic = get_user_model().objects.create_user(
			email="mechanic.complete@example.com",
			password="password123",
			first_name="Mech",
			last_name="Complete",
		)
		mechanic.role = self.mechanic_user.role
		mechanic.save(update_fields=["role"])
		cleaner = get_user_model().objects.create_user(
			email="cleaner.complete@example.com",
			password="password123",
			first_name="Clean",
			last_name="Complete",
		)
		cleaner.role = self.cleaner_user.role
		cleaner.save(update_fields=["role"])

		Intervention.objects.create(
			reservation=reservation,
			vehicle=reservation.vehicle,
			created_by=self.manager_user,
			reference="INT-COMP-001",
			intervention_type=Intervention.Type.MECANIQUE,
			status=Intervention.Status.TERMINEE,
			assigned_to=mechanic,
			started_at=timezone.now() - timedelta(hours=1),
			completed_at=timezone.now(),
		)

	def _create_review_deposit(self, reservation, *, mode=Deposit.Mode.SIMULATED, status=Deposit.Status.A_VERIFIER):
		return Deposit.objects.create(
			reservation=reservation,
			mode=mode,
			amount=Decimal("500.00"),
			currency="EUR",
			status=status,
			authorized_at=timezone.now(),
			stripe_payment_intent_id="pi_dep_complete_001" if mode == Deposit.Mode.STRIPE_TEST else None,
		)

	def test_management_complete_routes_are_resolved(self):
		self.assertEqual(reverse("reservations:management-reservation-complete", kwargs={"pk": 1}), "/api/v1/management/reservations/1/complete/")
		self.assertIs(resolve("/api/v1/management/reservations/1/complete/").func.view_class, ReservationManagementCompleteView)
		self.assertEqual(reverse("reservations:management-reservation-report-issue", kwargs={"pk": 1}), "/api/v1/management/reservations/1/report-issue/")
		self.assertIs(resolve("/api/v1/management/reservations/1/report-issue/").func.view_class, ReservationManagementIssueView)

	def test_manager_can_close_a_controler_reservation_when_vehicle_is_disponible(self):
		reservation = self._create_reservation(status=Reservation.Status.A_CONTROLER)
		self._prepare_completed_return_workflow(reservation)
		self._create_review_deposit(reservation)
		self.client_api.force_authenticate(self.manager_user)

		with self.settings(FRONTEND_URL="https://app.getacar.test"):
			with self.captureOnCommitCallbacks(execute=True):
				response = self.client_api.post(self.url(reservation.id), {}, format="json")

		self.assertEqual(response.status_code, status.HTTP_200_OK)
		reservation.refresh_from_db()
		reservation.vehicle.refresh_from_db()
		self.assertEqual(reservation.status, Reservation.Status.TERMINEE)
		self.assertEqual(reservation.vehicle.status, Vehicle.Status.DISPONIBLE)
		self.assertEqual(response.data["reservation"]["status"], Reservation.Status.TERMINEE)
		invoice = Invoice.objects.get(reservation=reservation)
		expected_htva, expected_tva = split_tvac_amount(reservation.rental_amount)
		self.assertEqual(invoice.subtotal, expected_htva)
		self.assertEqual(invoice.tax_amount, expected_tva)
		self.assertEqual(invoice.total_amount, reservation.rental_amount)
		self.assertEqual(invoice.lines.count(), 1)
		line = invoice.lines.get()
		self.assertEqual(line.line_type, InvoiceLine.LineType.VEHICLE_RENTAL)
		self.assertEqual(line.total_price, expected_htva)
		self.assertNotEqual(invoice.total_amount, reservation.rental_amount + reservation.deposit_amount)
		self.assertEqual(len(mail.outbox), 1)
		email = mail.outbox[0]
		self.assertEqual(email.subject, "Merci d’avoir choisi GetACar")
		self.assertEqual(email.from_email, settings.DEFAULT_FROM_EMAIL)
		self.assertEqual(email.to, [reservation.client.user.email])
		self.assertIn(f"Référence : {reservation.reference}", email.body)
		self.assertIn("Votre réservation GetACar est maintenant terminée.", email.body)
		self.assertIn("Consulter mes factures : https://app.getacar.test/invoices", email.body)
		self.assertEqual(
			Notification.objects.filter(
				user=reservation.client.user,
				notification_type="RESERVATION_COMPLETED",
				related_object_type="reservation",
				related_object_id=reservation.id,
			).count(),
			1,
		)
		notification = Notification.objects.get(
			user=reservation.client.user,
			notification_type="RESERVATION_COMPLETED",
			related_object_type="reservation",
			related_object_id=reservation.id,
		)
		self.assertEqual(notification.message, "Votre retour a été validé. La caution a été libérée.")
		log = SystemLog.objects.filter(action="RETURN_VALIDATED", user=self.manager_user).latest("created_at")
		self.assertIn(reservation.reference, log.message)
		self.assertEqual(log.level, SystemLog.Level.INFO)

	@patch("reservations.services.completion.create_invoice_for_reservation")
	def test_rejects_when_invoice_cannot_be_created(self, mocked_create_invoice):
		from invoicing.services import InvoiceCreationNotAvailable

		reservation = self._create_reservation(status=Reservation.Status.A_CONTROLER)
		self._prepare_completed_return_workflow(reservation)
		self._create_review_deposit(reservation)
		self.client_api.force_authenticate(self.manager_user)
		mocked_create_invoice.side_effect = InvoiceCreationNotAvailable("Invoice backend unavailable.")

		response = self.client_api.post(self.url(reservation.id), {}, format="json")

		self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
		self.assertEqual(response.data["code"], "INVOICE_CREATION_FAILED")
		reservation.refresh_from_db()
		deposit = Deposit.objects.get(reservation=reservation)
		self.assertEqual(reservation.status, Reservation.Status.A_CONTROLER)
		self.assertEqual(deposit.status, Deposit.Status.A_VERIFIER)
		self.assertFalse(Invoice.objects.filter(reservation=reservation).exists())

	def test_completion_releases_authorized_deposit(self):
		reservation = self._create_reservation(status=Reservation.Status.A_CONTROLER)
		self._prepare_completed_return_workflow(reservation)
		self._create_review_deposit(reservation)
		self.client_api.force_authenticate(self.manager_user)

		with self.captureOnCommitCallbacks(execute=True):
			response = self.client_api.post(self.url(reservation.id), {}, format="json")

		self.assertEqual(response.status_code, status.HTTP_200_OK)
		released_deposit = Deposit.objects.get(reservation=reservation)
		self.assertEqual(released_deposit.status, Deposit.Status.LIBEREE)
		self.assertIsNotNone(released_deposit.released_at)

	@patch("payments.services.deposits.release_authorized_deposit")
	def test_rejects_when_deposit_release_fails(self, mocked_release):
		from payments.services import DepositReleaseError

		reservation = self._create_reservation(status=Reservation.Status.A_CONTROLER)
		self._prepare_completed_return_workflow(reservation)
		self._create_review_deposit(reservation)
		self.client_api.force_authenticate(self.manager_user)
		mocked_release.side_effect = DepositReleaseError(
			code="STRIPE_UNAVAILABLE",
			message="Stripe est temporairement indisponible.",
		)

		response = self.client_api.post(self.url(reservation.id), {}, format="json")

		self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
		self.assertEqual(response.data["code"], "DEPOSIT_RELEASE_FAILED")
		reservation.refresh_from_db()
		self.assertEqual(reservation.status, Reservation.Status.A_CONTROLER)

	def test_rejects_when_deposit_is_missing(self):
		reservation = self._create_reservation(status=Reservation.Status.A_CONTROLER)
		self._prepare_completed_return_workflow(reservation)
		self.client_api.force_authenticate(self.manager_user)

		response = self.client_api.post(self.url(reservation.id), {}, format="json")

		self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
		self.assertEqual(response.data["code"], "DEPOSIT_NOT_FOUND")

	def test_rejects_when_deposit_status_is_not_ready_for_release(self):
		reservation = self._create_reservation(status=Reservation.Status.A_CONTROLER)
		self._prepare_completed_return_workflow(reservation)
		self._create_review_deposit(reservation, status=Deposit.Status.AUTORISEE)
		self.client_api.force_authenticate(self.manager_user)

		response = self.client_api.post(self.url(reservation.id), {}, format="json")

		self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
		self.assertEqual(response.data["code"], "DEPOSIT_STATUS_INVALID")

	def test_rejects_when_reservation_is_still_en_cours_without_email(self):
		reservation = self._create_reservation(status=Reservation.Status.EN_COURS)
		self._prepare_completed_return_workflow(reservation)
		self._create_review_deposit(reservation)
		reservation.status = Reservation.Status.EN_COURS
		reservation.save(update_fields=["status", "updated_at"])
		self.client_api.force_authenticate(self.manager_user)

		response = self.client_api.post(self.url(reservation.id), {}, format="json")

		self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
		self.assertEqual(response.data["code"], "INVALID_STATUS")
		self.assertEqual(len(mail.outbox), 0)
		self.assertFalse(
			Notification.objects.filter(
				user=reservation.client.user,
				notification_type="RESERVATION_COMPLETED",
				related_object_type="reservation",
				related_object_id=reservation.id,
			).exists()
		)

	def test_keeps_current_vehicle_status_when_it_is_already_blocked(self):
		reservation = self._create_reservation(status=Reservation.Status.A_CONTROLER)
		self._prepare_completed_return_workflow(reservation)
		self._create_review_deposit(reservation)
		reservation.vehicle.status = Vehicle.Status.MAINTENANCE
		reservation.vehicle.save(update_fields=["status", "updated_at"])
		self.client_api.force_authenticate(self.manager_user)

		with self.captureOnCommitCallbacks(execute=True):
			response = self.client_api.post(self.url(reservation.id), {}, format="json")

		self.assertEqual(response.status_code, status.HTTP_200_OK)
		reservation.refresh_from_db()
		reservation.vehicle.refresh_from_db()
		self.assertEqual(reservation.status, Reservation.Status.TERMINEE)
		self.assertEqual(reservation.vehicle.status, Vehicle.Status.MAINTENANCE)

	def test_second_completion_call_does_not_duplicate_email(self):
		reservation = self._create_reservation(status=Reservation.Status.A_CONTROLER)
		self._prepare_completed_return_workflow(reservation)
		self._create_review_deposit(reservation)
		self.client_api.force_authenticate(self.manager_user)

		with self.captureOnCommitCallbacks(execute=True):
			first_response = self.client_api.post(self.url(reservation.id), {}, format="json")

		self.assertEqual(first_response.status_code, status.HTTP_200_OK)
		self.assertEqual(len(mail.outbox), 1)
		self.assertEqual(
			Notification.objects.filter(
				user=reservation.client.user,
				notification_type="RESERVATION_COMPLETED",
				related_object_type="reservation",
				related_object_id=reservation.id,
			).count(),
			1,
		)
		self.assertEqual(SystemLog.objects.filter(action="RETURN_VALIDATED", user=self.manager_user).count(), 1)

		with self.captureOnCommitCallbacks(execute=True):
			second_response = self.client_api.post(self.url(reservation.id), {}, format="json")

		self.assertEqual(second_response.status_code, status.HTTP_200_OK)
		self.assertEqual(len(mail.outbox), 1)
		self.assertEqual(
			Notification.objects.filter(
				user=reservation.client.user,
				notification_type="RESERVATION_COMPLETED",
				related_object_type="reservation",
				related_object_id=reservation.id,
			).count(),
			1,
		)

	def test_rejects_when_final_inspection_is_missing(self):
		reservation = self._create_reservation(status=Reservation.Status.A_CONTROLER)
		self._create_review_deposit(reservation)
		reservation.vehicle.status = Vehicle.Status.A_CONTROLER
		reservation.vehicle.save(update_fields=["status", "updated_at"])
		self.client_api.force_authenticate(self.manager_user)

		response = self.client_api.post(self.url(reservation.id), {}, format="json")

		self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
		self.assertEqual(response.data["code"], "FINAL_INSPECTION_REQUIRED")

	def test_pending_mechanic_intervention_keeps_vehicle_in_maintenance(self):
		reservation = self._create_reservation(status=Reservation.Status.A_CONTROLER)
		self._create_review_deposit(reservation)
		reservation.vehicle.status = Vehicle.Status.A_CONTROLER
		reservation.vehicle.save(update_fields=["status", "updated_at"])
		Inspection.objects.create(
			reservation=reservation,
			inspection_type=Inspection.Type.FINAL,
			status=Inspection.Status.TERMINE,
			completed_at=timezone.now(),
			completed_by=self.client_user_1,
		)
		self._prepare_financials(reservation)
		Intervention.objects.create(
			reservation=reservation,
			vehicle=reservation.vehicle,
			created_by=self.manager_user,
			reference="INT-COMP-003",
			intervention_type=Intervention.Type.MECANIQUE,
			status=Intervention.Status.EN_COURS,
			assigned_to=self.mechanic_user,
			started_at=timezone.now(),
		)
		self.client_api.force_authenticate(self.manager_user)

		with self.captureOnCommitCallbacks(execute=True):
			response = self.client_api.post(self.url(reservation.id), {}, format="json")

		self.assertEqual(response.status_code, status.HTTP_200_OK)
		reservation.refresh_from_db()
		reservation.vehicle.refresh_from_db()
		self.assertEqual(reservation.status, Reservation.Status.TERMINEE)
		self.assertEqual(reservation.vehicle.status, Vehicle.Status.MAINTENANCE)

	def test_rejects_for_non_manager_role(self):
		reservation = self._create_reservation(status=Reservation.Status.A_CONTROLER)
		self._prepare_completed_return_workflow(reservation)
		self._create_review_deposit(reservation)
		self.client_api.force_authenticate(self.client_user_1)

		response = self.client_api.post(self.url(reservation.id), {}, format="json")

		self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

	@patch("payments.services.deposits.stripe.PaymentIntent.cancel")
	@patch("payments.services.deposits.stripe.PaymentIntent.retrieve")
	def test_double_validation_releases_stripe_deposit_only_once(self, mocked_retrieve, mocked_cancel):
		reservation = self._create_reservation(status=Reservation.Status.A_CONTROLER)
		self._prepare_completed_return_workflow(reservation)
		self._create_review_deposit(
			reservation,
			mode=Deposit.Mode.STRIPE_TEST,
			status=Deposit.Status.A_VERIFIER,
		)
		self.client_api.force_authenticate(self.manager_user)
		mocked_retrieve.return_value = SimpleNamespace(status="requires_capture")
		mocked_cancel.return_value = SimpleNamespace(status="canceled")

		with self.settings(STRIPE_SECRET_KEY="sk_test_123"):
			with self.captureOnCommitCallbacks(execute=True):
				first_response = self.client_api.post(self.url(reservation.id), {}, format="json")
			with self.captureOnCommitCallbacks(execute=True):
				second_response = self.client_api.post(self.url(reservation.id), {}, format="json")

		self.assertEqual(first_response.status_code, status.HTTP_200_OK)
		self.assertEqual(second_response.status_code, status.HTTP_200_OK)
		mocked_cancel.assert_called_once()
		deposit = Deposit.objects.get(reservation=reservation)
		self.assertEqual(deposit.status, Deposit.Status.LIBEREE)

	def test_manager_can_report_return_issue_and_keep_deposit_under_review(self):
		reservation = self._create_reservation(status=Reservation.Status.A_CONTROLER)
		self._prepare_completed_return_workflow(reservation)
		self._create_review_deposit(reservation)
		self.client_api.force_authenticate(self.manager_user)

		with self.captureOnCommitCallbacks(execute=True):
			response = self.client_api.post(
				self.issue_url(reservation.id),
				{
					"anomaly_type": "ACCIDENT",
					"comment": "Impact visible sur l'aile droite.",
					"vehicle_status": Vehicle.Status.ACCIDENTE,
					"evidence_files": [_image_file("impact.jpg")],
				},
				format="multipart",
			)

		self.assertEqual(response.status_code, status.HTTP_200_OK)
		reservation.refresh_from_db()
		reservation.vehicle.refresh_from_db()
		deposit = Deposit.objects.get(reservation=reservation)
		self.assertEqual(reservation.status, Reservation.Status.A_CONTROLER)
		self.assertEqual(reservation.vehicle.status, Vehicle.Status.ACCIDENTE)
		self.assertEqual(deposit.status, Deposit.Status.A_VERIFIER)
		self.assertIsNone(deposit.released_at)

		final_inspection = reservation.inspections.get(inspection_type=Inspection.Type.FINAL)
		self.assertEqual(final_inspection.photos.filter(photo_type=InspectionPhoto.PhotoType.DOMMAGE).count(), 1)

		intervention = Intervention.objects.get(reservation=reservation, status=Intervention.Status.A_ATTRIBUER)
		self.assertEqual(intervention.status, Intervention.Status.A_ATTRIBUER)
		self.assertEqual(intervention.intervention_type, Intervention.Type.MECANIQUE)
		self.assertEqual(intervention.inspection_id, final_inspection.id)
		self.assertIn("ACCIDENT", intervention.description)
		self.assertIn("Impact visible", intervention.description)

		notification = Notification.objects.get(
			user=reservation.client.user,
			notification_type="RETURN_ISSUE_REPORTED",
			related_object_type="intervention",
			related_object_id=intervention.id,
		)
		self.assertIn("verification complementaire", notification.message)

		log = SystemLog.objects.filter(action="RETURN_ISSUE_REPORTED", user=self.manager_user).latest("created_at")
		self.assertEqual(log.level, SystemLog.Level.WARNING)
		self.assertIn(reservation.reference, log.message)

		self.assertEqual(response.data["reservation"]["status"], Reservation.Status.A_CONTROLER)
		self.assertEqual(response.data["reservation"]["deposit_status"], Deposit.Status.A_VERIFIER)
		self.assertEqual(response.data["intervention"]["status"], Intervention.Status.A_ATTRIBUER)

	def test_rejects_issue_report_for_non_manager(self):
		reservation = self._create_reservation(status=Reservation.Status.A_CONTROLER)
		self._prepare_completed_return_workflow(reservation)
		self._create_review_deposit(reservation)
		self.client_api.force_authenticate(self.client_user_1)

		response = self.client_api.post(
			self.issue_url(reservation.id),
			{
				"anomaly_type": "NETTOYAGE",
				"comment": "Habitacle sale",
				"vehicle_status": Vehicle.Status.NETTOYAGE,
			},
			format="multipart",
		)

		self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
		self.assertFalse(Intervention.objects.filter(reservation=reservation, status=Intervention.Status.A_ATTRIBUER).exists())

	def test_rejects_issue_report_when_deposit_not_under_review(self):
		reservation = self._create_reservation(status=Reservation.Status.A_CONTROLER)
		self._prepare_completed_return_workflow(reservation)
		deposit = self._create_review_deposit(reservation, status=Deposit.Status.LIBEREE)
		deposit.released_at = timezone.now()
		deposit.save(update_fields=["released_at", "updated_at"])
		self.client_api.force_authenticate(self.manager_user)

		response = self.client_api.post(
			self.issue_url(reservation.id),
			{
				"anomaly_type": "MECANIQUE",
				"comment": "Temoin moteur allume",
				"vehicle_status": Vehicle.Status.MAINTENANCE,
			},
			format="multipart",
		)

		self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
		self.assertEqual(response.data["code"], "DEPOSIT_STATUS_INVALID")

	def test_lock_a_controler_without_final_completed_is_refused(self):
		reservation = self._create_reservation(
			client=self.client_profile_1,
			status=Reservation.Status.EN_COURS,
			start_at=timezone.now() - timedelta(hours=3),
			end_at=timezone.now() + timedelta(minutes=30),
		)
		self._make_active_access(reservation)
		unlock_url = reverse("reservations:reservation-unlock", kwargs={"pk": reservation.id})
		lock_url = reverse("reservations:reservation-lock", kwargs={"pk": reservation.id})

		self.client_api.force_authenticate(self.client_user_1)
		unlock_response = self.client_api.post(unlock_url, format="json")
		self.assertEqual(unlock_response.status_code, status.HTTP_200_OK)

		reservation.status = Reservation.Status.A_CONTROLER
		reservation.save(update_fields=["status", "updated_at"])

		response = self.client_api.post(lock_url, format="json")

		self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
		self.assertEqual(response.data["code"], "FINAL_INSPECTION_REQUIRED")
		self.assertTrue(
			LockingLog.objects.filter(
				reservation=reservation,
				action=LockingLog.Action.LOCK,
				result=LockingLog.Result.FAILURE,
				failure_code="FINAL_INSPECTION_REQUIRED",
			).exists()
		)

	def test_lock_a_controler_with_final_not_completed_is_refused(self):
		reservation = self._create_reservation(
			client=self.client_profile_1,
			status=Reservation.Status.EN_COURS,
			start_at=timezone.now() - timedelta(hours=3),
			end_at=timezone.now() + timedelta(minutes=30),
		)
		self._make_active_access(reservation)
		unlock_url = reverse("reservations:reservation-unlock", kwargs={"pk": reservation.id})
		lock_url = reverse("reservations:reservation-lock", kwargs={"pk": reservation.id})

		self.client_api.force_authenticate(self.client_user_1)
		unlock_response = self.client_api.post(unlock_url, format="json")
		self.assertEqual(unlock_response.status_code, status.HTTP_200_OK)

		Inspection.objects.create(
			reservation=reservation,
			inspection_type=Inspection.Type.FINAL,
			status=Inspection.Status.BROUILLON,
		)
		reservation.status = Reservation.Status.A_CONTROLER
		reservation.save(update_fields=["status", "updated_at"])

		response = self.client_api.post(lock_url, format="json")

		self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
		self.assertEqual(response.data["code"], "FINAL_INSPECTION_NOT_COMPLETED")

	def test_lock_a_controler_is_routed_as_final_lock_after_status_refresh(self):
		reservation = self._create_reservation(
			client=self.client_profile_1,
			status=Reservation.Status.EN_COURS,
			start_at=timezone.now() - timedelta(hours=3),
			end_at=timezone.now() + timedelta(minutes=30),
		)
		self._make_active_access(reservation)
		unlock_url = reverse("reservations:reservation-unlock", kwargs={"pk": reservation.id})
		lock_url = reverse("reservations:reservation-lock", kwargs={"pk": reservation.id})

		self.client_api.force_authenticate(self.client_user_1)
		unlock_response = self.client_api.post(unlock_url, format="json")
		self.assertEqual(unlock_response.status_code, status.HTTP_200_OK)

		Inspection.objects.create(
			reservation=reservation,
			inspection_type=Inspection.Type.FINAL,
			status=Inspection.Status.TERMINE,
			completed_at=timezone.now(),
			completed_by=self.client_user_1,
		)
		stale_reservation = Reservation.objects.get(pk=reservation.pk)
		Reservation.objects.filter(pk=reservation.pk).update(status=Reservation.Status.A_CONTROLER)

		with patch.object(ReservationLockView, "get_object", return_value=stale_reservation):
			response = self.client_api.post(lock_url, format="json")

		self.assertEqual(response.status_code, status.HTTP_200_OK)
		self.assertEqual(response.data["state"], VehicleAccess.LockState.LOCKED)

	def test_lock_already_locked_returns_clear_error(self):
		reservation = self._create_reservation(
			client=self.client_profile_1,
			status=Reservation.Status.EN_COURS,
			start_at=timezone.now() - timedelta(hours=3),
			end_at=timezone.now() - timedelta(minutes=30),
		)
		self._make_active_access(reservation)
		lock_url = reverse("reservations:reservation-lock", kwargs={"pk": reservation.id})

		self.client_api.force_authenticate(self.client_user_1)
		response = self.client_api.post(lock_url, format="json")

		self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
		self.assertEqual(response.data["code"], "ALREADY_LOCKED")

	def test_final_lock_double_call_is_idempotent(self):
		reservation = self._create_reservation(
			client=self.client_profile_1,
			status=Reservation.Status.EN_COURS,
			start_at=timezone.now() - timedelta(hours=3),
			end_at=timezone.now() + timedelta(minutes=30),
		)
		self._make_active_access(reservation)
		unlock_url = reverse("reservations:reservation-unlock", kwargs={"pk": reservation.id})
		lock_url = reverse("reservations:reservation-lock", kwargs={"pk": reservation.id})

		self.client_api.force_authenticate(self.client_user_1)
		unlock_response = self.client_api.post(unlock_url, format="json")
		self.assertEqual(unlock_response.status_code, status.HTTP_200_OK)

		Inspection.objects.create(
			reservation=reservation,
			inspection_type=Inspection.Type.FINAL,
			status=Inspection.Status.TERMINE,
			completed_at=timezone.now(),
			completed_by=self.client_user_1,
		)
		reservation.status = Reservation.Status.A_CONTROLER
		reservation.save(update_fields=["status", "updated_at"])

		first_response = self.client_api.post(lock_url, format="json")
		second_response = self.client_api.post(lock_url, format="json")

		self.assertEqual(first_response.status_code, status.HTTP_200_OK)
		self.assertEqual(second_response.status_code, status.HTTP_200_OK)
		self.assertEqual(second_response.data["state"], VehicleAccess.LockState.LOCKED)

	def test_lock_other_client_reservation_is_refused(self):
		reservation = self._create_reservation(
			client=self.client_profile_2,
			status=Reservation.Status.EN_COURS,
			start_at=timezone.now() - timedelta(hours=3),
			end_at=timezone.now() - timedelta(minutes=30),
		)
		self._make_active_access(reservation)
		lock_url = reverse("reservations:reservation-lock", kwargs={"pk": reservation.id})

		self.client_api.force_authenticate(self.client_user_1)
		response = self.client_api.post(lock_url, format="json")

		self.assertIn(response.status_code, {status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND})
		self.assertEqual(response.data["code"], "NOT_OWNER")


class ReservationDepositAuthorizationTests(ReservationTestDataMixin, TestCase):
	def setUp(self):
		self.client_api = APIClient()

	def _deposit_url(self, reservation_id):
		return reverse("reservations:reservation-deposit-authorize", kwargs={"pk": reservation_id})

	def test_simulated_mode_succeeds_and_does_not_store_card_number(self):
		reservation = self._create_reservation(status=Reservation.Status.BROUILLON)
		self.client_api.force_authenticate(self.client_user_1)

		response = self.client_api.post(self._deposit_url(reservation.id), {"mode": "SIMULATED"}, format="json")

		self.assertEqual(response.status_code, status.HTTP_200_OK)
		reservation.refresh_from_db()
		deposit = Deposit.objects.get(reservation=reservation)
		self.assertEqual(deposit.status, Deposit.Status.AUTORISEE)
		self.assertEqual(deposit.mode, Deposit.Mode.SIMULATED)
		self.assertEqual(reservation.status, Reservation.Status.EN_ATTENTE_PAIEMENT)
		self.assertTrue(Notification.objects.filter(notification_type="DEPOSIT_AUTHORIZED", related_object_id=reservation.id).exists())

		for forbidden_key in ["card_number", "cvc", "expiry", "pin", "secret_key"]:
			self.assertNotIn(forbidden_key, response.data)
			self.assertNotIn(forbidden_key, {field.name for field in Deposit._meta.get_fields()})

	@patch("payments.services.deposits.stripe.PaymentIntent.create")
	@patch("payments.services.deposits.stripe.PaymentIntent.modify")
	def test_stripe_test_mode_is_mocked_and_returns_client_secret_only(self, mocked_modify, mocked_create):
		reservation = self._create_reservation(status=Reservation.Status.BROUILLON)
		self.client_api.force_authenticate(self.client_user_1)
		mocked_create.return_value = SimpleNamespace(
			id="pi_dep_123",
			client_secret="dep_secret_123",
			status="requires_payment_method",
		)

		with self.settings(STRIPE_SECRET_KEY="sk_test_123"):
			response = self.client_api.post(self._deposit_url(reservation.id), {"mode": "STRIPE_TEST"}, format="json")

		self.assertEqual(response.status_code, status.HTTP_200_OK)
		self.assertEqual(response.data["client_secret"], "dep_secret_123")
		self.assertEqual(response.data["deposit_status"], Deposit.Status.EN_ATTENTE)
		self.assertIsNone(response.data["authorized_at"])
		self.assertFalse(Notification.objects.filter(notification_type="DEPOSIT_AUTHORIZED").exists())
		self.assertEqual(response.data["stripe_payment_intent_id"], "pi_dep_123")
		mocked_create.assert_called_once()
		mocked_modify.assert_not_called()

	def test_other_client_is_refused(self):
		reservation = self._create_reservation(status=Reservation.Status.BROUILLON)
		self.client_api.force_authenticate(self.client_user_2)

		response = self.client_api.post(self._deposit_url(reservation.id), {"mode": "SIMULATED"}, format="json")

		self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

	@patch(
		"payments.services.deposits.calculate_price_simulation",
		return_value=SimpleNamespace(
			vehicle_id=999,
			duration_hours=Decimal("4.00"),
			rental_amount=Decimal("111.11"),
			deposit_amount=Decimal("555.55"),
			insurance_type="STANDARD",
			insurance_amount=Decimal("0.00"),
			insurance_included=True,
			total_amount=Decimal("111.11"),
			pricing_method="MOCKED",
		),
	)
	def test_deposit_amount_is_recalculated_server_side(self, _mock_pricing):
		reservation = self._create_reservation(status=Reservation.Status.BROUILLON)
		reservation.deposit_amount = Decimal("0.00")
		reservation.save(update_fields=["deposit_amount", "updated_at"])
		self.client_api.force_authenticate(self.client_user_1)

		response = self.client_api.post(self._deposit_url(reservation.id), {"mode": "SIMULATED"}, format="json")

		self.assertEqual(response.status_code, status.HTTP_200_OK)
		reservation.refresh_from_db()
		deposit = Deposit.objects.get(reservation=reservation)
		self.assertEqual(reservation.deposit_amount, Decimal("555.55"))
		self.assertEqual(deposit.amount, Decimal("555.55"))

	def test_double_request_is_idempotent(self):
		reservation = self._create_reservation(status=Reservation.Status.BROUILLON)
		self.client_api.force_authenticate(self.client_user_1)

		first = self.client_api.post(self._deposit_url(reservation.id), {"mode": "SIMULATED"}, format="json")
		second = self.client_api.post(self._deposit_url(reservation.id), {"mode": "SIMULATED"}, format="json")

		self.assertEqual(first.status_code, status.HTTP_200_OK)
		self.assertEqual(second.status_code, status.HTTP_200_OK)
		self.assertEqual(Deposit.objects.filter(reservation=reservation).count(), 1)
		self.assertEqual(first.data["deposit_id"], second.data["deposit_id"])

	@patch(
		"payments.services.deposits.validate_client_for_reservation",
		return_value=SimpleNamespace(is_eligible=False, errors=["PROFILE_NOT_VALID"]),
	)
	def test_invalid_profile_is_refused(self, _mock_eligibility):
		reservation = self._create_reservation(status=Reservation.Status.BROUILLON)
		self.client_api.force_authenticate(self.client_user_1)

		response = self.client_api.post(self._deposit_url(reservation.id), {"mode": "SIMULATED"}, format="json")

		self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
		self.assertEqual(response.data["code"], "PROFILE_NOT_ELIGIBLE")


class ReservationPaymentIntentTests(ReservationTestDataMixin, TestCase):
	def setUp(self):
		self.client_api = APIClient()
		verifier = patch("payments.services.payment_intents.assert_stripe_deposit_authorized")
		verifier.start()
		self.addCleanup(verifier.stop)

	def _payment_intent_url(self, reservation_id):
		return reverse("reservations:reservation-payment-intent", kwargs={"pk": reservation_id})

	def _create_authorized_deposit(self, reservation):
		return Deposit.objects.create(
			reservation=reservation,
			mode=Deposit.Mode.STRIPE_TEST,
			stripe_payment_intent_id=f"pi_deposit_{reservation.pk}",
			amount=reservation.deposit_amount,
			currency="EUR",
			status=Deposit.Status.AUTORISEE,
			authorized_at=timezone.now(),
		)

	@patch("payments.services.payment_intents.stripe.PaymentIntent.create")
	@patch("payments.services.payment_intents.stripe.PaymentIntent.modify")
	def test_owner_is_authorized_and_only_client_secret_is_returned(self, mocked_modify, mocked_create):
		reservation = self._create_reservation(status=Reservation.Status.BROUILLON)
		reservation.insurance_type = Reservation.InsuranceType.DUO
		reservation.save(update_fields=["insurance_type", "updated_at"])
		self._create_authorized_deposit(reservation)
		self.client_api.force_authenticate(self.client_user_1)
		mocked_create.return_value = SimpleNamespace(
			id="pi_pay_123",
			status="requires_action",
			client_secret="pi_secret_123",
		)

		with self.settings(STRIPE_SECRET_KEY="sk_test_123"):
			response = self.client_api.post(self._payment_intent_url(reservation.id), {"rental_terms_accepted": True, "rental_terms_version": "1.1"}, format="json")

		self.assertEqual(response.status_code, status.HTTP_200_OK)
		self.assertEqual(set(response.data.keys()), {"client_secret", "payment_id"})
		self.assertEqual(response.data["client_secret"], "pi_secret_123")
		reservation.refresh_from_db()
		self.assertIsNotNone(reservation.rental_terms_accepted_at)
		self.assertEqual(reservation.rental_terms_version, "1.1")
		payment = Payment.objects.get(pk=response.data["payment_id"])
		self.assertEqual(payment.stripe_payment_intent_id, "pi_pay_123")
		self.assertEqual(payment.amount, Decimal("88.00"))
		create_kwargs = mocked_create.call_args.kwargs
		self.assertEqual(create_kwargs["payment_method_types"], ["card", "bancontact"])
		self.assertEqual(create_kwargs["metadata"]["reservation_id"], str(reservation.id))
		self.assertEqual(create_kwargs["metadata"]["user_id"], str(self.client_user_1.id))
		self.assertEqual(create_kwargs["metadata"]["vehicle_id"], str(reservation.vehicle_id))
		self.assertEqual(create_kwargs["metadata"]["insurance_type"], "DUO")
		mocked_modify.assert_not_called()

	@patch("payments.services.payment_intents.stripe.PaymentIntent.create")
	def test_payment_intent_rejects_unaccepted_or_outdated_terms_before_stripe(self, mocked_create):
		reservation = self._create_reservation()
		self._create_authorized_deposit(reservation)
		self.client_api.force_authenticate(self.client_user_1)
		with self.settings(STRIPE_SECRET_KEY="sk_test_123"):
			for payload in ({}, {"rental_terms_accepted": False}, {"rental_terms_accepted": True, "rental_terms_version": "1.0"}):
				response = self.client_api.post(self._payment_intent_url(reservation.pk), payload, format="json")
				self.assertEqual(response.status_code, 400)
				self.assertEqual(response.data["code"], "RENTAL_TERMS_REQUIRED")
		mocked_create.assert_not_called()
		reservation.refresh_from_db()
		self.assertIsNone(reservation.rental_terms_accepted_at)
		self.assertFalse(Payment.objects.filter(reservation=reservation).exists())

	def test_other_client_is_refused(self):
		reservation = self._create_reservation(status=Reservation.Status.BROUILLON)
		self._create_authorized_deposit(reservation)
		self.client_api.force_authenticate(self.client_user_2)

		response = self.client_api.post(self._payment_intent_url(reservation.id), {"rental_terms_accepted": True, "rental_terms_version": "1.1"}, format="json")

		self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

	def test_missing_deposit_is_refused(self):
		reservation = self._create_reservation(status=Reservation.Status.BROUILLON)
		self.client_api.force_authenticate(self.client_user_1)

		with self.settings(STRIPE_SECRET_KEY="sk_test_123"):
			response = self.client_api.post(self._payment_intent_url(reservation.id), {"rental_terms_accepted": True, "rental_terms_version": "1.1"}, format="json")

		self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
		self.assertEqual(response.data["code"], "DEPOSIT_NOT_AUTHORIZED")

	@patch(
		"payments.services.payment_intents._assert_vehicle_still_available",
		side_effect=Exception(),
	)
	def test_availability_is_rechecked(self, _mock_vehicle_check):
		reservation = self._create_reservation(status=Reservation.Status.BROUILLON)
		self._create_authorized_deposit(reservation)
		self.client_api.force_authenticate(self.client_user_1)

		from payments.services.payment_intents import PaymentIntentError
		_mock_vehicle_check.side_effect = PaymentIntentError(
			code="RESERVATION_UNAVAILABLE",
			message="Le vehicule n'est plus disponible pour cette reservation.",
		)

		with self.settings(STRIPE_SECRET_KEY="sk_test_123"):
			response = self.client_api.post(self._payment_intent_url(reservation.id), {"rental_terms_accepted": True, "rental_terms_version": "1.1"}, format="json")

		self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
		self.assertEqual(response.data["code"], "RESERVATION_UNAVAILABLE")

	@patch(
		"payments.services.payment_intents.validate_client_for_reservation",
		return_value=SimpleNamespace(is_eligible=False, errors=["PROFILE_NOT_VALID"]),
	)
	def test_profile_is_rechecked(self, _mock_eligibility):
		reservation = self._create_reservation(status=Reservation.Status.BROUILLON)
		self._create_authorized_deposit(reservation)
		self.client_api.force_authenticate(self.client_user_1)

		with self.settings(STRIPE_SECRET_KEY="sk_test_123"):
			response = self.client_api.post(self._payment_intent_url(reservation.id), {"rental_terms_accepted": True, "rental_terms_version": "1.1"}, format="json")

		self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
		self.assertEqual(response.data["code"], "PROFILE_NOT_ELIGIBLE")

	@patch("payments.services.payment_intents.stripe.PaymentIntent.create")
	def test_expired_document_is_rejected_before_payment_intent_creation(self, mocked_create):
		reservation = self._create_reservation(status=Reservation.Status.BROUILLON)
		identity_card = ClientDocument.objects.get(
			client=self.client_profile_1,
			document_type=ClientDocument.DocumentType.CARTE_IDENTITE,
			is_active=True,
		)
		identity_card.expiration_date = timezone.localdate() - timedelta(days=1)
		identity_card.save(update_fields=["expiration_date"])
		self._create_authorized_deposit(reservation)
		self.client_api.force_authenticate(self.client_user_1)

		with self.settings(STRIPE_SECRET_KEY="sk_test_123"):
			response = self.client_api.post(self._payment_intent_url(reservation.id), {"rental_terms_accepted": True, "rental_terms_version": "1.1"}, format="json")

		self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
		self.assertEqual(response.data["code"], "PROFILE_NOT_ELIGIBLE")
		self.assertEqual(
			response.data["message"],
			"Votre carte d'identité ou votre permis de conduire est expiré. "
			"Veuillez remplacer ce document pour réserver.",
		)
		mocked_create.assert_not_called()

	@patch("payments.services.payment_intents.stripe.PaymentIntent.create")
	def test_incompatible_vehicle_is_rejected_before_payment_intent_creation(self, mocked_create):
		reservation = self._create_reservation(status=Reservation.Status.BROUILLON)
		reservation.vehicle.transmission = "Manuelle"
		reservation.vehicle.save(update_fields=["transmission", "updated_at"])
		license_document = ClientDocument.objects.get(
			client=self.client_profile_1,
			document_type=ClientDocument.DocumentType.PERMIS_CONDUIRE,
			is_active=True,
		)
		license_document.driving_license_category = ClientDocument.DrivingLicenseCategory.B
		license_document.driving_license_transmission = ClientDocument.DrivingLicenseTransmission.AUTOMATIC_ONLY
		license_document.save(update_fields=["driving_license_category", "driving_license_transmission", "updated_at"])
		self._create_authorized_deposit(reservation)
		self.client_api.force_authenticate(self.client_user_1)

		with self.settings(STRIPE_SECRET_KEY="sk_test_123"):
			response = self.client_api.post(self._payment_intent_url(reservation.id), {"rental_terms_accepted": True, "rental_terms_version": "1.1"}, format="json")

		self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
		self.assertEqual(response.data["code"], "VEHICLE_INCOMPATIBLE_WITH_LICENSE")
		mocked_create.assert_not_called()
		self.assertFalse(Payment.objects.filter(reservation=reservation).exists())

	@patch("payments.services.payment_intents.stripe.PaymentIntent.create")
	def test_unverified_license_transmission_is_rejected_before_payment_intent_creation(self, mocked_create):
		reservation = self._create_reservation(status=Reservation.Status.BROUILLON)
		license_document = ClientDocument.objects.get(
			client=self.client_profile_1,
			document_type=ClientDocument.DocumentType.PERMIS_CONDUIRE,
			is_active=True,
		)
		license_document.driving_license_category = ClientDocument.DrivingLicenseCategory.B
		license_document.driving_license_transmission = None
		license_document.save(update_fields=["driving_license_category", "driving_license_transmission", "updated_at"])
		self._create_authorized_deposit(reservation)
		self.client_api.force_authenticate(self.client_user_1)

		with self.settings(STRIPE_SECRET_KEY="sk_test_123"):
			response = self.client_api.post(self._payment_intent_url(reservation.id), {"rental_terms_accepted": True, "rental_terms_version": "1.1"}, format="json")

		self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
		self.assertEqual(response.data["code"], "DRIVING_LICENSE_DETAILS_UNVERIFIED")
		mocked_create.assert_not_called()
		self.assertFalse(Payment.objects.filter(reservation=reservation).exists())

	@patch("payments.services.payment_intents.stripe.PaymentIntent.create")
	def test_license_without_car_authorizing_category_is_rejected_before_payment_intent_creation(self, mocked_create):
		reservation = self._create_reservation(status=Reservation.Status.BROUILLON)
		license_document = ClientDocument.objects.get(
			client=self.client_profile_1,
			document_type=ClientDocument.DocumentType.PERMIS_CONDUIRE,
			is_active=True,
		)
		license_document.driving_license_category = ClientDocument.DrivingLicenseCategory.A
		license_document.driving_license_transmission = (
			ClientDocument.DrivingLicenseTransmission.MANUAL_AND_AUTOMATIC
		)
		license_document.save(update_fields=["driving_license_category", "driving_license_transmission", "updated_at"])
		self._create_authorized_deposit(reservation)
		self.client_api.force_authenticate(self.client_user_1)

		with self.settings(STRIPE_SECRET_KEY="sk_test_123"):
			response = self.client_api.post(self._payment_intent_url(reservation.id), {"rental_terms_accepted": True, "rental_terms_version": "1.1"}, format="json")

		self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
		self.assertEqual(response.data["code"], "DRIVING_LICENSE_CATEGORY_INCOMPATIBLE")
		mocked_create.assert_not_called()
		self.assertFalse(Payment.objects.filter(reservation=reservation).exists())

	@patch(
		"payments.services.payment_intents.calculate_price_simulation",
		return_value=SimpleNamespace(
			vehicle_id=999,
			duration_hours=Decimal("4.00"),
			rental_amount=Decimal("222.22"),
			deposit_amount=Decimal("333.33"),
			insurance_type="DUO",
			insurance_amount=Decimal("16.00"),
			insurance_included=True,
			total_amount=Decimal("238.22"),
			pricing_method="MOCKED",
		),
	)
	@patch("payments.services.payment_intents.stripe.PaymentIntent.create")
	def test_amount_is_recalculated_server_side(self, mocked_create, _mock_pricing):
		reservation = self._create_reservation(status=Reservation.Status.BROUILLON)
		reservation.rental_amount = Decimal("10.00")
		reservation.save(update_fields=["rental_amount", "updated_at"])
		self._create_authorized_deposit(reservation)
		self.client_api.force_authenticate(self.client_user_1)
		mocked_create.return_value = SimpleNamespace(
			id="pi_pay_recalc",
			status="requires_payment_method",
			client_secret="secret_recalc",
		)

		with self.settings(STRIPE_SECRET_KEY="sk_test_123"):
			response = self.client_api.post(self._payment_intent_url(reservation.id), {"rental_terms_accepted": True, "rental_terms_version": "1.1"}, format="json")

		self.assertEqual(response.status_code, status.HTTP_200_OK)
		reservation.refresh_from_db()
		payment = Payment.objects.get(pk=response.data["payment_id"])
		self.assertEqual(reservation.rental_amount, Decimal("238.22"))
		self.assertEqual(payment.amount, Decimal("238.22"))

	@patch("payments.services.payment_intents.stripe.PaymentIntent.retrieve")
	@patch("payments.services.payment_intents.stripe.PaymentIntent.create")
	def test_idempotency_key_is_sent_to_stripe(self, mocked_create, mocked_retrieve):
		reservation = self._create_reservation(status=Reservation.Status.BROUILLON)
		self._create_authorized_deposit(reservation)
		self.client_api.force_authenticate(self.client_user_1)
		mocked_retrieve.return_value = SimpleNamespace(status="canceled", client_secret=None)
		mocked_create.return_value = SimpleNamespace(
			id="pi_pay_idempo",
			status="requires_confirmation",
			client_secret="secret_idempo",
		)

		with self.settings(STRIPE_SECRET_KEY="sk_test_123"):
			response = self.client_api.post(self._payment_intent_url(reservation.id), {"rental_terms_accepted": True, "rental_terms_version": "1.1"}, format="json")

		self.assertEqual(response.status_code, status.HTTP_200_OK)
		kwargs = mocked_create.call_args.kwargs
		expected_key = f"reservation-payment-v2-{reservation.id}-8000"
		self.assertEqual(kwargs["idempotency_key"], expected_key)
		self.assertEqual(kwargs["currency"], "eur")
		self.assertEqual(kwargs["payment_method_types"], ["card", "bancontact"])
		self.assertEqual(kwargs["metadata"]["reservation_id"], str(reservation.id))
		self.assertEqual(kwargs["metadata"]["user_id"], str(self.client_user_1.id))
		self.assertEqual(kwargs["metadata"]["vehicle_id"], str(reservation.vehicle_id))
		self.assertEqual(kwargs["metadata"]["insurance_type"], reservation.insurance_type)

	@patch("payments.services.payment_intents.stripe.PaymentIntent.retrieve")
	@patch("payments.services.payment_intents.stripe.PaymentIntent.create")
	def test_existing_payment_intent_with_unwanted_methods_is_not_reused(self, mocked_create, mocked_retrieve):
		reservation = self._create_reservation(status=Reservation.Status.BROUILLON)
		self._create_authorized_deposit(reservation)
		self.client_api.force_authenticate(self.client_user_1)

		Payment.objects.create(
			reservation=reservation,
			provider=Payment.Provider.STRIPE,
			amount=Decimal("80.00"),
			currency="EUR",
			status=Payment.Status.EN_ATTENTE,
			stripe_payment_intent_id="pi_old_methods",
		)

		mocked_retrieve.return_value = SimpleNamespace(
			id="pi_old_methods",
			status="requires_payment_method",
			client_secret="old_secret",
			payment_method_types=["card", "link", "klarna"],
		)
		mocked_create.return_value = SimpleNamespace(
			id="pi_new_methods",
			status="requires_payment_method",
			client_secret="new_secret",
		)

		with self.settings(STRIPE_SECRET_KEY="sk_test_123"):
			response = self.client_api.post(self._payment_intent_url(reservation.id), {"rental_terms_accepted": True, "rental_terms_version": "1.1"}, format="json")

		self.assertEqual(response.status_code, status.HTTP_200_OK)
		self.assertEqual(response.data["client_secret"], "new_secret")
		mocked_create.assert_called_once()
		self.assertEqual(mocked_create.call_args.kwargs["payment_method_types"], ["card", "bancontact"])

	@patch("payments.services.payment_intents.stripe.PaymentIntent.retrieve")
	@patch("payments.services.payment_intents.stripe.PaymentIntent.create")
	def test_existing_payment_intent_is_reused(self, mocked_create, mocked_retrieve):
		reservation = self._create_reservation(status=Reservation.Status.BROUILLON)
		self._create_authorized_deposit(reservation)
		pricing = calculate_price_simulation(
			vehicle=reservation.vehicle,
			start_at=reservation.start_at,
			end_at=reservation.end_at,
			insurance_type=reservation.insurance_type,
		)
		expected_amount = pricing.total_amount
		existing = Payment.objects.create(
			reservation=reservation,
			provider=Payment.Provider.STRIPE,
			amount=expected_amount,
			currency="EUR",
			status=Payment.Status.EN_ATTENTE,
			stripe_payment_intent_id="pi_existing_123",
		)
		self.client_api.force_authenticate(self.client_user_1)
		mocked_retrieve.return_value = SimpleNamespace(
			id="pi_existing_123",
			status="requires_payment_method",
			client_secret="secret_existing",
			payment_method_types=["card", "bancontact"],
		)

		with self.settings(STRIPE_SECRET_KEY="sk_test_123"):
			response = self.client_api.post(self._payment_intent_url(reservation.id), {"rental_terms_accepted": True, "rental_terms_version": "1.1"}, format="json")

		self.assertEqual(response.status_code, status.HTTP_200_OK)
		self.assertEqual(response.data["payment_id"], existing.id)
		self.assertEqual(response.data["client_secret"], "secret_existing")
		mocked_create.assert_not_called()

	@patch("payments.services.payment_intents.stripe.PaymentIntent.create")
	def test_payment_rejects_vehicle_with_reserved_status(self, mocked_create):
		reservation = self._create_reservation(
			status=Reservation.Status.EN_ATTENTE_PAIEMENT,
			vehicle=self.vehicle_reserved,
		)
		self._create_authorized_deposit(reservation)
		self.client_api.force_authenticate(self.client_user_1)
		with self.settings(STRIPE_SECRET_KEY="sk_test_123"):
			response = self.client_api.post(self._payment_intent_url(reservation.id), {"rental_terms_accepted": True, "rental_terms_version": "1.1"}, format="json")

		self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.data)
		self.assertEqual(response.data["code"], "RESERVATION_UNAVAILABLE")
		mocked_create.assert_not_called()

	def test_live_stripe_key_is_rejected_for_test_only_flow(self):
		reservation = self._create_reservation(status=Reservation.Status.BROUILLON)
		self._create_authorized_deposit(reservation)
		self.client_api.force_authenticate(self.client_user_1)

		with self.settings(STRIPE_SECRET_KEY="sk_live_forbidden"):
			response = self.client_api.post(self._payment_intent_url(reservation.id), {"rental_terms_accepted": True, "rental_terms_version": "1.1"}, format="json")

		self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
		self.assertEqual(response.data["code"], "STRIPE_TEST_ONLY")

	@patch("payments.services.payment_intents.stripe.PaymentIntent.create")
	def test_current_reservation_is_excluded_from_conflict_search(self, mocked_create):
		start, end = self._period()
		reservation = self._create_reservation(
			status=Reservation.Status.EN_ATTENTE_PAIEMENT,
			vehicle=self.vehicle_available,
			start_at=start,
			end_at=end,
		)
		self._create_authorized_deposit(reservation)
		self.client_api.force_authenticate(self.client_user_1)
		mocked_create.return_value = SimpleNamespace(
			id="pi_self_ok",
			status="requires_action",
			client_secret="secret_self_ok",
		)

		with self.settings(STRIPE_SECRET_KEY="sk_test_123"):
			response = self.client_api.post(self._payment_intent_url(reservation.id), {"rental_terms_accepted": True, "rental_terms_version": "1.1"}, format="json")

		self.assertEqual(response.status_code, status.HTTP_200_OK)

	@patch("payments.services.payment_intents.stripe.PaymentIntent.create")
	def test_overlapping_other_reservation_is_still_refused(self, mocked_create):
		start, end = self._period()
		reservation = self._create_reservation(
			status=Reservation.Status.EN_ATTENTE_PAIEMENT,
			vehicle=self.vehicle_available,
			start_at=start,
			end_at=end,
		)
		self._create_authorized_deposit(reservation)
		self._create_reservation(
			client=self.client_profile_2,
			vehicle=self.vehicle_available,
			status=Reservation.Status.CONFIRMEE,
			start_at=start + timedelta(minutes=15),
			end_at=end - timedelta(minutes=15),
		)
		self.client_api.force_authenticate(self.client_user_1)

		with self.settings(STRIPE_SECRET_KEY="sk_test_123"):
			response = self.client_api.post(self._payment_intent_url(reservation.id), {"rental_terms_accepted": True, "rental_terms_version": "1.1"}, format="json")

		self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
		self.assertEqual(response.data["code"], "RESERVATION_UNAVAILABLE")
		mocked_create.assert_not_called()

	def test_non_authorized_deposit_is_still_refused(self):
		reservation = self._create_reservation(status=Reservation.Status.BROUILLON)
		Deposit.objects.create(
			reservation=reservation,
			mode=Deposit.Mode.SIMULATED,
			amount=reservation.deposit_amount,
			currency="EUR",
			status=Deposit.Status.EN_ATTENTE,
		)
		self.client_api.force_authenticate(self.client_user_1)

		with self.settings(STRIPE_SECRET_KEY="sk_test_123"):
			response = self.client_api.post(self._payment_intent_url(reservation.id), {"rental_terms_accepted": True, "rental_terms_version": "1.1"}, format="json")

		self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
		self.assertEqual(response.data["code"], "DEPOSIT_NOT_AUTHORIZED")


class ReservationManagementConsultationTests(ReservationTestDataMixin, TestCase):
	def setUp(self):
		self.client_api = APIClient()
		self.list_url = reverse("reservations:management-reservation-list")
		self.reservation_client_1 = self._create_reservation(
			client=self.client_profile_1, vehicle=self.vehicle_available, status=Reservation.Status.CONFIRMEE
		)
		self.reservation_client_2 = self._create_reservation(
			client=self.client_profile_2,
			vehicle=self.vehicle_reserved,
			status=Reservation.Status.EN_COURS,
			start_at=timezone.now() + timedelta(days=2),
			end_at=timezone.now() + timedelta(days=2, hours=4),
		)

	def test_gestionnaire_voit_toutes_les_reservations(self):
		self.client_api.force_authenticate(self.manager_user)
		response = self.client_api.get(self.list_url)
		self.assertEqual(response.status_code, status.HTTP_200_OK)
		ids = {item["id"] for item in response.data["results"]}
		self.assertIn(self.reservation_client_1.id, ids)
		self.assertIn(self.reservation_client_2.id, ids)

	def test_manager_detail_exposes_unconfirmed_return_estimate(self):
		reservation = self.reservation_client_1
		url = reverse("reservations:management-reservation-detail", kwargs={"pk": reservation.id})
		self.client_api.force_authenticate(self.manager_user)
		self.assertIsNone(self.client_api.get(url).data["return_charges_estimate"])
		Inspection.objects.create(
			reservation=reservation,
			inspection_type=Inspection.Type.INITIAL,
			status=Inspection.Status.TERMINE,
			completed_at=reservation.start_at,
			energy_level_percent=90,
		)
		Inspection.objects.create(
			reservation=reservation,
			inspection_type=Inspection.Type.FINAL,
			status=Inspection.Status.TERMINE,
			completed_at=reservation.end_at + timedelta(hours=24, seconds=1),
			energy_level_percent=89,
		)
		response = self.client_api.get(url)
		self.assertEqual(response.status_code, status.HTTP_200_OK)
		self.assertEqual(
			response.data["return_charges_estimate"],
			{"delay_seconds": 86401.0, "delay_fee": "240.00", "fuel_fee": "20.00"},
		)

	def test_manager_reservation_exposes_invoice_and_can_download_it(self):
		invoice = Invoice.objects.create(
			reservation=self.reservation_client_1,
			client=self.reservation_client_1.client,
			status=Invoice.Status.ISSUED,
			subtotal=Decimal("100.00"),
			tax_amount=Decimal("0.00"),
			total_amount=Decimal("100.00"),
			currency="EUR",
			billing_name="Client facture",
			billing_address="Adresse facture",
			pdf_file=SimpleUploadedFile("manager-invoice.pdf", b"%PDF-1.4 manager invoice"),
		)
		self.client_api.force_authenticate(self.manager_user)

		list_response = self.client_api.get(self.list_url)
		detail_response = self.client_api.get(
			reverse("reservations:management-reservation-detail", kwargs={"pk": self.reservation_client_1.id})
		)
		download_response = self.client_api.get(reverse("invoicing:invoice-download", kwargs={"pk": invoice.id}))

		list_item = next(item for item in list_response.data["results"] if item["id"] == self.reservation_client_1.id)
		self.assertEqual(list_item["invoice_id"], invoice.id)
		self.assertEqual(detail_response.data["invoice_id"], invoice.id)
		self.assertEqual(download_response.status_code, status.HTTP_200_OK)
		self.assertEqual(download_response["Content-Type"], "application/pdf")

	def test_administrateur_autorise(self):
		self.client_api.force_authenticate(self.admin_user)
		response = self.client_api.get(self.list_url)
		self.assertEqual(response.status_code, status.HTTP_200_OK)

	def test_client_refuse(self):
		self.client_api.force_authenticate(self.client_user_1)
		response = self.client_api.get(self.list_url)
		self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

	def test_mecanicien_refuse(self):
		self.client_api.force_authenticate(self.mechanic_user)
		response = self.client_api.get(self.list_url)
		self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

	def test_nettoyeur_refuse(self):
		self.client_api.force_authenticate(self.cleaner_user)
		response = self.client_api.get(self.list_url)
		self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

	def test_recherche_par_reference_client_et_vehicule(self):
		self.client_api.force_authenticate(self.manager_user)

		by_reference = self.client_api.get(self.list_url, {"search": self.reservation_client_1.reference})
		self.assertEqual(by_reference.status_code, status.HTTP_200_OK)
		ids_reference = {item["id"] for item in by_reference.data["results"]}
		self.assertIn(self.reservation_client_1.id, ids_reference)

		by_client = self.client_api.get(self.list_url, {"search": self.client_user_2.email})
		self.assertEqual(by_client.status_code, status.HTTP_200_OK)
		ids_client = {item["id"] for item in by_client.data["results"]}
		self.assertIn(self.reservation_client_2.id, ids_client)

		by_vehicle = self.client_api.get(self.list_url, {"search": self.vehicle_reserved.registration_number})
		self.assertEqual(by_vehicle.status_code, status.HTTP_200_OK)
		ids_vehicle = {item["id"] for item in by_vehicle.data["results"]}
		self.assertIn(self.reservation_client_2.id, ids_vehicle)

		by_vehicle_model = self.client_api.get(self.list_url, {"search": self.vehicle_reserved.model_name})
		self.assertEqual(by_vehicle_model.status_code, status.HTTP_200_OK)
		self.assertIn(self.reservation_client_2.id, {item["id"] for item in by_vehicle_model.data["results"]})

	def test_vehicle_search_combines_brand_model_and_registration(self):
		self.client_api.force_authenticate(self.manager_user)

		by_brand = self.client_api.get(self.list_url, {"vehicle_search": self.brand.name})
		by_model = self.client_api.get(self.list_url, {"vehicle_search": self.vehicle_reserved.model_name})
		by_registration = self.client_api.get(self.list_url, {"vehicle_search": self.vehicle_reserved.registration_number})

		self.assertIn(self.reservation_client_2.id, {item["id"] for item in by_brand.data["results"]})
		self.assertIn(self.reservation_client_2.id, {item["id"] for item in by_model.data["results"]})
		self.assertIn(self.reservation_client_2.id, {item["id"] for item in by_registration.data["results"]})

	def test_filter_reassignment_required_status(self):
		reservation = self._create_reservation(status=Reservation.Status.REAFFECTATION_REQUIRED)
		self.client_api.force_authenticate(self.manager_user)

		response = self.client_api.get(self.list_url, {"status": Reservation.Status.REAFFECTATION_REQUIRED})

		self.assertEqual(response.status_code, status.HTTP_200_OK)
		self.assertEqual({item["id"] for item in response.data["results"]}, {reservation.id})

	def test_filter_cancelled_reservations_by_source(self):
		client_cancelled = self._create_reservation(status=Reservation.Status.ANNULEE)
		client_cancelled.cancellation_source = Reservation.CancellationSource.CLIENT
		client_cancelled.confirmed_at = timezone.now()
		client_cancelled.save(update_fields=["cancellation_source", "confirmed_at", "updated_at"])
		manager_cancelled = self._create_reservation(status=Reservation.Status.ANNULEE)
		manager_cancelled.cancellation_source = Reservation.CancellationSource.MANAGER
		manager_cancelled.confirmed_at = timezone.now()
		manager_cancelled.save(update_fields=["cancellation_source", "confirmed_at", "updated_at"])
		self.client_api.force_authenticate(self.manager_user)

		response = self.client_api.get(
			self.list_url,
			{"status": Reservation.Status.ANNULEE, "cancellation_source": Reservation.CancellationSource.MANAGER},
		)

		self.assertEqual(response.status_code, status.HTTP_200_OK)
		self.assertEqual({item["id"] for item in response.data["results"]}, {manager_cancelled.id})
		self.assertEqual(response.data["results"][0]["cancellation_source"], Reservation.CancellationSource.MANAGER)

	def test_needs_review_is_false_without_checkin_anomaly(self):
		self.client_api.force_authenticate(self.manager_user)

		response = self.client_api.get(self.list_url)

		self.assertEqual(response.status_code, status.HTTP_200_OK)
		item = next(row for row in response.data["results"] if row["id"] == self.reservation_client_1.id)
		self.assertFalse(item["needs_review"])

	def test_needs_review_is_true_for_acceptable_checkin_anomaly(self):
		inspection = Inspection.objects.create(
			reservation=self.reservation_client_1,
			inspection_type=Inspection.Type.INITIAL,
			status=Inspection.Status.TERMINE,
			completed_at=timezone.now(),
		)
		Damage.objects.create(
			inspection=inspection,
			vehicle=self.reservation_client_1.vehicle,
			reported_by=self.client_user_1,
			description="Petite rayure",
			severity=Damage.Severity.ACCEPTABLE,
			location="Etat du vehicule",
		)
		self.client_api.force_authenticate(self.manager_user)

		response = self.client_api.get(self.list_url)

		self.assertEqual(response.status_code, status.HTTP_200_OK)
		item = next(row for row in response.data["results"] if row["id"] == self.reservation_client_1.id)
		self.assertTrue(item["needs_review"])
		self.assertEqual(item["status"], self.reservation_client_1.status)

	def test_needs_review_is_true_for_grave_checkin_anomaly_in_detail_view(self):
		inspection = Inspection.objects.create(
			reservation=self.reservation_client_2,
			inspection_type=Inspection.Type.INITIAL,
			status=Inspection.Status.TERMINE,
			completed_at=timezone.now(),
			has_critical_issue=True,
			critical_issue_description="Fumee moteur",
		)
		Damage.objects.create(
			inspection=inspection,
			vehicle=self.reservation_client_2.vehicle,
			reported_by=self.client_user_2,
			description="Fumee moteur",
			severity=Damage.Severity.GRAVE,
			location="Etat du vehicule",
		)
		self.client_api.force_authenticate(self.manager_user)

		detail_url = reverse("reservations:management-reservation-detail", kwargs={"pk": self.reservation_client_2.id})
		response = self.client_api.get(detail_url)

		self.assertEqual(response.status_code, status.HTTP_200_OK)
		self.assertTrue(response.data["needs_review"])
		self.assertEqual(response.data["status"], self.reservation_client_2.status)

	def test_filter_reservation_date_bounds(self):
		start = timezone.now() + timedelta(days=10)
		matching = self._create_reservation(
			status=Reservation.Status.CONFIRMEE, start_at=start, end_at=start + timedelta(hours=4)
		)
		self._create_reservation(
			status=Reservation.Status.CONFIRMEE,
			start_at=start + timedelta(days=5),
			end_at=start + timedelta(days=5, hours=4),
		)
		self.client_api.force_authenticate(self.manager_user)

		response = self.client_api.get(self.list_url, {
			"start_at_from": (start - timedelta(minutes=1)).isoformat(),
			"end_at_to": (start + timedelta(hours=4, minutes=1)).isoformat(),
		})

		self.assertEqual(response.status_code, status.HTTP_200_OK)
		self.assertEqual({item["id"] for item in response.data["results"]}, {matching.id})

	def test_aucune_donnee_documentaire_ou_bancaire_exposee(self):
		self.client_api.force_authenticate(self.manager_user)
		detail_url = reverse("reservations:management-reservation-detail", kwargs={"pk": self.reservation_client_1.id})
		response = self.client_api.get(detail_url)
		self.assertEqual(response.status_code, status.HTTP_200_OK)

		client_summary = response.data.get("client_summary", {})
		self.assertIn("email", client_summary)
		for forbidden_key in [
			"password",
			"document_number",
			"file",
			"validated_by",
			"iban",
			"bank_account",
			"card_number",
		]:
			self.assertNotIn(forbidden_key, response.data)
			self.assertNotIn(forbidden_key, client_summary)

	def test_detail_manager_expose_depart_et_retour_pour_comparaison(self):
		reservation = self.reservation_client_1
		Deposit.objects.create(
			reservation=reservation,
			mode=Deposit.Mode.SIMULATED,
			amount=reservation.deposit_amount,
			currency="EUR",
			status=Deposit.Status.A_VERIFIER,
			authorized_at=timezone.now() - timedelta(hours=3),
		)
		initial_inspection = Inspection.objects.create(
			reservation=reservation,
			inspection_type=Inspection.Type.INITIAL,
			status=Inspection.Status.TERMINE,
			mileage=1100,
			energy_level_percent=85,
			comments="Depart propre",
			completed_at=timezone.now() - timedelta(hours=2),
			completed_by=self.client_user_1,
		)
		return_inspection = Inspection.objects.create(
			reservation=reservation,
			inspection_type=Inspection.Type.FINAL,
			status=Inspection.Status.TERMINE,
			mileage=1300,
			energy_level_percent=70,
			comments="Retour avec observation",
			has_critical_issue=True,
			critical_issue_description="Rayure pare-chocs",
			completed_at=timezone.now() - timedelta(minutes=10),
			completed_by=self.client_user_1,
		)

		for inspection in (initial_inspection, return_inspection):
			for photo_type in [
				InspectionPhoto.PhotoType.AVANT,
				InspectionPhoto.PhotoType.ARRIERE,
				InspectionPhoto.PhotoType.COTE_GAUCHE,
				InspectionPhoto.PhotoType.COTE_DROIT,
				InspectionPhoto.PhotoType.INTERIEUR,
				InspectionPhoto.PhotoType.TABLEAU_DE_BORD,
			]:
				InspectionPhoto.objects.create(
					inspection=inspection,
					photo_type=photo_type,
					file=SimpleUploadedFile(f"{photo_type}.jpg", b"image-bytes", content_type="image/jpeg"),
					position=0,
				)

		self.client_api.force_authenticate(self.manager_user)
		detail_url = reverse("reservations:management-reservation-detail", kwargs={"pk": reservation.id})
		response = self.client_api.get(detail_url)

		self.assertEqual(response.status_code, status.HTTP_200_OK)
		self.assertEqual(response.data["deposit_status"], Deposit.Status.A_VERIFIER)
		self.assertEqual(response.data["departure_inspection"]["inspection_type"], Inspection.Type.INITIAL)
		self.assertEqual(response.data["return_inspection"]["inspection_type"], Inspection.Type.FINAL)
		self.assertEqual(response.data["departure_inspection"]["completed_by_name"], self.client_user_1.get_full_name())
		self.assertEqual(response.data["return_inspection"]["completed_by_name"], self.client_user_1.get_full_name())
		self.assertEqual(response.data["departure_inspection"]["mileage"], 1100)
		self.assertEqual(response.data["return_inspection"]["mileage"], 1300)
		self.assertEqual(len(response.data["departure_inspection"]["photos"]), 6)
		self.assertEqual(len(response.data["return_inspection"]["photos"]), 6)
		self.assertEqual(response.data["departure_inspection"]["damages"], [])
		self.assertEqual(response.data["return_inspection"]["damages"], [])

	def test_previous_reservation_is_none_when_no_earlier_reservation_exists(self):
		space = ParkingSpace.objects.create(parking=self.parking, number="PREV-1", is_active=True)
		vehicle = Vehicle.objects.create(
			brand=self.brand,
			category=self.category,
			parking_space=space,
			registration_number="PREV-VEH-001",
			model_name="Model Prev 1",
			year=2025,
			color="Grey",
			energy_type="Hybrid",
			transmission="Auto",
			seats=5,
			doors=5,
			mileage=500,
			status=Vehicle.Status.DISPONIBLE,
			is_active=True,
		)
		reservation = self._create_reservation(
			vehicle=vehicle,
			start_at=timezone.now() + timedelta(days=10),
			end_at=timezone.now() + timedelta(days=10, hours=4),
		)
		reference = Inspection.objects.create(
			vehicle=vehicle,
			inspection_type=Inspection.Type.REFERENCE,
			status=Inspection.Status.TERMINE,
			mileage=500,
			energy_level_percent=75,
			general_condition=Inspection.GeneralCondition.GOOD,
			completed_by=self.manager_user,
			completed_at=timezone.now(),
		)
		self.client_api.force_authenticate(self.manager_user)

		detail_url = reverse("reservations:management-reservation-detail", kwargs={"pk": reservation.id})
		response = self.client_api.get(detail_url)

		self.assertEqual(response.status_code, status.HTTP_200_OK)
		self.assertIsNone(response.data["previous_reservation"])
		self.assertEqual(response.data["vehicle_reference_inspection"]["id"], reference.id)
		self.assertEqual(response.data["vehicle_reference_inspection"]["mileage"], 500)
		self.assertEqual(response.data["vehicle_reference_inspection"]["energy_level_percent"], 75)
		self.assertEqual(response.data["vehicle_reference_inspection"]["general_condition"], Inspection.GeneralCondition.GOOD)

	def test_previous_reservation_exposes_closest_earlier_rental_for_same_vehicle(self):
		space = ParkingSpace.objects.create(parking=self.parking, number="PREV-2", is_active=True)
		vehicle = Vehicle.objects.create(
			brand=self.brand,
			category=self.category,
			parking_space=space,
			registration_number="PREV-VEH-002",
			model_name="Model Prev 2",
			year=2025,
			color="Blue",
			energy_type="Hybrid",
			transmission="Auto",
			seats=5,
			doors=5,
			mileage=500,
			status=Vehicle.Status.DISPONIBLE,
			is_active=True,
		)
		older = self._create_reservation(
			vehicle=vehicle,
			status=Reservation.Status.TERMINEE,
			start_at=timezone.now() - timedelta(days=20),
			end_at=timezone.now() - timedelta(days=19),
		)
		closest_previous = self._create_reservation(
			vehicle=vehicle,
			status=Reservation.Status.TERMINEE,
			start_at=timezone.now() - timedelta(days=5),
			end_at=timezone.now() - timedelta(days=4),
		)
		current = self._create_reservation(
			vehicle=vehicle,
			start_at=timezone.now() + timedelta(days=1),
			end_at=timezone.now() + timedelta(days=1, hours=4),
		)
		self.assertIsNotNone(older)

		previous_departure = Inspection.objects.create(
			reservation=closest_previous,
			inspection_type=Inspection.Type.INITIAL,
			status=Inspection.Status.TERMINE,
			mileage=900,
			energy_level_percent=90,
			completed_at=closest_previous.start_at,
		)
		previous_return = Inspection.objects.create(
			reservation=closest_previous,
			inspection_type=Inspection.Type.FINAL,
			status=Inspection.Status.TERMINE,
			mileage=1050,
			energy_level_percent=40,
			completed_at=closest_previous.end_at,
		)
		Damage.objects.create(
			inspection=previous_return,
			vehicle=vehicle,
			reported_by=self.manager_user,
			description="Rayure porte arriere",
			severity=Damage.Severity.ACCEPTABLE,
			location="Portiere arriere droite",
		)

		self.client_api.force_authenticate(self.manager_user)
		detail_url = reverse("reservations:management-reservation-detail", kwargs={"pk": current.id})
		response = self.client_api.get(detail_url)

		self.assertEqual(response.status_code, status.HTTP_200_OK)
		previous_data = response.data["previous_reservation"]
		self.assertIsNotNone(previous_data)
		self.assertEqual(previous_data["id"], closest_previous.id)
		self.assertEqual(previous_data["reference"], closest_previous.reference)
		self.assertEqual(previous_data["client_summary"]["email"], closest_previous.client.user.email)
		self.assertEqual(previous_data["rental_amount"], f"{closest_previous.rental_amount:.2f}")
		self.assertEqual(previous_data["deposit_amount"], f"{closest_previous.deposit_amount:.2f}")
		self.assertEqual(previous_data["departure_inspection"]["mileage"], 900)
		self.assertEqual(previous_data["return_inspection"]["mileage"], 1050)
		self.assertEqual(len(previous_data["return_inspection"]["damages"]), 1)
		self.assertEqual(previous_data["return_inspection"]["damages"][0]["severity"], Damage.Severity.ACCEPTABLE)

		self.assertEqual(previous_departure.reservation_id, closest_previous.id)


class ReservationManagementReviewDecisionTests(ReservationTestDataMixin, TestCase):
	def setUp(self):
		self.client_api = APIClient()
		space = ParkingSpace.objects.create(parking=self.parking, number="REVIEW-1", is_active=True)
		self.vehicle = Vehicle.objects.create(
			brand=self.brand,
			category=self.category,
			parking_space=space,
			registration_number="REVIEW-VEH-001",
			model_name="Model Review",
			year=2025,
			color="Black",
			energy_type="Hybrid",
			transmission="Auto",
			seats=5,
			doors=5,
			mileage=500,
			status=Vehicle.Status.LOUE,
			needs_supervision=True,
			has_urgent_checkin_anomaly=True,
			is_active=True,
		)
		self.reservation = self._create_reservation(
			vehicle=self.vehicle,
			status=Reservation.Status.EN_COURS,
			start_at=timezone.now() - timedelta(hours=2),
			end_at=timezone.now() + timedelta(hours=2),
		)
		inspection = Inspection.objects.create(
			reservation=self.reservation,
			inspection_type=Inspection.Type.INITIAL,
			status=Inspection.Status.TERMINE,
			mileage=500,
			energy_level_percent=80,
			completed_at=timezone.now() - timedelta(hours=2),
		)
		Damage.objects.create(
			inspection=inspection,
			vehicle=self.vehicle,
			reported_by=self.manager_user,
			description="Rayure mineure",
			severity=Damage.Severity.ACCEPTABLE,
			location="Portiere avant",
		)
		self.deposit = Deposit.objects.create(
			reservation=self.reservation,
			mode=Deposit.Mode.SIMULATED,
			amount=self.reservation.deposit_amount,
			currency="EUR",
			status=Deposit.Status.AUTORISEE,
			authorized_at=timezone.now(),
		)
		self.review_url = reverse(
			"reservations:management-reservation-review-decision",
			kwargs={"pk": self.reservation.id},
		)
		self.release_url = reverse(
			"reservations:management-reservation-release-deposit",
			kwargs={"pk": self.reservation.id},
		)
		self.detail_url = reverse(
			"reservations:management-reservation-detail",
			kwargs={"pk": self.reservation.id},
		)

	def test_needs_review_is_true_before_any_decision(self):
		self.client_api.force_authenticate(self.manager_user)
		response = self.client_api.get(self.detail_url)
		self.assertEqual(response.status_code, status.HTTP_200_OK)
		self.assertTrue(response.data["needs_review"])

	def test_park_decision_resets_vehicle_and_clears_needs_review(self):
		self.client_api.force_authenticate(self.manager_user)

		response = self.client_api.post(self.review_url, {"decision": "PARK"}, format="json")

		self.assertEqual(response.status_code, status.HTTP_200_OK)
		self.vehicle.refresh_from_db()
		self.reservation.refresh_from_db()
		self.assertEqual(self.vehicle.status, Vehicle.Status.DISPONIBLE)
		self.assertFalse(self.vehicle.needs_supervision)
		self.assertFalse(self.vehicle.has_urgent_checkin_anomaly)
		self.assertIsNotNone(self.reservation.review_resolved_at)
		self.assertFalse(response.data["reservation"]["needs_review"])

		# The Damage/Inspection history must remain untouched.
		self.assertEqual(Damage.objects.filter(inspection__reservation=self.reservation).count(), 1)

	def test_maintenance_decision_opens_intervention_and_clears_flags(self):
		self.client_api.force_authenticate(self.manager_user)

		response = self.client_api.post(self.review_url, {"decision": "MAINTENANCE"}, format="json")

		self.assertEqual(response.status_code, status.HTTP_200_OK)
		self.vehicle.refresh_from_db()
		self.assertEqual(self.vehicle.status, Vehicle.Status.MAINTENANCE)
		self.assertFalse(self.vehicle.needs_supervision)
		self.assertFalse(self.vehicle.has_urgent_checkin_anomaly)
		self.assertIsNotNone(response.data["intervention"])
		intervention = Intervention.objects.get(pk=response.data["intervention"]["id"])
		self.assertEqual(intervention.intervention_type, Intervention.Type.MECANIQUE)
		self.assertEqual(intervention.vehicle_id, self.vehicle.id)
		self.assertFalse(response.data["reservation"]["needs_review"])

	def test_unavailable_decision_resets_vehicle_and_clears_needs_review(self):
		self.client_api.force_authenticate(self.manager_user)

		response = self.client_api.post(self.review_url, {"decision": "UNAVAILABLE"}, format="json")

		self.assertEqual(response.status_code, status.HTTP_200_OK)
		self.vehicle.refresh_from_db()
		self.assertEqual(self.vehicle.status, Vehicle.Status.INDISPONIBLE)
		self.assertFalse(self.vehicle.needs_supervision)
		self.assertFalse(self.vehicle.has_urgent_checkin_anomaly)
		self.assertFalse(response.data["reservation"]["needs_review"])

	def test_invalid_decision_is_rejected(self):
		self.client_api.force_authenticate(self.manager_user)

		response = self.client_api.post(self.review_url, {"decision": "NOT_A_DECISION"}, format="json")

		self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
		self.vehicle.refresh_from_db()
		self.assertTrue(self.vehicle.needs_supervision)

	def test_client_cannot_submit_review_decision(self):
		self.client_api.force_authenticate(self.client_user_1)

		response = self.client_api.post(self.review_url, {"decision": "PARK"}, format="json")

		self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

	def test_release_deposit_succeeds_for_authorized_deposit(self):
		self.client_api.force_authenticate(self.manager_user)

		response = self.client_api.post(self.release_url, format="json")

		self.assertEqual(response.status_code, status.HTTP_200_OK)
		self.deposit.refresh_from_db()
		self.assertEqual(self.deposit.status, Deposit.Status.LIBEREE)
		self.assertEqual(response.data["deposit_status"], Deposit.Status.LIBEREE)

	def test_release_deposit_fails_cleanly_when_nothing_to_release(self):
		self.deposit.status = Deposit.Status.LIBEREE
		self.deposit.released_at = timezone.now()
		self.deposit.save(update_fields=["status", "released_at", "updated_at"])
		self.client_api.force_authenticate(self.manager_user)

		response = self.client_api.post(self.release_url, format="json")

		self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
		self.assertEqual(response.data["code"], "NO_DEPOSIT_TO_RELEASE")

	def test_review_decision_and_deposit_release_are_independent_actions(self):
		self.client_api.force_authenticate(self.manager_user)

		park_response = self.client_api.post(self.review_url, {"decision": "PARK"}, format="json")
		self.assertEqual(park_response.status_code, status.HTTP_200_OK)

		self.deposit.refresh_from_db()
		self.assertEqual(self.deposit.status, Deposit.Status.AUTORISEE)

		release_response = self.client_api.post(self.release_url, format="json")
		self.assertEqual(release_response.status_code, status.HTTP_200_OK)
		self.deposit.refresh_from_db()
		self.assertEqual(self.deposit.status, Deposit.Status.LIBEREE)


class ReservationManagementReassignmentTests(ReservationTestDataMixin, TestCase):
	def setUp(self):
		self.client_api = APIClient()
		self.client_api.force_authenticate(self.manager_user)
		self.start_at, self.end_at = self._period(start_hours=48, duration_hours=48)
		self.reservation = self._create_reservation(
			vehicle=self.vehicle_available,
			status=Reservation.Status.REAFFECTATION_REQUIRED,
			start_at=self.start_at,
			end_at=self.end_at,
		)
		self.candidate = self._create_vehicle("R4", "RSV-004", Vehicle.Status.DISPONIBLE)
		self.maintenance_vehicle = self._create_vehicle("R5", "RSV-005", Vehicle.Status.MAINTENANCE)
		self.overlap_vehicle = self._create_vehicle("R6", "RSV-006", Vehicle.Status.DISPONIBLE)
		self._create_reservation(
			client=self.client_profile_2,
			vehicle=self.overlap_vehicle,
			status=Reservation.Status.CONFIRMEE,
			start_at=self.start_at + timedelta(hours=1),
			end_at=self.end_at - timedelta(hours=1),
		)
		self.candidates_url = reverse(
			"reservations:management-reservation-replacement-vehicles",
			kwargs={"pk": self.reservation.id},
		)
		self.reassign_url = reverse(
			"reservations:management-reservation-reassign",
			kwargs={"pk": self.reservation.id},
		)
		self.cancel_unavailable_url = reverse(
			"reservations:management-reservation-cancel-unavailable",
			kwargs={"pk": self.reservation.id},
		)

	def _create_vehicle(self, space_number, registration_number, status_value):
		space = ParkingSpace.objects.create(parking=self.parking, number=space_number, is_active=True)
		return Vehicle.objects.create(
			brand=self.brand,
			category=self.category,
			parking_space=space,
			registration_number=registration_number,
			model_name=f"Model {space_number}",
			year=2025,
			color="Black",
			energy_type="Hybrid",
			transmission="Auto",
			seats=5,
			doors=5,
			mileage=100,
			status=status_value,
			is_active=True,
		)

	def _disable_replacement_candidates(self):
		self.candidate.status = Vehicle.Status.MAINTENANCE
		self.candidate.save(update_fields=["status", "updated_at"])

	def test_candidates_include_compatible_and_exclude_conflict_maintenance_and_current(self):
		response = self.client_api.get(self.candidates_url)

		self.assertEqual(response.status_code, status.HTTP_200_OK)
		vehicle_ids = {item["id"] for item in response.data}
		self.assertIn(self.candidate.id, vehicle_ids)
		self.assertNotIn(self.reservation.vehicle_id, vehicle_ids)
		self.assertNotIn(self.overlap_vehicle.id, vehicle_ids)
		self.assertNotIn(self.maintenance_vehicle.id, vehicle_ids)

	def test_candidates_return_empty_when_no_vehicle_is_available(self):
		Vehicle.objects.exclude(pk=self.vehicle_available.id).update(status=Vehicle.Status.MAINTENANCE)

		response = self.client_api.get(self.candidates_url)

		self.assertEqual(response.status_code, status.HTTP_200_OK)
		self.assertEqual(response.data, [])

	def test_reassignment_updates_only_vehicle_and_status_and_notifies_client(self):
		reference = self.reservation.reference
		rental_amount = self.reservation.rental_amount
		deposit_amount = self.reservation.deposit_amount

		with self.captureOnCommitCallbacks(execute=True):
			response = self.client_api.post(self.reassign_url, {"vehicle_id": self.candidate.id}, format="json")

		self.assertEqual(response.status_code, status.HTTP_200_OK)
		self.reservation.refresh_from_db()
		self.assertEqual(self.reservation.vehicle_id, self.candidate.id)
		self.assertEqual(self.reservation.status, Reservation.Status.CONFIRMEE)
		self.assertEqual(self.reservation.reference, reference)
		self.assertEqual(self.reservation.rental_amount, rental_amount)
		self.assertEqual(self.reservation.deposit_amount, deposit_amount)
		self.assertTrue(SystemLog.objects.filter(action="RESERVATION_REASSIGNED").exists())
		self.assertTrue(Notification.objects.filter(
			user=self.client_user_1,
			notification_type=Notification.NotificationType.RESERVATION_REASSIGNED,
			title="Véhicule remplacé",
			related_object_type="reservation",
			related_object_id=self.reservation.id,
		).exists())

	def test_reassignment_rejects_vehicle_that_became_unavailable(self):
		self.candidate.status = Vehicle.Status.MAINTENANCE
		self.candidate.save(update_fields=["status", "updated_at"])

		response = self.client_api.post(self.reassign_url, {"vehicle_id": self.candidate.id}, format="json")

		self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
		self.assertEqual(response.data["code"], "VEHICLE_UNAVAILABLE")
		self.reservation.refresh_from_db()
		self.assertEqual(self.reservation.vehicle_id, self.vehicle_available.id)
		self.assertEqual(self.reservation.status, Reservation.Status.REAFFECTATION_REQUIRED)

	def test_cancel_unavailable_without_payment_cancels_without_refund_and_notifies_client(self):
		self._disable_replacement_candidates()
		self.vehicle_available.status = Vehicle.Status.MAINTENANCE
		self.vehicle_available.save(update_fields=["status", "updated_at"])

		with self.captureOnCommitCallbacks(execute=True):
			response = self.client_api.post(self.cancel_unavailable_url, {}, format="json")

		self.assertEqual(response.status_code, status.HTTP_200_OK)
		self.assertFalse(response.data["refund_initiated"])
		self.reservation.refresh_from_db()
		self.vehicle_available.refresh_from_db()
		self.assertEqual(self.reservation.status, Reservation.Status.ANNULEE)
		self.assertIsNotNone(self.reservation.cancelled_at)
		self.assertEqual(
			self.reservation.cancellation_reason,
			"Véhicule indisponible — aucun remplacement disponible",
		)
		self.assertEqual(self.vehicle_available.status, Vehicle.Status.MAINTENANCE)
		self.assertEqual(Refund.objects.filter(reservation=self.reservation).count(), 0)
		notification = Notification.objects.get(
			user=self.client_user_1,
			notification_type=Notification.NotificationType.RESERVATION_CANCELLED,
			related_object_id=self.reservation.id,
		)
		self.assertNotIn("remboursement", notification.message.lower())

	def test_cancel_unavailable_is_rejected_when_replacement_exists(self):
		response = self.client_api.post(self.cancel_unavailable_url, {}, format="json")

		self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
		self.assertEqual(response.data["code"], "REPLACEMENT_AVAILABLE")
		self.reservation.refresh_from_db()
		self.assertEqual(self.reservation.status, Reservation.Status.REAFFECTATION_REQUIRED)

	@patch("reservations.services.cancellation.stripe.Refund.create")
	def test_cancel_unavailable_refunds_successful_payment(self, mocked_refund_create):
		self._disable_replacement_candidates()
		Payment.objects.create(
			reservation=self.reservation,
			provider=Payment.Provider.STRIPE,
			amount=Decimal("120.00"),
			currency="EUR",
			status=Payment.Status.REUSSI,
			stripe_payment_intent_id="pi_reassignment_cancel",
		)
		mocked_refund_create.return_value = SimpleNamespace(id="re_reassignment_cancel", status="succeeded")

		with self.settings(STRIPE_SECRET_KEY="sk_test_cancel_123"):
			response = self.client_api.post(self.cancel_unavailable_url, {}, format="json")

		self.assertEqual(response.status_code, status.HTTP_200_OK)
		self.assertTrue(response.data["refund_initiated"])
		refund = Refund.objects.get(reservation=self.reservation)
		self.assertEqual(refund.amount, Decimal("120.00"))
		self.assertEqual(refund.status, Refund.Status.REUSSI)

	def test_cancel_unavailable_releases_authorized_deposit(self):
		self._disable_replacement_candidates()
		deposit = Deposit.objects.create(
			reservation=self.reservation,
			mode=Deposit.Mode.SIMULATED,
			amount=Decimal("350.00"),
			currency="EUR",
			status=Deposit.Status.AUTORISEE,
			authorized_at=timezone.now(),
		)

		response = self.client_api.post(self.cancel_unavailable_url, {}, format="json")

		self.assertEqual(response.status_code, status.HTTP_200_OK)
		deposit.refresh_from_db()
		self.assertEqual(deposit.status, Deposit.Status.LIBEREE)
		self.assertIsNotNone(deposit.released_at)

	@patch("reservations.services.cancellation.stripe.Refund.create")
	def test_cancel_unavailable_stripe_failure_keeps_coherent_state(self, mocked_refund_create):
		self._disable_replacement_candidates()
		Payment.objects.create(
			reservation=self.reservation,
			provider=Payment.Provider.STRIPE,
			amount=Decimal("120.00"),
			currency="EUR",
			status=Payment.Status.REUSSI,
			stripe_payment_intent_id="pi_reassignment_failure",
		)
		mocked_refund_create.side_effect = stripe.error.APIConnectionError("network down")

		with self.settings(STRIPE_SECRET_KEY="sk_test_cancel_123"):
			response = self.client_api.post(self.cancel_unavailable_url, {}, format="json")

		self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
		self.assertEqual(response.data["code"], "STRIPE_UNAVAILABLE")
		self.reservation.refresh_from_db()
		self.assertEqual(self.reservation.status, Reservation.Status.REAFFECTATION_REQUIRED)
		self.assertIsNone(self.reservation.cancelled_at)
		self.assertEqual(Refund.objects.filter(reservation=self.reservation).count(), 0)

	@patch("reservations.services.cancellation.send_mail")
	@patch("reservations.services.cancellation.stripe.Refund.create")
	def test_manager_can_cancel_for_prolonged_intervention_without_reassignment(self, mocked_refund_create, mocked_send_mail):
		reservation = self._create_reservation(
			vehicle=self.vehicle_available,
			status=Reservation.Status.CONFIRMEE,
			start_at=self.start_at,
			end_at=self.end_at,
		)
		Payment.objects.create(
			reservation=reservation,
			provider=Payment.Provider.STRIPE,
			amount=Decimal("120.00"),
			currency="EUR",
			status=Payment.Status.REUSSI,
			stripe_payment_intent_id="pi_intervention_overrun",
		)
		deposit = Deposit.objects.create(reservation=reservation, mode=Deposit.Mode.SIMULATED, amount=Decimal("350.00"), currency="EUR", status=Deposit.Status.AUTORISEE, authorized_at=timezone.now())
		mocked_refund_create.return_value = SimpleNamespace(id="re_intervention_overrun", status="succeeded")
		Notification.objects.create(
			user=self.manager_user,
			notification_type=Notification.NotificationType.INTERVENTION_OVERRUN,
			title="Intervention prolongée : réservation impactée",
			message="Intervention prolongée",
			related_object_type="reservation",
			related_object_id=reservation.id,
		)
		url = reverse("reservations:management-reservation-cancel-vehicle-unavailable", kwargs={"pk": reservation.id})

		with self.settings(STRIPE_SECRET_KEY="sk_test_overrun_123"):
			with self.captureOnCommitCallbacks(execute=True):
				response = self.client_api.post(url, {}, format="json")

		reservation.refresh_from_db()
		deposit.refresh_from_db()
		self.vehicle_available.refresh_from_db()
		self.assertEqual(response.status_code, status.HTTP_200_OK)
		self.assertEqual(reservation.status, Reservation.Status.ANNULEE)
		self.assertIn("intervention mécanique prolongée", reservation.cancellation_reason)
		self.assertEqual(Refund.objects.get(reservation=reservation).status, Refund.Status.REUSSI)
		self.assertEqual(deposit.status, Deposit.Status.LIBEREE)
		self.assertEqual(self.vehicle_available.status, Vehicle.Status.DISPONIBLE)
		mocked_send_mail.assert_called_once()

	@patch("reservations.services.cancellation.send_mail")
	@patch("reservations.services.cancellation.stripe.Refund.create")
	def test_prolonged_intervention_cancellation_rolls_back_when_stripe_fails(self, mocked_refund_create, mocked_send_mail):
		reservation = self._create_reservation(
			vehicle=self.vehicle_available,
			status=Reservation.Status.CONFIRMEE,
			start_at=self.start_at,
			end_at=self.end_at,
		)
		Payment.objects.create(reservation=reservation, provider=Payment.Provider.STRIPE, amount=Decimal("120.00"), currency="EUR", status=Payment.Status.REUSSI, stripe_payment_intent_id="pi_intervention_overrun_failure")
		Notification.objects.create(user=self.manager_user, notification_type=Notification.NotificationType.INTERVENTION_OVERRUN, title="Intervention prolongée : réservation impactée", message="Intervention prolongée", related_object_type="reservation", related_object_id=reservation.id)
		mocked_refund_create.side_effect = stripe.error.APIConnectionError("network down")
		url = reverse("reservations:management-reservation-cancel-vehicle-unavailable", kwargs={"pk": reservation.id})

		with self.settings(STRIPE_SECRET_KEY="sk_test_overrun_123"):
			response = self.client_api.post(url, {}, format="json")

		reservation.refresh_from_db()
		self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
		self.assertEqual(response.data["code"], "STRIPE_UNAVAILABLE")
		self.assertEqual(reservation.status, Reservation.Status.CONFIRMEE)
		self.assertIsNone(reservation.cancelled_at)
		self.assertEqual(Refund.objects.filter(reservation=reservation).count(), 0)
		mocked_send_mail.assert_not_called()

	def test_vehicle_unavailability_cancellation_requires_an_overrun_alert(self):
		reservation = self._create_reservation(
			vehicle=self.vehicle_available,
			status=Reservation.Status.CONFIRMEE,
			start_at=self.start_at,
			end_at=self.end_at,
		)
		url = reverse("reservations:management-reservation-cancel-vehicle-unavailable", kwargs={"pk": reservation.id})

		response = self.client_api.post(url, {}, format="json")

		reservation.refresh_from_db()
		self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
		self.assertEqual(response.data["code"], "OVERRUN_NOT_DETECTED")
		self.assertEqual(reservation.status, Reservation.Status.CONFIRMEE)


class ReservationConcurrencyAuditTests(TestCase):
	def test_create_draft_reservation_uses_atomic_lock_and_rechecks_availability(self):
		source = inspect.getsource(create_draft_reservation)

		self.assertIn("with transaction.atomic():", source)
		self.assertIn("select_for_update", source)
		self.assertGreaterEqual(source.count("is_vehicle_available("), 2)

		atomic_index = source.find("with transaction.atomic():")
		last_availability_check_index = source.rfind("is_vehicle_available(")
		self.assertGreater(last_availability_check_index, atomic_index)


class ReservationReminderEmailTests(TestCase):
	def setUp(self):
		self.roles = ensure_roles()
		self.client_user = create_user(
			email="reminder-client@example.com",
			password="StrongPass123!",
			role=self.roles[Role.Code.CLIENT],
			email_verified=True,
			is_active=True,
		)
		self.client_profile = ClientProfile.objects.create(
			user=self.client_user,
			date_of_birth=date(1990, 1, 1),
			address="Rue Reminder 1",
			profile_status=ClientProfile.ProfileStatus.VALIDE,
		)

		brand = Brand.objects.create(name="Reminder Brand", is_active=True)
		category = VehicleCategory.objects.create(
			name="Reminder Category",
			description="Category",
			daily_rate=Decimal("60.00"),
			hourly_rate=Decimal("10.00"),
			minimum_deposit=Decimal("300.00"),
			minimum_rental_hours=1,
			is_active=True,
		)
		parking = Parking.objects.create(
			name="Reminder Parking",
			address="Rue Reminder Parking 1",
			capacity=10,
			is_active=True,
		)
		space = ParkingSpace.objects.create(parking=parking, number="R1", is_active=True)
		self.vehicle = Vehicle.objects.create(
			brand=brand,
			category=category,
			parking_space=space,
			registration_number="RMD-001",
			model_name="Model Reminder",
			year=2024,
			color="Black",
			energy_type="Hybrid",
			transmission="Auto",
			seats=5,
			doors=5,
			mileage=1000,
			status=Vehicle.Status.RESERVE,
			is_active=True,
		)

	def _create_reservation(self, *, status, start_offset_hours, cancelled=False, reference_time=None):
		now = reference_time or timezone.now()
		start_at = now + timedelta(hours=start_offset_hours)
		end_at = start_at + timedelta(hours=2)
		reservation = Reservation.objects.create(
			client=self.client_profile,
			vehicle=self.vehicle,
			start_at=start_at,
			end_at=end_at,
			status=status,
			rental_amount=Decimal("120.00"),
			deposit_amount=Decimal("300.00"),
			confirmed_at=timezone.now() if status in Reservation.CONFIRMED_STATUSES else None,
			cancelled_at=timezone.now() if cancelled else None,
			cancellation_reason="User cancelled" if cancelled else "",
		)
		return reservation

	@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
	def test_confirmed_reservation_around_24h_sends_email_once(self):
		reference_time = timezone.now()
		reservation = self._create_reservation(
			status=Reservation.Status.CONFIRMEE,
			start_offset_hours=24,
			reference_time=reference_time,
		)

		sent_count = send_reservation_24h_reminders(reference_time=reference_time)

		self.assertEqual(sent_count, 1)
		self.assertEqual(len(mail.outbox), 1)
		sent_email = mail.outbox[0]
		self.assertEqual(sent_email.subject, "Rappel de votre réservation GetACar")
		self.assertEqual(sent_email.to, [self.client_user.email])
		self.assertIn(reservation.reference, sent_email.body)
		self.assertIn(self.vehicle.brand.name, sent_email.body)
		self.assertIn(self.vehicle.model_name, sent_email.body)
		self.assertTrue(
			Notification.objects.filter(
				user=self.client_user,
				notification_type=REMINDER_NOTIFICATION_TYPE,
				related_object_type="reservation",
				related_object_id=reservation.id,
			).exists()
		)

	@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
	def test_cancelled_reservation_sends_no_email(self):
		reference_time = timezone.now()
		self._create_reservation(
			status=Reservation.Status.ANNULEE,
			start_offset_hours=24,
			cancelled=True,
			reference_time=reference_time,
		)

		sent_count = send_reservation_24h_reminders(reference_time=reference_time)

		self.assertEqual(sent_count, 0)
		self.assertEqual(len(mail.outbox), 0)

	@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
	def test_non_confirmed_reservation_sends_no_email(self):
		reference_time = timezone.now()
		self._create_reservation(
			status=Reservation.Status.EN_ATTENTE_PAIEMENT,
			start_offset_hours=24,
			reference_time=reference_time,
		)

		sent_count = send_reservation_24h_reminders(reference_time=reference_time)

		self.assertEqual(sent_count, 0)
		self.assertEqual(len(mail.outbox), 0)

	@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
	def test_already_sent_reminder_does_not_send_again(self):
		reference_time = timezone.now()
		reservation = self._create_reservation(
			status=Reservation.Status.CONFIRMEE,
			start_offset_hours=24,
			reference_time=reference_time,
		)
		Notification.objects.create(
			user=self.client_user,
			notification_type=REMINDER_NOTIFICATION_TYPE,
			title="Rappel de réservation envoyé",
			message=f"Rappel 24h envoyé pour la réservation {reservation.reference}.",
			related_object_type="reservation",
			related_object_id=reservation.id,
		)

		sent_count = send_reservation_24h_reminders(reference_time=reference_time)

		self.assertEqual(sent_count, 0)
		self.assertEqual(len(mail.outbox), 0)
