from __future__ import annotations

import json
from datetime import datetime, time

from django.utils import timezone

from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from accounts.models import User
from interventions.models import Intervention, InterventionWorkPeriod, TechnicalInspection, TechnicalPhoto
from reservations.models import Reservation
from vehicles.models import Vehicle


class InterventionManagementCreateSerializer(serializers.Serializer):
    vehicle_id = serializers.IntegerField(required=True)
    reservation_id = serializers.IntegerField(required=False, allow_null=True)
    type = serializers.ChoiceField(choices=Intervention.Type.choices, required=True, source="intervention_type")
    description = serializers.CharField(required=False, allow_blank=True, default="")

    def validate_vehicle_id(self, value):
        if not Vehicle.objects.filter(pk=value).exists():
            raise serializers.ValidationError("Le vehicule demande est introuvable.")
        return value

    def validate_reservation_id(self, value):
        if value is None:
            return value
        if not Reservation.objects.filter(pk=value).exists():
            raise serializers.ValidationError("La reservation demandee est introuvable.")
        return value


class InterventionManagementAssignSerializer(serializers.Serializer):
    assigned_user_id = serializers.IntegerField(required=True)

    def validate_assigned_user_id(self, value):
        if not User.objects.filter(pk=value).exists():
            raise serializers.ValidationError("L'utilisateur assigne est introuvable.")
        return value

class InterventionDecisionSerializer(serializers.Serializer):
    decision = serializers.ChoiceField(choices=Intervention.Decision.choices)
    comment = serializers.CharField(required=False, allow_blank=True, default="")
    assigned_user_id = serializers.IntegerField(required=False, min_value=1)
    planned_start_date = serializers.DateField(required=False)
    planned_end_date = serializers.DateField(required=False)
    description = serializers.CharField(required=False, allow_blank=True, default="")

    def validate(self, attrs):
        planning_decisions = {
            Intervention.Decision.PLAN_MAINTENANCE,
            Intervention.Decision.PLAN_CLEANING,
        }
        if attrs["decision"] not in planning_decisions:
            return attrs
        if "planned_start_at" in self.initial_data or "planned_end_at" in self.initial_data:
            raise serializers.ValidationError(
                "Les horaires ne sont pas modifiables ; veuillez fournir uniquement les dates."
            )
        start_date = attrs.pop("planned_start_date", None)
        end_date = attrs.pop("planned_end_date", None)
        if start_date is None or end_date is None:
            raise serializers.ValidationError({"planned_end_date": "Les dates prévues sont obligatoires."})
        if end_date < start_date:
            raise serializers.ValidationError(
                {"planned_end_date": "La date de fin prévue ne peut pas être antérieure à la date de début."}
            )
        current_timezone = timezone.get_current_timezone()
        attrs["planned_start_at"] = timezone.make_aware(
            datetime.combine(start_date, time(10, 0)),
            current_timezone,
        )
        attrs["planned_end_at"] = timezone.make_aware(
            datetime.combine(end_date, time(22, 0)),
            current_timezone,
        )
        return attrs


class InterventionManagementPlanSerializer(serializers.Serializer):
    vehicle_id = serializers.IntegerField(min_value=1)
    type = serializers.ChoiceField(choices=Intervention.Type.choices, source="intervention_type")
    assigned_user_id = serializers.IntegerField(min_value=1)
    planned_start_date = serializers.DateField()
    planned_end_date = serializers.DateField()
    description = serializers.CharField(allow_blank=False, trim_whitespace=True)

    def validate(self, attrs):
        if "planned_start_at" in self.initial_data or "planned_end_at" in self.initial_data:
            raise serializers.ValidationError(
                "Les horaires ne sont pas modifiables ; veuillez fournir uniquement les dates."
            )
        start_date = attrs.pop("planned_start_date")
        end_date = attrs.pop("planned_end_date")
        if end_date < start_date:
            raise serializers.ValidationError({"planned_end_date": "La date de fin prévue ne peut pas être antérieure à la date de début."})
        current_timezone = timezone.get_current_timezone()
        attrs["planned_start_at"] = timezone.make_aware(
            datetime.combine(start_date, time(10, 0)),
            current_timezone,
        )
        attrs["planned_end_at"] = timezone.make_aware(
            datetime.combine(end_date, time(22, 0)),
            current_timezone,
        )
        if attrs["planned_end_at"] <= attrs["planned_start_at"]:
            raise serializers.ValidationError({"planned_end_at": "La fin prévue doit être postérieure au début prévu."})
        return attrs


class InterventionAssigneeSummarySerializer(serializers.Serializer):
    id = serializers.IntegerField(read_only=True)
    email = serializers.EmailField(read_only=True)
    first_name = serializers.CharField(read_only=True)
    last_name = serializers.CharField(read_only=True)
    role = serializers.CharField(source="role.code", read_only=True)


class InterventionAssignableUserSerializer(serializers.Serializer):
    id = serializers.IntegerField(read_only=True)
    email = serializers.EmailField(read_only=True)
    first_name = serializers.CharField(read_only=True)
    last_name = serializers.CharField(read_only=True)
    role = serializers.CharField(source="role.code", read_only=True)


class InterventionVehicleSummarySerializer(serializers.Serializer):
    id = serializers.IntegerField(read_only=True)
    registration_number = serializers.CharField(read_only=True)
    brand = serializers.CharField(source="brand.name", read_only=True)
    model_name = serializers.CharField(read_only=True)
    color = serializers.CharField(read_only=True)
    status = serializers.CharField(read_only=True)
    parking_name = serializers.CharField(source="parking_space.parking.name", read_only=True)
    parking_space_number = serializers.CharField(source="parking_space.number", read_only=True)


class InterventionReservationSummarySerializer(serializers.Serializer):
    id = serializers.IntegerField(read_only=True)
    reference = serializers.CharField(read_only=True)


class TechnicalPhotoSummarySerializer(serializers.ModelSerializer):
    class Meta:
        model = TechnicalPhoto
        fields = ["id", "file", "caption", "created_at"]


class TechnicalInspectionSummarySerializer(serializers.ModelSerializer):
    photos = TechnicalPhotoSummarySerializer(many=True, read_only=True)

    class Meta:
        model = TechnicalInspection
        fields = ["id", "phase", "mileage", "energy_level_percent", "observations", "created_at", "photos"]


class InterventionWorkPeriodSerializer(serializers.ModelSerializer):
    class Meta:
        model = InterventionWorkPeriod
        fields = ["id", "started_at", "ended_at"]


class InterventionManagementResponseSerializer(serializers.ModelSerializer):
    type = serializers.CharField(source="intervention_type", read_only=True)
    vehicle = InterventionVehicleSummarySerializer(read_only=True)
    reservation = InterventionReservationSummarySerializer(read_only=True, allow_null=True)
    assigned_to = InterventionAssigneeSummarySerializer(read_only=True, allow_null=True)
    created_by = InterventionAssigneeSummarySerializer(read_only=True)
    check_in = serializers.SerializerMethodField()
    check_out = serializers.SerializerMethodField()
    work_data = serializers.SerializerMethodField()
    final_report = serializers.SerializerMethodField()
    work_periods = InterventionWorkPeriodSerializer(many=True, read_only=True)

    class Meta:
        model = Intervention
        fields = [
            "id",
            "reference",
            "type",
            "intervention_type",
            "status",
            "description",
            "cancellation_reason",
            "cancelled_at",
            "vehicle",
            "reservation",
            "assigned_to",
            "created_by",
            "check_in",
            "check_out",
            "estimated_cost",
            "planned_start_at",
            "planned_end_at",
            "started_at",
            "completed_at",
            "decision",
            "decided_at",
            "decided_by",
            "decision_comment",
            "work_data",
            "work_periods",
            "final_report",
            "created_at",
            "updated_at",
        ]

    @extend_schema_field(TechnicalInspectionSummarySerializer(allow_null=True))
    def get_check_in(self, obj):
        technical_inspection = obj.technical_inspections.filter(phase=TechnicalInspection.Phase.INITIAL).order_by("id").first()
        if technical_inspection is None:
            technical_inspection = obj.technical_inspections.order_by("id").first()
        if technical_inspection is None:
            return None
        return TechnicalInspectionSummarySerializer(technical_inspection, context=self.context).data

    @extend_schema_field(TechnicalInspectionSummarySerializer(allow_null=True))
    def get_check_out(self, obj):
        technical_inspection = obj.technical_inspections.filter(phase=TechnicalInspection.Phase.FINAL).order_by("id").first()
        if technical_inspection is None:
            return None
        return TechnicalInspectionSummarySerializer(technical_inspection, context=self.context).data

    @extend_schema_field(OpenApiTypes.ANY)
    def get_work_data(self, obj):
        if not obj.report:
            return None

        try:
            payload = json.loads(obj.report)
        except (TypeError, ValueError):
            return None

        if not isinstance(payload, dict):
            return None

        return payload.get("work_in_progress")

    @extend_schema_field(OpenApiTypes.ANY)
    def get_final_report(self, obj):
        if not obj.report:
            return None

        try:
            payload = json.loads(obj.report)
        except (TypeError, ValueError):
            return None

        if not isinstance(payload, dict):
            return None

        return payload.get("final_report")


class InterventionWorkerPhotoCreateSerializer(serializers.Serializer):
    file = serializers.ImageField(required=True)
    caption = serializers.CharField(required=False, allow_blank=True, default="")


class InterventionWorkerPhotoResponseSerializer(serializers.Serializer):
    id = serializers.IntegerField(read_only=True)
    file = serializers.ImageField(read_only=True)
    caption = serializers.CharField(read_only=True)
    created_at = serializers.DateTimeField(read_only=True)


class InterventionWorkerCompleteSerializer(serializers.Serializer):
    report = serializers.CharField(required=False, allow_blank=True, default="")


class InterventionWorkerWorkSerializer(serializers.Serializer):
    work_data = serializers.JSONField(required=True)
    estimated_cost = serializers.DecimalField(max_digits=10, decimal_places=2, required=False, allow_null=True)


class InterventionWorkerCheckOutSerializer(serializers.Serializer):
    final_mileage = serializers.IntegerField(min_value=0, required=True)
    final_vehicle_state = serializers.CharField(required=False, allow_blank=True, default="")
    conclusions = serializers.CharField(required=False, allow_blank=True, default="")
    final_energy_level_percent = serializers.IntegerField(min_value=0, max_value=100, required=False, default=0)
    vehicle_operational = serializers.BooleanField(required=False, allow_null=True)
    vehicle_clean = serializers.BooleanField(required=False, allow_null=True)
    new_intervention_needed = serializers.BooleanField(required=False, default=False)
    final_comment = serializers.CharField(required=False, allow_blank=True, default="")
    anomaly_present = serializers.BooleanField(required=False, default=False)
    anomaly_description = serializers.CharField(required=False, allow_blank=True, default="")
    anomaly_severity = serializers.ChoiceField(choices=["ACCEPTABLE", "GRAVE"], required=False, allow_blank=True)

    def validate(self, attrs):
        if attrs["anomaly_present"]:
            if not attrs.get("anomaly_description", "").strip():
                raise serializers.ValidationError({"anomaly_description": "La description de l'anomalie est obligatoire."})
            if not attrs.get("anomaly_severity"):
                raise serializers.ValidationError({"anomaly_severity": "La gravite de l'anomalie est obligatoire."})
        return attrs


class InterventionWorkerCheckInSerializer(serializers.Serializer):
    mileage = serializers.IntegerField(min_value=0, required=True)
    observations = serializers.CharField(required=False, allow_blank=True, default="")
    vehicle_condition = serializers.CharField(required=False, allow_blank=True, default="")
    cleanliness_state = serializers.CharField(required=False, allow_blank=True, default="")
    energy_level_percent = serializers.IntegerField(min_value=0, max_value=100, required=False, default=0)
    cleanliness_notes = serializers.CharField(required=False, allow_blank=True, default="")
    anomaly_present = serializers.BooleanField(required=False, default=False)
    anomaly_description = serializers.CharField(required=False, allow_blank=True, default="")
    anomaly_severity = serializers.ChoiceField(choices=["ACCEPTABLE", "GRAVE"], required=False, allow_blank=True)

    def validate(self, attrs):
        if attrs["anomaly_present"]:
            if not attrs.get("anomaly_description", "").strip():
                raise serializers.ValidationError({"anomaly_description": "La description de l'anomalie est obligatoire."})
            if not attrs.get("anomaly_severity"):
                raise serializers.ValidationError({"anomaly_severity": "La gravite de l'anomalie est obligatoire."})
        return attrs


class InterventionWorkerInterruptSerializer(serializers.Serializer):
    reason_type = serializers.ChoiceField(
        choices=[
            ("vehicule_accidente", "Vehicule accidente"),
            ("probleme_securite", "Probleme de securite"),
            ("vehicule_inaccessible", "Vehicule inaccessible"),
            ("vehicule_non_deplacable", "Vehicule non deplacable"),
            ("mauvais_vehicule", "Mauvais vehicule"),
            ("autre", "Autre"),
        ],
        required=True,
    )
    reason_detail = serializers.CharField(required=False, allow_blank=True, default="")
    photo = serializers.ImageField(required=False)
