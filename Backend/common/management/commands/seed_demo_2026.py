import os
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from django.apps import apps
from django.conf import settings
from django.core.files.storage import FileSystemStorage
from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction
from django.db.models import F
from django.utils import timezone
from django.utils.text import slugify

from accounts.models import AccountErasureRequest, ClientDocument, ClientProfile, DocumentVerificationChange, Role, User
from accounts.services.profile_status import recalculate_profile_status
from accounts.services.profile_validation import check_vehicle_compatibility_for_client, validate_client_for_reservation
from common.models import SystemLog
from inspections.models import Inspection, InspectionPhoto
from interventions.models import Intervention, InterventionWorkPeriod, LockingLog, TechnicalInspection, VehicleAccess
from invoicing.models import Invoice
from invoicing.services.invoice_creation import create_additional_charges_invoice, create_invoice_for_reservation
from invoicing.services.pdf_generator import ensure_invoice_pdf
from notifications.models import Notification
from payments.models import Deposit, Payment, StripeEvent
from reservations.models import Reservation, ReservationAdditionalCharge
from reservations.services.pricing import calculate_price_simulation
from reservations.services.return_charges import calculate_return_charges
from vehicles.models import Vehicle


FIRST_NAMES = (
    "Amélie", "Mathis", "Inès", "Yassin", "Lotte", "Simon", "Nadia", "Jules", "Camille", "Sofia",
    "Noah", "Elise", "Samuel", "Daria", "Milan", "Nora", "Leïla", "Niels", "Maya", "Antoine",
    "Aïcha", "Adrien", "Éva", "Hugo", "Fatou", "Lucia", "Thomas", "Sander", "Nina", "Karim",
    "Wout", "Oksana", "Miguel", "Chloé", "Imane", "Ruben", "Selma", "Louis", "Anouk", "Rania",
    "Elena", "Giulia", "Omar", "Eva", "Aurore", "Marius", "Mina", "Jonas", "Laura", "Ismaël",
    "Théo", "Marieke", "Jade", "Anaïs", "Ella", "Rafael", "Alina", "Oscar", "Lina", "Hana",
    "Robin", "Léonie", "Mehdi", "Marco", "Mila", "Kenza", "Tariq", "Adam", "Mona", "Basile",
    "Ninon", "Iris", "Adil", "Klara", "Maël", "Hélène", "Naïma", "Pieter", "Dina", "Tom",
    "Salomé", "Yara", "Marek", "Gaëlle", "Anis", "Mélanie", "Viktor", "Aline", "Noémie", "Amir",
    "Sarah", "Arthur", "Luca", "Yuna", "Ilyas", "Célia", "Emil", "Nina", "Diego", "Oumaima",
    "Florian", "Alicia", "Noor", "Félix", "Samira", "Freya", "Léo", "Nawal", "Jana", "Pablo",
)
LAST_NAMES = (
    "Peeters", "Dubois", "El Idrissi", "Janssens", "Bouchard", "Diallo", "De Smet", "Martinez",
    "Vermeulen", "Kowalski", "Laurent", "Benali", "Deman", "Moretti", "Lefèvre", "Nguyen",
    "Maes", "Rocha", "Van Acker", "Petrov", "Leclercq", "Aydin", "Kone", "Silva", "Lejeune",
    "Yilmaz", "Haddad", "Willems", "Dumont", "Wagner", "Stevens",
)
TOWNS = ("1000 Bruxelles", "1030 Schaerbeek", "1050 Ixelles", "1180 Uccle", "1300 Wavre",
         "1348 Louvain-la-Neuve", "3000 Leuven", "5000 Namur", "6000 Charleroi", "9000 Gent")
STREETS = ("rue des Lucioles", "avenue des Mésanges", "allée du Verger", "rue des Hirondelles",
           "clos des Amandiers", "rue du Printemps", "allée des Pervenches")
SLOTS = (("AVANT", 0), ("COTE_DROIT", 0), ("COTE_GAUCHE", 0), ("ARRIERE", 0),
         ("TABLEAU_DE_BORD", 0), ("INTERIEUR", 1), ("INTERIEUR", 2), ("AUTRE", 1))
START = date(2026, 1, 1)
END = date(2026, 12, 6)
DURATIONS = (1, 2, 3, 5, 7, 10)
DEMO_DB = "getacar_demo_2026"


def moment(day, hour=10, minute=0):
    return timezone.make_aware(datetime.combine(day, time(hour, minute)))


def set_dates(obj, **fields):
    type(obj).objects.filter(pk=obj.pk).update(**fields)
    for key, value in fields.items():
        setattr(obj, key, value)


def historical_price(vehicle, start, end, index):
    # Le calcul journalier doit se placer avant le départ historique.
    with patch("vehicles.services.availability.timezone.now", return_value=start - timedelta(days=1)):
        return calculate_price_simulation(
            vehicle=vehicle, start_at=start, end_at=end, is_daily_rate_booking=True,
            insurance_type=Reservation.InsuranceType.values[index % len(Reservation.InsuranceType.values)],
        )


class Command(BaseCommand):
    help = "Planifie ou remplace uniquement le jeu GetaCar 2026 dans le clone local dédié."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="Sans cette option, effectue uniquement une simulation.")

    def handle(self, *args, **options):
        base = Path(settings.BASE_DIR)
        media = Path(settings.MEDIA_ROOT).resolve()
        backup = base / "backups/demo-2026-verified"
        db = connection.settings_dict
        if (
            os.getenv("DJANGO_SETTINGS_MODULE") != "config.settings.local"
            or not settings.ALLOW_DEMO_SEED
            or connection.vendor != "mysql" or db["NAME"] != DEMO_DB
            or db["HOST"] != "127.0.0.1" or str(db["PORT"]) != "3310"
            or media != (backup / "media-demo").resolve()
            or settings.EMAIL_BACKEND != "django.core.mail.backends.locmem.EmailBackend"
            or settings.STORAGES["default"]["BACKEND"] != "django.core.files.storage.FileSystemStorage"
            or not (backup / "restore-verified").is_file()
        ):
            raise CommandError("Le clone MySQL, le stockage local et la sauvegarde vérifiée sont requis.")

        photos = sorted((base / "demo_assets/inspections").glob("*.png"))
        documents = sorted((base / "demo_assets/documents").glob("*.png"))
        if len(photos) != 8 or len(documents) != 2:
            raise CommandError("Les dix PNG d'origine sont requis.")

        fleet = list(Vehicle.objects.filter(is_active=True).select_related("category", "brand").order_by("id"))
        if len(fleet) != 13:
            raise CommandError("Le parc attendu contient 13 véhicules actifs.")
        staff = User.objects.exclude(role__code=Role.Code.CLIENT).select_related("role")
        professionals = {user.role.code: user for user in staff}
        if len(staff) != 4 or set(professionals) != {
            "ADMINISTRATEUR", "GESTIONNAIRE_COMPTABLE", "MECANICIEN", "NETTOYEUR",
        }:
            raise CommandError("Les quatre comptes professionnels attendus sont requis.")

        bookings, interventions = self.plan(fleet)
        for index, (vehicle, start, end, _) in enumerate(bookings):
            historical_price(vehicle, start, end, index)
        self.stdout.write("Plan : 110 profils, 105 locations terminées, 210 états des lieux, 1680 photos, 70 interventions.")
        if not options["apply"]:
            self.stdout.write("Simulation terminée sans écriture.")
            return

        password = os.environ.get("GETACAR_DEMO_CLIENT_PASSWORD")
        if not password or len(password) < 14:
            raise CommandError("GETACAR_DEMO_CLIENT_PASSWORD doit contenir au moins 14 caractères.")
        storage = FileSystemStorage(location=media)
        created_files = []

        def place(source, relative):
            target = Path(storage.path(relative))
            target.parent.mkdir(parents=True, exist_ok=True)
            os.link(source, target)
            created_files.append(target)
            return relative

        try:
            with transaction.atomic():
                self.reset()
                profiles = self.create_clients(bookings, professionals["GESTIONNAIRE_COMPTABLE"], documents, password, place)
                self.create_history(bookings, profiles, professionals["GESTIONNAIRE_COMPTABLE"], photos, place, created_files)
                self.create_interventions(interventions, professionals)
                self.verify(profiles)
        except Exception:
            for path in reversed(created_files):
                path.unlink(missing_ok=True)
            raise
        self.stdout.write(self.style.SUCCESS("Historique GetaCar installé dans le clone local."))

    def plan(self, fleet):
        bookings = []
        occupied = {vehicle.pk: [] for vehicle in fleet}
        for index in range(105):
            vehicle = fleet[index % len(fleet)]
            start_day = START + timedelta(days=2 + (index * 334 // 104))
            start = moment(start_day)
            end = moment(start_day + timedelta(days=DURATIONS[index % len(DURATIONS)]))
            returned = end + timedelta(minutes=45 if index % 17 == 0 else 0)
            if returned.date() > END or any(s < returned and e > start for s, e in occupied[vehicle.pk]):
                raise CommandError("Un créneau de location est invalide.")
            occupied[vehicle.pk].append((start, returned))
            bookings.append((vehicle, start, end, returned))

        interventions = []
        for index in range(70):
            vehicle = fleet[(index * 5 + 2) % len(fleet)]
            start = moment(START + timedelta(days=1 + (index * 337 // 69)), 15)
            kind = Intervention.Type.NETTOYAGE if index % 7 < 5 else Intervention.Type.MECANIQUE
            duration = (35 + (index % 5) * 10) if kind == Intervention.Type.NETTOYAGE else (60 + (index % 5) * 20)
            while True:
                end = start + timedelta(minutes=duration)
                if end.date() > END:
                    raise CommandError("Aucun créneau d'intervention disponible.")
                if not any(s < end and e > start for s, e in occupied[vehicle.pk]) and not any(
                    other_kind == kind and other_start < end and other_end > start
                    for _, other_kind, other_start, other_end in interventions
                ):
                    break
                start += timedelta(days=1)
            occupied[vehicle.pk].append((start, end))
            interventions.append((vehicle, kind, start, end))
        return bookings, interventions

    def reset(self):
        clients = User.objects.filter(role__code=Role.Code.CLIENT)
        reservations = Reservation.objects.filter(client__user__in=clients)
        Notification.objects.filter(
            notification_type__in=["INTERVENTION_ASSIGNED", "VEHICLE_REQUIRES_REVIEW"],
        ).delete()
        LockingLog.objects.filter(reservation__in=reservations).delete()
        LockingLog.objects.filter(user__in=clients).delete()
        Intervention.objects.all().delete()
        Invoice.objects.filter(reservation__in=reservations).delete()
        ReservationAdditionalCharge.objects.filter(reservation__in=reservations).delete()
        VehicleAccess.objects.filter(reservation__in=reservations).delete()
        Inspection.objects.filter(reservation__in=reservations).delete()
        reservations.delete()
        DocumentVerificationChange.objects.filter(document__client__user__in=clients).delete()
        AccountErasureRequest.objects.filter(user__in=clients).delete()
        apps.get_model("token_blacklist", "OutstandingToken").objects.filter(user__in=clients).delete()
        clients.delete()
        StripeEvent.objects.all().delete()
        SystemLog.objects.all().delete()
        Vehicle.objects.filter(status=Vehicle.Status.RESERVE).update(status=Vehicle.Status.DISPONIBLE)

    def create_clients(self, bookings, manager, sources, password, place):
        role = Role.objects.get(code=Role.Code.CLIENT)
        profiles = []
        for index, first in enumerate(FIRST_NAMES):
            last = LAST_NAMES[index % len(LAST_NAMES)]
            signup_day = (bookings[index][1].date() - timedelta(days=2)) if index < 95 else (
                START + timedelta(days=239 + 7 * (index - 95))
            )
            registered = moment(signup_day, 8, index % 60)
            birth = date(1962 + (index * 11 % 41), 1 + (index * 7 % 12), 1 + (index * 13 % 28))
            incomplete = index - 95
            ready = incomplete < 0
            user = User.objects.create_user(
                email=f"{slugify(first)}.{slugify(last)}@demo.test",
                password=password, role=role, first_name=first, last_name=last,
                email_verified=ready or incomplete % 4 != 0,
                phone=f"0490{(320000 + 179 * index):06d}",
            )
            set_dates(user, date_joined=registered)
            profile = ClientProfile.objects.create(
                user=user, date_of_birth=birth,
                address=f"{10 + index * 3} {STREETS[index % len(STREETS)]}, {TOWNS[index % len(TOWNS)]} (démo)",
            )
            set_dates(profile, created_at=registered, updated_at=registered)
            automatic = index % 2 == 0 and index < 95 and all(
                "auto" in vehicle.transmission.lower()
                for position, (vehicle, *_dates) in enumerate(bookings) if position % 95 == index
            )
            transmission = (ClientDocument.DrivingLicenseTransmission.AUTOMATIC_ONLY if automatic
                            else ClientDocument.DrivingLicenseTransmission.MANUAL_AND_AUTOMATIC)
            for position, kind in enumerate(ClientDocument.DocumentType.values):
                if not ready and incomplete % 4 == 1 and position == 1:
                    continue
                state = ClientDocument.Status.VALIDE
                if not ready and position == 1:
                    state = {2: ClientDocument.Status.REFUSE, 3: ClientDocument.Status.EN_ATTENTE}.get(
                        incomplete % 4, ClientDocument.Status.VALIDE,
                    )
                verified = state == ClientDocument.Status.VALIDE
                identity = kind == ClientDocument.DocumentType.CARTE_IDENTITE
                source = sources[0 if identity else 1]
                document = ClientDocument.objects.create(
                    client=profile, document_type=kind, document_number=f"SPEC-{kind[:3]}-{index + 1:04d}",
                    expiration_date=date(2028 + index % 4, 1 + index % 12, 1 + index % 25),
                    file=place(source, f"client_documents/demo-2026/{user.pk}/{kind}.png"),
                    status=state, validated_by=manager if state != ClientDocument.Status.EN_ATTENTE else None,
                    validated_at=registered + timedelta(hours=4) if state != ClientDocument.Status.EN_ATTENTE else None,
                    verified_date_of_birth=birth if identity and verified else None,
                    driving_license_category="B" if not identity and verified else None,
                    driving_license_transmission=transmission if not identity and verified else None,
                    driving_license_transmission_declared=transmission if not identity else None,
                    rejection_reason="Spécimen de démonstration refusé : données à vérifier." if state == ClientDocument.Status.REFUSE else "",
                )
                set_dates(document, uploaded_at=registered + timedelta(hours=1),
                          created_at=registered + timedelta(hours=1), updated_at=registered + timedelta(hours=4))
            recalculate_profile_status(profile)
            profiles.append(profile)
        return profiles

    def create_history(self, bookings, profiles, manager, photos, place, files):
        odometers = {}
        for index, (vehicle, start, end, returned) in enumerate(bookings):
            client = profiles[index % 95]
            eligibility = validate_client_for_reservation(client, start.date(), end.date())
            compatibility = check_vehicle_compatibility_for_client(client=client, vehicle=vehicle)
            if not eligibility.is_eligible or not compatibility.is_compatible:
                raise CommandError(f"Location {index + 1} : client ou permis non éligible.")
            price = historical_price(vehicle, start, end, index)
            confirmed = start - timedelta(days=1)
            full = 92 + index % 9
            remaining = 74 + index % 12 if index % 9 == 0 else 90 + index % 10
            fees = calculate_return_charges(
                scheduled_return=end, actual_return=returned, departure_fuel=full, return_fuel=remaining,
            )
            reservation = Reservation.objects.create(
                client=client, vehicle=vehicle, start_at=start, end_at=end, is_daily_rate_booking=True,
                status=Reservation.Status.TERMINEE, confirmed_at=confirmed, insurance_type=price.insurance_type,
                rental_amount=price.total_amount, deposit_amount=price.deposit_amount,
                return_delay_fee=fees.delay_fee, return_fuel_fee=fees.fuel_fee,
                return_charges_confirmed_by=manager, return_charges_confirmed_at=returned + timedelta(minutes=12),
            )
            set_dates(reservation, created_at=confirmed - timedelta(minutes=10), updated_at=returned + timedelta(minutes=20))
            payment = Payment.objects.create(
                reservation=reservation, amount=price.total_amount, status=Payment.Status.REUSSI, succeeded_at=confirmed,
            )
            set_dates(payment, created_at=confirmed - timedelta(minutes=5), updated_at=confirmed)
            retained = fees.delay_fee + (fees.fuel_fee or Decimal("0"))
            settled = returned + timedelta(minutes=15)
            deposit = Deposit.objects.create(
                reservation=reservation, amount=price.deposit_amount, mode=Deposit.Mode.SIMULATED,
                status=Deposit.Status.CAPTUREE if retained else Deposit.Status.LIBEREE,
                authorized_at=confirmed - timedelta(minutes=5), captured_amount=retained,
                captured_at=settled if retained else None, released_at=None if retained else settled,
            )
            set_dates(deposit, created_at=confirmed - timedelta(minutes=5), updated_at=settled)
            for code, amount, reason in (("RETARD", fees.delay_fee, "Retour après l'heure prévue"),
                                          ("CARBURANT", fees.fuel_fee, "Carburant sous le seuil au retour")):
                if amount:
                    charge = ReservationAdditionalCharge.objects.create(
                        reservation=reservation, charge_type=code, amount=amount, justification=reason,
                        status=ReservationAdditionalCharge.Status.VALIDEE, created_by=manager,
                    )
                    set_dates(charge, created_at=settled, updated_at=settled)
            departure_mileage = odometers.get(vehicle.pk, vehicle.mileage)
            arrival_mileage = departure_mileage + (end.date() - start.date()).days * (24 + index % 69)
            odometers[vehicle.pk] = arrival_mileage
            for kind, at, mileage, level in (
                (Inspection.Type.INITIAL, start, departure_mileage, full),
                (Inspection.Type.FINAL, returned, arrival_mileage, remaining),
            ):
                inspection = Inspection.objects.create(
                    reservation=reservation, inspection_type=kind, status=Inspection.Status.TERMINE,
                    started_at=at - timedelta(minutes=8), completed_at=at, completed_by=client.user,
                    mileage=mileage, energy_level_percent=level, general_condition=Inspection.GeneralCondition.GOOD,
                    demo_key_check_completed_at=at - timedelta(minutes=2),
                    comments="État des lieux fictif. Photos génériques de l'Austral blanc.",
                )
                set_dates(inspection, created_at=at - timedelta(minutes=8), updated_at=at)
                InspectionPhoto.objects.bulk_create([
                    InspectionPhoto(inspection=inspection, photo_type=photo_type, position=position,
                                    file=place(source, f"inspections/photos/demo-2026/{inspection.pk}/{slot}.png"))
                    for slot, (source, (photo_type, position)) in enumerate(zip(photos, SLOTS, strict=True), 1)
                ])
            VehicleAccess.objects.create(
                reservation=reservation, client=client.user, vehicle=vehicle, status=VehicleAccess.Status.REVOKED,
                lock_state=VehicleAccess.LockState.LOCKED, valid_from=start - timedelta(minutes=30),
                valid_until=returned, activated_at=confirmed, revoked_at=returned,
                last_unlocked_at=start - timedelta(minutes=8), last_locked_at=returned,
            )
            for invoice in (create_invoice_for_reservation(reservation), create_additional_charges_invoice(reservation)):
                if invoice is not None:
                    issued = confirmed if invoice.invoice_type == Invoice.InvoiceType.LOCATION else settled
                    set_dates(invoice, issue_date=issued.date(), created_at=issued, updated_at=issued)
                    invoice = ensure_invoice_pdf(invoice)
                    files.append(Path(invoice.pdf_file.path))
        for vehicle_id, mileage in odometers.items():
            Vehicle.objects.filter(pk=vehicle_id).update(mileage=mileage)

    def create_interventions(self, interventions, professionals):
        cleaning = ("Nettoyage intérieur et aspiration", "Lavage extérieur et vitrages", "Désinfection des points de contact")
        repairs = ("Contrôle des freins", "Contrôle des pneus et des pressions", "Révision des niveaux et éclairages")
        for index, (vehicle, kind, start, end) in enumerate(interventions, 1):
            is_cleaning = kind == Intervention.Type.NETTOYAGE
            task = (cleaning if is_cleaning else repairs)[index % 3]
            worker = professionals["NETTOYEUR" if is_cleaning else "MECANICIEN"]
            intervention = Intervention.objects.create(
                vehicle=vehicle, assigned_to=worker, created_by=professionals["GESTIONNAIRE_COMPTABLE"],
                reference=f"DEMO-2026-{index:03d}", intervention_type=kind, status=Intervention.Status.TERMINEE,
                description=f"{task} · {vehicle.brand.name} {vehicle.model_name}",
                report=f"{task} effectué. Aucun point bloquant au contrôle final.",
                planned_start_at=start, planned_end_at=end, started_at=start, completed_at=end,
                final_cost=Decimal(25 + index % 13 if is_cleaning else 85 + index % 65),
            )
            set_dates(intervention, created_at=start - timedelta(hours=18), updated_at=end)
            period = InterventionWorkPeriod.objects.create(intervention=intervention, started_at=start, ended_at=end)
            set_dates(period, created_at=start)
            previous = Inspection.objects.filter(
                reservation__vehicle=vehicle, inspection_type=Inspection.Type.FINAL, completed_at__lte=start,
            ).order_by("-completed_at").first()
            first = Inspection.objects.filter(
                reservation__vehicle=vehicle, inspection_type=Inspection.Type.INITIAL,
            ).order_by("completed_at").first()
            mileage = previous.mileage if previous else (first.mileage if first else vehicle.mileage)
            for phase, at in ((TechnicalInspection.Phase.INITIAL, start), (TechnicalInspection.Phase.FINAL, end)):
                inspection = TechnicalInspection.objects.create(
                    intervention=intervention, vehicle=vehicle, phase=phase, mileage=mileage,
                    energy_level_percent=previous.energy_level_percent if previous else 98,
                    observations=f"{task}. Contrôle de démonstration.",
                )
                set_dates(inspection, created_at=at)

    def verify(self, profiles):
        ids = [profile.pk for profile in profiles]
        reservations = Reservation.objects.filter(client_id__in=ids)
        photos = InspectionPhoto.objects.filter(inspection__reservation__in=reservations)
        docs = ClientDocument.objects.filter(client_id__in=ids)
        valid = ClientProfile.objects.filter(pk__in=ids, profile_status=ClientProfile.ProfileStatus.VALIDE)
        if (
            User.objects.count() != 114 or valid.count() != 95 or reservations.count() != 105
            or reservations.exclude(status=Reservation.Status.TERMINEE).exists()
            or reservations.filter(client__user__date_joined__gte=F("created_at")).exists()
            or Inspection.objects.filter(reservation__in=reservations).count() != 210 or photos.count() != 1680
            or Intervention.objects.filter(intervention_type=Intervention.Type.NETTOYAGE).count() != 50
            or Intervention.objects.filter(intervention_type=Intervention.Type.MECANIQUE).count() != 20
            or docs.filter(client__in=valid, status=ClientDocument.Status.VALIDE).count() != 190
        ):
            raise CommandError("Les effectifs générés diffèrent des effectifs attendus.")
        for queryset, attribute in ((photos, "file"), (docs, "file"), (Invoice.objects.filter(reservation__in=reservations), "pdf_file")):
            for obj in queryset.iterator():
                field = getattr(obj, attribute)
                if not field or not field.storage.exists(field.name):
                    raise CommandError(f"Média absent : {attribute}, ID {obj.pk}.")
