"""
Serializers pour le management des réservations (point 39F).

Accessibles uniquement par:
- IsManagerOrAdministrator (gestionnaire-comptable, administrateur)

Données volontairement masquées pour la sécurité:
- Aucun mot de passe
- Aucun numéro complet de document d'identité
- Aucun fichier de document
- Aucune donnée bancaire
"""

from django.db.models import Prefetch
from django.utils import timezone
from drf_spectacular.utils import extend_schema_field
from inspections.models import Damage, Inspection
from inspections.serializers import (
    InspectionDamageReadSerializer,
    InspectionPhotoReadSerializer,
)
from interventions.serializers import InterventionManagementResponseSerializer
from payments.models import Deposit
from rest_framework import serializers
from vehicles.models import Vehicle
from vehicles.serializers.public import VehiclePhotoPublicSerializer

from reservations.models import Reservation, ReservationAdditionalCharge
from reservations.services.return_charges import calculate_return_charges

REVIEW_TRIGGER_SEVERITIES = {Damage.Severity.ACCEPTABLE, Damage.Severity.GRAVE}


def _reservation_needs_review(obj) -> bool:
    """Return True when the check-in (departure) inspection reported an ACCEPTABLE or GRAVE anomaly.

    This is a display-only indicator for the manager list/detail views: it does not
    replace the reservation's real business status (obj.status). A manager decision
    (see reservations.services.review) sets review_resolved_at, which clears this flag
    without touching the underlying Damage/Inspection history.
    """

    if obj.review_resolved_at is not None:
        return False

    inspections = getattr(obj, "prefetched_inspections", None)
    if inspections is None:
        inspections = obj.inspections.filter(inspection_type=Inspection.Type.INITIAL).prefetch_related("damages")

    for inspection in inspections:
        if inspection.inspection_type != Inspection.Type.INITIAL:
            continue
        for damage in inspection.damages.all():
            if damage.severity in REVIEW_TRIGGER_SEVERITIES:
                return True

    return False


# ==============================================================================
# Client résumé pour le management (données limitées)
# ==============================================================================


def _primary_reservation_invoice(obj):
    """Facture principale d'une reservation : LOCATION en priorite, sinon la plus recente."""
    invoices = list(obj.invoices.all())
    for invoice in invoices:
        if invoice.invoice_type == "LOCATION":
            return invoice
    return invoices[0] if invoices else None


class ReservationManagementClientSummarySerializer(serializers.Serializer):
    """Client résumé pour le management - données limitées."""

    id = serializers.IntegerField(source="client.id", read_only=True)
    first_name = serializers.CharField(source="client.user.first_name", read_only=True)
    last_name = serializers.CharField(source="client.user.last_name", read_only=True)
    email = serializers.EmailField(source="client.user.email", read_only=True)
    phone = serializers.CharField(source="client.user.phone", read_only=True, allow_blank=True)
    profile_status = serializers.CharField(source="client.profile_status", read_only=True)
    date_of_birth = serializers.DateField(source="client.date_of_birth", read_only=True, allow_null=True)


# ==============================================================================
# Véhicule résumé pour le management
# ==============================================================================


class ReservationManagementVehicleSummarySerializer(serializers.Serializer):
    """Véhicule résumé pour le management."""

    id = serializers.IntegerField(read_only=True)
    brand = serializers.CharField(source="brand.name", read_only=True)
    model_name = serializers.CharField(read_only=True)
    category = serializers.CharField(source="category.name", read_only=True)
    year = serializers.IntegerField(read_only=True)
    color = serializers.CharField(read_only=True)
    registration_plate = serializers.CharField(source="registration_number", read_only=True)
    energy_type = serializers.CharField(read_only=True)
    transmission = serializers.CharField(read_only=True)
    seats = serializers.IntegerField(read_only=True)
    doors = serializers.IntegerField(read_only=True)
    status = serializers.CharField(read_only=True)
    parking_name = serializers.CharField(source="parking_space.parking.name", read_only=True)
    parking_space_number = serializers.CharField(source="parking_space.number", read_only=True)
    main_photo = serializers.SerializerMethodField()

    @extend_schema_field(VehiclePhotoPublicSerializer(allow_null=True))
    def get_main_photo(self, obj):
        photos = list(obj.photos.all())
        primary = next((photo for photo in photos if photo.is_primary), None)
        photo = primary or (photos[0] if photos else None)
        if photo is None:
            return None
        return VehiclePhotoPublicSerializer(photo, context=self.context).data


class ReservationManagementInspectionSerializer(serializers.ModelSerializer):
    photos = InspectionPhotoReadSerializer(many=True, read_only=True)
    damages = InspectionDamageReadSerializer(many=True, read_only=True)
    completed_by_name = serializers.SerializerMethodField()

    def get_completed_by_name(self, obj) -> str | None:
        if obj.completed_by is None:
            return None
        return obj.completed_by.get_full_name().strip() or None

    class Meta:
        model = Inspection
        fields = [
            "id",
            "inspection_type",
            "status",
            "mileage",
            "energy_level_percent",
            "general_condition",
            "comments",
            "has_critical_issue",
            "critical_issue_description",
            "started_at",
            "completed_at",
            "completed_by",
            "completed_by_name",
            "created_at",
            "updated_at",
            "photos",
            "damages",
        ]


class ReservationManagementPreviousSerializer(serializers.ModelSerializer):
    """Etat resume de la reservation precedente du meme vehicule (comparaison manager).

    Reutilise ReservationManagementInspectionSerializer : aucune duplication des
    photos/dommages, seule une lecture des inspections deja existantes.
    """

    client_summary = ReservationManagementClientSummarySerializer(source="*", read_only=True)
    rental_amount = serializers.DecimalField(max_digits=10, decimal_places=2, read_only=True)
    deposit_amount = serializers.DecimalField(max_digits=10, decimal_places=2, read_only=True)
    departure_inspection = serializers.SerializerMethodField()
    return_inspection = serializers.SerializerMethodField()

    class Meta:
        model = Reservation
        fields = [
            "id",
            "reference",
            "client_summary",
            "start_at",
            "end_at",
            "status",
            "rental_amount",
            "deposit_amount",
            "departure_inspection",
            "return_inspection",
        ]

    def _get_inspection(self, obj, inspection_type):
        for inspection in obj.inspections.all():
            if inspection.inspection_type == inspection_type:
                return inspection
        return None

    @extend_schema_field(ReservationManagementInspectionSerializer(allow_null=True))
    def get_departure_inspection(self, obj):
        inspection = self._get_inspection(obj, Inspection.Type.INITIAL)
        if inspection is None:
            return None
        return ReservationManagementInspectionSerializer(inspection, context=self.context).data

    @extend_schema_field(ReservationManagementInspectionSerializer(allow_null=True))
    def get_return_inspection(self, obj):
        inspection = self._get_inspection(obj, Inspection.Type.FINAL)
        if inspection is None:
            return None
        return ReservationManagementInspectionSerializer(inspection, context=self.context).data


# ==============================================================================
# Réservation en list/detail pour le management
# ==============================================================================


class ReservationManagementListSerializer(serializers.ModelSerializer):
    """Réservation en liste pour le management."""

    vehicle = ReservationManagementVehicleSummarySerializer(read_only=True)
    client_summary = ReservationManagementClientSummarySerializer(source="*", read_only=True)
    rental_amount = serializers.DecimalField(max_digits=10, decimal_places=2, read_only=True)
    deposit_amount = serializers.DecimalField(max_digits=10, decimal_places=2, read_only=True)
    needs_review = serializers.SerializerMethodField()
    invoice_id = serializers.SerializerMethodField()

    def get_needs_review(self, obj) -> bool:
        return _reservation_needs_review(obj)

    def get_invoice_id(self, obj) -> int | None:
        invoice = _primary_reservation_invoice(obj)
        return invoice.id if invoice else None

    class Meta:
        model = Reservation
        fields = [
            "id",
            "reference",
            "client_summary",
            "vehicle",
            "start_at",
            "end_at",
            "status",
            "cancellation_source",
            "rental_amount",
            "deposit_amount",
            "needs_review",
            "invoice_id",
            "created_at",
            "confirmed_at",
            "cancelled_at",
        ]


class ReservationManagementAdditionalChargeSerializer(serializers.ModelSerializer):
    amount = serializers.DecimalField(max_digits=10, decimal_places=2, read_only=True)

    class Meta:
        model = ReservationAdditionalCharge
        fields = [
            "id",
            "charge_type",
            "amount",
            "justification",
            "status",
            "created_at",
            "updated_at",
        ]


class ReservationReturnChargesEstimateSerializer(serializers.Serializer):
    delay_seconds = serializers.FloatField()
    delay_fee = serializers.CharField()
    fuel_fee = serializers.CharField(allow_null=True)


class ReservationManagementDetailSerializer(serializers.ModelSerializer):
    """Réservation en détail pour le management."""

    vehicle = ReservationManagementVehicleSummarySerializer(read_only=True)
    client_summary = ReservationManagementClientSummarySerializer(source="*", read_only=True)
    deposit_status = serializers.SerializerMethodField()
    return_charges_editable = serializers.SerializerMethodField()
    departure_inspection = serializers.SerializerMethodField()
    return_inspection = serializers.SerializerMethodField()
    interventions = serializers.SerializerMethodField()
    additional_charges = serializers.SerializerMethodField()
    rental_amount = serializers.DecimalField(max_digits=10, decimal_places=2, read_only=True)
    deposit_amount = serializers.DecimalField(max_digits=10, decimal_places=2, read_only=True)
    needs_review = serializers.SerializerMethodField()
    previous_reservation = serializers.SerializerMethodField()
    vehicle_reference_inspection = serializers.SerializerMethodField()
    invoice_id = serializers.SerializerMethodField()
    invoice_pdf_available = serializers.SerializerMethodField()
    return_charges_estimate = serializers.SerializerMethodField()

    def get_needs_review(self, obj) -> bool:
        return _reservation_needs_review(obj)

    def get_invoice_id(self, obj) -> int | None:
        invoice = _primary_reservation_invoice(obj)
        return invoice.id if invoice else None

    def get_invoice_pdf_available(self, obj) -> bool:
        from reservations.serializers.reservation import ReservationListDetailSerializer
        return ReservationListDetailSerializer().get_invoice_pdf_available(obj)

    class Meta:
        model = Reservation
        fields = [
            "id",
            "reference",
            "client_summary",
            "vehicle",
            "start_at",
            "end_at",
            "status",
            "cancellation_source",
            "rental_amount",
            "deposit_amount",
            "deposit_status",
            "return_charges_editable",
            "departure_inspection",
            "return_inspection",
            "return_charges_estimate",
            "return_delay_fee",
            "return_fuel_fee",
            "return_charges_confirmed_at",
            "return_charges_confirmed_by",
            "interventions",
            "additional_charges",
            "needs_review",
            "previous_reservation",
            "vehicle_reference_inspection",
            "invoice_id",
            "invoice_pdf_available",
            "created_at",
            "confirmed_at",
            "cancelled_at",
            "cancellation_reason",
        ]

    def _get_inspection(self, obj, inspection_type):
        inspections = getattr(obj, "prefetched_inspections", None)
        if inspections is None:
            inspections = list(
                obj.inspections.select_related("completed_by").prefetch_related(
                    "photos",
                    "damages",
                    "damages__evidence_photos",
                )
            )

        for inspection in inspections:
            if inspection.inspection_type == inspection_type:
                return inspection
        return None

    def _get_current_deposit(self, obj):
        deposits = getattr(obj, "prefetched_deposits", None)
        if deposits is None:
            return obj.deposits.order_by("-authorized_at", "-created_at", "-id").first()
        return deposits[0] if deposits else None

    def get_deposit_status(self, obj) -> str | None:
        deposit = self._get_current_deposit(obj)
        if not deposit:
            return None
        if deposit.mode == Deposit.Mode.STRIPE_TEST and deposit.status == Deposit.Status.LIBEREE and deposit.stripe_payment_intent_id:
            from payments.models import StripeEvent

            payload = StripeEvent.objects.filter(
                event_type="payment_intent.canceled",
                payload__data__object__id=deposit.stripe_payment_intent_id,
            ).values_list("payload", flat=True).first()
            if payload:
                intent = payload["data"]["object"]
                if "latest_charge" in intent and intent["latest_charge"] is None:
                    return Deposit.Status.ANNULEE
        return deposit.status

    def get_return_charges_editable(self, obj) -> bool:
        if obj.status != Reservation.Status.A_CONTROLER:
            return False
        deposit = self._get_current_deposit(obj)
        if not deposit or deposit.status not in {Deposit.Status.AUTORISEE, Deposit.Status.A_VERIFIER}:
            return False
        if deposit.authorization_expires_at and deposit.authorization_expires_at <= timezone.now():
            return False
        if deposit.currency != "EUR" or (deposit.mode == Deposit.Mode.STRIPE_TEST and not deposit.stripe_payment_intent_id):
            return False
        charges = getattr(obj, "prefetched_additional_charges", None)
        if charges is None:
            charges = obj.additional_charges.all()
        statuses = {charge.status for charge in charges}
        return ReservationAdditionalCharge.Status.VALIDEE not in statuses and (
            obj.return_charges_confirmed_at is None or ReservationAdditionalCharge.Status.PROVISOIRE in statuses
        )

    @extend_schema_field(ReservationManagementInspectionSerializer(allow_null=True))
    def get_departure_inspection(self, obj):
        inspection = self._get_inspection(obj, Inspection.Type.INITIAL)
        if inspection is None:
            return None
        return ReservationManagementInspectionSerializer(inspection, context=self.context).data

    @extend_schema_field(ReservationManagementInspectionSerializer(allow_null=True))
    def get_return_inspection(self, obj):
        inspection = self._get_inspection(obj, Inspection.Type.FINAL)
        if inspection is None:
            return None
        return ReservationManagementInspectionSerializer(inspection, context=self.context).data

    @extend_schema_field(ReservationReturnChargesEstimateSerializer(allow_null=True))
    def get_return_charges_estimate(self, obj):
        departure = self._get_inspection(obj, Inspection.Type.INITIAL)
        returned = self._get_inspection(obj, Inspection.Type.FINAL)
        if returned is None or returned.status != Inspection.Status.TERMINE or returned.completed_at is None:
            return None
        charges = calculate_return_charges(
            scheduled_return=obj.end_at,
            actual_return=returned.completed_at,
            departure_fuel=departure.energy_level_percent if departure and departure.status == Inspection.Status.TERMINE else None,
            return_fuel=returned.energy_level_percent,
        )
        return {
            "delay_seconds": charges.delay.total_seconds(),
            "delay_fee": str(charges.delay_fee),
            "fuel_fee": str(charges.fuel_fee) if charges.fuel_fee is not None else None,
        }

    @extend_schema_field(ReservationManagementPreviousSerializer(allow_null=True))
    def get_previous_reservation(self, obj):
        """Return the closest earlier reservation of the same vehicle, if any.

        Used by the manager detail page to compare the vehicle's previous
        check-in/check-out state with the current one. Read-only lookup: it
        does not alter any reservation/inspection data.
        """

        previous = (
            Reservation.objects.filter(vehicle_id=obj.vehicle_id, start_at__lt=obj.start_at)
            .exclude(pk=obj.pk)
            .select_related("client__user")
            .prefetch_related(
                Prefetch(
                    "inspections",
                    queryset=Inspection.objects.select_related("completed_by").prefetch_related(
                        "photos",
                        "damages",
                        "damages__evidence_photos",
                    ),
                )
            )
            .order_by("-start_at")
            .first()
        )
        if previous is None:
            return None
        return ReservationManagementPreviousSerializer(previous, context=self.context).data

    @extend_schema_field(ReservationManagementInspectionSerializer(allow_null=True))
    def get_vehicle_reference_inspection(self, obj):
        inspections = getattr(obj.vehicle, "prefetched_reference_inspections", None)
        if inspections is None:
            inspection = obj.vehicle.reference_inspections.filter(
                inspection_type=Inspection.Type.REFERENCE,
            ).first()
        else:
            inspection = next(
                (item for item in inspections if item.inspection_type == Inspection.Type.REFERENCE),
                None,
            )
        if inspection is None:
            return None
        return ReservationManagementInspectionSerializer(inspection, context=self.context).data

    @extend_schema_field(InterventionManagementResponseSerializer(many=True))
    def get_interventions(self, obj):
        interventions = getattr(obj, "prefetched_interventions", None)
        if interventions is None:
            interventions = list(
                obj.interventions.select_related(
                    "vehicle",
                    "vehicle__brand",
                    "reservation",
                    "assigned_to",
                    "assigned_to__role",
                    "created_by",
                    "created_by__role",
                )
            )
        return InterventionManagementResponseSerializer(interventions, many=True, context=self.context).data

    @extend_schema_field(ReservationManagementAdditionalChargeSerializer(many=True))
    def get_additional_charges(self, obj):
        charges = getattr(obj, "prefetched_additional_charges", None)
        if charges is None:
            charges = list(obj.additional_charges.order_by("-created_at", "-id"))
        return ReservationManagementAdditionalChargeSerializer(charges, many=True).data


class ReservationManagementCompleteRequestSerializer(serializers.Serializer):
    confirm_vehicle_available = serializers.BooleanField(required=False, default=True)


class ReservationManagementCompleteResponseSerializer(serializers.Serializer):
    message = serializers.CharField(read_only=True)
    reservation = ReservationManagementDetailSerializer(read_only=True)


class ReservationManagementIssueRequestSerializer(serializers.Serializer):
    anomaly_type = serializers.ChoiceField(
        choices=[
            ("MECANIQUE", "Mecanique"),
            ("ACCIDENT", "Accident"),
            ("NETTOYAGE", "Nettoyage"),
            ("AUTRE", "Autre"),
        ]
    )
    comment = serializers.CharField(required=False, allow_blank=True, default="")
    vehicle_status = serializers.ChoiceField(
        choices=[
            Vehicle.Status.MAINTENANCE,
            Vehicle.Status.ACCIDENTE,
            Vehicle.Status.NETTOYAGE,
            Vehicle.Status.A_CONTROLER,
            Vehicle.Status.INDISPONIBLE,
        ]
    )
    evidence_files = serializers.ListField(
        child=serializers.ImageField(),
        required=False,
        allow_empty=True,
    )


class ReservationManagementIssueResponseSerializer(serializers.Serializer):
    message = serializers.CharField(read_only=True)
    reservation = ReservationManagementDetailSerializer(read_only=True)
    intervention = InterventionManagementResponseSerializer(read_only=True, allow_null=True)


class ReservationManagementAdditionalChargeWriteSerializer(serializers.Serializer):
    charge_type = serializers.ChoiceField(choices=ReservationAdditionalCharge.ChargeType.choices)
    amount = serializers.DecimalField(max_digits=10, decimal_places=2, min_value=0)
    justification = serializers.CharField(required=False, allow_blank=True, default="")

    def validate(self, attrs):
        amount = attrs["amount"]
        justification = " ".join(attrs.get("justification", "").split())
        if amount > 0 and not justification:
            raise serializers.ValidationError({"justification": "Une justification est obligatoire pour un montant supérieur à 0 EUR."})
        attrs["justification"] = justification
        return attrs


class ReservationManagementAdditionalChargesUpdateRequestSerializer(serializers.Serializer):
    charges = ReservationManagementAdditionalChargeWriteSerializer(many=True)

    def validate(self, attrs):
        charges = attrs["charges"]
        seen = set()
        duplicate_types = set()
        for item in charges:
            charge_type = item["charge_type"]
            if charge_type in seen:
                duplicate_types.add(charge_type)
            seen.add(charge_type)

        if duplicate_types:
            raise serializers.ValidationError({"charges": [f"Type de frais dupliqué: {value}" for value in sorted(duplicate_types)]})

        required = {choice for choice, _ in ReservationAdditionalCharge.ChargeType.choices}
        missing = sorted(required - seen)
        if missing:
            raise serializers.ValidationError({"charges": [f"Type de frais manquant: {value}" for value in missing]})

        unexpected = sorted(seen - required)
        if unexpected:
            raise serializers.ValidationError({"charges": [f"Type de frais invalide: {value}" for value in unexpected]})

        return attrs


# ==============================================================================
# Decision du gestionnaire suite a une anomalie signalee au check-in ("A verifier")
# ==============================================================================


class ReservationManagementSettlementConfirmationSerializer(ReservationManagementAdditionalChargesUpdateRequestSerializer):
    deposit_id = serializers.IntegerField(min_value=1)
    deposit_amount = serializers.DecimalField(max_digits=10, decimal_places=2, min_value=0)


class ReservationReviewDecisionRequestSerializer(serializers.Serializer):
    decision = serializers.ChoiceField(choices=["PARK", "MAINTENANCE", "UNAVAILABLE"])


class ReservationReviewDecisionResponseSerializer(serializers.Serializer):
    message = serializers.CharField(read_only=True)
    reservation = ReservationManagementDetailSerializer(read_only=True)
    intervention = InterventionManagementResponseSerializer(read_only=True, allow_null=True)


class ReservationDepositReleaseResponseSerializer(serializers.Serializer):
    message = serializers.CharField(read_only=True)
    reservation = ReservationManagementDetailSerializer(read_only=True)
    deposit_status = serializers.CharField(read_only=True)


class ReservationReplacementVehicleSerializer(serializers.Serializer):
    id = serializers.IntegerField(read_only=True)
    brand = serializers.CharField(source="brand.name", read_only=True)
    model_name = serializers.CharField(read_only=True)
    registration_number = serializers.CharField(read_only=True)
    category = serializers.CharField(source="category.name", read_only=True)
    category_daily_rate = serializers.DecimalField(source="category.daily_rate", max_digits=10, decimal_places=2, read_only=True)
    parking_name = serializers.CharField(source="parking_space.parking.name", read_only=True)
    parking_space_number = serializers.CharField(source="parking_space.number", read_only=True)
    main_photo = serializers.SerializerMethodField()

    @extend_schema_field(VehiclePhotoPublicSerializer(allow_null=True))
    def get_main_photo(self, obj):
        photos = list(obj.photos.all())
        primary = next((photo for photo in photos if photo.is_primary), None)
        photo = primary or (photos[0] if photos else None)
        if photo is None:
            return None
        return VehiclePhotoPublicSerializer(photo, context=self.context).data


class ReservationReassignRequestSerializer(serializers.Serializer):
    vehicle_id = serializers.IntegerField(min_value=1)


class ReservationReassignResponseSerializer(serializers.Serializer):
    message = serializers.CharField(read_only=True)
    reservation = ReservationManagementDetailSerializer(read_only=True)


class ReservationUnavailableCancellationResponseSerializer(serializers.Serializer):
    message = serializers.CharField(read_only=True)
    reservation = ReservationManagementDetailSerializer(read_only=True)
    refund_initiated = serializers.BooleanField(read_only=True)
