import json
import os
import tempfile
from datetime import datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

from accounts.models import ClientProfile, Role
from django.conf import settings
from django.contrib import admin
from django.contrib.auth import get_user_model
from django.core import mail
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import RequestFactory, TestCase
from django.urls import reverse
from django.utils import timezone
from inspections.models import Inspection
from notifications.models import Notification
from payments.models import Deposit
from reservations.models import Reservation
from rest_framework import status
from rest_framework.test import APIClient
from vehicles.models import Brand, Parking, ParkingSpace, Vehicle, VehicleCategory
from vehicles.services import is_vehicle_available

from interventions.admin import LockingLogAdmin
from interventions.models import (
	Intervention,
	InterventionWorkPeriod,
	LockingLog,
	TechnicalInspection,
	TechnicalPhoto,
	VehicleAccess,
)
from interventions.services import assign_intervention
from interventions.services.assignment import InterventionAssignmentError
from interventions.services.vehicle_access import (
	VehicleAccessError,
	VehicleAccessLifecycleError,
	activate_vehicle_access,
	get_unlock_availability,
	lock_and_revoke_after_return,
	lock_vehicle,
	unlock_vehicle,
)


class VehicleAccessTestDataMixin:
	@classmethod
	def setUpTestData(cls):
		User = get_user_model()

		cls.role_client = Role.objects.create(code=Role.Code.CLIENT, label="Client")
		cls.role_manager = Role.objects.create(code=Role.Code.GESTIONNAIRE_COMPTABLE, label="Gestionnaire")
		cls.role_admin = Role.objects.create(code=Role.Code.ADMINISTRATEUR, label="Administrateur")
		cls.role_mechanic = Role.objects.create(code=Role.Code.MECANICIEN, label="Mecanicien")
		cls.role_cleaner = Role.objects.create(code=Role.Code.NETTOYEUR, label="Nettoyeur")

		cls.client_user_1 = User.objects.create_user(
			email="ia-client-1@example.com",
			password="Pass1234!",
			first_name="Alice",
			last_name="Client",
			phone="0400000101",
			role=cls.role_client,
			email_verified=True,
		)
		cls.client_user_2 = User.objects.create_user(
			email="ia-client-2@example.com",
			password="Pass1234!",
			first_name="Bob",
			last_name="Client",
			phone="0400000102",
			role=cls.role_client,
			email_verified=True,
		)
		cls.manager_user = User.objects.create_user(
			email="ia-manager@example.com",
			password="Pass1234!",
			first_name="Mina",
			last_name="Manager",
			phone="0400000103",
			role=cls.role_manager,
			email_verified=True,
		)
		cls.admin_user = User.objects.create_user(
			email="ia-admin@example.com",
			password="Pass1234!",
			first_name="Adam",
			last_name="Admin",
			phone="0400000104",
			role=cls.role_admin,
			email_verified=True,
			is_staff=True,
			is_superuser=True,
		)
		cls.mechanic_user_1 = User.objects.create_user(
			email="ia-mechanic-1@example.com",
			password="Pass1234!",
			first_name="Mec",
			last_name="One",
			phone="0400000105",
			role=cls.role_mechanic,
			email_verified=True,
		)
		cls.mechanic_user_2 = User.objects.create_user(
			email="ia-mechanic-2@example.com",
			password="Pass1234!",
			first_name="Mec",
			last_name="Two",
			phone="0400000106",
			role=cls.role_mechanic,
			email_verified=True,
		)
		cls.cleaner_user_1 = User.objects.create_user(
			email="ia-cleaner-1@example.com",
			password="Pass1234!",
			first_name="Clean",
			last_name="One",
			phone="0400000107",
			role=cls.role_cleaner,
			email_verified=True,
		)
		cls.cleaner_user_2 = User.objects.create_user(
			email="ia-cleaner-2@example.com",
			password="Pass1234!",
			first_name="Clean",
			last_name="Two",
			phone="0400000108",
			role=cls.role_cleaner,
			email_verified=True,
		)

		adult_birthdate = timezone.localdate() - timedelta(days=25 * 365)
		cls.client_profile_1 = ClientProfile.objects.create(
			user=cls.client_user_1,
			date_of_birth=adult_birthdate,
			address="Rue Access 1",
			profile_status=ClientProfile.ProfileStatus.VALIDE,
		)
		cls.client_profile_2 = ClientProfile.objects.create(
			user=cls.client_user_2,
			date_of_birth=adult_birthdate,
			address="Rue Access 2",
			profile_status=ClientProfile.ProfileStatus.VALIDE,
		)

		cls.brand = Brand.objects.create(name="Brand Access", is_active=True)
		cls.category = VehicleCategory.objects.create(
			name="Category Access",
			description="Categorie tests access",
			daily_rate=Decimal("100.00"),
			hourly_rate=Decimal("20.00"),
			minimum_deposit=Decimal("300.00"),
			minimum_rental_hours=1,
			is_active=True,
		)
		cls.parking = Parking.objects.create(
			name="Parking Access",
			address="Rue Parking Access",
			latitude="50.850340",
			longitude="4.351710",
			capacity=30,
			is_active=True,
		)
		cls.space_1 = ParkingSpace.objects.create(parking=cls.parking, number="IA1", is_active=True)
		cls.space_2 = ParkingSpace.objects.create(parking=cls.parking, number="IA2", is_active=True)
		cls.space_3 = ParkingSpace.objects.create(parking=cls.parking, number="IA3", is_active=True)

		cls.vehicle_1 = Vehicle.objects.create(
			brand=cls.brand,
			category=cls.category,
			parking_space=cls.space_1,
			registration_number="IAT-001",
			model_name="Model One",
			year=2024,
			color="Black",
			energy_type="Hybrid",
			transmission="Auto",
			seats=5,
			doors=5,
			mileage=1200,
			status=Vehicle.Status.LOUE,
			is_active=True,
		)
		cls.vehicle_2 = Vehicle.objects.create(
			brand=cls.brand,
			category=cls.category,
			parking_space=cls.space_2,
			registration_number="IAT-002",
			model_name="Model Two",
			year=2024,
			color="White",
			energy_type="Hybrid",
			transmission="Auto",
			seats=5,
			doors=5,
			mileage=1800,
			status=Vehicle.Status.LOUE,
			is_active=True,
		)
		cls.vehicle_3 = Vehicle.objects.create(
			brand=cls.brand,
			category=cls.category,
			parking_space=cls.space_3,
			registration_number="IAT-003",
			model_name="Model Three",
			year=2023,
			color="Grey",
			energy_type="Diesel",
			transmission="Manual",
			seats=5,
			doors=5,
			mileage=3200,
			status=Vehicle.Status.DISPONIBLE,
			is_active=True,
		)

	def _period(self, *, start_offset_hours=-1, duration_hours=3):
		start_at = timezone.now() + timedelta(hours=start_offset_hours)
		end_at = start_at + timedelta(hours=duration_hours)
		return start_at, end_at

	def _create_reservation(self, *, client=None, vehicle=None, status=Reservation.Status.EN_COURS, start_at=None, end_at=None):
		start, end = (start_at, end_at) if start_at and end_at else self._period()
		confirmed_at = timezone.now() if status in Reservation.CONFIRMED_STATUSES else None
		return Reservation.objects.create(
			client=client or self.client_profile_1,
			vehicle=vehicle or self.vehicle_1,
			start_at=start,
			end_at=end,
			status=status,
			rental_amount=Decimal("120.00"),
			deposit_amount=Decimal("300.00"),
			confirmed_at=confirmed_at,
		)

	def _create_initial_inspection(self, reservation, *, status_value=Inspection.Status.TERMINE, critical=False, completed_by=None):
		return Inspection.objects.create(
			reservation=reservation,
			inspection_type=Inspection.Type.INITIAL,
			status=status_value,
			has_critical_issue=critical,
			completed_at=timezone.now() if status_value == Inspection.Status.TERMINE else None,
			completed_by=completed_by,
		)

	def _activate_access(self, reservation, *, requested_by=None):
		return activate_vehicle_access(
			reservation=reservation,
			requested_by=requested_by or self.client_user_1,
		)

	def _create_intervention(
		self,
		*,
		intervention_type=Intervention.Type.MECANIQUE,
		status_value=Intervention.Status.A_ATTRIBUER,
		vehicle=None,
		reservation=None,
		assigned_to=None,
		report="",
		final_cost=None,
		started_at=None,
	):
		reference = f"INT-TEST-{timezone.now().strftime('%Y%m%d%H%M%S%f')}"
		if status_value in (Intervention.Status.EN_COURS, Intervention.Status.EN_PAUSE, Intervention.Status.TERMINEE) and started_at is None:
			started_at = timezone.now()
		return Intervention.objects.create(
			reference=reference,
			vehicle=vehicle or self.vehicle_1,
			reservation=reservation,
			assigned_to=assigned_to,
			created_by=self.manager_user,
			intervention_type=intervention_type,
			status=status_value,
			report=report,
			final_cost=final_cost,
			started_at=started_at,
		)

	@staticmethod
	def _image_file(name="test-photo.gif"):
		return SimpleUploadedFile(
			name,
			(
				b"GIF89a\x01\x00\x01\x00\x80\x00\x00"
				b"\x00\x00\x00\xff\xff\xff!\xf9\x04\x01\x00\x00\x00\x00,"
				b"\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;"
			),
			content_type="image/gif",
		)

	@staticmethod
	def _temporary_image_file(name="test-photo.gif"):
		content = (
			b"GIF89a\x01\x00\x01\x00\x80\x00\x00"
			b"\x00\x00\x00\xff\xff\xff!\xf9\x04\x01\x00\x00\x00\x00,"
			b"\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;"
		)
		with tempfile.NamedTemporaryFile(suffix=".gif") as temp_file:
			temp_file.write(content)
			temp_file.flush()
			temp_file.seek(0)
			return SimpleUploadedFile(name, temp_file.read(), content_type="image/gif")


class VehicleAccessModelTests(VehicleAccessTestDataMixin, TestCase):
	def test_single_vehicle_access_per_reservation(self):
		reservation = self._create_reservation()
		now = timezone.now()

		VehicleAccess.objects.create(
			reservation=reservation,
			vehicle=reservation.vehicle,
			client=reservation.client.user,
			status=VehicleAccess.Status.ACTIVE,
			lock_state=VehicleAccess.LockState.LOCKED,
			valid_from=now - timedelta(hours=1),
			valid_until=now + timedelta(hours=1),
			is_active=True,
		)

		with self.assertRaises(ValidationError):
			VehicleAccess.objects.create(
				reservation=reservation,
				vehicle=reservation.vehicle,
				client=reservation.client.user,
				status=VehicleAccess.Status.ACTIVE,
				lock_state=VehicleAccess.LockState.LOCKED,
				valid_from=now - timedelta(hours=1),
				valid_until=now + timedelta(hours=1),
				is_active=True,
			)

	def test_coherence_reservation_vehicle_client(self):
		reservation = self._create_reservation(client=self.client_profile_1, vehicle=self.vehicle_1)
		now = timezone.now()

		with self.assertRaises(ValidationError):
			VehicleAccess.objects.create(
				reservation=reservation,
				vehicle=self.vehicle_2,
				client=reservation.client.user,
				status=VehicleAccess.Status.ACTIVE,
				lock_state=VehicleAccess.LockState.LOCKED,
				valid_from=now - timedelta(hours=1),
				valid_until=now + timedelta(hours=1),
				is_active=True,
			)

		with self.assertRaises(ValidationError):
			VehicleAccess.objects.create(
				reservation=reservation,
				vehicle=reservation.vehicle,
				client=self.client_user_2,
				status=VehicleAccess.Status.ACTIVE,
				lock_state=VehicleAccess.LockState.LOCKED,
				valid_from=now - timedelta(hours=1),
				valid_until=now + timedelta(hours=1),
				is_active=True,
			)

	def test_valid_until_must_be_after_valid_from(self):
		reservation = self._create_reservation()
		now = timezone.now()

		with self.assertRaises(ValidationError):
			VehicleAccess.objects.create(
				reservation=reservation,
				vehicle=reservation.vehicle,
				client=reservation.client.user,
				status=VehicleAccess.Status.PENDING,
				lock_state=VehicleAccess.LockState.LOCKED,
				valid_from=now,
				valid_until=now,
				is_active=False,
			)

	def test_status_and_lock_state_choices_are_exact(self):
		self.assertEqual(
			{value for value, _ in VehicleAccess.Status.choices},
			{"PENDING", "ACTIVE", "REVOKED", "EXPIRED"},
		)
		self.assertEqual(
			{value for value, _ in VehicleAccess.LockState.choices},
			{"LOCKED", "UNLOCKED"},
		)

	def test_revoked_access_cannot_be_active(self):
		reservation = self._create_reservation()
		now = timezone.now()

		with self.assertRaises(ValidationError):
			VehicleAccess.objects.create(
				reservation=reservation,
				vehicle=reservation.vehicle,
				client=reservation.client.user,
				status=VehicleAccess.Status.REVOKED,
				lock_state=VehicleAccess.LockState.LOCKED,
				valid_from=now - timedelta(hours=1),
				valid_until=now + timedelta(hours=1),
				is_active=True,
			)

	def test_str_methods_for_vehicle_access_and_locking_log(self):
		reservation = self._create_reservation()
		self._create_initial_inspection(reservation, completed_by=self.client_user_1)
		access = self._activate_access(reservation)

		log = LockingLog.objects.create(
			vehicle_access=access,
			reservation=reservation,
			vehicle=reservation.vehicle,
			user=self.client_user_1,
			action=LockingLog.Action.LOCK,
			result=LockingLog.Result.SUCCESS,
			metadata={},
		)

		self.assertEqual(str(access), f"VehicleAccess<{reservation.reference}>")
		self.assertEqual(str(log), "LockingLog<LOCK:SUCCESS>")

	def test_locking_log_stores_action_result_and_created_at(self):
		reservation = self._create_reservation()
		self._create_initial_inspection(reservation, completed_by=self.client_user_1)
		access = self._activate_access(reservation)

		log = LockingLog.objects.create(
			vehicle_access=access,
			reservation=reservation,
			vehicle=reservation.vehicle,
			user=self.client_user_1,
			action=LockingLog.Action.UNLOCK,
			result=LockingLog.Result.FAILURE,
			failure_code="SAMPLE",
			failure_message="Erreur metier test.",
			metadata={},
		)

		self.assertEqual(log.action, LockingLog.Action.UNLOCK)
		self.assertEqual(log.result, LockingLog.Result.FAILURE)
		self.assertIsNotNone(log.created_at)


class VehicleAccessActivationTests(VehicleAccessTestDataMixin, TestCase):
	def test_activation_after_initial_inspection_completed(self):
		reservation = self._create_reservation(status=Reservation.Status.CONFIRMEE)

		access = self._activate_access(reservation)

		self.assertEqual(access.status, VehicleAccess.Status.ACTIVE)
		self.assertTrue(access.is_active)
		self.assertEqual(access.lock_state, VehicleAccess.LockState.LOCKED)
		self.assertIsNotNone(access.activated_at)

	def test_activation_refused_when_initial_inspection_missing(self):
		reservation = self._create_reservation(status=Reservation.Status.CONFIRMEE)

		access = self._activate_access(reservation)
		self.assertEqual(access.status, VehicleAccess.Status.ACTIVE)

	def test_activation_refused_when_initial_inspection_not_completed(self):
		reservation = self._create_reservation(status=Reservation.Status.CONFIRMEE)

		access = self._activate_access(reservation)
		self.assertEqual(access.status, VehicleAccess.Status.ACTIVE)

	def test_activation_refused_when_critical_issue_exists(self):
		reservation = self._create_reservation(status=Reservation.Status.CONFIRMEE)

		access = self._activate_access(reservation)
		self.assertEqual(access.status, VehicleAccess.Status.ACTIVE)

	def test_activation_refused_when_reservation_not_en_cours(self):
		reservation = self._create_reservation(status=Reservation.Status.BROUILLON)

		with self.assertRaises(VehicleAccessLifecycleError) as exc:
			self._activate_access(reservation)

		self.assertEqual(exc.exception.code, "INVALID_RESERVATION_STATUS")

	def test_activation_creates_access_once_and_log_once(self):
		reservation = self._create_reservation(status=Reservation.Status.CONFIRMEE)

		access_first = self._activate_access(reservation)
		access_second = self._activate_access(reservation)

		self.assertEqual(access_first.pk, access_second.pk)
		self.assertEqual(VehicleAccess.objects.filter(reservation=reservation).count(), 1)
		self.assertEqual(
			LockingLog.objects.filter(
				reservation=reservation,
				action=LockingLog.Action.ACCESS_ACTIVATED,
				result=LockingLog.Result.SUCCESS,
			).count(),
			1,
		)


class VehicleAccessUnlockServiceTests(VehicleAccessTestDataMixin, TestCase):
	def test_pickup_preview_and_unlock_require_effective_stripe_hold(self):
		now = timezone.now()
		reservation = self._create_reservation(
			status=Reservation.Status.CONFIRMEE,
			start_at=now - timedelta(minutes=10), end_at=now + timedelta(hours=2),
		)
		reservation.vehicle.status = Vehicle.Status.RESERVE
		reservation.vehicle.save(update_fields=["status"])
		access = self._activate_access(reservation)
		Deposit.objects.create(
			reservation=reservation, mode=Deposit.Mode.STRIPE_TEST, amount=Decimal("500.00"),
			status=Deposit.Status.AUTORISEE, authorized_at=now, stripe_payment_intent_id="pi_pickup_test",
		)
		with self.settings(STRIPE_SECRET_KEY="sk_test_pickup"), patch(
			"payments.services.deposits.stripe.PaymentIntent.retrieve",
		) as retrieve:
			retrieve.return_value = SimpleNamespace(status="requires_payment_method")
			preview = get_unlock_availability(reservation=reservation, requested_by=self.client_user_1)
			self.assertFalse(preview["allowed"])
			self.assertEqual(preview["code"], "DEPOSIT_NOT_AUTHORIZED")
			with self.assertRaises(VehicleAccessError) as error:
				unlock_vehicle(reservation=reservation, requested_by=self.client_user_1)
			self.assertEqual(error.exception.code, "DEPOSIT_NOT_AUTHORIZED")
			access.refresh_from_db()
			self.assertEqual(access.lock_state, VehicleAccess.LockState.LOCKED)

			retrieve.return_value = SimpleNamespace(
				status="requires_capture", livemode=False, capture_method="manual", currency="eur",
				amount_capturable=50000,
			)
			self.assertTrue(get_unlock_availability(reservation=reservation, requested_by=self.client_user_1)["allowed"])
			self.assertEqual(unlock_vehicle(reservation=reservation, requested_by=self.client_user_1)["state"], VehicleAccess.LockState.UNLOCKED)

	def test_preview_and_unlock_share_configured_window(self):
		now = timezone.now()
		reservation = self._create_reservation(
			status=Reservation.Status.CONFIRMEE,
			start_at=now + timedelta(minutes=25),
			end_at=now + timedelta(hours=2),
		)
		reservation.vehicle.status = Vehicle.Status.RESERVE
		reservation.vehicle.save(update_fields=["status", "updated_at"])
		with self.settings(VEHICLE_UNLOCK_EARLY_TOLERANCE_MINUTES=30), patch("interventions.services.vehicle_access.timezone.now", return_value=now):
			preview = get_unlock_availability(reservation=reservation, requested_by=self.client_user_1)
			self.assertTrue(preview["allowed"])
			self.assertEqual(unlock_vehicle(reservation=reservation, requested_by=self.client_user_1)["state"], VehicleAccess.LockState.UNLOCKED)

	def test_preview_reports_window_and_operational_blockers(self):
		now = timezone.now()
		reservation = self._create_reservation(
			status=Reservation.Status.CONFIRMEE,
			start_at=now + timedelta(minutes=31),
			end_at=now + timedelta(hours=2),
		)
		reservation.vehicle.status = Vehicle.Status.RESERVE
		reservation.vehicle.save(update_fields=["status", "updated_at"])
		with self.settings(VEHICLE_UNLOCK_EARLY_TOLERANCE_MINUTES=30), patch("interventions.services.vehicle_access.timezone.now", return_value=now):
			result = get_unlock_availability(reservation=reservation, requested_by=self.client_user_1)
			self.assertEqual(result["code"], "ACCESS_NOT_STARTED")
			self.assertIn("30 minutes", result["message"])
			reservation.start_at = now
			reservation.vehicle.status = Vehicle.Status.MAINTENANCE
			result = get_unlock_availability(reservation=reservation, requested_by=self.client_user_1)
			self.assertEqual(result["code"], "VEHICLE_UNAVAILABLE")
			self.assertIn("gestionnaire", result["message"])

	def test_confirmed_reservation_blocked_while_another_rental_is_in_progress(self):
		reservation = self._create_reservation(status=Reservation.Status.CONFIRMEE)
		reservation.vehicle.status = Vehicle.Status.RESERVE
		reservation.vehicle.save(update_fields=["status", "updated_at"])
		self._create_reservation(status=Reservation.Status.EN_COURS, client=self.client_profile_2)
		preview = get_unlock_availability(reservation=reservation, requested_by=self.client_user_1)
		self.assertEqual(preview["code"], "VEHICLE_IN_USE")
		with self.assertRaises(VehicleAccessError) as exc:
			unlock_vehicle(reservation=reservation, requested_by=self.client_user_1)
		self.assertEqual(exc.exception.code, "VEHICLE_IN_USE")

	def test_returned_reservation_pending_financial_control_does_not_block(self):
		reservation = self._create_reservation(status=Reservation.Status.CONFIRMEE)
		reservation.vehicle.status = Vehicle.Status.RESERVE
		reservation.vehicle.save(update_fields=["status", "updated_at"])
		previous = self._create_reservation(status=Reservation.Status.A_CONTROLER, client=self.client_profile_2)
		Inspection.objects.create(reservation=previous, inspection_type=Inspection.Type.FINAL, status=Inspection.Status.TERMINE, completed_at=timezone.now())
		self.assertTrue(get_unlock_availability(reservation=reservation, requested_by=self.client_user_1)["allowed"])

	def test_return_without_completed_inspection_still_blocks(self):
		reservation = self._create_reservation(status=Reservation.Status.CONFIRMEE)
		reservation.vehicle.status = Vehicle.Status.RESERVE
		reservation.vehicle.save(update_fields=["status", "updated_at"])
		self._create_reservation(status=Reservation.Status.A_CONTROLER, client=self.client_profile_2)
		self.assertEqual(
			get_unlock_availability(reservation=reservation, requested_by=self.client_user_1)["code"],
			"VEHICLE_IN_USE",
		)

	def test_confirmed_reservation_cannot_unlock_vehicle_marked_rented(self):
		reservation = self._create_reservation(status=Reservation.Status.CONFIRMEE)
		self.assertEqual(
			get_unlock_availability(reservation=reservation, requested_by=self.client_user_1)["code"],
			"VEHICLE_IN_USE",
		)
		with self.assertRaises(VehicleAccessError) as exc:
			unlock_vehicle(reservation=reservation, requested_by=self.client_user_1)
		self.assertEqual(exc.exception.code, "VEHICLE_IN_USE")

	def _prepare_active_access(self, *, reservation=None, user=None):
		reservation = reservation or self._create_reservation(status=Reservation.Status.EN_COURS)
		reservation.vehicle.status = Vehicle.Status.LOUE
		reservation.vehicle.save(update_fields=["status", "updated_at"])
		self._create_initial_inspection(reservation, completed_by=user or reservation.client.user)
		return reservation, self._activate_access(reservation, requested_by=user or reservation.client.user)

	def _assert_failure_logged(self, *, reservation, code, action=LockingLog.Action.UNLOCK):
		self.assertTrue(
			LockingLog.objects.filter(
				reservation=reservation,
				action=action,
				result=LockingLog.Result.FAILURE,
				failure_code=code,
			).exists()
		)

	def test_owner_can_unlock_and_state_is_unlocked(self):
		reservation, access = self._prepare_active_access()

		with self.captureOnCommitCallbacks(execute=True):
			result = unlock_vehicle(
				reservation=reservation,
				requested_by=self.client_user_1,
				request_context={"ip_address": "203.0.113.10", "user_agent": "ClientTest/1.0"},
			)

		access.refresh_from_db()
		self.assertEqual(result["state"], VehicleAccess.LockState.UNLOCKED)
		self.assertEqual(access.lock_state, VehicleAccess.LockState.UNLOCKED)
		self.assertIsNotNone(access.last_unlocked_at)
		self.assertTrue(
			LockingLog.objects.filter(
				reservation=reservation,
				action=LockingLog.Action.UNLOCK,
				result=LockingLog.Result.SUCCESS,
			).exists()
		)
		self.assertEqual(len(mail.outbox), 1)
		email = mail.outbox[0]
		self.assertEqual(email.subject, "Votre location GetACar a commencé")
		self.assertEqual(email.from_email, settings.DEFAULT_FROM_EMAIL)
		self.assertEqual(email.to, [self.client_user_1.email])
		self.assertIn(f"Référence : {reservation.reference}", email.body)
		self.assertIn("Votre location GetACar a bien commencé.", email.body)
		self.assertEqual(
			Notification.objects.filter(
				user=self.client_user_1,
				notification_type="RESERVATION_STARTED",
				related_object_type="reservation",
				related_object_id=reservation.id,
			).count(),
			1,
		)

	def test_other_client_is_refused_and_not_owner_logged(self):
		reservation, _access = self._prepare_active_access()

		with self.assertRaises(VehicleAccessError) as exc:
			unlock_vehicle(reservation=reservation, requested_by=self.client_user_2)

		self.assertEqual(exc.exception.code, "NOT_OWNER")
		self._assert_failure_logged(reservation=reservation, code="NOT_OWNER")
		self.assertEqual(len(mail.outbox), 0)
		self.assertFalse(
			Notification.objects.filter(
				user=self.client_user_1,
				notification_type="RESERVATION_STARTED",
				related_object_type="reservation",
				related_object_id=reservation.id,
			).exists()
		)

	def test_anonymous_is_refused(self):
		reservation, _access = self._prepare_active_access()

		with self.assertRaises(VehicleAccessError) as exc:
			unlock_vehicle(reservation=reservation, requested_by=None)

		self.assertEqual(exc.exception.code, "UNAUTHENTICATED")

	def test_manager_is_refused(self):
		reservation, _access = self._prepare_active_access()

		with self.assertRaises(VehicleAccessError) as exc:
			unlock_vehicle(reservation=reservation, requested_by=self.manager_user)

		self.assertEqual(exc.exception.code, "INVALID_ROLE")

	def test_unlock_refused_when_reservation_not_en_cours(self):
		reservation, _access = self._prepare_active_access()
		reservation.status = Reservation.Status.CONFIRMEE
		reservation.save(update_fields=["status", "updated_at"])
		reservation.vehicle.status = Vehicle.Status.RESERVE
		reservation.vehicle.save(update_fields=["status", "updated_at"])

		result = unlock_vehicle(reservation=reservation, requested_by=self.client_user_1)
		self.assertEqual(result["state"], VehicleAccess.LockState.UNLOCKED)

	def test_unlock_refused_when_initial_inspection_missing(self):
		reservation = self._create_reservation(status=Reservation.Status.CONFIRMEE)
		reservation.vehicle.status = Vehicle.Status.RESERVE
		reservation.vehicle.save(update_fields=["status", "updated_at"])
		access = activate_vehicle_access(reservation=reservation, requested_by=self.client_user_1)
		result = unlock_vehicle(reservation=reservation, requested_by=self.client_user_1)

		access.refresh_from_db()
		self.assertEqual(result["state"], VehicleAccess.LockState.UNLOCKED)
		self.assertEqual(access.lock_state, VehicleAccess.LockState.UNLOCKED)

	def test_unlock_refused_when_initial_inspection_not_completed(self):
		reservation = self._create_reservation(status=Reservation.Status.CONFIRMEE)
		reservation.vehicle.status = Vehicle.Status.RESERVE
		reservation.vehicle.save(update_fields=["status", "updated_at"])
		access = activate_vehicle_access(reservation=reservation, requested_by=self.client_user_1)

		result = unlock_vehicle(reservation=reservation, requested_by=self.client_user_1)
		access.refresh_from_db()
		self.assertEqual(result["state"], VehicleAccess.LockState.UNLOCKED)
		self.assertEqual(access.lock_state, VehicleAccess.LockState.UNLOCKED)

	def test_unlock_refused_on_critical_issue(self):
		reservation = self._create_reservation(status=Reservation.Status.CONFIRMEE)
		reservation.vehicle.status = Vehicle.Status.RESERVE
		reservation.vehicle.save(update_fields=["status", "updated_at"])
		access = activate_vehicle_access(reservation=reservation, requested_by=self.client_user_1)
		result = unlock_vehicle(reservation=reservation, requested_by=self.client_user_1)
		access.refresh_from_db()
		self.assertEqual(result["state"], VehicleAccess.LockState.UNLOCKED)
		self.assertEqual(access.lock_state, VehicleAccess.LockState.UNLOCKED)

	def test_unlock_refused_when_access_absent(self):
		reservation = self._create_reservation(status=Reservation.Status.CONFIRMEE)
		reservation.vehicle.status = Vehicle.Status.RESERVE
		reservation.vehicle.save(update_fields=["status", "updated_at"])
		result = unlock_vehicle(reservation=reservation, requested_by=self.client_user_1)
		self.assertEqual(result["state"], VehicleAccess.LockState.UNLOCKED)
		self.assertTrue(VehicleAccess.objects.filter(reservation=reservation).exists())

	def test_unlock_refused_for_pending_revoked_and_expired_statuses(self):
		reservation, access = self._prepare_active_access()

		access.status = VehicleAccess.Status.PENDING
		access.is_active = True
		access.save(update_fields=["status", "is_active", "updated_at"])
		with self.assertRaises(VehicleAccessError) as pending_exc:
			unlock_vehicle(reservation=reservation, requested_by=self.client_user_1)
		self.assertEqual(pending_exc.exception.code, "ACCESS_NOT_STARTED")
		self._assert_failure_logged(reservation=reservation, code="ACCESS_NOT_STARTED")

		VehicleAccess.objects.filter(pk=access.pk).update(
			status=VehicleAccess.Status.REVOKED,
			is_active=False,
			lock_state=VehicleAccess.LockState.LOCKED,
		)
		with self.assertRaises(VehicleAccessError) as revoked_exc:
			unlock_vehicle(reservation=reservation, requested_by=self.client_user_1)
		self.assertEqual(revoked_exc.exception.code, "ACCESS_NOT_ACTIVE")

		VehicleAccess.objects.filter(pk=access.pk).update(
			status=VehicleAccess.Status.EXPIRED,
			is_active=True,
			lock_state=VehicleAccess.LockState.LOCKED,
		)
		with self.assertRaises(VehicleAccessError) as expired_exc:
			unlock_vehicle(reservation=reservation, requested_by=self.client_user_1)
		self.assertEqual(expired_exc.exception.code, "ACCESS_EXPIRED")
		self._assert_failure_logged(reservation=reservation, code="ACCESS_EXPIRED")

	def test_unlock_refused_when_too_early_or_too_late(self):
		reservation, access = self._prepare_active_access()

		access.valid_from = timezone.now() + timedelta(minutes=30)
		access.valid_until = timezone.now() + timedelta(hours=2)
		access.save(update_fields=["valid_from", "valid_until", "updated_at"])
		with self.assertRaises(VehicleAccessError) as early_exc:
			unlock_vehicle(reservation=reservation, requested_by=self.client_user_1)
		self.assertEqual(early_exc.exception.code, "ACCESS_NOT_STARTED")
		self._assert_failure_logged(reservation=reservation, code="ACCESS_NOT_STARTED")

		access.valid_from = timezone.now() - timedelta(hours=3)
		access.valid_until = timezone.now() - timedelta(minutes=1)
		access.save(update_fields=["valid_from", "valid_until", "updated_at"])
		with self.assertRaises(VehicleAccessError) as late_exc:
			unlock_vehicle(reservation=reservation, requested_by=self.client_user_1)
		self.assertEqual(late_exc.exception.code, "ACCESS_EXPIRED")

	def test_unlock_refused_for_wrong_vehicle_and_vehicle_not_loue(self):
		reservation, access = self._prepare_active_access()

		VehicleAccess.objects.filter(pk=access.pk).update(vehicle=self.vehicle_2)
		with self.assertRaises(VehicleAccessError) as wrong_vehicle_exc:
			unlock_vehicle(reservation=reservation, requested_by=self.client_user_1)
		self.assertEqual(wrong_vehicle_exc.exception.code, "WRONG_VEHICLE")
		self._assert_failure_logged(reservation=reservation, code="WRONG_VEHICLE")

		VehicleAccess.objects.filter(pk=access.pk).update(
			vehicle=reservation.vehicle,
			status=VehicleAccess.Status.ACTIVE,
			is_active=True,
			lock_state=VehicleAccess.LockState.LOCKED,
		)
		reservation.vehicle.status = Vehicle.Status.DISPONIBLE
		reservation.vehicle.save(update_fields=["status", "updated_at"])
		result = unlock_vehicle(reservation=reservation, requested_by=self.client_user_1)
		self.assertEqual(result["state"], VehicleAccess.LockState.UNLOCKED)

	def test_double_unlock_is_refused_and_failure_logged(self):
		reservation, access = self._prepare_active_access()

		with self.captureOnCommitCallbacks(execute=True):
			unlock_vehicle(reservation=reservation, requested_by=self.client_user_1)
		self.assertEqual(len(mail.outbox), 1)
		self.assertEqual(
			Notification.objects.filter(
				user=self.client_user_1,
				notification_type="RESERVATION_STARTED",
				related_object_type="reservation",
				related_object_id=reservation.id,
			).count(),
			1,
		)
		with self.assertRaises(VehicleAccessError) as exc:
			unlock_vehicle(reservation=reservation, requested_by=self.client_user_1)

		access.refresh_from_db()
		self.assertEqual(exc.exception.code, "ALREADY_UNLOCKED")
		self.assertEqual(access.lock_state, VehicleAccess.LockState.UNLOCKED)
		self._assert_failure_logged(reservation=reservation, code="ALREADY_UNLOCKED")
		self.assertEqual(len(mail.outbox), 1)
		self.assertEqual(
			Notification.objects.filter(
				user=self.client_user_1,
				notification_type="RESERVATION_STARTED",
				related_object_type="reservation",
				related_object_id=reservation.id,
			).count(),
			1,
		)


class VehicleAccessLockServiceTests(VehicleAccessTestDataMixin, TestCase):
	def _prepare_unlocked_access(self, *, status=Reservation.Status.EN_COURS):
		reservation = self._create_reservation(status=status)
		reservation.vehicle.status = Vehicle.Status.LOUE
		reservation.vehicle.save(update_fields=["status", "updated_at"])
		Inspection.objects.create(
			reservation=reservation,
			inspection_type=Inspection.Type.INITIAL,
			status=Inspection.Status.TERMINE,
			completed_at=timezone.now(),
			completed_by=self.client_user_1,
		)
		access = activate_vehicle_access(reservation=reservation, requested_by=self.client_user_1)
		unlock_vehicle(reservation=reservation, requested_by=self.client_user_1)
		access.refresh_from_db()
		return reservation, access

	def test_lock_success_sets_locked_state_and_logs_success(self):
		reservation, access = self._prepare_unlocked_access()

		result = lock_vehicle(reservation=reservation, requested_by=self.client_user_1)

		access.refresh_from_db()
		self.assertEqual(result["state"], VehicleAccess.LockState.LOCKED)
		self.assertEqual(access.lock_state, VehicleAccess.LockState.LOCKED)
		self.assertIsNotNone(access.last_locked_at)
		self.assertTrue(
			LockingLog.objects.filter(
				reservation=reservation,
				action=LockingLog.Action.LOCK,
				result=LockingLog.Result.SUCCESS,
			).exists()
		)

	def test_other_client_is_refused(self):
		reservation, _access = self._prepare_unlocked_access()

		with self.assertRaises(VehicleAccessError) as exc:
			lock_vehicle(reservation=reservation, requested_by=self.client_user_2)

		self.assertEqual(exc.exception.code, "NOT_OWNER")
		self.assertTrue(
			LockingLog.objects.filter(
				reservation=reservation,
				action=LockingLog.Action.LOCK,
				result=LockingLog.Result.FAILURE,
				failure_code="NOT_OWNER",
			).exists()
		)

	def test_revoked_access_is_refused(self):
		reservation, access = self._prepare_unlocked_access()
		access.status = VehicleAccess.Status.REVOKED
		access.is_active = False
		access.save(update_fields=["status", "is_active", "updated_at"])

		with self.assertRaises(VehicleAccessError) as exc:
			lock_vehicle(reservation=reservation, requested_by=self.client_user_1)

		self.assertEqual(exc.exception.code, "ACCESS_REVOKED")

	def test_double_lock_is_refused(self):
		reservation, _access = self._prepare_unlocked_access()
		lock_vehicle(reservation=reservation, requested_by=self.client_user_1)

		with self.assertRaises(VehicleAccessError) as exc:
			lock_vehicle(reservation=reservation, requested_by=self.client_user_1)

		self.assertEqual(exc.exception.code, "ALREADY_LOCKED")

	def test_final_lock_after_return_revokes_access_and_logs(self):
		reservation, access = self._prepare_unlocked_access(status=Reservation.Status.EN_COURS)
		Inspection.objects.create(
			reservation=reservation,
			inspection_type=Inspection.Type.FINAL,
			status=Inspection.Status.TERMINE,
			completed_at=timezone.now(),
			completed_by=self.client_user_1,
		)
		reservation.status = Reservation.Status.A_CONTROLER
		reservation.save(update_fields=["status", "updated_at"])

		result = lock_and_revoke_after_return(
			reservation=reservation,
			requested_by=self.client_user_1,
		)

		access.refresh_from_db()
		self.assertEqual(result["state"], VehicleAccess.LockState.LOCKED)
		self.assertEqual(access.lock_state, VehicleAccess.LockState.LOCKED)
		self.assertEqual(access.status, VehicleAccess.Status.REVOKED)
		self.assertFalse(access.is_active)
		self.assertIsNotNone(access.revoked_at)
		self.assertTrue(
			LockingLog.objects.filter(
				reservation=reservation,
				action=LockingLog.Action.ACCESS_REVOKED,
				result=LockingLog.Result.SUCCESS,
			).exists()
		)


class VehicleAccessLoggingAndTransactionTests(VehicleAccessTestDataMixin, TestCase):
	def _prepare_active_access(self):
		reservation = self._create_reservation(status=Reservation.Status.EN_COURS)
		reservation.vehicle.status = Vehicle.Status.LOUE
		reservation.vehicle.save(update_fields=["status", "updated_at"])
		Inspection.objects.create(
			reservation=reservation,
			inspection_type=Inspection.Type.INITIAL,
			status=Inspection.Status.TERMINE,
			completed_at=timezone.now(),
			completed_by=self.client_user_1,
		)
		access = activate_vehicle_access(reservation=reservation, requested_by=self.client_user_1)
		return reservation, access

	def test_failure_log_is_created_for_authenticated_business_error(self):
		reservation, _access = self._prepare_active_access()

		with self.assertRaises(VehicleAccessError):
			unlock_vehicle(reservation=reservation, requested_by=self.client_user_2)

		self.assertTrue(
			LockingLog.objects.filter(
				reservation=reservation,
				result=LockingLog.Result.FAILURE,
				failure_code="NOT_OWNER",
				action=LockingLog.Action.UNLOCK,
			).exists()
		)

	def test_logs_do_not_contain_authorization_or_secrets(self):
		reservation, _access = self._prepare_active_access()

		with self.assertRaises(VehicleAccessError):
			unlock_vehicle(
				reservation=reservation,
				requested_by=self.client_user_2,
				request_context={
					"headers": {
						"Authorization": "Bearer secret-token-value",
						"User-Agent": "TestUA/1.0",
					},
					"ip_address": "203.0.113.20",
				},
			)

		forbidden_fragments = [
			"authorization",
			"bearer",
			"jwt",
			"password",
			"stripe_secret",
			"card_number",
			"iban",
			"cvv",
		]
		for log in LockingLog.objects.all():
			payload = " ".join(
				[
					str(log.failure_code or ""),
					str(log.failure_message or ""),
					str(log.metadata or ""),
					str(log.user_agent or ""),
				]
			).lower()
			for fragment in forbidden_fragments:
				self.assertNotIn(fragment, payload)

	def test_transaction_rolls_back_partial_state_on_unexpected_error(self):
		reservation, access = self._prepare_active_access()
		unlock_vehicle(reservation=reservation, requested_by=self.client_user_1)
		access.refresh_from_db()
		self.assertEqual(access.lock_state, VehicleAccess.LockState.UNLOCKED)

		from unittest.mock import patch

		with patch("interventions.services.vehicle_access.LockingLog.objects.create", side_effect=RuntimeError("log failure")):
			with self.assertRaises(RuntimeError):
				lock_vehicle(reservation=reservation, requested_by=self.client_user_1)

		access.refresh_from_db()
		self.assertEqual(access.lock_state, VehicleAccess.LockState.UNLOCKED)

	def test_failure_log_survives_business_rule_rollback(self):
		reservation, access = self._prepare_active_access()
		pre_lock_state = access.lock_state

		with self.assertRaises(VehicleAccessError):
			unlock_vehicle(reservation=reservation, requested_by=self.client_user_2)

		access.refresh_from_db()
		self.assertEqual(access.lock_state, pre_lock_state)
		self.assertTrue(
			LockingLog.objects.filter(
				reservation=reservation,
				action=LockingLog.Action.UNLOCK,
				result=LockingLog.Result.FAILURE,
				failure_code="NOT_OWNER",
			).exists()
		)


class VehicleAccessApiTests(VehicleAccessTestDataMixin, TestCase):
	def setUp(self):
		self.client_api = APIClient()

	def _prepare_active_access(self, *, client_profile=None):
		reservation = self._create_reservation(
			client=client_profile or self.client_profile_1,
			status=Reservation.Status.EN_COURS,
			start_at=timezone.now() - timedelta(hours=1),
			end_at=timezone.now() + timedelta(hours=3),
		)
		reservation.vehicle.status = Vehicle.Status.LOUE
		reservation.vehicle.save(update_fields=["status", "updated_at"])
		Inspection.objects.create(
			reservation=reservation,
			inspection_type=Inspection.Type.INITIAL,
			status=Inspection.Status.TERMINE,
			completed_at=timezone.now(),
			completed_by=reservation.client.user,
		)
		activate_vehicle_access(reservation=reservation, requested_by=reservation.client.user)
		return reservation

	def test_urls_exactes(self):
		self.assertEqual(
			reverse("reservations:reservation-unlock", kwargs={"pk": 1}),
			"/api/v1/reservations/1/unlock/",
		)
		self.assertEqual(
			reverse("reservations:reservation-lock", kwargs={"pk": 1}),
			"/api/v1/reservations/1/lock/",
		)

	def test_reservation_detail_exposes_server_unlock_reason_without_unlocking(self):
		reservation = self._create_reservation(status=Reservation.Status.CONFIRMEE)
		reservation.vehicle.status = Vehicle.Status.MAINTENANCE
		reservation.vehicle.save(update_fields=["status", "updated_at"])
		self.client_api.force_authenticate(self.client_user_1)
		response = self.client_api.get(reverse("reservations:reservation-detail", kwargs={"pk": reservation.id}))
		self.assertEqual(response.status_code, status.HTTP_200_OK)
		self.assertEqual(response.data["unlock_availability"]["code"], "VEHICLE_UNAVAILABLE")
		self.assertFalse(response.data["unlock_availability"]["allowed"])
		self.assertFalse(VehicleAccess.objects.filter(reservation=reservation).exists())
		unlock = self.client_api.post(reverse("reservations:reservation-unlock", kwargs={"pk": reservation.id}), {}, format="json")
		self.assertEqual(unlock.data["code"], "VEHICLE_UNAVAILABLE")

	def test_unlock_and_lock_return_200(self):
		reservation = self._prepare_active_access()
		self.client_api.force_authenticate(self.client_user_1)

		unlock_response = self.client_api.post(
			reverse("reservations:reservation-unlock", kwargs={"pk": reservation.id}),
			format="json",
		)
		self.assertEqual(unlock_response.status_code, status.HTTP_200_OK)

		lock_response = self.client_api.post(
			reverse("reservations:reservation-lock", kwargs={"pk": reservation.id}),
			format="json",
		)
		self.assertEqual(lock_response.status_code, status.HTTP_200_OK)

	def test_unlock_returns_401_for_anonymous(self):
		reservation = self._prepare_active_access()

		response = self.client_api.post(
			reverse("reservations:reservation-unlock", kwargs={"pk": reservation.id}),
			format="json",
		)
		self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

	def test_unlock_returns_403_for_forbidden_role(self):
		reservation = self._prepare_active_access()
		self.client_api.force_authenticate(self.manager_user)

		response = self.client_api.post(
			reverse("reservations:reservation-unlock", kwargs={"pk": reservation.id}),
			format="json",
		)
		self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

	def test_unlock_returns_404_for_foreign_reservation_without_sensitive_data(self):
		reservation = self._prepare_active_access(client_profile=self.client_profile_2)
		self.client_api.force_authenticate(self.client_user_1)

		response = self.client_api.post(
			reverse("reservations:reservation-unlock", kwargs={"pk": reservation.id}),
			format="json",
		)
		self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
		self.assertEqual(response.data["code"], "NOT_OWNER")
		self.assertNotIn("reference", response.data)
		self.assertNotIn("vehicle", response.data)

	def test_unlock_returns_409_for_double_unlock(self):
		reservation = self._prepare_active_access()
		self.client_api.force_authenticate(self.client_user_1)

		first = self.client_api.post(
			reverse("reservations:reservation-unlock", kwargs={"pk": reservation.id}),
			format="json",
		)
		self.assertEqual(first.status_code, status.HTTP_200_OK)

		second = self.client_api.post(
			reverse("reservations:reservation-unlock", kwargs={"pk": reservation.id}),
			format="json",
		)
		self.assertEqual(second.status_code, status.HTTP_409_CONFLICT)
		self.assertEqual(second.data["code"], "ALREADY_UNLOCKED")

	def test_unlock_rejects_vehicle_id_from_frontend(self):
		reservation = self._prepare_active_access()
		self.client_api.force_authenticate(self.client_user_1)

		response = self.client_api.post(
			reverse("reservations:reservation-unlock", kwargs={"pk": reservation.id}),
			{"vehicle_id": self.vehicle_1.id},
			format="json",
		)
		self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
		self.assertIn("vehicle_id", response.data)


class LockingLogAdminTests(VehicleAccessTestDataMixin, TestCase):
	def setUp(self):
		self.factory = RequestFactory()
		self.admin_instance = LockingLogAdmin(LockingLog, admin.site)

	def test_locking_log_admin_is_registered_and_read_only(self):
		self.assertIn(LockingLog, admin.site._registry)
		request = self.factory.get("/admin/interventions/lockinglog/")
		request.user = self.admin_user

		self.assertTrue(self.admin_instance.has_view_permission(request))
		self.assertFalse(self.admin_instance.has_add_permission(request))
		self.assertFalse(self.admin_instance.has_change_permission(request))
		self.assertFalse(self.admin_instance.has_delete_permission(request))


class InterventionModelTests(VehicleAccessTestDataMixin, TestCase):
	def test_creation_intervention(self):
		intervention = self._create_intervention(intervention_type=Intervention.Type.MECANIQUE)

		self.assertEqual(intervention.created_by, self.manager_user)
		self.assertEqual(intervention.status, Intervention.Status.A_ATTRIBUER)
		self.assertEqual(intervention.intervention_type, Intervention.Type.MECANIQUE)

	def test_paused_intervention_is_a_valid_started_state(self):
		intervention = self._create_intervention(
			intervention_type=Intervention.Type.MECANIQUE,
			status_value=Intervention.Status.EN_PAUSE,
			assigned_to=self.mechanic_user_1,
		)

		self.assertEqual(intervention.status, Intervention.Status.EN_PAUSE)
		self.assertIsNotNone(intervention.started_at)

	def test_creation_technical_inspection(self):
		intervention = self._create_intervention(
			intervention_type=Intervention.Type.MECANIQUE,
			status_value=Intervention.Status.EN_COURS,
			assigned_to=self.mechanic_user_1,
		)
		technical_inspection = TechnicalInspection.objects.create(
			intervention=intervention,
			vehicle=intervention.vehicle,
			mileage=1540,
			energy_level_percent=68,
			observations="Controle visuel avant cloture.",
		)

		self.assertEqual(technical_inspection.intervention_id, intervention.id)
		self.assertEqual(technical_inspection.vehicle_id, intervention.vehicle_id)
		self.assertEqual(technical_inspection.energy_level_percent, 68)

	def test_creation_technical_photo(self):
		intervention = self._create_intervention(
			intervention_type=Intervention.Type.MECANIQUE,
			status_value=Intervention.Status.EN_COURS,
			assigned_to=self.mechanic_user_1,
		)
		technical_inspection = TechnicalInspection.objects.create(
			intervention=intervention,
			vehicle=intervention.vehicle,
			mileage=1540,
			energy_level_percent=68,
		)
		photo = TechnicalPhoto.objects.create(
			technical_inspection=technical_inspection,
			file=self._image_file("model-photo.gif"),
			caption="Photo modele",
		)

		self.assertEqual(photo.technical_inspection_id, technical_inspection.id)
		self.assertEqual(photo.caption, "Photo modele")


class InterventionAssignmentTests(VehicleAccessTestDataMixin, TestCase):
	def test_assign_mechanic_accepted_for_mechanical_intervention(self):
		intervention = self._create_intervention(intervention_type=Intervention.Type.MECANIQUE)

		assign_intervention(
			intervention=intervention,
			assigned_user_id=self.mechanic_user_1.id,
			manager=self.manager_user,
		)
		intervention.refresh_from_db()

		self.assertEqual(intervention.assigned_to_id, self.mechanic_user_1.id)
		self.assertEqual(intervention.status, Intervention.Status.ATTRIBUEE)

	def test_assign_cleaner_accepted_for_cleaning_intervention(self):
		intervention = self._create_intervention(intervention_type=Intervention.Type.NETTOYAGE)

		assign_intervention(
			intervention=intervention,
			assigned_user_id=self.cleaner_user_1.id,
			manager=self.manager_user,
		)
		intervention.refresh_from_db()

		self.assertEqual(intervention.assigned_to_id, self.cleaner_user_1.id)
		self.assertEqual(intervention.status, Intervention.Status.ATTRIBUEE)

	def test_assign_wrong_role_refused(self):
		intervention = self._create_intervention(intervention_type=Intervention.Type.MECANIQUE)

		with self.assertRaises(InterventionAssignmentError) as exc:
			assign_intervention(
				intervention=intervention,
				assigned_user_id=self.cleaner_user_1.id,
				manager=self.manager_user,
			)

		self.assertEqual(exc.exception.code, "INVALID_ASSIGNEE_ROLE")


class InterventionManagementApiTests(VehicleAccessTestDataMixin, TestCase):
	def setUp(self):
		self.client_api = APIClient()

	def test_manager_create_intervention(self):
		self.client_api.force_authenticate(self.manager_user)

		response = self.client_api.post(
			"/api/v1/management/interventions/",
			{
				"vehicle_id": self.vehicle_1.id,
				"type": Intervention.Type.MECANIQUE,
				"description": "Controle freinage",
			},
			format="json",
		)

		self.assertEqual(response.status_code, status.HTTP_201_CREATED)
		self.assertEqual(Intervention.objects.count(), 1)
		created = Intervention.objects.get()
		self.assertEqual(created.created_by_id, self.manager_user.id)

	def test_manager_assign_intervention(self):
		intervention = self._create_intervention(intervention_type=Intervention.Type.MECANIQUE)
		self.client_api.force_authenticate(self.manager_user)

		with self.captureOnCommitCallbacks(execute=True):
			response = self.client_api.patch(
				f"/api/v1/management/interventions/{intervention.id}/assign/",
				{"assigned_user_id": self.mechanic_user_1.id},
				format="json",
			)

		intervention.refresh_from_db()
		self.assertEqual(response.status_code, status.HTTP_200_OK)
		self.assertEqual(intervention.assigned_to_id, self.mechanic_user_1.id)
		self.assertEqual(intervention.status, Intervention.Status.ATTRIBUEE)

	def test_manager_list_interventions(self):
		self._create_intervention(intervention_type=Intervention.Type.MECANIQUE)
		self._create_intervention(intervention_type=Intervention.Type.NETTOYAGE)
		self.client_api.force_authenticate(self.manager_user)

		response = self.client_api.get("/api/v1/management/interventions/")

		self.assertEqual(response.status_code, status.HTTP_200_OK)
		self.assertEqual(response.data["count"], 2)
		self.assertEqual(len(response.data["results"]), 2)

	def test_manager_list_returns_paused_intervention_status(self):
		self._create_intervention(
			intervention_type=Intervention.Type.MECANIQUE,
			status_value=Intervention.Status.EN_PAUSE,
			assigned_to=self.mechanic_user_1,
		)
		self.client_api.force_authenticate(self.manager_user)

		response = self.client_api.get("/api/v1/management/interventions/")

		self.assertEqual(response.status_code, status.HTTP_200_OK)
		self.assertEqual(response.data["results"][0]["status"], Intervention.Status.EN_PAUSE)

	def test_manager_list_assignable_intervention_users(self):
		self.client_api.force_authenticate(self.manager_user)

		response = self.client_api.get("/api/v1/management/interventions/assignees/")

		self.assertEqual(response.status_code, status.HTTP_200_OK)
		roles = {item["role"] for item in response.data}
		emails = {item["email"] for item in response.data}
		self.assertEqual(roles, {Role.Code.MECANICIEN, Role.Code.NETTOYEUR})
		self.assertIn(self.mechanic_user_1.email, emails)
		self.assertIn(self.cleaner_user_1.email, emails)
		self.assertNotIn(self.manager_user.email, emails)

	def test_manager_decides_return_to_park(self):
		intervention = self._create_intervention(intervention_type=Intervention.Type.MECANIQUE, status_value=Intervention.Status.TERMINEE, assigned_to=self.mechanic_user_1)
		self.client_api.force_authenticate(self.manager_user)

		response = self.client_api.post(
			f"/api/v1/management/interventions/{intervention.id}/decision/",
			{"decision": "RETURN_TO_PARK"},
			format="json",
		)

		intervention.refresh_from_db()
		intervention.vehicle.refresh_from_db()
		self.assertEqual(response.status_code, status.HTTP_200_OK)
		self.assertEqual(intervention.decision, Intervention.Decision.RETURN_TO_PARK)
		self.assertEqual(intervention.decided_by_id, self.manager_user.id)
		self.assertEqual(intervention.vehicle.status, Vehicle.Status.DISPONIBLE)

	def test_manager_decides_unavailable_and_rejects_second_decision(self):
		intervention = self._create_intervention(intervention_type=Intervention.Type.NETTOYAGE, status_value=Intervention.Status.TERMINEE, assigned_to=self.cleaner_user_1)
		self.client_api.force_authenticate(self.manager_user)
		url = f"/api/v1/management/interventions/{intervention.id}/decision/"

		first = self.client_api.post(url, {"decision": "MARK_UNAVAILABLE", "comment": "Anomalie à contrôler"}, format="json")
		second = self.client_api.post(url, {"decision": "RETURN_TO_PARK"}, format="json")

		intervention.refresh_from_db()
		intervention.vehicle.refresh_from_db()
		self.assertEqual(first.status_code, status.HTTP_200_OK)
		self.assertEqual(second.status_code, status.HTTP_409_CONFLICT)
		self.assertEqual(intervention.vehicle.status, Vehicle.Status.INDISPONIBLE)
		self.assertEqual(intervention.decision_comment, "Anomalie à contrôler")

	def _plan_payload(self, *, intervention_type=Intervention.Type.MECANIQUE, start_at=None, end_at=None, assigned_user_id=None):
		start_date = (start_at or timezone.now() + timedelta(days=2)).date()
		end_date = (end_at or start_at or timezone.now() + timedelta(days=2)).date()
		return {
			"vehicle_id": self.vehicle_3.id,
			"type": intervention_type,
			"assigned_user_id": assigned_user_id or (
				self.mechanic_user_1.id if intervention_type == Intervention.Type.MECANIQUE else self.cleaner_user_1.id
			),
			"planned_start_date": start_date.isoformat(),
			"planned_end_date": end_date.isoformat(),
			"description": "Intervention planifiée",
		}

	def test_plan_maintenance_without_reservation_conflict(self):
		self.client_api.force_authenticate(self.manager_user)
		response = self.client_api.post("/api/v1/management/interventions/plan/", self._plan_payload(), format="json")

		self.assertEqual(response.status_code, status.HTTP_201_CREATED)
		intervention = Intervention.objects.get(pk=response.data["id"])
		self.vehicle_3.refresh_from_db()
		self.assertEqual(intervention.status, Intervention.Status.PLANIFIEE)
		self.assertEqual(intervention.assigned_to_id, self.mechanic_user_1.id)
		self.assertIsNotNone(intervention.planned_start_at)
		self.assertIsNotNone(intervention.planned_end_at)
		self.assertEqual(self.vehicle_3.status, Vehicle.Status.DISPONIBLE)

	def test_plan_allows_single_day_with_fixed_hours(self):
		start = (timezone.localdate() + timedelta(days=2))
		self.client_api.force_authenticate(self.manager_user)
		response = self.client_api.post(
			"/api/v1/management/interventions/plan/",
			{
				"vehicle_id": self.vehicle_3.id,
				"type": Intervention.Type.MECANIQUE,
				"assigned_user_id": self.mechanic_user_1.id,
				"planned_start_date": start.isoformat(),
				"planned_end_date": start.isoformat(),
				"description": "Intervention sur une journée",
			},
			format="json",
		)

		self.assertEqual(response.status_code, status.HTTP_201_CREATED)
		intervention = Intervention.objects.get(pk=response.data["id"])
		self.assertEqual(timezone.localtime(intervention.planned_start_at).date(), start)
		self.assertEqual(timezone.localtime(intervention.planned_start_at).strftime("%H:%M"), "10:00")
		self.assertEqual(timezone.localtime(intervention.planned_end_at).date(), start)
		self.assertEqual(timezone.localtime(intervention.planned_end_at).strftime("%H:%M"), "22:00")

	def test_plan_rejects_manager_supplied_custom_hours(self):
		start = timezone.localdate() + timedelta(days=2)
		self.client_api.force_authenticate(self.manager_user)

		response = self.client_api.post(
			"/api/v1/management/interventions/plan/",
			{
				**self._plan_payload(start_at=timezone.make_aware(datetime.combine(start, datetime.min.time()))),
				"planned_start_at": "2026-04-04T11:00:00+02:00",
			},
			format="json",
		)

		self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
		self.assertIn("non_field_errors", response.data)

	def test_manager_is_notified_once_when_mechanical_intervention_overruns_reservation(self):
		now = timezone.now()
		intervention = self._create_intervention(
			intervention_type=Intervention.Type.MECANIQUE,
			status_value=Intervention.Status.EN_COURS,
			vehicle=self.vehicle_3,
			assigned_to=self.mechanic_user_1,
		)
		intervention.planned_start_at = now - timedelta(hours=2)
		intervention.planned_end_at = now - timedelta(hours=1)
		intervention.save(update_fields=["planned_start_at", "planned_end_at", "updated_at"])
		reservation = self._create_reservation(
			vehicle=self.vehicle_3,
			status=Reservation.Status.CONFIRMEE,
			start_at=now + timedelta(minutes=30),
			end_at=now + timedelta(hours=2),
		)
		self.client_api.force_authenticate(self.manager_user)

		with self.captureOnCommitCallbacks(execute=True):
			response = self.client_api.get("/api/v1/management/interventions/")
		with self.captureOnCommitCallbacks(execute=True):
			self.client_api.get("/api/v1/management/interventions/")

		self.assertEqual(response.status_code, status.HTTP_200_OK)
		self.assertEqual(reservation.status, Reservation.Status.CONFIRMEE)
		notifications = Notification.objects.filter(
			notification_type=Notification.NotificationType.INTERVENTION_OVERRUN,
			related_object_type="reservation",
			related_object_id=reservation.id,
		)
		self.assertEqual(notifications.count(), 2)
		self.assertEqual({notification.user.role.code for notification in notifications.select_related("user__role")}, {Role.Code.GESTIONNAIRE_COMPTABLE, Role.Code.ADMINISTRATEUR})
		self.assertTrue(all(reservation.reference in notification.message for notification in notifications))
		client_label = f"{reservation.client.user.first_name} {reservation.client.user.last_name}".strip() or reservation.client.user.email
		self.assertTrue(all(client_label in notification.message for notification in notifications))

	def test_plan_cleaning_without_reservation_conflict(self):
		self.client_api.force_authenticate(self.manager_user)
		response = self.client_api.post(
			"/api/v1/management/interventions/plan/",
			self._plan_payload(intervention_type=Intervention.Type.NETTOYAGE),
			format="json",
		)

		self.assertEqual(response.status_code, status.HTTP_201_CREATED)
		intervention = Intervention.objects.get(pk=response.data["id"])
		self.vehicle_3.refresh_from_db()
		self.assertEqual(intervention.assigned_to_id, self.cleaner_user_1.id)
		self.assertEqual(self.vehicle_3.status, Vehicle.Status.DISPONIBLE)

	def test_plan_refuses_overlapping_reservation_without_writes(self):
		start = (timezone.now() + timedelta(days=2)).replace(minute=0, second=0, microsecond=0)
		end = start + timedelta(hours=3)
		reservation = self._create_reservation(
			vehicle=self.vehicle_3,
			status=Reservation.Status.CONFIRMEE,
			start_at=start + timedelta(hours=1),
			end_at=end + timedelta(hours=1),
		)
		self.client_api.force_authenticate(self.manager_user)

		response = self.client_api.post(
			"/api/v1/management/interventions/plan/",
			self._plan_payload(start_at=start, end_at=end),
			format="json",
		)

		self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
		self.assertEqual(response.data["code"], "RESERVATION_CONFLICT")
		self.assertEqual(response.data["reservation"]["id"], reservation.id)
		self.assertFalse(Intervention.objects.filter(vehicle=self.vehicle_3).exists())
		self.vehicle_3.refresh_from_db()
		self.assertEqual(self.vehicle_3.status, Vehicle.Status.DISPONIBLE)

	def test_plan_refuses_overlapping_planned_intervention(self):
		start = (timezone.now() + timedelta(days=2)).replace(minute=0, second=0, microsecond=0)
		end = start + timedelta(hours=3)
		existing = self._create_intervention(
			intervention_type=Intervention.Type.MECANIQUE,
			status_value=Intervention.Status.ATTRIBUEE,
			vehicle=self.vehicle_3,
			assigned_to=self.mechanic_user_1,
		)
		existing.planned_start_at = start + timedelta(hours=1)
		existing.planned_end_at = end + timedelta(hours=1)
		existing.save(update_fields=["planned_start_at", "planned_end_at", "updated_at"])
		self.client_api.force_authenticate(self.manager_user)

		response = self.client_api.post(
			"/api/v1/management/interventions/plan/",
			self._plan_payload(start_at=start, end_at=end),
			format="json",
		)

		self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
		self.assertEqual(response.data["code"], "INTERVENTION_CONFLICT")
		self.assertEqual(Intervention.objects.filter(vehicle=self.vehicle_3).count(), 1)

	def test_plan_allows_reservation_ending_at_planned_start(self):
		start = timezone.make_aware(
			datetime.combine(timezone.localdate() + timedelta(days=2), datetime.min.time()).replace(hour=10),
			timezone.get_current_timezone(),
		)
		self._create_reservation(
			vehicle=self.vehicle_3,
			status=Reservation.Status.CONFIRMEE,
			start_at=start - timedelta(hours=3),
			end_at=start,
		)
		self.client_api.force_authenticate(self.manager_user)

		response = self.client_api.post(
			"/api/v1/management/interventions/plan/",
			self._plan_payload(start_at=start, end_at=start + timedelta(hours=3)),
			format="json",
		)
		self.assertEqual(response.status_code, status.HTTP_201_CREATED)

	def test_plan_allows_reservation_starting_at_planned_end(self):
		start = timezone.make_aware(
			datetime.combine(timezone.localdate() + timedelta(days=2), datetime.min.time()).replace(hour=10),
			timezone.get_current_timezone(),
		)
		end = start.replace(hour=22)
		self._create_reservation(
			vehicle=self.vehicle_3,
			status=Reservation.Status.CONFIRMEE,
			start_at=end,
			end_at=end + timedelta(hours=3),
		)
		self.client_api.force_authenticate(self.manager_user)

		response = self.client_api.post(
			"/api/v1/management/interventions/plan/",
			self._plan_payload(start_at=start, end_at=end),
			format="json",
		)
		self.assertEqual(response.status_code, status.HTTP_201_CREATED)

	def test_plan_rejects_invalid_period_and_missing_assignee(self):
		start = timezone.localdate() + timedelta(days=2)
		self.client_api.force_authenticate(self.manager_user)

		invalid_period = self.client_api.post(
			"/api/v1/management/interventions/plan/",
			{
				**self._plan_payload(start_at=timezone.make_aware(datetime.combine(start, datetime.min.time()))),
				"planned_end_date": (start - timedelta(days=1)).isoformat(),
			},
			format="json",
		)
		payload = self._plan_payload(start_at=timezone.make_aware(datetime.combine(start, datetime.min.time())))
		payload.pop("assigned_user_id")
		missing_assignee = self.client_api.post("/api/v1/management/interventions/plan/", payload, format="json")

		self.assertEqual(invalid_period.status_code, status.HTTP_400_BAD_REQUEST)
		self.assertIn("planned_end_date", invalid_period.data)
		self.assertEqual(missing_assignee.status_code, status.HTTP_400_BAD_REQUEST)
		self.assertIn("assigned_user_id", missing_assignee.data)

	def test_planned_intervention_blocks_central_availability(self):
		start = timezone.now() + timedelta(days=2)
		end = start + timedelta(hours=3)
		intervention = self._create_intervention(
			intervention_type=Intervention.Type.MECANIQUE,
			status_value=Intervention.Status.ATTRIBUEE,
			vehicle=self.vehicle_3,
			assigned_to=self.mechanic_user_1,
		)
		intervention.planned_start_at = start
		intervention.planned_end_at = end
		intervention.save(update_fields=["planned_start_at", "planned_end_at", "updated_at"])

		self.assertFalse(is_vehicle_available(vehicle=self.vehicle_3, start=start, end=end))
		self.assertTrue(
			is_vehicle_available(
				vehicle=self.vehicle_3,
				start=end,
				end=end + timedelta(hours=2),
			)
		)


class MechanicInterventionApiTests(VehicleAccessTestDataMixin, TestCase):
	def setUp(self):
		self.client_api = APIClient()

	def _assigned_mechanic_intervention(self, *, assigned_to=None, status_value=Intervention.Status.ATTRIBUEE):
		return self._create_intervention(
			intervention_type=Intervention.Type.MECANIQUE,
			status_value=status_value,
			assigned_to=assigned_to or self.mechanic_user_1,
		)

	def test_mechanic_sees_only_his_interventions(self):
		mine = self._assigned_mechanic_intervention(assigned_to=self.mechanic_user_1)
		self._assigned_mechanic_intervention(assigned_to=self.mechanic_user_2)
		self.client_api.force_authenticate(self.mechanic_user_1)

		response = self.client_api.get("/api/v1/mechanic/interventions/")

		self.assertEqual(response.status_code, status.HTTP_200_OK)
		returned_ids = {item["id"] for item in response.data}
		self.assertEqual(returned_ids, {mine.id})

	def test_mechanic_start_intervention_requires_check_in(self):
		intervention = self._assigned_mechanic_intervention(status_value=Intervention.Status.ATTRIBUEE)
		self.client_api.force_authenticate(self.mechanic_user_1)

		response = self.client_api.post(f"/api/v1/mechanic/interventions/{intervention.id}/start/", format="json")

		intervention.refresh_from_db()
		self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
		self.assertEqual(intervention.status, Intervention.Status.ATTRIBUEE)

	def test_mechanic_check_in_creates_initial_state_and_starts_intervention(self):
		intervention = self._assigned_mechanic_intervention(status_value=Intervention.Status.ATTRIBUEE)
		self.client_api.force_authenticate(self.mechanic_user_1)

		response = self.client_api.post(
			f"/api/v1/mechanic/interventions/{intervention.id}/check-in/",
			{
				"mileage": 1234,
				"energy_level_percent": 68,
				"observations": "Controle initial mecanicien",
				"anomaly_present": True,
				"anomaly_description": "Rayure acceptable",
				"anomaly_severity": "ACCEPTABLE",
				"vehicle_condition": "Bon etat general",
				"photos": [self._image_file("mechanic-check-in.gif")],
			},
			format="multipart",
		)

		intervention.refresh_from_db()
		self.assertEqual(response.status_code, status.HTTP_200_OK)
		self.assertEqual(intervention.status, Intervention.Status.EN_COURS)
		self.assertIsNotNone(intervention.started_at)
		intervention.vehicle.refresh_from_db()
		self.assertEqual(intervention.vehicle.status, Vehicle.Status.MAINTENANCE)
		self.assertEqual(intervention.work_periods.count(), 1)
		self.assertIsNone(intervention.work_periods.get().ended_at)
		technical_inspection = intervention.technical_inspections.get()
		self.assertEqual(technical_inspection.mileage, 1234)
		self.assertEqual(technical_inspection.energy_level_percent, 68)
		self.assertIn("Controle initial mecanicien", technical_inspection.observations)
		self.assertIn("Bon etat general", technical_inspection.observations)
		self.assertIn("Anomalie ACCEPTABLE: Rayure acceptable", technical_inspection.observations)
		self.assertEqual(technical_inspection.photos.count(), 1)

	def test_mechanic_can_pause_and_resume_started_intervention(self):
		intervention = self._assigned_mechanic_intervention(status_value=Intervention.Status.EN_COURS)
		intervention.vehicle.status = Vehicle.Status.MAINTENANCE
		intervention.vehicle.save(update_fields=["status", "updated_at"])
		self.client_api.force_authenticate(self.mechanic_user_1)

		pause_response = self.client_api.post(f"/api/v1/mechanic/interventions/{intervention.id}/pause/", format="json")

		intervention.refresh_from_db()
		intervention.vehicle.refresh_from_db()
		self.assertEqual(pause_response.status_code, status.HTTP_200_OK)
		self.assertEqual(pause_response.data["status"], Intervention.Status.EN_PAUSE)
		self.assertEqual(intervention.status, Intervention.Status.EN_PAUSE)
		self.assertEqual(intervention.vehicle.status, Vehicle.Status.MAINTENANCE)
		self.assertEqual(InterventionWorkPeriod.objects.filter(intervention=intervention, ended_at__isnull=True).count(), 0)

		resume_response = self.client_api.post(f"/api/v1/mechanic/interventions/{intervention.id}/resume/", format="json")

		intervention.refresh_from_db()
		self.assertEqual(resume_response.status_code, status.HTTP_200_OK)
		self.assertEqual(resume_response.data["status"], Intervention.Status.EN_COURS)
		self.assertEqual(intervention.status, Intervention.Status.EN_COURS)
		self.assertEqual(InterventionWorkPeriod.objects.filter(intervention=intervention, ended_at__isnull=True).count(), 1)

	def test_mechanic_pause_and_resume_reject_invalid_statuses(self):
		assigned = self._assigned_mechanic_intervention(status_value=Intervention.Status.ATTRIBUEE)
		finished = self._assigned_mechanic_intervention(status_value=Intervention.Status.TERMINEE)
		started = self._assigned_mechanic_intervention(status_value=Intervention.Status.EN_COURS)
		self.client_api.force_authenticate(self.mechanic_user_1)

		for intervention, endpoint in ((assigned, "pause"), (finished, "pause"), (started, "resume")):
			response = self.client_api.post(f"/api/v1/mechanic/interventions/{intervention.id}/{endpoint}/", format="json")
			self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
			self.assertEqual(response.data["code"], "INVALID_STATUS")

	def test_mechanic_cannot_pause_another_mechanics_intervention(self):
		intervention = self._assigned_mechanic_intervention(
			assigned_to=self.mechanic_user_2,
			status_value=Intervention.Status.EN_COURS,
		)
		self.client_api.force_authenticate(self.mechanic_user_1)

		response = self.client_api.post(f"/api/v1/mechanic/interventions/{intervention.id}/pause/", format="json")

		intervention.refresh_from_db()
		self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
		self.assertEqual(intervention.status, Intervention.Status.EN_COURS)

	def test_mechanic_can_save_work_and_add_photos_while_paused(self):
		intervention = self._assigned_mechanic_intervention(status_value=Intervention.Status.EN_PAUSE)
		self.client_api.force_authenticate(self.mechanic_user_1)

		work_response = self.client_api.post(
			f"/api/v1/mechanic/interventions/{intervention.id}/work/",
			{"work_data": {"diagnostic": "Diagnostic conservé pendant la pause"}},
			format="json",
		)
		photo_response = self.client_api.post(
			f"/api/v1/mechanic/interventions/{intervention.id}/photos/",
			{"file": self._image_file("mechanic-paused-photo.gif"), "caption": "Photo pendant pause"},
			format="multipart",
		)

		intervention.refresh_from_db()
		self.assertEqual(work_response.status_code, status.HTTP_200_OK)
		self.assertEqual(photo_response.status_code, status.HTTP_201_CREATED)
		self.assertEqual(intervention.status, Intervention.Status.EN_PAUSE)
		self.assertEqual(work_response.data["work_data"]["diagnostic"], "Diagnostic conservé pendant la pause")
		self.assertTrue(TechnicalPhoto.objects.filter(technical_inspection__intervention=intervention, caption="Photo pendant pause").exists())

	def test_mechanic_interrupt_intervention(self):
		intervention = self._assigned_mechanic_intervention(status_value=Intervention.Status.ATTRIBUEE)
		self.client_api.force_authenticate(self.mechanic_user_1)

		response = self.client_api.post(
			f"/api/v1/mechanic/interventions/{intervention.id}/interrupt/",
			{"reason_type": "probleme_securite", "reason_detail": "Fuite carburant"},
			format="multipart",
		)

		intervention.refresh_from_db()
		self.assertEqual(response.status_code, status.HTTP_200_OK)
		self.assertEqual(intervention.status, Intervention.Status.ANNULEE)
		self.assertIsNotNone(intervention.cancelled_at)
		self.assertIn("probleme_securite", intervention.cancellation_reason)

	def test_mechanic_add_photo(self):
		intervention = self._assigned_mechanic_intervention(status_value=Intervention.Status.EN_COURS)
		self.client_api.force_authenticate(self.mechanic_user_1)

		response = self.client_api.post(
			f"/api/v1/mechanic/interventions/{intervention.id}/photos/",
			{"file": self._image_file("mechanic-photo.gif"), "caption": "Avant intervention"},
			format="multipart",
		)

		self.assertEqual(response.status_code, status.HTTP_201_CREATED)
		self.assertTrue(
			TechnicalPhoto.objects.filter(
				technical_inspection__intervention=intervention,
				caption="Avant intervention",
			).exists()
		)

	def test_mechanic_photo_upload_schema_and_multipart_request(self):
		intervention = self._assigned_mechanic_intervention(status_value=Intervention.Status.EN_COURS)
		self.client_api.force_authenticate(self.mechanic_user_1)

		response = self.client_api.post(
			f"/api/v1/mechanic/interventions/{intervention.id}/photos/",
			{"file": self._temporary_image_file("mechanic-schema.gif"), "caption": "Controle schema"},
			format="multipart",
		)

		self.assertEqual(response.status_code, status.HTTP_201_CREATED)

		with tempfile.NamedTemporaryFile(mode="r", encoding="utf-8", suffix=".yml", delete=False) as schema_file:
			schema_path = schema_file.name

		try:
			call_command("spectacular", "--file", schema_path)
			with open(schema_path, "r", encoding="utf-8") as generated_schema:
				schema = generated_schema.read()
		finally:
			if os.path.exists(schema_path):
				os.remove(schema_path)

		self.assertIn("/api/v1/mechanic/interventions/{id}/photos/:", schema)
		self.assertIn("/api/v1/cleaning/interventions/{id}/photos/:", schema)
		self.assertIn("InterventionWorkerPhotoUploadRequestRequest:", schema)
		self.assertIn("format: binary", schema)

	def test_mechanic_close_intervention(self):
		intervention = self._assigned_mechanic_intervention(status_value=Intervention.Status.EN_COURS)
		intervention.started_at = timezone.now() - timedelta(minutes=30)
		intervention.save(update_fields=["started_at", "updated_at"])
		self.client_api.force_authenticate(self.mechanic_user_1)

		response = self.client_api.post(
			f"/api/v1/mechanic/interventions/{intervention.id}/complete/",
			{"report": "Intervention terminee"},
			format="json",
		)

		intervention.refresh_from_db()
		self.assertEqual(response.status_code, status.HTTP_200_OK)
		self.assertEqual(intervention.status, Intervention.Status.TERMINEE)
		self.assertEqual(intervention.report, "Intervention terminee")
		self.assertIsNotNone(intervention.started_at)

	def test_mechanic_save_work_keeps_intervention_in_progress(self):
		intervention = self._assigned_mechanic_intervention(status_value=Intervention.Status.EN_COURS)
		self.client_api.force_authenticate(self.mechanic_user_1)

		response = self.client_api.post(
			f"/api/v1/mechanic/interventions/{intervention.id}/work/",
			{
				"estimated_cost": "125.50",
				"work_data": {
					"diagnostic": "Courroie usee",
					"repairs_done": "Remplacement courroie",
					"anomaly_type": "securite",
					"anomaly_comment": "Controle conseille",
				},
			},
			format="json",
		)

		intervention.refresh_from_db()
		self.assertEqual(response.status_code, status.HTTP_200_OK)
		self.assertEqual(intervention.status, Intervention.Status.EN_COURS)
		self.assertEqual(intervention.estimated_cost, Decimal("125.50"))
		self.assertEqual(response.data["work_data"]["diagnostic"], "Courroie usee")

		detail_response = self.client_api.get(f"/api/v1/mechanic/interventions/{intervention.id}/")
		self.assertEqual(detail_response.status_code, status.HTTP_200_OK)
		self.assertEqual(detail_response.data["work_data"]["diagnostic"], "Courroie usee")

	def test_mechanic_check_out_completes_with_final_inspection(self):
		intervention = self._assigned_mechanic_intervention(status_value=Intervention.Status.EN_COURS)
		planned_start_at = timezone.now() - timedelta(hours=1)
		planned_end_at = timezone.now() + timedelta(hours=1)
		intervention.started_at = timezone.now() - timedelta(minutes=30)
		intervention.planned_start_at = planned_start_at
		intervention.planned_end_at = planned_end_at
		intervention.save(update_fields=["started_at", "planned_start_at", "planned_end_at", "updated_at"])
		TechnicalInspection.objects.create(
			intervention=intervention,
			vehicle=intervention.vehicle,
			phase=TechnicalInspection.Phase.INITIAL,
			mileage=1000,
			energy_level_percent=0,
			observations="Initial ok",
		)
		self.client_api.force_authenticate(self.mechanic_user_1)

		response = self.client_api.post(
			f"/api/v1/mechanic/interventions/{intervention.id}/check-out/",
			{
				"final_mileage": 1010,
				"final_energy_level_percent": 55,
				"final_vehicle_state": "Etat final ok",
				"conclusions": "Reparation terminee",
				"anomaly_present": True,
				"anomaly_description": "Bruit persistant",
				"anomaly_severity": "GRAVE",
				"vehicle_operational": True,
				"new_intervention_needed": False,
				"photos": [self._image_file("mechanic-final.gif")],
			},
			format="multipart",
		)

		intervention.refresh_from_db()
		self.assertEqual(response.status_code, status.HTTP_200_OK)
		self.assertEqual(intervention.status, Intervention.Status.TERMINEE)
		self.assertIsNotNone(intervention.completed_at)
		self.assertEqual(intervention.planned_start_at, planned_start_at)
		self.assertEqual(intervention.planned_end_at, planned_end_at)
		self.assertNotEqual(intervention.completed_at, intervention.planned_end_at)
		self.assertEqual(intervention.vehicle.status, Vehicle.Status.DISPONIBLE)
		final_inspection = intervention.technical_inspections.get(phase=TechnicalInspection.Phase.FINAL)
		self.assertEqual(final_inspection.mileage, 1010)
		self.assertEqual(final_inspection.energy_level_percent, 55)
		self.assertIn("Anomalie GRAVE: Bruit persistant", final_inspection.observations)
		self.assertEqual(final_inspection.photos.count(), 1)
		self.assertIsNotNone(response.data["final_report"])
		self.assertIsNotNone(response.data["started_at"])
		self.assertIsNotNone(response.data["completed_at"])
		self.assertEqual(InterventionWorkPeriod.objects.filter(intervention=intervention, ended_at__isnull=True).count(), 0)

	def test_mechanic_checkout_with_reported_anomaly_returns_vehicle_to_park(self):
		intervention = self._assigned_mechanic_intervention(status_value=Intervention.Status.EN_COURS)
		intervention.report = json.dumps({"work_in_progress": {"anomaly_type": "securite", "anomaly_comment": "Anomalie traitee"}})
		intervention.save(update_fields=["report", "updated_at"])
		TechnicalInspection.objects.create(intervention=intervention, vehicle=intervention.vehicle, phase=TechnicalInspection.Phase.INITIAL, mileage=1000, energy_level_percent=0, observations="Initial ok")
		self.client_api.force_authenticate(self.mechanic_user_1)

		response = self.client_api.post(
			f"/api/v1/mechanic/interventions/{intervention.id}/check-out/",
			{
				"final_mileage": 1010,
				"final_vehicle_state": "Etat final sûr",
				"conclusions": "Anomalie traitée",
				"vehicle_operational": True,
				"new_intervention_needed": True,
				"final_comment": "Anomalie consignée dans le rapport",
				"photos": [self._image_file("mechanic-problem.gif")],
			},
			format="multipart",
		)

		intervention.refresh_from_db()
		intervention.vehicle.refresh_from_db()
		self.assertEqual(response.status_code, status.HTTP_200_OK)
		self.assertEqual(intervention.status, Intervention.Status.TERMINEE)
		self.assertEqual(intervention.vehicle.status, Vehicle.Status.DISPONIBLE)
		self.assertEqual(response.data["final_report"]["work"]["anomaly_type"], "securite")

	def test_mechanic_checkout_assumes_vehicle_operational_without_confirmation_fields(self):
		intervention = self._assigned_mechanic_intervention(status_value=Intervention.Status.EN_COURS)
		TechnicalInspection.objects.create(intervention=intervention, vehicle=intervention.vehicle, phase=TechnicalInspection.Phase.INITIAL, mileage=1000, energy_level_percent=0, observations="Initial ok")
		self.client_api.force_authenticate(self.mechanic_user_1)

		response = self.client_api.post(
			f"/api/v1/mechanic/interventions/{intervention.id}/check-out/",
			{"final_mileage": 1010, "final_vehicle_state": "Etat final", "conclusions": "Conclusion", "photos": [self._image_file("missing-confirmation.gif")]},
			format="multipart",
		)

		intervention.refresh_from_db()
		self.assertEqual(response.status_code, status.HTTP_200_OK)
		self.assertEqual(intervention.status, Intervention.Status.TERMINEE)
		self.assertEqual(intervention.vehicle.status, Vehicle.Status.DISPONIBLE)
		self.assertTrue(response.data["final_report"]["check_out"]["vehicle_operational"])
		self.assertFalse(response.data["final_report"]["check_out"]["new_intervention_needed"])

	def test_mechanic_checkout_rejects_paused_intervention(self):
		intervention = self._assigned_mechanic_intervention(status_value=Intervention.Status.EN_PAUSE)
		TechnicalInspection.objects.create(intervention=intervention, vehicle=intervention.vehicle, phase=TechnicalInspection.Phase.INITIAL, mileage=1000, energy_level_percent=0, observations="Initial ok")
		self.client_api.force_authenticate(self.mechanic_user_1)

		response = self.client_api.post(
			f"/api/v1/mechanic/interventions/{intervention.id}/check-out/",
			{"final_mileage": 1010, "final_vehicle_state": "Etat final", "conclusions": "Conclusion", "vehicle_operational": True, "new_intervention_needed": False, "photos": [self._image_file("paused-checkout.gif")]},
			format="multipart",
		)

		self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
		self.assertEqual(response.data["code"], "INVALID_STATUS")

	def test_mechanic_check_out_rejects_invalid_final_state(self):
		intervention = self._assigned_mechanic_intervention(status_value=Intervention.Status.EN_COURS)
		TechnicalInspection.objects.create(intervention=intervention, vehicle=intervention.vehicle, phase=TechnicalInspection.Phase.INITIAL, mileage=1000, energy_level_percent=0, observations="Initial ok")
		self.client_api.force_authenticate(self.mechanic_user_1)

		response = self.client_api.post(
			f"/api/v1/mechanic/interventions/{intervention.id}/check-out/",
			{"final_mileage": 900, "final_vehicle_state": "Etat", "conclusions": "Conclusion", "vehicle_operational": True, "new_intervention_needed": False, "photos": [self._image_file("invalid-final.gif")]},
			format="multipart",
		)

		self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
		self.assertEqual(response.data["code"], "INVALID_FINAL_MILEAGE")


class CleaningInterventionApiTests(VehicleAccessTestDataMixin, TestCase):
	def setUp(self):
		self.client_api = APIClient()

	def _assigned_cleaning_intervention(self, *, assigned_to=None, status_value=Intervention.Status.ATTRIBUEE):
		return self._create_intervention(
			intervention_type=Intervention.Type.NETTOYAGE,
			status_value=status_value,
			assigned_to=assigned_to or self.cleaner_user_1,
		)

	def test_cleaner_sees_only_his_interventions(self):
		mine = self._assigned_cleaning_intervention(assigned_to=self.cleaner_user_1)
		self._assigned_cleaning_intervention(assigned_to=self.cleaner_user_2)
		self.client_api.force_authenticate(self.cleaner_user_1)

		response = self.client_api.get("/api/v1/cleaning/interventions/")

		self.assertEqual(response.status_code, status.HTTP_200_OK)
		returned_ids = {item["id"] for item in response.data}
		self.assertEqual(returned_ids, {mine.id})

	def test_cleaner_start_intervention_requires_check_in(self):
		intervention = self._assigned_cleaning_intervention(status_value=Intervention.Status.ATTRIBUEE)
		self.client_api.force_authenticate(self.cleaner_user_1)

		response = self.client_api.post(f"/api/v1/cleaning/interventions/{intervention.id}/start/", format="json")

		intervention.refresh_from_db()
		self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
		self.assertEqual(intervention.status, Intervention.Status.ATTRIBUEE)

	def test_cleaner_check_in_creates_initial_state_and_starts_intervention(self):
		intervention = self._assigned_cleaning_intervention(status_value=Intervention.Status.ATTRIBUEE)
		self.client_api.force_authenticate(self.cleaner_user_1)

		response = self.client_api.post(
			f"/api/v1/cleaning/interventions/{intervention.id}/check-in/",
			{
				"mileage": 2234,
				"energy_level_percent": 72,
				"observations": "Controle initial nettoyage",
				"anomaly_present": False,
				"cleanliness_state": "Habitacle poussiereux",
				"cleanliness_notes": "Odeur tabac et dechets arriere",
				"photos": [self._image_file("cleaning-check-in.gif")],
			},
			format="multipart",
		)

		intervention.refresh_from_db()
		self.assertEqual(response.status_code, status.HTTP_200_OK)
		self.assertEqual(intervention.status, Intervention.Status.EN_COURS)
		self.assertIsNotNone(intervention.started_at)
		intervention.vehicle.refresh_from_db()
		self.assertEqual(intervention.vehicle.status, Vehicle.Status.NETTOYAGE)
		technical_inspection = intervention.technical_inspections.get()
		self.assertEqual(technical_inspection.mileage, 2234)
		self.assertEqual(technical_inspection.energy_level_percent, 72)
		self.assertIn("Controle initial nettoyage", technical_inspection.observations)
		self.assertIn("Habitacle poussiereux", technical_inspection.observations)
		self.assertIn("Odeur tabac", technical_inspection.observations)
		self.assertEqual(technical_inspection.photos.count(), 1)

	def test_cleaner_add_photo(self):
		intervention = self._assigned_cleaning_intervention(status_value=Intervention.Status.EN_COURS)
		self.client_api.force_authenticate(self.cleaner_user_1)

		response = self.client_api.post(
			f"/api/v1/cleaning/interventions/{intervention.id}/photos/",
			{"file": self._image_file("cleaning-photo.gif"), "caption": "Apres nettoyage"},
			format="multipart",
		)

		self.assertEqual(response.status_code, status.HTTP_201_CREATED)
		self.assertTrue(
			TechnicalPhoto.objects.filter(
				technical_inspection__intervention=intervention,
				caption="Apres nettoyage",
			).exists()
		)

	def test_cleaner_photo_upload_accepts_multipart_image(self):
		intervention = self._assigned_cleaning_intervention(status_value=Intervention.Status.EN_COURS)
		self.client_api.force_authenticate(self.cleaner_user_1)

		response = self.client_api.post(
			f"/api/v1/cleaning/interventions/{intervention.id}/photos/",
			{"file": self._temporary_image_file("cleaning-schema.gif"), "caption": "Controle nettoyage"},
			format="multipart",
		)

		self.assertEqual(response.status_code, status.HTTP_201_CREATED)

	def test_cleaner_close_intervention(self):
		intervention = self._assigned_cleaning_intervention(status_value=Intervention.Status.EN_COURS)
		intervention.started_at = timezone.now() - timedelta(minutes=30)
		intervention.save(update_fields=["started_at", "updated_at"])
		self.client_api.force_authenticate(self.cleaner_user_1)

		response = self.client_api.post(
			f"/api/v1/cleaning/interventions/{intervention.id}/complete/",
			{"report": "Nettoyage termine"},
			format="json",
		)

		intervention.refresh_from_db()
		self.assertEqual(response.status_code, status.HTTP_200_OK)
		self.assertEqual(intervention.status, Intervention.Status.TERMINEE)
		self.assertEqual(intervention.report, "Nettoyage termine")
		self.assertIsNotNone(intervention.started_at)

	def test_cleaner_save_work_keeps_intervention_in_progress(self):
		intervention = self._assigned_cleaning_intervention(status_value=Intervention.Status.EN_COURS)
		self.client_api.force_authenticate(self.cleaner_user_1)

		response = self.client_api.post(
			f"/api/v1/cleaning/interventions/{intervention.id}/work/",
			{
				"work_data": {
					"waste_removed": True,
					"vacuuming": True,
					"cleanliness_after": "Propre",
					"anomaly_type": "objet_trouve",
					"anomaly_comment": "Carte retrouvee",
				},
			},
			format="json",
		)

		intervention.refresh_from_db()
		self.assertEqual(response.status_code, status.HTTP_200_OK)
		self.assertEqual(intervention.status, Intervention.Status.EN_COURS)
		self.assertTrue(response.data["work_data"]["waste_removed"])
		self.assertEqual(response.data["work_data"]["cleanliness_after"], "Propre")

	def test_cleaner_check_out_completes_with_final_inspection(self):
		intervention = self._assigned_cleaning_intervention(status_value=Intervention.Status.EN_COURS)
		intervention.started_at = timezone.now() - timedelta(minutes=30)
		intervention.save(update_fields=["started_at", "updated_at"])
		TechnicalInspection.objects.create(intervention=intervention, vehicle=intervention.vehicle, phase=TechnicalInspection.Phase.INITIAL, mileage=2000, energy_level_percent=0, observations="Initial nettoyage")
		self.client_api.force_authenticate(self.cleaner_user_1)

		response = self.client_api.post(
			f"/api/v1/cleaning/interventions/{intervention.id}/check-out/",
			{"final_mileage": 2005, "final_energy_level_percent": 70, "final_vehicle_state": "Propre", "conclusions": "Nettoyage termine", "anomaly_present": False, "vehicle_clean": True, "new_intervention_needed": False, "photos": [self._image_file("cleaning-final.gif")]},
			format="multipart",
		)

		intervention.refresh_from_db()
		self.assertEqual(response.status_code, status.HTTP_200_OK)
		self.assertEqual(intervention.status, Intervention.Status.TERMINEE)
		intervention.vehicle.refresh_from_db()
		self.assertEqual(intervention.vehicle.status, Vehicle.Status.DISPONIBLE)
		self.assertIsNotNone(intervention.completed_at)
		final_inspection = intervention.technical_inspections.get(phase=TechnicalInspection.Phase.FINAL)
		self.assertEqual(final_inspection.mileage, 2005)
		self.assertEqual(final_inspection.energy_level_percent, 70)
		self.assertEqual(final_inspection.photos.count(), 1)

	def test_cleaner_check_out_requires_conclusions_and_photo(self):
		intervention = self._assigned_cleaning_intervention(status_value=Intervention.Status.EN_COURS)
		TechnicalInspection.objects.create(intervention=intervention, vehicle=intervention.vehicle, phase=TechnicalInspection.Phase.INITIAL, mileage=2000, energy_level_percent=0, observations="Initial nettoyage")
		self.client_api.force_authenticate(self.cleaner_user_1)

		response = self.client_api.post(
			f"/api/v1/cleaning/interventions/{intervention.id}/check-out/",
			{"final_mileage": 2001, "final_vehicle_state": "Propre", "conclusions": "", "vehicle_clean": True, "new_intervention_needed": False},
			format="multipart",
		)

		self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)


class InterventionSecurityApiTests(VehicleAccessTestDataMixin, TestCase):
	def setUp(self):
		self.client_api = APIClient()

	def test_mechanic_cannot_access_other_mechanic_intervention(self):
		other = self._create_intervention(
			intervention_type=Intervention.Type.MECANIQUE,
			status_value=Intervention.Status.ATTRIBUEE,
			assigned_to=self.mechanic_user_2,
		)
		self.client_api.force_authenticate(self.mechanic_user_1)

		response = self.client_api.get(f"/api/v1/mechanic/interventions/{other.id}/")

		self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

	def test_cleaner_cannot_access_other_cleaner_intervention(self):
		other = self._create_intervention(
			intervention_type=Intervention.Type.NETTOYAGE,
			status_value=Intervention.Status.ATTRIBUEE,
			assigned_to=self.cleaner_user_2,
		)
		self.client_api.force_authenticate(self.cleaner_user_1)

		response = self.client_api.get(f"/api/v1/cleaning/interventions/{other.id}/")

		self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

	def test_client_cannot_access_any_intervention_endpoint(self):
		intervention = self._create_intervention(intervention_type=Intervention.Type.MECANIQUE)
		self.client_api.force_authenticate(self.client_user_1)

		responses = [
			self.client_api.get("/api/v1/management/interventions/"),
			self.client_api.post(
				"/api/v1/management/interventions/",
				{"vehicle_id": self.vehicle_1.id, "type": Intervention.Type.MECANIQUE},
				format="json",
			),
			self.client_api.patch(
				f"/api/v1/management/interventions/{intervention.id}/assign/",
				{"assigned_user_id": self.mechanic_user_1.id},
				format="json",
			),
			self.client_api.get("/api/v1/mechanic/interventions/"),
			self.client_api.post(f"/api/v1/mechanic/interventions/{intervention.id}/start/", format="json"),
			self.client_api.post(
				f"/api/v1/mechanic/interventions/{intervention.id}/photos/",
				{"file": self._image_file("security-mechanic.gif")},
				format="multipart",
			),
			self.client_api.post(
				f"/api/v1/mechanic/interventions/{intervention.id}/complete/",
				{"report": "No access"},
				format="json",
			),
			self.client_api.get("/api/v1/cleaning/interventions/"),
			self.client_api.post(f"/api/v1/cleaning/interventions/{intervention.id}/start/", format="json"),
			self.client_api.post(
				f"/api/v1/cleaning/interventions/{intervention.id}/photos/",
				{"file": self._image_file("security-cleaning.gif")},
				format="multipart",
			),
			self.client_api.post(
				f"/api/v1/cleaning/interventions/{intervention.id}/complete/",
				{"report": "No access"},
				format="json",
			),
		]

		for response in responses:
			self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
