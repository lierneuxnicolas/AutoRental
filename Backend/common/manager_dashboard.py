from django.db.models import Q, Sum
from django.utils import timezone
from drf_spectacular.utils import extend_schema, inline_serializer
from rest_framework import serializers
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.models import ClientDocument, User
from accounts.permissions import IsManagerOrAdministrator
from interventions.models import Intervention
from invoicing.models import Invoice
from reservations.models import Reservation
from vehicles.services.availability import get_currently_available_vehicles


class ManagerDashboardView(APIView):
    permission_classes = [IsAuthenticated, IsManagerOrAdministrator]

    @extend_schema(responses=inline_serializer(
        name="ManagerDashboard",
        fields={
            "pending_documents": serializers.IntegerField(min_value=0),
            "available_vehicles": serializers.IntegerField(min_value=0),
            "reservations_to_check": serializers.IntegerField(min_value=0),
            "active_users": serializers.IntegerField(min_value=0),
            "open_interventions": serializers.IntegerField(min_value=0),
            "revenue": inline_serializer(name="ManagerDashboardRevenue", fields={
                "amount": serializers.CharField(),
                "year_amount": serializers.CharField(),
                "currency": serializers.ChoiceField(choices=["EUR"]),
                "period_start": serializers.DateField(),
                "year_period_start": serializers.DateField(),
                "period_end": serializers.DateField(),
            }),
        },
    ))
    def get(self, request):
        now = timezone.now()
        today = timezone.localdate(now)
        month_start = today.replace(day=1)
        year_start = today.replace(month=1, day=1)
        # Le sous-total intègre les corrections portées sur les factures, hors TVA.
        revenue = Invoice.objects.filter(
            status__in=(Invoice.Status.ISSUED, Invoice.Status.PAID),
            currency="EUR",
            issue_date__range=(year_start, today),
        ).aggregate(
            month=Sum("subtotal", filter=Q(issue_date__gte=month_start), default=0),
            year=Sum("subtotal", default=0),
        )
        return Response({
            "pending_documents": ClientDocument.objects.filter(
                status=ClientDocument.Status.EN_ATTENTE, is_active=True,
            ).count(),
            "available_vehicles": get_currently_available_vehicles(at=now).count(),
            "reservations_to_check": Reservation.objects.filter(status=Reservation.Status.A_CONTROLER).count(),
            "active_users": User.objects.filter(is_active=True).count(),
            "open_interventions": Intervention.objects.exclude(
                status__in=(Intervention.Status.TERMINEE, Intervention.Status.ANNULEE),
            ).count(),
            "revenue": {
                "amount": f"{revenue['month']:.2f}",
                "year_amount": f"{revenue['year']:.2f}",
                "currency": "EUR",
                "period_start": month_start.isoformat(),
                "year_period_start": year_start.isoformat(),
                "period_end": today.isoformat(),
            },
        }, headers={"Cache-Control": "private, no-store"})
