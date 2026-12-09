import os
from datetime import datetime, time, timedelta
from decimal import Decimal
from io import BytesIO, StringIO
from unittest.mock import patch
from zoneinfo import ZoneInfo

from accounts.models import ClientProfile, Role
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.db.models import Q
from django.test import TestCase, override_settings
from django.utils import timezone
from inspections.models import Damage, Inspection, InspectionPhoto
from interventions.models import Intervention
from notifications.models import Notification
from PIL import Image
from reservations.models import Reservation
from rest_framework import status
from rest_framework.test import APIClient

from vehicles.models import (
	Brand,
	Parking,
	ParkingSpace,
	Vehicle,
	VehicleCategory,
	VehicleEquipment,
	VehiclePhoto,
)
from vehicles.services import (
	AvailabilityValidationError,
	calculate_duration_hours,
	get_available_vehicles,
	get_blocking_reservation_statuses,
	is_vehicle_available,
	validate_availability_period,
)


def _create_test_image_file(name="vehicle.jpg", image_format="JPEG", content_type="image/jpeg"):
	buffer = BytesIO()
	Image.new("RGB", (40, 40), color=(220, 20, 60)).save(buffer, format=image_format)
	return SimpleUploadedFile(name, buffer.getvalue(), content_type=content_type)


def _create_corrupted_image_file(name="broken.jpg", content_type="image/jpeg"):
	return SimpleUploadedFile(name, b"not-an-image", content_type=content_type)


class VehicleTestDataMixin:
	@classmethod
	def setUpTestData(cls):
		cls.role_client = Role.objects.create(code=Role.Code.CLIENT, label="Client")
		cls.role_manager = Role.objects.create(
			code=Role.Code.GESTIONNAIRE_COMPTABLE,
			label="Gestionnaire",
		)
		cls.role_admin = Role.objects.create(code=Role.Code.ADMINISTRATEUR, label="Admin")
		cls.role_mechanic = Role.objects.create(code=Role.Code.MECANICIEN, label="Mecanicien")

		User = get_user_model()
		cls.manager_user = User.objects.create_user(
			email="manager@example.com",
			password="Pass1234!",
			first_name="Manager",
			last_name="User",
			role=cls.role_manager,
		)
		cls.admin_user = User.objects.create_user(
			email="admin@example.com",
			password="Pass1234!",
			first_name="Admin",
			last_name="User",
			role=cls.role_admin,
		)
		cls.client_user = User.objects.create_user(
			email="client@example.com",
			password="Pass1234!",
			first_name="Client",
			last_name="User",
			role=cls.role_client,
		)
		cls.mechanic_user = User.objects.create_user(
			email="mechanic@example.com",
			password="Pass1234!",
			first_name="Mecanicien",
			last_name="User",
			role=cls.role_mechanic,
		)

		cls.brand_active = Brand.objects.create(name="Toyota", is_active=True)
		cls.brand_inactive = Brand.objects.create(name="OldBrand", is_active=False)

		cls.category_active = VehicleCategory.objects.create(
			name="Citadine",
			description="Cat active",
			daily_rate="49.99",
			hourly_rate="9.99",
			minimum_deposit="300.00",
			minimum_rental_hours=1,
			is_active=True,
		)
		cls.category_inactive = VehicleCategory.objects.create(
			name="Luxury Inactive",
			description="Cat inactive",
			daily_rate="99.99",
			hourly_rate="19.99",
			minimum_deposit="500.00",
			minimum_rental_hours=1,
			is_active=False,
		)

		cls.parking_active = Parking.objects.create(
			name="Parking A",
			address="1 rue de la Gare",
			latitude="50.850340",
			longitude="4.351710",
			capacity=100,
			is_active=True,
		)
		cls.parking_inactive = Parking.objects.create(
			name="Parking B",
			address="2 rue inactive",
			latitude="50.845000",
			longitude="4.360000",
			capacity=20,
			is_active=False,
		)

		cls.space_a1 = ParkingSpace.objects.create(parking=cls.parking_active, number="A1", is_active=True)
		cls.space_a2 = ParkingSpace.objects.create(parking=cls.parking_active, number="A2", is_active=True)
		cls.space_a3 = ParkingSpace.objects.create(parking=cls.parking_active, number="A3", is_active=True)
		cls.space_b1 = ParkingSpace.objects.create(parking=cls.parking_inactive, number="B1", is_active=True)

		cls.equipment_climatisation, _ = VehicleEquipment.objects.get_or_create(
			code="climatisation",
			defaults={"label": "Climatisation"},
		)
		cls.equipment_gps, _ = VehicleEquipment.objects.get_or_create(
			code="gps",
			defaults={"label": "GPS"},
		)
		cls.equipment_bluetooth, _ = VehicleEquipment.objects.get_or_create(
			code="bluetooth",
			defaults={"label": "Bluetooth / CarPlay"},
		)
		cls.equipment_radar, _ = VehicleEquipment.objects.get_or_create(
			code="radar",
			defaults={"label": "Radar / caméra de recul"},
		)
		cls.equipment_limiteur, _ = VehicleEquipment.objects.get_or_create(
			code="regulateur",
			defaults={"label": "Régulateur / limiteur"},
		)
		cls.equipment_isofix, _ = VehicleEquipment.objects.get_or_create(
			code="isofix",
			defaults={"label": "ISOFIX"},
		)
		cls.equipment_usb, _ = VehicleEquipment.objects.get_or_create(
			code="usb",
			defaults={"label": "USB"},
		)

		cls.vehicle_active = Vehicle.objects.create(
			brand=cls.brand_active,
			category=cls.category_active,
			parking_space=cls.space_a1,
			registration_number="AA-111-AA",
			model_name="Corolla",
			year=2023,
			color="Blue",
			energy_type="Hybrid",
			transmission="Auto",
			seats=5,
			doors=5,
			mileage=12000,
			power_hp=120,
			consumption="5.8",
			trunk_volume=320,
			euro_standard="Euro 6",
			included_km_per_day=1000,
			extra_km_price="0.20",
			minimum_age=21,
			required_license="Permis B",
			status=Vehicle.Status.DISPONIBLE,
			description="Vehicule actif",
			is_active=True,
		)
		cls.vehicle_active.equipment.set([
			cls.equipment_climatisation,
			cls.equipment_gps,
			cls.equipment_bluetooth,
			cls.equipment_radar,
			cls.equipment_limiteur,
			cls.equipment_isofix,
			cls.equipment_usb,
		])
		cls.vehicle_loue = Vehicle.objects.create(
			brand=cls.brand_active,
			category=cls.category_active,
			parking_space=cls.space_a2,
			registration_number="BB-222-BB",
			model_name="Yaris",
			year=2022,
			color="White",
			energy_type="Essence",
			transmission="Manual",
			seats=5,
			doors=5,
			mileage=25000,
			status=Vehicle.Status.LOUE,
			description="Vehicule loue",
			is_active=True,
		)
		cls.vehicle_inactive = Vehicle.objects.create(
			brand=cls.brand_active,
			category=cls.category_active,
			parking_space=cls.space_a3,
			registration_number="CC-333-CC",
			model_name="Auris",
			year=2020,
			color="Gray",
			energy_type="Diesel",
			transmission="Manual",
			seats=5,
			doors=5,
			mileage=60000,
			status=Vehicle.Status.DISPONIBLE,
			description="Vehicule inactif",
			is_active=False,
		)


class VehicleModelTests(VehicleTestDataMixin, TestCase):
	def test_brand_name_unique(self):
		with self.assertRaises(ValidationError):
			Brand.objects.create(name="Toyota", is_active=True)

	def test_category_negative_amount_rejected(self):
		with self.assertRaises(ValidationError):
			VehicleCategory.objects.create(
				name="InvalidCat",
				description="invalid",
				daily_rate="-1.00",
				hourly_rate="1.00",
				minimum_deposit="200.00",
				minimum_rental_hours=1,
			)

	def test_parking_space_unique_in_parking(self):
		with self.assertRaises(ValidationError):
			ParkingSpace.objects.create(parking=self.parking_active, number="A1", is_active=True)

	def test_registration_number_unique(self):
		with self.assertRaises(ValidationError):
			Vehicle.objects.create(
				brand=self.brand_active,
				category=self.category_active,
				parking_space=ParkingSpace.objects.create(parking=self.parking_active, number="A4", is_active=True),
				registration_number="AA-111-AA",
				model_name="Duplicate",
				year=2021,
				color="Red",
				energy_type="Essence",
				transmission="Manual",
				seats=5,
				doors=5,
				mileage=1000,
				status=Vehicle.Status.DISPONIBLE,
				is_active=True,
			)

	def test_two_vehicles_cannot_share_same_space(self):
		with self.assertRaises(ValidationError):
			Vehicle.objects.create(
				brand=self.brand_active,
				category=self.category_active,
				parking_space=self.space_a1,
				registration_number="DD-444-DD",
				model_name="SharedSpace",
				year=2021,
				color="Red",
				energy_type="Essence",
				transmission="Manual",
				seats=5,
				doors=5,
				mileage=1000,
				status=Vehicle.Status.DISPONIBLE,
				is_active=True,
			)

	def test_status_choices_exact(self):
		expected = {
			"DISPONIBLE",
			"RESERVE",
			"LOUE",
			"A_CONTROLER",
			"MAINTENANCE",
			"NETTOYAGE",
			"ACCIDENTE",
			"INDISPONIBLE",
		}
		self.assertEqual({value for value, _ in Vehicle.Status.choices}, expected)

	def test_only_one_primary_photo_and_old_primary_disabled(self):
		photo1 = VehiclePhoto.objects.create(
			vehicle=self.vehicle_active,
			file=_create_test_image_file("p1.jpg", "JPEG", "image/jpeg"),
			is_primary=True,
			position=1,
		)
		photo2 = VehiclePhoto.objects.create(
			vehicle=self.vehicle_active,
			file=_create_test_image_file("p2.jpg", "JPEG", "image/jpeg"),
			is_primary=True,
			position=2,
		)
		photo1.refresh_from_db()
		photo2.refresh_from_db()
		self.assertFalse(photo1.is_primary)
		self.assertTrue(photo2.is_primary)
		self.assertEqual(VehiclePhoto.objects.filter(vehicle=self.vehicle_active, is_primary=True).count(), 1)


class VehiclePublicCatalogTests(VehicleTestDataMixin, TestCase):
	def setUp(self):
		self.client_api = APIClient()
		self.client_profile, _ = ClientProfile.objects.get_or_create(
			user=self.client_user,
			defaults={"profile_status": ClientProfile.ProfileStatus.VALIDE},
		)

	def _create_reservation(self, vehicle, status_value):
		start_at = timezone.now() + timedelta(days=2)
		return Reservation.objects.create(
			client=self.client_profile,
			vehicle=vehicle,
			start_at=start_at,
			end_at=start_at + timedelta(days=1),
			status=status_value,
			rental_amount=Decimal("100.00"),
			deposit_amount=Decimal("300.00"),
			confirmed_at=timezone.now() if status_value in Reservation.CONFIRMED_STATUSES else None,
			cancelled_at=timezone.now() if status_value == Reservation.Status.ANNULEE else None,
			cancellation_reason="Annulee" if status_value == Reservation.Status.ANNULEE else "",
		)

	def test_public_list_access_without_auth(self):
		response = self.client_api.get("/api/v1/vehicles/")
		self.assertEqual(response.status_code, status.HTTP_200_OK)

	def test_popular_vehicles_are_ranked_by_completed_reservations(self):
		space = ParkingSpace.objects.create(parking=self.parking_active, number="A4", is_active=True)
		third_vehicle = Vehicle.objects.create(
			brand=self.brand_active,
			category=self.category_active,
			parking_space=space,
			registration_number="DD-444-DD",
			model_name="Prius",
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
		for _ in range(2):
			self._create_reservation(self.vehicle_loue, Reservation.Status.TERMINEE)
			self._create_reservation(third_vehicle, Reservation.Status.TERMINEE)
		self._create_reservation(self.vehicle_active, Reservation.Status.TERMINEE)
		for ignored_status in (
			Reservation.Status.BROUILLON,
			Reservation.Status.EN_ATTENTE_PAIEMENT,
			Reservation.Status.CONFIRMEE,
			Reservation.Status.ANNULEE,
		):
			for _ in range(2):
				self._create_reservation(self.vehicle_active, ignored_status)

		response = self.client_api.get("/api/v1/vehicles/popular/")

		self.assertEqual(response.status_code, status.HTTP_200_OK)
		self.assertEqual(len(response.data), 3)
		for item in response.data:
			self.assertNotIn("reservation_count", item)
		self.assertEqual(
			[item["id"] for item in response.data],
			sorted([self.vehicle_loue.id, third_vehicle.id]) + [self.vehicle_active.id],
		)

	def test_public_list_is_paginated(self):
		response = self.client_api.get("/api/v1/vehicles/")
		self.assertIn("count", response.data)
		self.assertIn("results", response.data)

	def test_public_list_only_active_vehicles(self):
		response = self.client_api.get("/api/v1/vehicles/")
		returned_ids = {item["id"] for item in response.data["results"]}
		self.assertIn(self.vehicle_active.id, returned_ids)
		self.assertIn(self.vehicle_loue.id, returned_ids)
		self.assertNotIn(self.vehicle_inactive.id, returned_ids)

	def test_public_vehicle_detail(self):
		response = self.client_api.get(f"/api/v1/vehicles/{self.vehicle_active.id}/")
		self.assertEqual(response.status_code, status.HTTP_200_OK)
		self.assertEqual(response.data["id"], self.vehicle_active.id)

	def test_only_active_categories(self):
		response = self.client_api.get("/api/v1/vehicle-categories/")
		self.assertEqual(response.status_code, status.HTTP_200_OK)
		category_ids = {item["id"] for item in response.data}
		self.assertIn(self.category_active.id, category_ids)
		self.assertNotIn(self.category_inactive.id, category_ids)

	def test_only_active_parkings(self):
		response = self.client_api.get("/api/v1/parkings/")
		self.assertEqual(response.status_code, status.HTTP_200_OK)
		parking_ids = {item["id"] for item in response.data}
		self.assertIn(self.parking_active.id, parking_ids)
		self.assertNotIn(self.parking_inactive.id, parking_ids)

	def test_public_payload_hides_confidential_fields(self):
		response = self.client_api.get(f"/api/v1/vehicles/{self.vehicle_active.id}/")
		self.assertEqual(response.status_code, status.HTTP_200_OK)
		for field in ["mileage", "registration_number", "created_at", "updated_at"]:
			self.assertNotIn(field, response.data)

	def test_public_vehicle_detail_includes_extended_vehicle_fields(self):
		response = self.client_api.get(f"/api/v1/vehicles/{self.vehicle_active.id}/")
		self.assertEqual(response.status_code, status.HTTP_200_OK)
		self.assertEqual(response.data["power_hp"], 120)
		self.assertEqual(response.data["consumption"], "5.80")
		self.assertEqual(response.data["trunk_volume"], 320)
		self.assertEqual(response.data["euro_standard"], "Euro 6")
		self.assertEqual(response.data["included_km_per_day"], 1000)
		self.assertEqual(response.data["extra_km_price"], "0.20")
		self.assertEqual(response.data["minimum_age"], 21)
		self.assertEqual(response.data["required_license"], "Permis B")
		self.assertIn("equipment", response.data)
		equipment_codes = {item["code"] for item in response.data["equipment"]}
		self.assertTrue(
			{
				"climatisation",
				"gps",
				"bluetooth",
				"radar",
				"regulateur",
				"isofix",
				"usb",
			}.issubset(equipment_codes)
		)

	def test_conditions_are_exposed_in_vehicle_detail_only(self):
		detail_response = self.client_api.get(f"/api/v1/vehicles/{self.vehicle_active.id}/")
		self.assertEqual(detail_response.status_code, status.HTTP_200_OK)
		self.assertIn("conditions", detail_response.data)

		conditions = detail_response.data["conditions"]
		self.assertEqual(conditions["included_km_per_day"], 1000)
		self.assertEqual(str(conditions["extra_km_price"]), "0.20")
		self.assertEqual(str(conditions["minimum_deposit"]), "500.00")
		self.assertEqual(conditions["minimum_age"], 21)
		self.assertEqual(conditions["required_license"], "Permis B")
		self.assertEqual(
			conditions["reservation_profile_validation"]["required_documents"],
			["CARTE_IDENTITE", "PERMIS_CONDUIRE"],
		)
		self.assertTrue(conditions["fuel_tracking"]["managed_in_inspections"])
		self.assertEqual(conditions["fuel_tracking"]["field"], "energy_level_percent")
		self.assertTrue(conditions["late_policy"]["managed_in_departure_inspection_window"])
		self.assertEqual(conditions["late_policy"]["early_tolerance_minutes"], 30)
		self.assertEqual(conditions["late_policy"]["late_tolerance_minutes"], 120)
		self.assertIn("CONFIRMEE", conditions["cancellation_policy"]["allowed_statuses"])
		self.assertTrue(conditions["cancellation_policy"]["confirmed_requires_future_start"])
		self.assertTrue(conditions["inspection_policy"]["departure_required"])
		self.assertTrue(conditions["inspection_policy"]["return_required"])
		self.assertEqual(conditions["inspection_policy"]["mandatory_photo_count"], 6)

		list_response = self.client_api.get("/api/v1/vehicles/")
		self.assertEqual(list_response.status_code, status.HTTP_200_OK)
		self.assertTrue(list_response.data["results"])
		self.assertNotIn("conditions", list_response.data["results"][0])

	def test_exact_location_hidden_when_vehicle_loue(self):
		response = self.client_api.get(f"/api/v1/vehicles/{self.vehicle_loue.id}/")
		self.assertEqual(response.status_code, status.HTTP_200_OK)
		self.assertIsNone(response.data["parking_name"])
		self.assertIsNone(response.data["parking_address"])
		self.assertIsNone(response.data["parking_space_number"])


class VehicleManagementTests(VehicleTestDataMixin, TestCase):
	def setUp(self):
		self.client_api = APIClient()
		self.client_profile, _ = ClientProfile.objects.get_or_create(
			user=self.client_user,
			defaults={"profile_status": ClientProfile.ProfileStatus.VALIDE},
		)

	def _create_future_reservation(self, status_value):
		start_at = timezone.now() + timedelta(days=2)
		return Reservation.objects.create(
			client=self.client_profile,
			vehicle=self.vehicle_active,
			start_at=start_at,
			end_at=start_at + timedelta(days=2),
			status=status_value,
			rental_amount="100.00",
			deposit_amount="200.00",
			confirmed_at=timezone.now() if status_value in Reservation.CONFIRMED_STATUSES else None,
			cancelled_at=timezone.now() if status_value == Reservation.Status.ANNULEE else None,
			cancellation_reason="Annulee" if status_value == Reservation.Status.ANNULEE else "",
		)

	def _payload(self, **kwargs):
		base = {
			"brand": self.brand_active.id,
			"category": self.category_active.id,
			"parking_space": kwargs.pop("parking_space", self.space_a3.id),
			"registration_number": kwargs.pop("registration_number", "ZZ-999-ZZ"),
			"model_name": kwargs.pop("model_name", "C-HR"),
			"year": kwargs.pop("year", 2024),
			"color": kwargs.pop("color", "Black"),
			"fuel_type": kwargs.pop("fuel_type", "Hybrid"),
			"transmission": kwargs.pop("transmission", "Auto"),
			"seats": kwargs.pop("seats", 5),
			"doors": kwargs.pop("doors", 5),
			"mileage": kwargs.pop("mileage", 100),
			"initial_energy_level_percent": kwargs.pop("initial_energy_level_percent", 80),
			"initial_damages": kwargs.pop("initial_damages", "[]"),
			"reference_front_left": kwargs.pop("reference_front_left", _create_test_image_file("front-left.jpg")),
			"reference_front_right": kwargs.pop("reference_front_right", _create_test_image_file("front-right.jpg")),
			"reference_rear_left": kwargs.pop("reference_rear_left", _create_test_image_file("rear-left.jpg")),
			"reference_rear_right": kwargs.pop("reference_rear_right", _create_test_image_file("rear-right.jpg")),
			"reference_dashboard": kwargs.pop("reference_dashboard", _create_test_image_file("dashboard.jpg")),
			"reference_front_seats": kwargs.pop("reference_front_seats", _create_test_image_file("front-seats.jpg")),
			"reference_rear_seats": kwargs.pop("reference_rear_seats", _create_test_image_file("rear-seats.jpg")),
			"reference_trunk": kwargs.pop("reference_trunk", _create_test_image_file("trunk.jpg")),
			"description": kwargs.pop("description", "New vehicle"),
			"status": kwargs.pop("status", Vehicle.Status.DISPONIBLE),
			"is_active": kwargs.pop("is_active", True),
		}
		base.update(kwargs)
		return base

	def test_manager_can_create_vehicle(self):
		space = ParkingSpace.objects.create(parking=self.parking_active, number="A5", is_active=True)
		self.client_api.force_authenticate(self.manager_user)
		response = self.client_api.post(
			"/api/v1/management/vehicles/",
			self._payload(parking_space=space.id, registration_number="MM-555-MM"),
			format="multipart",
		)
		self.assertEqual(response.status_code, status.HTTP_201_CREATED)
		vehicle = Vehicle.objects.get(registration_number="MM-555-MM")
		reference = Inspection.objects.get(vehicle=vehicle, inspection_type=Inspection.Type.REFERENCE)
		self.assertIsNone(reference.reservation_id)
		self.assertEqual(reference.mileage, vehicle.mileage)
		self.assertEqual(reference.energy_level_percent, 80)
		self.assertEqual(reference.status, Inspection.Status.TERMINE)
		self.assertEqual(reference.photos.count(), 8)

	def test_create_requires_all_reference_photos(self):
		space = ParkingSpace.objects.create(parking=self.parking_active, number="A5-PHOTOS", is_active=True)
		self.client_api.force_authenticate(self.manager_user)
		payload = self._payload(parking_space=space.id, registration_number="PHOTOS-001")
		payload.pop("reference_trunk")

		response = self.client_api.post("/api/v1/management/vehicles/", payload, format="multipart")

		self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
		self.assertIn("reference_trunk", response.data)
		self.assertFalse(Vehicle.objects.filter(registration_number="PHOTOS-001").exists())

	def test_create_requires_initial_metrics(self):
		self.client_api.force_authenticate(self.manager_user)
		for index, field_name in enumerate(("mileage", "initial_energy_level_percent"), start=1):
			with self.subTest(field_name=field_name):
				space = ParkingSpace.objects.create(
					parking=self.parking_active,
					number=f"A5-METRIC-{index}",
					is_active=True,
				)
				registration = f"METRIC-{index:03d}"
				payload = self._payload(parking_space=space.id, registration_number=registration)
				payload.pop(field_name)

				response = self.client_api.post("/api/v1/management/vehicles/", payload, format="multipart")

				self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
				self.assertIn(field_name, response.data)
				self.assertFalse(Vehicle.objects.filter(registration_number=registration).exists())

	def test_create_reference_with_existing_damage_and_evidence(self):
		space = ParkingSpace.objects.create(parking=self.parking_active, number="A5-DAMAGE", is_active=True)
		self.client_api.force_authenticate(self.manager_user)
		payload = self._payload(
			parking_space=space.id,
			registration_number="DAMAGE-001",
			initial_damages='[{"description":"Rayure portiere","severity":"ACCEPTABLE","photo_index":0}]',
			initial_damage_photos=[_create_test_image_file("damage.jpg")],
		)

		response = self.client_api.post("/api/v1/management/vehicles/", payload, format="multipart")

		self.assertEqual(response.status_code, status.HTTP_201_CREATED)
		vehicle = Vehicle.objects.get(registration_number="DAMAGE-001")
		damage = Damage.objects.get(vehicle=vehicle)
		vehicle.refresh_from_db()
		self.assertFalse(damage.is_new)
		self.assertEqual(damage.status, Damage.Status.CONFIRME)
		self.assertEqual(damage.evidence_photos.count(), 1)
		self.assertEqual(damage.evidence_photos.first().photo_type, InspectionPhoto.PhotoType.DOMMAGE)
		self.assertTrue(vehicle.needs_supervision)
		self.assertFalse(vehicle.has_urgent_checkin_anomaly)
		self.assertEqual(vehicle.status, Vehicle.Status.DISPONIBLE)

	def test_create_reference_rejects_legacy_damage_severity(self):
		space = ParkingSpace.objects.create(parking=self.parking_active, number="A5-LEGACY", is_active=True)
		self.client_api.force_authenticate(self.manager_user)
		payload = self._payload(
			parking_space=space.id,
			registration_number="LEGACY-001",
			initial_damages='[{"description":"Ancienne gravite","severity":"MINEUR"}]',
		)

		response = self.client_api.post("/api/v1/management/vehicles/", payload, format="multipart")

		self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
		self.assertIn("initial_damages", response.data)
		self.assertFalse(Vehicle.objects.filter(registration_number="LEGACY-001").exists())

	def test_create_reference_rejects_multiple_initial_damages(self):
		space = ParkingSpace.objects.create(parking=self.parking_active, number="A5-MULTI", is_active=True)
		self.client_api.force_authenticate(self.manager_user)
		payload = self._payload(
			parking_space=space.id,
			registration_number="MULTI-001",
			initial_damages=(
				'[{"description":"Rayure","severity":"ACCEPTABLE"},'
				'{"description":"Freinage","severity":"GRAVE"}]'
			),
		)

		response = self.client_api.post("/api/v1/management/vehicles/", payload, format="multipart")

		self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
		self.assertIn("initial_damages", response.data)
		self.assertFalse(Vehicle.objects.filter(registration_number="MULTI-001").exists())

	def test_create_reference_with_grave_damage_marks_vehicle_urgent(self):
		space = ParkingSpace.objects.create(parking=self.parking_active, number="A5-GRAVE", is_active=True)
		self.client_api.force_authenticate(self.manager_user)
		payload = self._payload(
			parking_space=space.id,
			registration_number="GRAVE-001",
			initial_damages='[{"description":"Freinage dangereux","severity":"GRAVE"}]',
		)

		response = self.client_api.post("/api/v1/management/vehicles/", payload, format="multipart")

		self.assertEqual(response.status_code, status.HTTP_201_CREATED)
		vehicle = Vehicle.objects.get(registration_number="GRAVE-001")
		self.assertFalse(vehicle.needs_supervision)
		self.assertTrue(vehicle.has_urgent_checkin_anomaly)
		self.assertEqual(vehicle.status, Vehicle.Status.A_CONTROLER)

	def test_create_forces_available_status(self):
		space = ParkingSpace.objects.create(parking=self.parking_active, number="A5-STATUS", is_active=True)
		self.client_api.force_authenticate(self.manager_user)

		response = self.client_api.post(
			"/api/v1/management/vehicles/",
			self._payload(
				parking_space=space.id,
				registration_number="STATUS-001",
				status=Vehicle.Status.MAINTENANCE,
			),
			format="multipart",
		)

		self.assertEqual(response.status_code, status.HTTP_201_CREATED)
		vehicle = Vehicle.objects.get(registration_number="STATUS-001")
		self.assertEqual(vehicle.status, Vehicle.Status.DISPONIBLE)

	def test_create_requires_parking_space(self):
		self.client_api.force_authenticate(self.manager_user)
		payload = self._payload(registration_number="NOPARK-001")
		payload.pop("parking_space")

		response = self.client_api.post("/api/v1/management/vehicles/", payload, format="multipart")

		self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
		self.assertIn("parking_space", response.data)

	def test_create_rejects_negative_mileage(self):
		space = ParkingSpace.objects.create(parking=self.parking_active, number="A5-MILEAGE", is_active=True)
		self.client_api.force_authenticate(self.manager_user)

		response = self.client_api.post(
			"/api/v1/management/vehicles/",
			self._payload(parking_space=space.id, registration_number="MILEAGE-001", mileage=-1),
			format="multipart",
		)

		self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
		self.assertIn("mileage", response.data)

	def test_manager_list_exposes_registration_and_assigned_parking(self):
		self.client_api.force_authenticate(self.manager_user)

		response = self.client_api.get("/api/v1/management/vehicles/")

		self.assertEqual(response.status_code, status.HTTP_200_OK)
		item = next(row for row in response.data["results"] if row["id"] == self.vehicle_active.id)
		self.assertEqual(item["registration_number"], self.vehicle_active.registration_number)
		self.assertEqual(item["parking_name"], self.parking_active.name)
		self.assertEqual(item["parking_space_number"], self.space_a1.number)

	def test_manager_list_exposes_supervision_and_urgent_checkin_flags(self):
		self.assertFalse(self.vehicle_active.needs_supervision)
		self.assertFalse(self.vehicle_active.has_urgent_checkin_anomaly)

		self.vehicle_active.needs_supervision = True
		self.vehicle_active.has_urgent_checkin_anomaly = True
		self.vehicle_active.save(update_fields=["needs_supervision", "has_urgent_checkin_anomaly", "updated_at"])

		self.client_api.force_authenticate(self.manager_user)
		response = self.client_api.get("/api/v1/management/vehicles/")

		self.assertEqual(response.status_code, status.HTTP_200_OK)
		item = next(row for row in response.data["results"] if row["id"] == self.vehicle_active.id)
		self.assertTrue(item["needs_supervision"])
		self.assertTrue(item["has_urgent_checkin_anomaly"])

	def test_admin_can_create_vehicle(self):
		space = ParkingSpace.objects.create(parking=self.parking_active, number="A6", is_active=True)
		self.client_api.force_authenticate(self.admin_user)
		response = self.client_api.post(
			"/api/v1/management/vehicles/",
			self._payload(parking_space=space.id, registration_number="NN-666-NN"),
			format="multipart",
		)
		self.assertEqual(response.status_code, status.HTTP_201_CREATED)

	def test_client_cannot_create_vehicle(self):
		space = ParkingSpace.objects.create(parking=self.parking_active, number="A7", is_active=True)
		self.client_api.force_authenticate(self.client_user)
		response = self.client_api.post(
			"/api/v1/management/vehicles/",
			self._payload(parking_space=space.id, registration_number="CC-777-CC"),
			format="multipart",
		)
		self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

	def test_mechanic_cannot_create_vehicle(self):
		space = ParkingSpace.objects.create(parking=self.parking_active, number="A8", is_active=True)
		self.client_api.force_authenticate(self.mechanic_user)
		response = self.client_api.post(
			"/api/v1/management/vehicles/",
			self._payload(parking_space=space.id, registration_number="MC-888-MC"),
			format="multipart",
		)
		self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

	def test_create_fails_for_occupied_parking_space(self):
		self.client_api.force_authenticate(self.manager_user)
		response = self.client_api.post(
			"/api/v1/management/vehicles/",
			self._payload(parking_space=self.space_a1.id, registration_number="OO-111-OO"),
			format="multipart",
		)
		self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
		self.assertIn("parking_space", response.data)

	def test_create_fails_for_duplicated_registration(self):
		space = ParkingSpace.objects.create(parking=self.parking_active, number="A9", is_active=True)
		self.client_api.force_authenticate(self.manager_user)
		response = self.client_api.post(
			"/api/v1/management/vehicles/",
			self._payload(parking_space=space.id, registration_number=self.vehicle_active.registration_number),
			format="multipart",
		)
		self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
		self.assertIn("registration_number", response.data)

	def test_partial_update_vehicle(self):
		self.client_api.force_authenticate(self.manager_user)
		url = f"/api/v1/management/vehicles/{self.vehicle_active.id}/"
		response = self.client_api.patch(url, {"color": "Green"}, format="json")
		self.assertEqual(response.status_code, status.HTTP_200_OK)
		self.vehicle_active.refresh_from_db()
		self.assertEqual(self.vehicle_active.color, "Green")

	def test_partial_update_vehicle_category_daily_rate(self):
		self.client_api.force_authenticate(self.manager_user)
		url = f"/api/v1/management/vehicles/{self.vehicle_active.id}/"
		response = self.client_api.patch(url, {"category_daily_rate": "91.00"}, format="json")
		self.assertEqual(response.status_code, status.HTTP_200_OK)
		self.category_active.refresh_from_db()
		self.assertEqual(self.category_active.daily_rate, Decimal("91.00"))
		self.assertEqual(response.data["category_daily_rate"], "91.00")

	def test_withdrawal_rejects_vehicle_marked_rented(self):
		self.vehicle_active.status = Vehicle.Status.LOUE
		self.vehicle_active.save(update_fields=["status"])
		self.client_api.force_authenticate(self.manager_user)
		url = f"/api/v1/management/vehicles/{self.vehicle_active.id}/"

		response = self.client_api.patch(url, {"is_active": False}, format="json")

		self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
		self.assertEqual(response.data["code"], "VEHICLE_RENTAL_IN_PROGRESS")
		self.vehicle_active.refresh_from_db()
		self.assertTrue(self.vehicle_active.is_active)

	def test_withdrawal_rejects_active_reservation_outside_planned_hours(self):
		reservation = self._create_future_reservation(Reservation.Status.EN_COURS)
		self.client_api.force_authenticate(self.manager_user)
		url = f"/api/v1/management/vehicles/{self.vehicle_active.id}/"
		now = timezone.now()
		for offset in (timedelta(minutes=10), timedelta(hours=-3)):
			with self.subTest(offset=offset):
				start_at = now + offset
				Reservation.objects.filter(pk=reservation.pk).update(
					start_at=start_at, end_at=start_at + timedelta(hours=1),
				)
				response = self.client_api.patch(url, {"is_active": False}, format="json")
				self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
				self.assertEqual(response.data["code"], "VEHICLE_RENTAL_IN_PROGRESS")
		self.vehicle_active.refresh_from_db()
		reservation.refresh_from_db()
		self.assertTrue(self.vehicle_active.is_active)
		self.assertEqual(reservation.status, Reservation.Status.EN_COURS)

	def test_withdrawal_flags_future_confirmed_reservation_and_notifies_manager(self):
		reservation = self._create_future_reservation(Reservation.Status.CONFIRMEE)
		self.client_api.force_authenticate(self.manager_user)
		url = f"/api/v1/management/vehicles/{self.vehicle_active.id}/"

		with self.captureOnCommitCallbacks(execute=True):
			response = self.client_api.patch(url, {"is_active": False}, format="json")

		self.assertEqual(response.status_code, status.HTTP_200_OK)
		self.vehicle_active.refresh_from_db()
		reservation.refresh_from_db()
		self.assertFalse(self.vehicle_active.is_active)
		self.assertEqual(reservation.status, Reservation.Status.REAFFECTATION_REQUIRED)
		self.assertTrue(Notification.objects.filter(
			notification_type=Notification.NotificationType.RESERVATION_REASSIGNMENT_REQUIRED,
			related_object_id=reservation.id,
			user=self.manager_user,
		).exists())
		self.assertEqual(
			self.client_api.patch(url, {"is_active": True}, format="json").status_code,
			status.HTTP_200_OK,
		)
		self.vehicle_active.refresh_from_db()
		self.assertTrue(self.vehicle_active.is_active)

	def test_status_update_success(self):
		self.client_api.force_authenticate(self.manager_user)
		url = f"/api/v1/management/vehicles/{self.vehicle_active.id}/status/"
		response = self.client_api.patch(url, {"status": Vehicle.Status.RESERVE}, format="json")
		self.assertEqual(response.status_code, status.HTTP_200_OK)
		self.vehicle_active.refresh_from_db()
		self.assertEqual(self.vehicle_active.status, Vehicle.Status.RESERVE)

	def test_maintenance_flags_future_confirmed_reservation_for_reassignment(self):
		reservation = self._create_future_reservation(Reservation.Status.CONFIRMEE)
		self.client_api.force_authenticate(self.manager_user)

		with self.captureOnCommitCallbacks(execute=True):
			response = self.client_api.patch(
				f"/api/v1/management/vehicles/{self.vehicle_active.id}/status/",
				{"status": Vehicle.Status.MAINTENANCE},
				format="json",
			)

		self.assertEqual(response.status_code, status.HTTP_200_OK)
		reservation.refresh_from_db()
		self.assertEqual(reservation.status, Reservation.Status.REAFFECTATION_REQUIRED)
		self.assertTrue(Notification.objects.filter(
			notification_type=Notification.NotificationType.RESERVATION_REASSIGNMENT_REQUIRED,
			related_object_type="reservation",
			related_object_id=reservation.id,
			user=self.manager_user,
		).exists())

	def test_unavailable_flags_future_confirmed_reservation_for_reassignment(self):
		reservation = self._create_future_reservation(Reservation.Status.CONFIRMEE)
		self.client_api.force_authenticate(self.manager_user)

		response = self.client_api.patch(
			f"/api/v1/management/vehicles/{self.vehicle_active.id}/status/",
			{"status": Vehicle.Status.INDISPONIBLE},
			format="json",
		)

		self.assertEqual(response.status_code, status.HTTP_200_OK)
		reservation.refresh_from_db()
		self.assertEqual(reservation.status, Reservation.Status.REAFFECTATION_REQUIRED)

	def test_unavailable_vehicle_does_not_change_cancelled_reservation(self):
		reservation = self._create_future_reservation(Reservation.Status.ANNULEE)
		self.client_api.force_authenticate(self.manager_user)

		response = self.client_api.patch(
			f"/api/v1/management/vehicles/{self.vehicle_active.id}/status/",
			{"status": Vehicle.Status.INDISPONIBLE},
			format="json",
		)

		self.assertEqual(response.status_code, status.HTTP_200_OK)
		reservation.refresh_from_db()
		self.assertEqual(reservation.status, Reservation.Status.ANNULEE)

	def test_unavailable_vehicle_does_not_change_completed_reservation(self):
		reservation = self._create_future_reservation(Reservation.Status.TERMINEE)
		self.client_api.force_authenticate(self.manager_user)

		response = self.client_api.patch(
			f"/api/v1/management/vehicles/{self.vehicle_active.id}/status/",
			{"status": Vehicle.Status.INDISPONIBLE},
			format="json",
		)

		self.assertEqual(response.status_code, status.HTTP_200_OK)
		reservation.refresh_from_db()
		self.assertEqual(reservation.status, Reservation.Status.TERMINEE)

	def test_status_update_maintenance_to_available_after_completed_mechanical_intervention(self):
		self.vehicle_active.status = Vehicle.Status.MAINTENANCE
		self.vehicle_active.save(update_fields=["status", "updated_at"])
		Intervention.objects.create(
			reference="INT-TEST-MECA-DONE",
			vehicle=self.vehicle_active,
			intervention_type=Intervention.Type.MECANIQUE,
			status=Intervention.Status.TERMINEE,
			assigned_to=self.mechanic_user,
			created_by=self.manager_user,
			started_at=timezone.now(),
			completed_at=timezone.now(),
		)
		self.client_api.force_authenticate(self.manager_user)
		url = f"/api/v1/management/vehicles/{self.vehicle_active.id}/status/"

		response = self.client_api.patch(url, {"status": Vehicle.Status.DISPONIBLE}, format="json")

		self.assertEqual(response.status_code, status.HTTP_200_OK)
		self.vehicle_active.refresh_from_db()
		self.assertEqual(self.vehicle_active.status, Vehicle.Status.DISPONIBLE)

	def test_status_update_rejects_invalid_status(self):
		self.client_api.force_authenticate(self.manager_user)
		url = f"/api/v1/management/vehicles/{self.vehicle_active.id}/status/"
		response = self.client_api.patch(url, {"status": "INVALID"}, format="json")
		self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
		self.assertIn("status", response.data)

	def test_status_update_rejects_incoherent_transition(self):
		self.client_api.force_authenticate(self.manager_user)
		url = f"/api/v1/management/vehicles/{self.vehicle_loue.id}/status/"
		response = self.client_api.patch(url, {"status": Vehicle.Status.DISPONIBLE}, format="json")
		self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
		self.assertIn("status", response.data)


@override_settings(USE_TZ=True, TIME_ZONE="Europe/Brussels")
class AvailabilityServiceTests(TestCase):
	def test_validate_period_rejects_missing_start(self):
		start = None
		end = timezone.now() + timedelta(hours=2)

		with self.assertRaises(AvailabilityValidationError) as context:
			validate_availability_period(start=start, end=end)

		self.assertEqual(context.exception.code, "START_REQUIRED")

	def test_validate_period_rejects_missing_end(self):
		start = timezone.now() + timedelta(hours=1)

		with self.assertRaises(AvailabilityValidationError) as context:
			validate_availability_period(start=start, end=None)

		self.assertEqual(context.exception.code, "END_REQUIRED")

	def test_validate_period_rejects_invalid_start(self):
		end = timezone.now() + timedelta(hours=2)

		with self.assertRaises(AvailabilityValidationError) as context:
			validate_availability_period(start="2026-01-01", end=end)

		self.assertEqual(context.exception.code, "INVALID_START")

	def test_validate_period_rejects_invalid_end(self):
		start = timezone.now() + timedelta(hours=1)

		with self.assertRaises(AvailabilityValidationError) as context:
			validate_availability_period(start=start, end="2026-01-01")

		self.assertEqual(context.exception.code, "INVALID_END")

	def test_validate_period_rejects_end_equal_start(self):
		start = timezone.now() + timedelta(hours=1)

		with self.assertRaises(AvailabilityValidationError) as context:
			validate_availability_period(start=start, end=start)

		self.assertEqual(context.exception.code, "END_BEFORE_START")

	def test_validate_period_rejects_end_before_start(self):
		start = timezone.now() + timedelta(hours=2)
		end = start - timedelta(minutes=15)

		with self.assertRaises(AvailabilityValidationError) as context:
			validate_availability_period(start=start, end=end)

		self.assertEqual(context.exception.code, "END_BEFORE_START")

	def test_validate_period_rejects_start_in_past(self):
		start = timezone.now() - timedelta(minutes=1)
		end = timezone.now() + timedelta(hours=1)

		with self.assertRaises(AvailabilityValidationError) as context:
			validate_availability_period(start=start, end=end)

		self.assertEqual(context.exception.code, "START_IN_PAST")

	def test_validate_period_rejects_negative_minimum_hours(self):
		start = timezone.now() + timedelta(hours=1)
		end = start + timedelta(hours=2)

		with self.assertRaises(AvailabilityValidationError) as context:
			validate_availability_period(start=start, end=end, minimum_hours=-1)

		self.assertEqual(context.exception.code, "INVALID_MINIMUM_HOURS")

	def test_validate_period_rejects_too_short_duration(self):
		start = timezone.now() + timedelta(hours=1)
		end = start + timedelta(minutes=30)

		with self.assertRaises(AvailabilityValidationError) as context:
			validate_availability_period(start=start, end=end, minimum_hours=1)

		self.assertEqual(context.exception.code, "DURATION_TOO_SHORT")

	def test_validate_period_returns_normalized_period_for_valid_data(self):
		start = timezone.now() + timedelta(hours=1)
		end = start + timedelta(hours=2, minutes=30)

		result = validate_availability_period(start=start, end=end, minimum_hours=2)

		self.assertEqual(result["start"], start)
		self.assertEqual(result["end"], end)
		self.assertEqual(result["duration_hours"], 2.5)

	def test_calculate_duration_hours_returns_exact_fractional_hours(self):
		start = timezone.now() + timedelta(hours=1)
		end = start + timedelta(hours=1, minutes=15)

		duration = calculate_duration_hours(start, end)

		self.assertEqual(duration, 1.25)

	def test_validate_period_normalizes_naive_datetimes_when_timezone_support_is_enabled(self):
		start = datetime(2030, 1, 1, 10, 0, 0)
		end = datetime(2030, 1, 1, 12, 30, 0)

		result = validate_availability_period(start=start, end=end, minimum_hours=2)

		self.assertTrue(timezone.is_aware(result["start"]))
		self.assertTrue(timezone.is_aware(result["end"]))
		self.assertEqual(result["duration_hours"], 2.5)

	def test_validate_period_accepts_timezone_aware_datetimes(self):
		brussels = ZoneInfo("Europe/Brussels")
		start = datetime.now(brussels) + timedelta(hours=1)
		end = start + timedelta(hours=3)

		result = validate_availability_period(start=start, end=end, minimum_hours=2)

		self.assertEqual(result["start"], start)
		self.assertEqual(result["end"], end)
		self.assertEqual(result["duration_hours"], 3.0)


def _evaluate_lookup(key, value, reservation):
	if key == "status__in":
		return reservation.get("status") in value
	if key == "status":
		return reservation.get("status") == value
	if key == "start_at__lt":
		return reservation.get("start") < value
	if key == "end_at__gt":
		return reservation.get("end") > value
	if key == "created_at__gte":
		created_at = reservation.get("created_at")
		return created_at is not None and created_at >= value
	if key == "vehicle_id":
		return reservation.get("vehicle_id") == value
	raise NotImplementedError(f"Unsupported fake queryset lookup: {key}")


def _evaluate_q(q, reservation):
	results = []
	for child in q.children:
		if isinstance(child, Q):
			results.append(_evaluate_q(child, reservation))
		else:
			key, value = child
			results.append(_evaluate_lookup(key, value, reservation))

	result = all(results) if q.connector == "AND" else any(results)
	if not results:
		result = q.connector == "AND"
	return not result if q.negated else result


class _FakeReservationQuerySet:
	def __init__(self, reservations):
		self._reservations = list(reservations)

	def filter(self, *args, **kwargs):
		filtered = []
		for reservation in self._reservations:
			if not all(_evaluate_q(q, reservation) for q in args):
				continue
			if "vehicle_id" in kwargs and reservation.get("vehicle_id") != kwargs["vehicle_id"]:
				continue
			if "status__in" in kwargs and reservation.get("status") not in kwargs["status__in"]:
				continue
			if "start_at__lt" in kwargs and not (reservation.get("start") < kwargs["start_at__lt"]):
				continue
			if "end_at__gt" in kwargs and not (reservation.get("end") > kwargs["end_at__gt"]):
				continue
			filtered.append(reservation)
		return _FakeReservationQuerySet(filtered)

	def exists(self):
		return bool(self._reservations)


@override_settings(USE_TZ=True, TIME_ZONE="Europe/Brussels")
class AvailabilityOverlapAndStatusTests(VehicleTestDataMixin, TestCase):
	def _period(self):
		start = timezone.now() + timedelta(days=1)
		end = start + timedelta(hours=4)
		return start, end

	def _reservation(self, *, start, end, status="CONFIRMEE", vehicle=None):
		return {
			"vehicle_id": (vehicle or self.vehicle_active).id,
			"start": start,
			"end": end,
			"start_at": start,
			"end_at": end,
			"status": status,
		}

	def _is_available(self, reservations, *, start=None, end=None):
		if start is None or end is None:
			start, end = self._period()
		reservation_queryset = _FakeReservationQuerySet(reservations)
		return is_vehicle_available(
			vehicle=self.vehicle_active,
			start=start,
			end=end,
			reservation_queryset=reservation_queryset,
		)

	def test_overlap_total_blocks_vehicle(self):
		start, end = self._period()
		reservations = [
			self._reservation(
				start=start + timedelta(minutes=30),
				end=end - timedelta(minutes=30),
			)
		]

		self.assertFalse(self._is_available(reservations))

	def test_overlap_at_beginning_blocks_vehicle(self):
		start, _ = self._period()
		reservations = [
			self._reservation(
				start=start - timedelta(hours=2),
				end=start + timedelta(minutes=30),
			)
		]

		self.assertFalse(self._is_available(reservations))

	def test_overlap_at_end_blocks_vehicle(self):
		_, end = self._period()
		reservations = [
			self._reservation(
				start=end - timedelta(minutes=30),
				end=end + timedelta(hours=2),
			)
		]

		self.assertFalse(self._is_available(reservations))

	def test_encompassing_reservation_blocks_vehicle(self):
		start, end = self._period()
		reservations = [
			self._reservation(
				start=start - timedelta(hours=2),
				end=end + timedelta(hours=2),
			)
		]

		self.assertFalse(self._is_available(reservations))

	def test_left_edge_touching_does_not_overlap(self):
		start, _ = self._period()
		reservations = [
			self._reservation(
				start=start - timedelta(hours=2),
				end=start,
			)
		]

		self.assertTrue(self._is_available(reservations))

	def test_right_edge_touching_does_not_overlap(self):
		start, end = self._period()
		reservations = [
			self._reservation(
				start=end,
				end=end + timedelta(hours=2),
			)
		]

		self.assertTrue(self._is_available(reservations, start=start, end=end))

	def test_blocking_reservation_statuses_block_availability(self):
		start, end = self._period()
		for status_value in get_blocking_reservation_statuses():
			with self.subTest(status=status_value):
				reservation_queryset = _FakeReservationQuerySet(
					[
						self._reservation(
							start=start + timedelta(minutes=10),
							end=end - timedelta(minutes=10),
							status=status_value,
						)
					]
				)

				available = is_vehicle_available(
					vehicle=self.vehicle_active,
					start=start,
					end=end,
					reservation_queryset=reservation_queryset,
				)

				self.assertFalse(available)

	def test_en_attente_caution_does_not_block_availability(self):
		start, end = self._period()
		reservation_queryset = _FakeReservationQuerySet(
			[
				self._reservation(
					start=start + timedelta(minutes=10),
					end=end - timedelta(minutes=10),
					status=Reservation.Status.EN_ATTENTE_CAUTION,
				)
			]
		)

		available = is_vehicle_available(
			vehicle=self.vehicle_active,
			start=start,
			end=end,
			reservation_queryset=reservation_queryset,
		)

		self.assertTrue(available)

	def test_non_blocking_reservation_statuses_do_not_block_availability(self):
		non_blocking_statuses = ["BROUILLON", "ANNULEE", "TERMINEE", "PAIEMENT_ECHOUE"]
		start, end = self._period()
		for status_value in non_blocking_statuses:
			with self.subTest(status=status_value):
				reservation_queryset = _FakeReservationQuerySet(
					[
						self._reservation(
							start=start + timedelta(minutes=10),
							end=end - timedelta(minutes=10),
							status=status_value,
						)
					]
				)

				available = is_vehicle_available(
					vehicle=self.vehicle_active,
					start=start,
					end=end,
					reservation_queryset=reservation_queryset,
				)

				self.assertTrue(available)

	def test_only_disponible_vehicle_status_is_bookable(self):
		non_bookable_statuses = [
			Vehicle.Status.RESERVE,
			Vehicle.Status.LOUE,
			Vehicle.Status.A_CONTROLER,
			Vehicle.Status.MAINTENANCE,
			Vehicle.Status.NETTOYAGE,
			Vehicle.Status.ACCIDENTE,
			Vehicle.Status.INDISPONIBLE,
		]
		start, end = self._period()
		reservation_queryset = _FakeReservationQuerySet([])

		available = is_vehicle_available(
			vehicle=self.vehicle_active,
			start=start,
			end=end,
			reservation_queryset=reservation_queryset,
		)
		self.assertTrue(available)

		for index, status_value in enumerate(non_bookable_statuses, start=1):
			with self.subTest(status=status_value):
				space = ParkingSpace.objects.create(
					parking=self.parking_active,
					number=f"S-{index}",
					is_active=True,
				)
				vehicle = Vehicle.objects.create(
					brand=self.brand_active,
					category=self.category_active,
					parking_space=space,
					registration_number=f"ST-{index:03d}-TS",
					model_name=f"Status {index}",
					year=2024,
					color="Black",
					energy_type="Hybrid",
					transmission="Auto",
					seats=5,
					doors=5,
					mileage=100,
					status=status_value,
					is_active=True,
				)

				is_available = is_vehicle_available(
					vehicle=vehicle,
					start=start,
					end=end,
					reservation_queryset=reservation_queryset,
				)

				self.assertFalse(is_available)


@override_settings(USE_TZ=True, TIME_ZONE="Europe/Brussels")
class VehicleAvailableEndpointTests(VehicleTestDataMixin, TestCase):
	@classmethod
	def setUpTestData(cls):
		super().setUpTestData()
		cls.category_min_48h = VehicleCategory.objects.create(
			name="SUV Min 48h",
			description="Categorie avec minimum 48h",
			daily_rate="79.99",
			hourly_rate="14.99",
			minimum_deposit="400.00",
			minimum_rental_hours=48,
			is_active=True,
		)
		cls.space_a4 = ParkingSpace.objects.create(parking=cls.parking_active, number="A4", is_active=True)
		cls.space_a5 = ParkingSpace.objects.create(parking=cls.parking_active, number="A5", is_active=True)
		cls.space_a6 = ParkingSpace.objects.create(parking=cls.parking_active, number="A6", is_active=True)
		cls.vehicle_min_48h = Vehicle.objects.create(
			brand=cls.brand_active,
			category=cls.category_min_48h,
			parking_space=cls.space_a4,
			registration_number="DD-444-DD",
			model_name="RAV4",
			year=2024,
			color="Green",
			energy_type="Hybrid",
			transmission="Auto",
			seats=5,
			doors=5,
			mileage=5000,
			status=Vehicle.Status.DISPONIBLE,
			description="Vehicule min 48h",
			is_active=True,
		)
		cls.vehicle_inactive_category = Vehicle.objects.create(
			brand=cls.brand_active,
			category=cls.category_inactive,
			parking_space=cls.space_a5,
			registration_number="EE-555-EE",
			model_name="Inactive Cat",
			year=2022,
			color="Silver",
			energy_type="Essence",
			transmission="Manual",
			seats=5,
			doors=5,
			mileage=18000,
			status=Vehicle.Status.DISPONIBLE,
			description="Categorie inactive",
			is_active=True,
		)
		cls.vehicle_reserved = Vehicle.objects.create(
			brand=cls.brand_active,
			category=cls.category_active,
			parking_space=cls.space_a6,
			registration_number="FF-666-FF",
			model_name="Reserved",
			year=2021,
			color="Red",
			energy_type="Diesel",
			transmission="Manual",
			seats=5,
			doors=5,
			mileage=22000,
			status=Vehicle.Status.RESERVE,
			description="Vehicule reserve",
			is_active=True,
		)

	def setUp(self):
		self.client_api = APIClient()

	def _tomorrow_at_ten(self):
		return timezone.make_aware(datetime.combine(timezone.localdate() + timedelta(days=1), time(10)))

	def _availability_params(self, *, start=None, end=None):
		start_dt = start or self._tomorrow_at_ten()
		end_dt = end or (start_dt + timedelta(days=1))
		return {
			"start": start_dt.isoformat(),
			"end": end_dt.isoformat(),
		}

	def _fake_get_available_vehicles(self, *, start, end, base_queryset=None, reservation_queryset=None):
		self.assertIsNotNone(base_queryset)
		return base_queryset.filter(status=Vehicle.Status.DISPONIBLE)

	@patch("vehicles.views.public.get_available_vehicles")
	def test_available_endpoint_is_public(self, mocked_get_available_vehicles):
		mocked_get_available_vehicles.side_effect = self._fake_get_available_vehicles

		response = self.client_api.get("/api/v1/vehicles/available/", self._availability_params())

		self.assertEqual(response.status_code, status.HTTP_200_OK)

	@patch("vehicles.views.public.get_available_vehicles")
	def test_available_endpoint_returns_paginated_response(self, mocked_get_available_vehicles):
		mocked_get_available_vehicles.side_effect = self._fake_get_available_vehicles

		response = self.client_api.get("/api/v1/vehicles/available/", self._availability_params())

		self.assertIn("count", response.data)
		self.assertIn("results", response.data)

	@patch("vehicles.views.public.get_available_vehicles")
	def test_available_endpoint_returns_only_expected_public_vehicles(self, mocked_get_available_vehicles):
		mocked_get_available_vehicles.side_effect = self._fake_get_available_vehicles
		response = self.client_api.get("/api/v1/vehicles/available/", self._availability_params())
		self.assertEqual(response.status_code, status.HTTP_200_OK)

		returned_ids = {item["id"] for item in response.data["results"]}
		self.assertIn(self.vehicle_active.id, returned_ids)
		self.assertIn(self.vehicle_min_48h.id, returned_ids)
		self.assertNotIn(self.vehicle_inactive.id, returned_ids)
		self.assertNotIn(self.vehicle_inactive_category.id, returned_ids)
		self.assertNotIn(self.vehicle_reserved.id, returned_ids)

	@patch("vehicles.views.public.get_available_vehicles")
	def test_available_endpoint_uses_daily_minimum_instead_of_legacy_category_hours(self, mocked_get_available_vehicles):
		mocked_get_available_vehicles.side_effect = self._fake_get_available_vehicles
		response = self.client_api.get(
			"/api/v1/vehicles/available/",
			self._availability_params(),
		)
		self.assertEqual(response.status_code, status.HTTP_200_OK)

		returned_ids = {item["id"] for item in response.data["results"]}
		self.assertIn(self.vehicle_active.id, returned_ids)
		self.assertIn(self.vehicle_min_48h.id, returned_ids)

	@patch("vehicles.views.public.get_available_vehicles")
	def test_available_endpoint_returns_400_for_missing_start(self, mocked_get_available_vehicles):
		response = self.client_api.get(
			"/api/v1/vehicles/available/",
			{"end": (timezone.now() + timedelta(days=1, hours=2)).isoformat()},
		)

		self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
		self.assertIn("start", response.data)
		mocked_get_available_vehicles.assert_not_called()

	@patch("vehicles.views.public.get_available_vehicles")
	def test_available_endpoint_returns_400_for_missing_end(self, mocked_get_available_vehicles):
		response = self.client_api.get(
			"/api/v1/vehicles/available/",
			{"start": (timezone.now() + timedelta(days=1, hours=1)).isoformat()},
		)

		self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
		self.assertIn("end", response.data)
		mocked_get_available_vehicles.assert_not_called()

	@patch("vehicles.views.public.get_available_vehicles")
	def test_available_endpoint_returns_400_for_invalid_datetime_format(self, mocked_get_available_vehicles):
		response = self.client_api.get(
			"/api/v1/vehicles/available/",
			{"start": "not-a-date", "end": "still-not-a-date"},
		)

		self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
		self.assertIn("start", response.data)
		self.assertIn("end", response.data)
		mocked_get_available_vehicles.assert_not_called()

	@patch("vehicles.views.public.get_available_vehicles")
	def test_available_endpoint_returns_400_for_end_before_start(self, mocked_get_available_vehicles):
		start_dt = timezone.now() + timedelta(days=1, hours=2)
		end_dt = start_dt - timedelta(minutes=10)

		response = self.client_api.get(
			"/api/v1/vehicles/available/",
			self._availability_params(start=start_dt, end=end_dt),
		)

		self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
		self.assertIn("end", response.data)
		mocked_get_available_vehicles.assert_not_called()

	@patch("vehicles.views.public.get_available_vehicles")
	def test_available_endpoint_returns_400_for_start_in_past(self, mocked_get_available_vehicles):
		start_dt = timezone.now() - timedelta(minutes=30)
		end_dt = timezone.now() + timedelta(hours=1)

		response = self.client_api.get(
			"/api/v1/vehicles/available/",
			self._availability_params(start=start_dt, end=end_dt),
		)

		self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
		self.assertIn("start", response.data)
		mocked_get_available_vehicles.assert_not_called()

	@patch("vehicles.views.public.get_available_vehicles")
	def test_available_endpoint_returns_400_for_invalid_return_hour(self, mocked_get_available_vehicles):
		start_dt = self._tomorrow_at_ten()
		end_dt = start_dt + timedelta(days=1, minutes=30)

		response = self.client_api.get(
			"/api/v1/vehicles/available/",
			self._availability_params(start=start_dt, end=end_dt),
		)

		self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
		self.assertIn("end", response.data)
		mocked_get_available_vehicles.assert_not_called()

	@patch("vehicles.views.public.get_available_vehicles")
	def test_available_endpoint_hides_confidential_fields(self, mocked_get_available_vehicles):
		mocked_get_available_vehicles.side_effect = self._fake_get_available_vehicles

		response = self.client_api.get("/api/v1/vehicles/available/", self._availability_params())
		self.assertEqual(response.status_code, status.HTTP_200_OK)

		first_item = response.data["results"][0]
		for field in ["mileage", "registration_number", "created_at", "updated_at"]:
			self.assertNotIn(field, first_item)

	@patch("vehicles.views.public.get_available_vehicles")
	def test_available_endpoint_uses_service_once_and_avoids_n_plus_one(self, mocked_get_available_vehicles):
		mocked_get_available_vehicles.side_effect = self._fake_get_available_vehicles

		with self.assertNumQueries(4):  # COUNT, SELECT vehicles, prefetch photos, prefetch equipment
			response = self.client_api.get("/api/v1/vehicles/available/", self._availability_params())

		self.assertEqual(response.status_code, status.HTTP_200_OK)
		mocked_get_available_vehicles.assert_called_once()


class AvailabilityIntegrationDeferredTests(VehicleTestDataMixin, TestCase):
	def setUp(self):
		super().setUp()
		self.client_profile, _ = ClientProfile.objects.get_or_create(
			user=self.client_user,
			defaults={"profile_status": ClientProfile.ProfileStatus.VALIDE},
		)

	def _period(self):
		start = timezone.now() + timedelta(days=1)
		end = start + timedelta(hours=4)
		return start, end

	def _create_reservation(self, *, start_at, end_at, status):
		return Reservation.objects.create(
			client=self.client_profile,
			vehicle=self.vehicle_active,
			start_at=start_at,
			end_at=end_at,
			status=status,
			rental_amount="100.00",
			deposit_amount="200.00",
			confirmed_at=start_at if status in {Reservation.Status.CONFIRMEE, Reservation.Status.EN_COURS} else None,
			cancelled_at=start_at if status == Reservation.Status.ANNULEE else None,
			cancellation_reason="Annulee" if status == Reservation.Status.ANNULEE else "",
		)

	def _is_available_with_real_reservations(self, start, end):
		return is_vehicle_available(
			vehicle=self.vehicle_active,
			start=start,
			end=end,
		)

	def _available_vehicle_ids_with_real_reservations(self, start, end):
		queryset = get_available_vehicles(start=start, end=end)
		return set(queryset.values_list("id", flat=True))

	def test_available_vehicle_is_bookable_when_requested_period_does_not_conflict(self):
		start, end = self._period()
		vehicle = Vehicle.objects.create(
			brand=self.brand_active,
			category=self.category_active,
			parking_space=ParkingSpace.objects.create(parking=self.parking_active, number="A7", is_active=True),
			registration_number="GG-777-GG",
			model_name="Available Future",
			year=2024,
			color="Blue",
			energy_type="Hybrid",
			transmission="Auto",
			seats=5,
			doors=5,
			mileage=8000,
			status=Vehicle.Status.DISPONIBLE,
			description="Vehicule reserve hors conflit",
			is_active=True,
		)

		Reservation.objects.create(
			client=self.client_profile,
			vehicle=vehicle,
			start_at=start - timedelta(days=2),
			end_at=start - timedelta(days=1),
			status=Reservation.Status.CONFIRMEE,
			rental_amount="100.00",
			deposit_amount="200.00",
			confirmed_at=start - timedelta(days=2),
		)

		self.assertTrue(is_vehicle_available(vehicle=vehicle, start=start, end=end))
		self.assertIn(vehicle.id, self._available_vehicle_ids_with_real_reservations(start, end))

	def test_available_vehicle_is_not_bookable_when_requested_period_conflicts(self):
		start, end = self._period()
		vehicle = Vehicle.objects.create(
			brand=self.brand_active,
			category=self.category_active,
			parking_space=ParkingSpace.objects.create(parking=self.parking_active, number="A8", is_active=True),
			registration_number="HH-888-HH",
			model_name="Available Conflict",
			year=2024,
			color="Red",
			energy_type="Diesel",
			transmission="Manual",
			seats=5,
			doors=5,
			mileage=9000,
			status=Vehicle.Status.DISPONIBLE,
			description="Vehicule reserve en conflit",
			is_active=True,
		)

		Reservation.objects.create(
			client=self.client_profile,
			vehicle=vehicle,
			start_at=start + timedelta(minutes=10),
			end_at=end - timedelta(minutes=10),
			status=Reservation.Status.CONFIRMEE,
			rental_amount="100.00",
			deposit_amount="200.00",
			confirmed_at=start + timedelta(minutes=10),
		)

		self.assertFalse(is_vehicle_available(vehicle=vehicle, start=start, end=end))
		self.assertNotIn(vehicle.id, self._available_vehicle_ids_with_real_reservations(start, end))

	def test_real_reservation_model_integration(self):
		start, end = self._period()

		self._create_reservation(
			start_at=start + timedelta(minutes=5),
			end_at=end - timedelta(minutes=5),
			status=Reservation.Status.CONFIRMEE,
		)
		self.assertFalse(self._is_available_with_real_reservations(start, end))
		self.assertNotIn(self.vehicle_active.id, self._available_vehicle_ids_with_real_reservations(start, end))

		Reservation.objects.all().delete()
		self._create_reservation(
			start_at=start + timedelta(minutes=5),
			end_at=end - timedelta(minutes=5),
			status=Reservation.Status.EN_COURS,
		)
		self.assertFalse(self._is_available_with_real_reservations(start, end))
		self.assertNotIn(self.vehicle_active.id, self._available_vehicle_ids_with_real_reservations(start, end))

		Reservation.objects.all().delete()
		self._create_reservation(
			start_at=start + timedelta(minutes=5),
			end_at=end - timedelta(minutes=5),
			status=Reservation.Status.EN_ATTENTE_PAIEMENT,
		)
		self.assertFalse(self._is_available_with_real_reservations(start, end))
		self.assertNotIn(self.vehicle_active.id, self._available_vehicle_ids_with_real_reservations(start, end))

		Reservation.objects.all().delete()
		self._create_reservation(
			start_at=start + timedelta(minutes=5),
			end_at=end - timedelta(minutes=5),
			status=Reservation.Status.BROUILLON,
		)
		# A fresh BROUILLON still blocks during its temporary hold window (see
		# Reservation.DRAFT_HOLD_MINUTES); it stops blocking once it expires.
		self.assertFalse(self._is_available_with_real_reservations(start, end))
		self.assertNotIn(self.vehicle_active.id, self._available_vehicle_ids_with_real_reservations(start, end))

		Reservation.objects.all().delete()
		stale_draft = self._create_reservation(
			start_at=start + timedelta(minutes=5),
			end_at=end - timedelta(minutes=5),
			status=Reservation.Status.BROUILLON,
		)
		Reservation.objects.filter(pk=stale_draft.pk).update(
			created_at=timezone.now() - timedelta(minutes=Reservation.DRAFT_HOLD_MINUTES + 1)
		)
		self.assertTrue(self._is_available_with_real_reservations(start, end))
		self.assertIn(self.vehicle_active.id, self._available_vehicle_ids_with_real_reservations(start, end))

		Reservation.objects.all().delete()
		self._create_reservation(
			start_at=start + timedelta(minutes=5),
			end_at=end - timedelta(minutes=5),
			status=Reservation.Status.ANNULEE,
		)
		self.assertTrue(self._is_available_with_real_reservations(start, end))
		self.assertIn(self.vehicle_active.id, self._available_vehicle_ids_with_real_reservations(start, end))

		Reservation.objects.all().delete()
		self._create_reservation(
			start_at=start - timedelta(hours=1),
			end_at=start,
			status=Reservation.Status.CONFIRMEE,
		)
		self.assertTrue(self._is_available_with_real_reservations(start, end))
		self.assertIn(self.vehicle_active.id, self._available_vehicle_ids_with_real_reservations(start, end))

		Reservation.objects.all().delete()
		self._create_reservation(
			start_at=end,
			end_at=end + timedelta(hours=1),
			status=Reservation.Status.CONFIRMEE,
		)
		self.assertTrue(self._is_available_with_real_reservations(start, end))
		self.assertIn(self.vehicle_active.id, self._available_vehicle_ids_with_real_reservations(start, end))


@override_settings(VEHICLE_PHOTO_MAX_SIZE=1024)
class VehiclePhotoManagementTests(VehicleTestDataMixin, TestCase):
	def setUp(self):
		self.client_api = APIClient()
		self.client_api.force_authenticate(self.manager_user)

	def _photo_create_url(self, vehicle_id):
		return f"/api/v1/management/vehicles/{vehicle_id}/photos/"

	def _photo_delete_url(self, vehicle_id, photo_id):
		return f"/api/v1/management/vehicles/{vehicle_id}/photos/{photo_id}/"

	def test_add_jpg_photo(self):
		response = self.client_api.post(
			self._photo_create_url(self.vehicle_active.id),
			{"file": _create_test_image_file("car.jpg", "JPEG", "image/jpeg")},
			format="multipart",
		)
		self.assertEqual(response.status_code, status.HTTP_201_CREATED)

	def test_add_png_photo(self):
		response = self.client_api.post(
			self._photo_create_url(self.vehicle_active.id),
			{"file": _create_test_image_file("car.png", "PNG", "image/png")},
			format="multipart",
		)
		self.assertEqual(response.status_code, status.HTTP_201_CREATED)

	def test_add_webp_photo(self):
		response = self.client_api.post(
			self._photo_create_url(self.vehicle_active.id),
			{"file": _create_test_image_file("car.webp", "WEBP", "image/webp")},
			format="multipart",
		)
		self.assertEqual(response.status_code, status.HTTP_201_CREATED)

	def test_pdf_photo_rejected(self):
		pdf = SimpleUploadedFile("car.pdf", b"%PDF-1.5\n", content_type="application/pdf")
		response = self.client_api.post(
			self._photo_create_url(self.vehicle_active.id),
			{"file": pdf},
			format="multipart",
		)
		self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
		self.assertIn("file", response.data)

	def test_corrupted_photo_rejected(self):
		response = self.client_api.post(
			self._photo_create_url(self.vehicle_active.id),
			{"file": _create_corrupted_image_file()},
			format="multipart",
		)
		self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
		self.assertIn("file", response.data)

	def test_too_large_photo_rejected(self):
		big = SimpleUploadedFile("big.jpg", b"x" * 2048, content_type="image/jpeg")
		response = self.client_api.post(
			self._photo_create_url(self.vehicle_active.id),
			{"file": big},
			format="multipart",
		)
		self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
		self.assertIn("file", response.data)

	def test_client_cannot_add_photo(self):
		self.client_api.force_authenticate(self.client_user)
		response = self.client_api.post(
			self._photo_create_url(self.vehicle_active.id),
			{"file": _create_test_image_file("x.jpg", "JPEG", "image/jpeg")},
			format="multipart",
		)
		self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

	def test_only_one_primary_after_adding_primary(self):
		VehiclePhoto.objects.create(
			vehicle=self.vehicle_active,
			file=_create_test_image_file("old.jpg", "JPEG", "image/jpeg"),
			is_primary=True,
			position=1,
		)
		response = self.client_api.post(
			self._photo_create_url(self.vehicle_active.id),
			{
				"file": _create_test_image_file("new.jpg", "JPEG", "image/jpeg"),
				"is_primary": True,
				"position": 2,
			},
			format="multipart",
		)
		self.assertEqual(response.status_code, status.HTTP_201_CREATED)
		self.assertEqual(VehiclePhoto.objects.filter(vehicle=self.vehicle_active, is_primary=True).count(), 1)

	def test_delete_photo(self):
		photo = VehiclePhoto.objects.create(
			vehicle=self.vehicle_active,
			file=_create_test_image_file("del.jpg", "JPEG", "image/jpeg"),
			is_primary=False,
			position=3,
		)
		response = self.client_api.delete(self._photo_delete_url(self.vehicle_active.id, photo.id))
		self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
		self.assertFalse(VehiclePhoto.objects.filter(id=photo.id).exists())

	def test_delete_photo_from_other_vehicle_returns_404(self):
		photo = VehiclePhoto.objects.create(
			vehicle=self.vehicle_loue,
			file=_create_test_image_file("other.jpg", "JPEG", "image/jpeg"),
			is_primary=False,
			position=1,
		)
		response = self.client_api.delete(self._photo_delete_url(self.vehicle_active.id, photo.id))
		self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

	def test_new_primary_is_selected_when_primary_deleted(self):
		primary = VehiclePhoto.objects.create(
			vehicle=self.vehicle_active,
			file=_create_test_image_file("primary.jpg", "JPEG", "image/jpeg"),
			is_primary=True,
			position=3,
		)
		backup = VehiclePhoto.objects.create(
			vehicle=self.vehicle_active,
			file=_create_test_image_file("backup.jpg", "JPEG", "image/jpeg"),
			is_primary=False,
			position=1,
		)
		response = self.client_api.delete(self._photo_delete_url(self.vehicle_active.id, primary.id))
		self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
		backup.refresh_from_db()
		self.assertTrue(backup.is_primary)


@override_settings(DEBUG=True)
class ResetVehicleMileageCommandTests(VehicleTestDataMixin, TestCase):
	def setUp(self):
		Vehicle.objects.all().update(mileage=200)
		Vehicle.objects.filter(pk=self.vehicle_active.pk).update(mileage=12000)

	def test_command_previews_without_changing_vehicle(self):
		output = StringIO()

		with patch.dict(os.environ, {"DJANGO_SETTINGS_MODULE": "config.settings.local"}):
			call_command("reset_vehicle_mileage", stdout=output)

		self.vehicle_active.refresh_from_db()
		self.assertEqual(self.vehicle_active.mileage, 12000)
		self.assertIn("1 véhicule(s)", output.getvalue())
		self.assertIn("Aucune modification effectuée.", output.getvalue())

	def test_command_updates_only_when_apply_is_passed(self):
		original_status = self.vehicle_active.status

		with patch.dict(os.environ, {"DJANGO_SETTINGS_MODULE": "config.settings.local"}):
			call_command("reset_vehicle_mileage", "--apply", stdout=StringIO())

		self.vehicle_active.refresh_from_db()
		self.assertEqual(self.vehicle_active.mileage, 200)
		self.assertEqual(self.vehicle_active.status, original_status)
