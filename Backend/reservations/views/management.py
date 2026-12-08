"""
Point 39F: Consultation des réservations par le gestionnaire-comptable et l'administrateur.

Endpoints:
- GET /api/v1/management/reservations/
- GET /api/v1/management/reservations/{id}/

Permissions:
- IsAuthenticated
- IsManagerOrAdministrator

Exclut:
- Clients
- Mécaniciens
- Nettoyeurs
- Anonymes

Note sur les mécaniciens et nettoyeurs:
Les informations utiles leur seront exposées uniquement via:
- Leurs interventions attribuées
- Un serializer limité
Aucun endpoint général n'est créé pour eux.
"""

from django.db.models import Prefetch, Q
from django_filters import rest_framework as filters
from drf_spectacular.utils import OpenApiParameter, OpenApiResponse, extend_schema, inline_serializer
from rest_framework import generics, serializers, status
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from accounts.permissions import IsManagerOrAdministrator
from common.pagination import ManagerPagination
from inspections.models import Inspection
from interventions.models import Intervention
from notifications.models import Notification
from payments.models import Deposit
from reservations.models import Reservation
from reservations.services.expiration import expire_missed_reservations
from reservations.serializers.management import (
    ReservationManagementDetailSerializer,
    ReservationManagementCompleteRequestSerializer,
    ReservationManagementCompleteResponseSerializer,
    ReservationManagementIssueRequestSerializer,
    ReservationManagementIssueResponseSerializer,
    ReservationManagementListSerializer,
    ReservationReassignRequestSerializer,
    ReservationReassignResponseSerializer,
    ReservationReplacementVehicleSerializer,
    ReservationUnavailableCancellationResponseSerializer,
    ReservationReviewDecisionRequestSerializer,
    ReservationReviewDecisionResponseSerializer,
    ReservationDepositReleaseResponseSerializer,
    ReservationManagementAdditionalChargesUpdateRequestSerializer,
    ReservationManagementSettlementConfirmationSerializer,
)
from reservations.services import ReservationCompletionError, complete_reservation, report_return_issue
from reservations.services.completion import (
    assert_return_settlement_matches_confirmation,
    confirm_return_charges,
    get_return_closure_readiness,
)
from reservations.services.additional_charges import (
    ReservationAdditionalChargesError,
    get_positive_provisional_additional_charges_total,
    save_provisional_additional_charges,
)
from reservations.services.reassignment import (
    ReservationReassignmentError,
    get_replacement_vehicles,
    reassign_reservation,
)
from reservations.services.cancellation import CancellationError, cancel_reservation
from reservations.services.review import ReservationReviewError, resolve_reservation_review
from payments.services.deposits import (
    DepositReleaseError,
    DepositSettlementOperationError,
    release_reservation_deposit_for_management,
    settle_reservation_deposit,
)


ErrorDetailResponseSerializer = OpenApiResponse(description="Erreur de validation ou d'autorisation.")


class ReservationManagementPagination(ManagerPagination):
    """Pagination dédiée au management pour exposer proprement page_size."""

    page_size_query_param = "page_size"
    max_page_size = 100


# ==============================================================================
# Filtres personnalisés pour la liste management
# ==============================================================================


class ReservationManagementFilterSet(filters.FilterSet):
    """
    Filtres pour la consultation des réservations par le management.

    Supported filters:
    - status: statut de la réservation
    - vehicle: ID du véhicule
    - client: ID du client
    - start_at_from: début de période (>=)
    - start_at_to: début de période (<=)
    - end_at_from: fin de période (>=)
    - end_at_to: fin de période (<=)
    - reference: recherche par référence (icontains)
    - client_email: recherche par email du client (icontains)
    - client_first_name: recherche par prénom du client (icontains)
    - client_last_name: recherche par nom du client (icontains)
    - vehicle_registration_plate: recherche par immatriculation (icontains)
    """

    # Filtres exacts
    status = filters.CharFilter(field_name="status", lookup_expr="exact")
    cancellation_source = filters.CharFilter(field_name="cancellation_source", lookup_expr="exact")
    vehicle = filters.NumberFilter(field_name="vehicle_id", lookup_expr="exact")
    client = filters.NumberFilter(field_name="client_id", lookup_expr="exact")
    start_at = filters.DateTimeFilter(field_name="start_at", lookup_expr="exact")
    end_at = filters.DateTimeFilter(field_name="end_at", lookup_expr="exact")

    # Filtres de période
    start_at_from = filters.DateTimeFilter(field_name="start_at", lookup_expr="gte")
    start_at_to = filters.DateTimeFilter(field_name="start_at", lookup_expr="lte")
    end_at_from = filters.DateTimeFilter(field_name="end_at", lookup_expr="gte")
    end_at_to = filters.DateTimeFilter(field_name="end_at", lookup_expr="lte")

    # Recherche texte
    reference = filters.CharFilter(field_name="reference", lookup_expr="icontains")
    client_email = filters.CharFilter(field_name="client__user__email", lookup_expr="icontains")
    client_first_name = filters.CharFilter(field_name="client__user__first_name", lookup_expr="icontains")
    client_last_name = filters.CharFilter(field_name="client__user__last_name", lookup_expr="icontains")
    vehicle_registration_plate = filters.CharFilter(field_name="vehicle__registration_number", lookup_expr="icontains")
    vehicle_search = filters.CharFilter(method="filter_vehicle_search")

    def filter_vehicle_search(self, queryset, name, value):
        cleaned_value = (value or "").strip()
        if not cleaned_value:
            return queryset
        return queryset.filter(
            Q(vehicle__brand__name__icontains=cleaned_value)
            | Q(vehicle__model_name__icontains=cleaned_value)
            | Q(vehicle__registration_number__icontains=cleaned_value)
        )

    class Meta:
        model = Reservation
        fields = []  # Tous les filtres sont définis ci-dessus


# ==============================================================================
# Vue de liste des réservations pour le management
# ==============================================================================


class ReservationManagementListView(generics.ListAPIView):
    """
    Liste toutes les réservations avec filtres et recherche.

    Permissions:
    - IsAuthenticated: l'utilisateur doit être connecté
    - IsManagerOrAdministrator: rôle GESTIONNAIRE_COMPTABLE ou ADMINISTRATEUR

    Filtres supportés:
    - status: Filtrer par statut de réservation
    - vehicle: Filtrer par ID du véhicule
    - client: Filtrer par ID du client
    - start_at / end_at: Filtrer par date exacte de début/fin de réservation
    - start_at_from/start_at_to: Filtrer par date de début de réservation
    - end_at_from/end_at_to: Filtrer par date de fin de réservation

    Recherche supportée:
    - search: Recherche globale sur référence, email, prénom, nom, immatriculation
    - reference/client_email/client_first_name/client_last_name/vehicle_registration_plate: recherche ciblée (contient)

    Ordering supporté:
    - created_at, -created_at
    - start_at, -start_at
    - rental_amount, -rental_amount

    Pagination:
    - Page size: 100 pour le gestionnaire, 20 pour les autres rôles autorisés (ajustable).

    Sécurité des données:
    - Aucun mot de passe exposé
    - Aucun numéro complet de document d'identité
    - Aucun fichier de document
    - Aucune donnée bancaire
    """

    permission_classes = [IsAuthenticated, IsManagerOrAdministrator]
    serializer_class = ReservationManagementListSerializer
    pagination_class = ReservationManagementPagination
    filterset_class = ReservationManagementFilterSet
    search_fields = [
        "reference",
        "client__user__email",
        "client__user__first_name",
        "client__user__last_name",
        "vehicle__brand__name",
        "vehicle__model_name",
        "vehicle__registration_number",
    ]
    ordering_fields = ["created_at", "start_at", "rental_amount"]
    ordering = ["-created_at"]

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return Reservation.objects.none()

        expire_missed_reservations()

        return Reservation.objects.exclude(Reservation.unlisted_filter()).select_related(
            "client",
            "client__user",
            "vehicle",
            "vehicle__brand",
            "vehicle__category",
            "vehicle__parking_space",
            "vehicle__parking_space__parking",
        ).prefetch_related(
            "invoices",
            "vehicle__photos",
            Prefetch(
                "vehicle__reference_inspections",
                queryset=Inspection.objects.select_related("completed_by").prefetch_related(
                    "photos",
                    "damages",
                    "damages__evidence_photos",
                ),
                to_attr="prefetched_reference_inspections",
            ),
            Prefetch(
                "inspections",
                queryset=Inspection.objects.filter(inspection_type=Inspection.Type.INITIAL).prefetch_related("damages"),
                to_attr="prefetched_inspections",
            ),
        ).order_by(*self.ordering)

    @extend_schema(
        tags=["Reservation Management"],
        description=(
            "Liste paginée de toutes les réservations pour le gestionnaire-comptable et l'administrateur. "
            "Accès refusé aux clients, mécaniciens, nettoyeurs et utilisateurs anonymes. "
            "Les mécaniciens/nettoyeurs consomment uniquement les données nécessaires via leurs interventions attribuées "
            "et un serializer limité."
        ),
        parameters=[
            OpenApiParameter(
                name="status",
                type=str,
                location=OpenApiParameter.QUERY,
                required=False,
                description="Filtrer par statut de réservation (exact match).",
            ),
            OpenApiParameter(
                name="vehicle",
                type=int,
                location=OpenApiParameter.QUERY,
                required=False,
                description="Filtrer par ID du véhicule.",
            ),
            OpenApiParameter(
                name="client",
                type=int,
                location=OpenApiParameter.QUERY,
                required=False,
                description="Filtrer par ID du client.",
            ),
            OpenApiParameter(
                name="start_at",
                type=str,
                location=OpenApiParameter.QUERY,
                required=False,
                description="Filtrer par date de début exacte. Format: ISO 8601 datetime.",
            ),
            OpenApiParameter(
                name="end_at",
                type=str,
                location=OpenApiParameter.QUERY,
                required=False,
                description="Filtrer par date de fin exacte. Format: ISO 8601 datetime.",
            ),
            OpenApiParameter(
                name="start_at_from",
                type=str,
                location=OpenApiParameter.QUERY,
                required=False,
                description="Filtrer par date de début (>=). Format: ISO 8601 datetime.",
            ),
            OpenApiParameter(
                name="start_at_to",
                type=str,
                location=OpenApiParameter.QUERY,
                required=False,
                description="Filtrer par date de début (<=). Format: ISO 8601 datetime.",
            ),
            OpenApiParameter(
                name="end_at_from",
                type=str,
                location=OpenApiParameter.QUERY,
                required=False,
                description="Filtrer par date de fin (>=). Format: ISO 8601 datetime.",
            ),
            OpenApiParameter(
                name="end_at_to",
                type=str,
                location=OpenApiParameter.QUERY,
                required=False,
                description="Filtrer par date de fin (<=). Format: ISO 8601 datetime.",
            ),
            OpenApiParameter(
                name="search",
                type=str,
                location=OpenApiParameter.QUERY,
                required=False,
                description="Recherche globale (référence, email client, prénom, nom, immatriculation).",
            ),
            OpenApiParameter(
                name="reference",
                type=str,
                location=OpenApiParameter.QUERY,
                required=False,
                description="Rechercher par référence (contient).",
            ),
            OpenApiParameter(
                name="client_email",
                type=str,
                location=OpenApiParameter.QUERY,
                required=False,
                description="Rechercher par email du client (contient).",
            ),
            OpenApiParameter(
                name="client_first_name",
                type=str,
                location=OpenApiParameter.QUERY,
                required=False,
                description="Rechercher par prénom du client (contient).",
            ),
            OpenApiParameter(
                name="client_last_name",
                type=str,
                location=OpenApiParameter.QUERY,
                required=False,
                description="Rechercher par nom du client (contient).",
            ),
            OpenApiParameter(
                name="vehicle_registration_plate",
                type=str,
                location=OpenApiParameter.QUERY,
                required=False,
                description="Rechercher par immatriculation du véhicule (contient).",
            ),
            OpenApiParameter(
                name="ordering",
                type=str,
                location=OpenApiParameter.QUERY,
                required=False,
                description="Tri autorisé: created_at, -created_at, start_at, -start_at, rental_amount, -rental_amount.",
            ),
            OpenApiParameter(
                name="page",
                type=int,
                location=OpenApiParameter.QUERY,
                required=False,
                description="Numéro de page (pagination).",
            ),
            OpenApiParameter(
                name="page_size",
                type=int,
                location=OpenApiParameter.QUERY,
                required=False,
                description="Nombre d'éléments par page.",
            ),
        ],
        responses={
            401: ErrorDetailResponseSerializer,
            403: ErrorDetailResponseSerializer,
        },
    )
    def get(self, request, *args, **kwargs):
        return super().get(request, *args, **kwargs)


# ==============================================================================
# Vue de détail d'une réservation pour le management
# ==============================================================================


class ReservationManagementDetailView(generics.RetrieveAPIView):
    """
    Consulte les détails complets d'une réservation.

    Permissions:
    - IsAuthenticated: l'utilisateur doit être connecté
    - IsManagerOrAdministrator: rôle GESTIONNAIRE_COMPTABLE ou ADMINISTRATEUR

    Retourne:
    - Informations de réservation complètes
    - Résumé du client (email, nom, prénom, statut du profil)
    - Résumé du véhicule (marque, modèle, immatriculation, etc.)
    - Dates de confirmation/annulation
    - Motif d'annulation (si applicable)
    - Montants (location, caution)

    Sécurité des données:
    - Aucun mot de passe exposé
    - Aucun numéro complet de document d'identité
    - Aucun fichier de document
    - Aucune donnée bancaire
    """

    permission_classes = [IsAuthenticated, IsManagerOrAdministrator]
    serializer_class = ReservationManagementDetailSerializer
    lookup_field = "id"
    lookup_url_kwarg = "pk"

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return Reservation.objects.none()

        expire_missed_reservations()

        return Reservation.objects.select_related(
            "client",
            "client__user",
            "vehicle",
            "vehicle__brand",
            "vehicle__category",
            "vehicle__parking_space",
            "vehicle__parking_space__parking",
        ).prefetch_related(
            "invoices",
            "vehicle__photos",
            Prefetch(
                "inspections",
                queryset=Inspection.objects.select_related("completed_by").prefetch_related(
                    "photos",
                    "damages",
                    "damages__evidence_photos",
                ),
                to_attr="prefetched_inspections",
            ),
            Prefetch(
                "deposits",
                queryset=Deposit.objects.order_by("-authorized_at", "-created_at", "-id"),
                to_attr="prefetched_deposits",
            ),
            Prefetch(
                "interventions",
                queryset=Intervention.objects.select_related(
                    "vehicle",
                    "vehicle__brand",
                    "reservation",
                    "assigned_to",
                    "assigned_to__role",
                    "created_by",
                    "created_by__role",
                ),
                to_attr="prefetched_interventions",
            ),
            Prefetch(
                "additional_charges",
                to_attr="prefetched_additional_charges",
            ),
        )

    @extend_schema(
        tags=["Reservation Management"],
        description=(
            "Récupère les détails d'une réservation pour le gestionnaire-comptable et l'administrateur. "
            "Aucun mot de passe, document d'identité complet, fichier de document ou donnée bancaire n'est exposé. "
            "Accès refusé aux clients, mécaniciens, nettoyeurs et anonymes."
        ),
        responses={
            200: ReservationManagementDetailSerializer,
            401: ErrorDetailResponseSerializer,
            403: ErrorDetailResponseSerializer,
            404: ErrorDetailResponseSerializer,
        },
    )
    def get(self, request, *args, **kwargs):
        return super().get(request, *args, **kwargs)


class ReservationReplacementVehicleListView(generics.GenericAPIView):
    permission_classes = [IsAuthenticated, IsManagerOrAdministrator]
    serializer_class = ReservationReplacementVehicleSerializer

    def get(self, request, pk):
        reservation = generics.get_object_or_404(
            Reservation.objects.select_related("vehicle", "vehicle__category"),
            pk=pk,
        )
        try:
            vehicles = get_replacement_vehicles(reservation=reservation)
        except ReservationReassignmentError as error:
            return Response({"code": error.code, "detail": str(error)}, status=error.http_status)

        return Response(
            ReservationReplacementVehicleSerializer(vehicles, many=True, context={"request": request}).data,
            status=status.HTTP_200_OK,
        )


class ReservationReassignView(generics.GenericAPIView):
    permission_classes = [IsAuthenticated, IsManagerOrAdministrator]
    serializer_class = ReservationReassignRequestSerializer

    def post(self, request, pk):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            reservation = reassign_reservation(
                reservation_id=pk,
                new_vehicle_id=serializer.validated_data["vehicle_id"],
                actor=request.user,
            )
        except ReservationReassignmentError as error:
            return Response({"code": error.code, "detail": str(error)}, status=error.http_status)

        reservation = ReservationManagementDetailView().get_queryset().get(pk=reservation.pk)
        payload = {
            "message": "Réservation réaffectée avec succès.",
            "reservation": reservation,
        }
        return Response(
            ReservationReassignResponseSerializer(payload, context={"request": request}).data,
            status=status.HTTP_200_OK,
        )


class ReservationManagementCancellationView(generics.GenericAPIView):
    permission_classes = [IsAuthenticated, IsManagerOrAdministrator]
    serializer_class = ReservationUnavailableCancellationResponseSerializer

    def post(self, request, pk):
        reservation = generics.get_object_or_404(
            Reservation.objects.select_related("client", "client__user", "vehicle"),
            pk=pk,
        )
        if reservation.status != Reservation.Status.CONFIRMEE:
            return Response(
                {
                    "code": "CANNOT_CANCEL",
                    "detail": "Seule une réservation confirmée peut être annulée par le gestionnaire.",
                },
                status=status.HTTP_409_CONFLICT,
            )

        try:
            reservation = cancel_reservation(
                reservation=reservation,
                requested_by=request.user,
                reason="Réservation annulée par le gestionnaire",
                cancellation_source=Reservation.CancellationSource.MANAGER,
            )
        except CancellationError as error:
            payload = {"code": error.code, "detail": error.message}
            if error.details:
                payload["details"] = error.details
            return Response(payload, status=status.HTTP_409_CONFLICT)

        refund_initiated = reservation.cancellation_financials.refundable_amount > 0
        reservation = ReservationManagementDetailView().get_queryset().get(pk=reservation.pk)
        return Response(
            ReservationUnavailableCancellationResponseSerializer(
                {
                    "message": "Réservation annulée par le gestionnaire.",
                    "reservation": reservation,
                    "refund_initiated": refund_initiated,
                },
                context={"request": request},
            ).data,
            status=status.HTTP_200_OK,
        )


class ReservationUnavailableCancellationView(generics.GenericAPIView):
    permission_classes = [IsAuthenticated, IsManagerOrAdministrator]
    serializer_class = ReservationUnavailableCancellationResponseSerializer

    def post(self, request, pk):
        reservation = generics.get_object_or_404(
            Reservation.objects.select_related("client", "client__user", "vehicle", "vehicle__category"),
            pk=pk,
        )
        try:
            if get_replacement_vehicles(reservation=reservation).exists():
                return Response(
                    {
                        "code": "REPLACEMENT_AVAILABLE",
                        "detail": "Un véhicule de remplacement est encore disponible pour cette période.",
                    },
                    status=status.HTTP_409_CONFLICT,
                )
        except ReservationReassignmentError as error:
            return Response({"code": error.code, "detail": str(error)}, status=error.http_status)

        try:
            reservation = cancel_reservation(
                reservation=reservation,
                requested_by=request.user,
                reason="Véhicule indisponible — aucun remplacement disponible",
                allow_reassignment_required=True,
                cancellation_source=Reservation.CancellationSource.MANAGER,
            )
        except CancellationError as error:
            payload = {"code": error.code, "detail": error.message}
            if error.details:
                payload["details"] = error.details
            return Response(payload, status=status.HTTP_409_CONFLICT)

        refund_initiated = reservation.cancellation_financials.refundable_amount > 0
        reservation = ReservationManagementDetailView().get_queryset().get(pk=reservation.pk)
        payload = {
            "message": "Réservation annulée.",
            "reservation": reservation,
            "refund_initiated": refund_initiated,
        }
        return Response(
            ReservationUnavailableCancellationResponseSerializer(payload, context={"request": request}).data,
            status=status.HTTP_200_OK,
        )


class ReservationVehicleUnavailableCancellationView(generics.GenericAPIView):
    permission_classes = [IsAuthenticated, IsManagerOrAdministrator]
    serializer_class = ReservationUnavailableCancellationResponseSerializer

    def post(self, request, pk):
        reservation = generics.get_object_or_404(
            Reservation.objects.select_related("client", "client__user", "vehicle", "vehicle__brand"),
            pk=pk,
        )
        if not Notification.objects.filter(
            notification_type=Notification.NotificationType.INTERVENTION_OVERRUN,
            related_object_type="reservation",
            related_object_id=reservation.id,
        ).exists():
            return Response(
                {
                    "code": "OVERRUN_NOT_DETECTED",
                    "detail": "Cette réservation n'est pas signalée comme impactée par une intervention mécanique prolongée.",
                },
                status=status.HTTP_409_CONFLICT,
            )
        try:
            reservation = cancel_reservation(
                reservation=reservation,
                requested_by=request.user,
                reason="Véhicule indisponible en raison d’une intervention mécanique prolongée",
                vehicle_unavailable=True,
                cancellation_source=Reservation.CancellationSource.MANAGER,
            )
        except CancellationError as error:
            payload = {"code": error.code, "detail": error.message}
            if error.details:
                payload["details"] = error.details
            return Response(payload, status=status.HTTP_409_CONFLICT)

        refund_initiated = reservation.cancellation_financials.refundable_amount > 0
        reservation = ReservationManagementDetailView().get_queryset().get(pk=reservation.pk)
        return Response(
            ReservationUnavailableCancellationResponseSerializer(
                {
                    "message": "Réservation annulée pour indisponibilité du véhicule.",
                    "reservation": reservation,
                    "refund_initiated": refund_initiated,
                },
                context={"request": request},
            ).data,
            status=status.HTTP_200_OK,
        )


class ReservationManagementConfirmChargesView(generics.GenericAPIView):
    permission_classes = [IsAuthenticated, IsManagerOrAdministrator]
    queryset = Reservation.objects.all()

    @extend_schema(
        tags=["Reservation Management"],
        request=None,
        responses={
            200: ReservationManagementDetailSerializer,
            400: ErrorDetailResponseSerializer,
            401: ErrorDetailResponseSerializer,
            403: ErrorDetailResponseSerializer,
            404: ErrorDetailResponseSerializer,
            409: ErrorDetailResponseSerializer,
        },
    )
    def post(self, request, *args, **kwargs):
        if request.data:
            return Response({"code": "UNEXPECTED_INPUT", "message": "Les frais sont calculés par le serveur."}, status=status.HTTP_400_BAD_REQUEST)
        try:
            reservation = confirm_return_charges(reservation=self.get_object(), requested_by=request.user)
        except ReservationCompletionError as exc:
            return Response({"code": exc.code, "message": exc.message}, status=exc.http_status)
        return Response(ReservationManagementDetailSerializer(reservation, context={"request": request}).data)


class ReservationManagementAdditionalChargesView(generics.GenericAPIView):
    permission_classes = [IsAuthenticated, IsManagerOrAdministrator]
    serializer_class = ReservationManagementAdditionalChargesUpdateRequestSerializer
    lookup_field = "id"
    lookup_url_kwarg = "pk"

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return Reservation.objects.none()

        return ReservationManagementDetailView().get_queryset()

    def post(self, request, *args, **kwargs):
        reservation = self.get_object()
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            save_provisional_additional_charges(
                reservation=reservation,
                requested_by=request.user,
                charges=serializer.validated_data["charges"],
            )
        except ReservationAdditionalChargesError as exc:
            return Response({"code": exc.code, "message": exc.message}, status=exc.http_status)
        updated_reservation = self.get_queryset().get(pk=reservation.pk)
        return Response(ReservationManagementDetailSerializer(updated_reservation, context={"request": request}).data)


class ReservationManagementCompleteView(generics.GenericAPIView):
    permission_classes = [IsAuthenticated, IsManagerOrAdministrator]
    serializer_class = ReservationManagementCompleteRequestSerializer
    lookup_field = "id"
    lookup_url_kwarg = "pk"

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return Reservation.objects.none()

        return Reservation.objects.select_related(
            "client",
            "client__user",
            "vehicle",
            "vehicle__brand",
            "vehicle__category",
        )

    def get(self, request, *args, **kwargs):
        try:
            return Response(get_return_closure_readiness(reservation=self.get_object()))
        except ReservationCompletionError as exc:
            return Response({"code": exc.code, "message": exc.message}, status=exc.http_status)

    @extend_schema(
        tags=["Reservation Management"],
        request=ReservationManagementCompleteRequestSerializer,
        description=(
            "Cloture une reservation après les vérifications finales. "
            "La reservation doit être en A_CONTROLER et le véhicule en DISPONIBLE."
        ),
        responses={
            200: ReservationManagementCompleteResponseSerializer,
            400: ErrorDetailResponseSerializer,
            401: ErrorDetailResponseSerializer,
            403: ErrorDetailResponseSerializer,
            404: ErrorDetailResponseSerializer,
            409: ErrorDetailResponseSerializer,
        },
    )
    def post(self, request, *args, **kwargs):
        reservation = self.get_object()
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            completed_reservation = complete_reservation(reservation=reservation, requested_by=request.user)
        except ReservationCompletionError as exc:
            detail = {"code": exc.code, "message": exc.message}
            return Response(detail, status=exc.http_status)

        response_serializer = ReservationManagementCompleteResponseSerializer(
            {"message": "Reservation terminee.", "reservation": completed_reservation}
        )
        return Response(response_serializer.data, status=status.HTTP_200_OK)


class ReservationManagementIssueView(generics.GenericAPIView):
    permission_classes = [IsAuthenticated, IsManagerOrAdministrator]
    serializer_class = ReservationManagementIssueRequestSerializer
    parser_classes = [MultiPartParser, FormParser]
    lookup_field = "id"
    lookup_url_kwarg = "pk"

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return Reservation.objects.none()

        return ReservationManagementDetailView().get_queryset()

    @extend_schema(
        tags=["Reservation Management"],
        request=ReservationManagementIssueRequestSerializer,
        description=(
            "Signale une anomalie constatee lors du controle retour, conserve la caution A_VERIFIER "
            "et oriente le vehicule vers le statut operationnel approprie."
        ),
        responses={
            200: ReservationManagementIssueResponseSerializer,
            400: ErrorDetailResponseSerializer,
            401: ErrorDetailResponseSerializer,
            403: ErrorDetailResponseSerializer,
            404: ErrorDetailResponseSerializer,
            409: ErrorDetailResponseSerializer,
        },
    )
    def post(self, request, *args, **kwargs):
        reservation = self.get_object()
        data = request.data.copy()
        data.setlist("evidence_files", request.FILES.getlist("evidence_files"))
        serializer = self.get_serializer(data=data)
        serializer.is_valid(raise_exception=True)

        try:
            updated_reservation, intervention = report_return_issue(
                reservation=reservation,
                requested_by=request.user,
                anomaly_type=serializer.validated_data["anomaly_type"],
                comment=serializer.validated_data.get("comment", ""),
                vehicle_status=serializer.validated_data["vehicle_status"],
                evidence_files=serializer.validated_data.get("evidence_files", []),
            )
        except ReservationCompletionError as exc:
            detail = {"code": exc.code, "message": exc.message}
            return Response(detail, status=exc.http_status)

        updated_reservation = self.get_queryset().get(pk=updated_reservation.pk)
        response_serializer = ReservationManagementIssueResponseSerializer(
            {
                "message": "Anomalie enregistree. La caution reste en verification.",
                "reservation": updated_reservation,
                "intervention": intervention,
            },
            context={"request": request},
        )
        return Response(response_serializer.data, status=status.HTTP_200_OK)


class ReservationManagementReviewDecisionView(generics.GenericAPIView):
    """Décision du gestionnaire pour une réservation marquée 'À vérifier' (anomalie check-in)."""

    permission_classes = [IsAuthenticated, IsManagerOrAdministrator]
    serializer_class = ReservationReviewDecisionRequestSerializer
    lookup_field = "id"
    lookup_url_kwarg = "pk"

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return Reservation.objects.none()

        return ReservationManagementDetailView().get_queryset()

    @extend_schema(
        tags=["Reservation Management"],
        request=ReservationReviewDecisionRequestSerializer,
        description=(
            "Applique la decision du gestionnaire (remise au parc, mise en maintenance ou indisponibilite) "
            "suite a une anomalie de check-in, et retire l'indicateur 'A verifier' de la reservation. "
            "N'affecte ni la caution, ni les inspections/dommages/photos existants."
        ),
        responses={
            200: ReservationReviewDecisionResponseSerializer,
            400: ErrorDetailResponseSerializer,
            401: ErrorDetailResponseSerializer,
            403: ErrorDetailResponseSerializer,
            404: ErrorDetailResponseSerializer,
        },
    )
    def post(self, request, *args, **kwargs):
        reservation = self.get_object()
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        decision = serializer.validated_data["decision"]
        try:
            updated_reservation, _vehicle, intervention = resolve_reservation_review(
                reservation=reservation,
                requested_by=request.user,
                decision=decision,
            )
        except ReservationReviewError as exc:
            return Response({"code": exc.code, "message": exc.message}, status=status.HTTP_400_BAD_REQUEST)

        decision_labels = {
            "PARK": "Vehicule remis au parc.",
            "MAINTENANCE": "Vehicule mis en maintenance.",
            "UNAVAILABLE": "Vehicule rendu indisponible.",
        }
        updated_reservation = self.get_queryset().get(pk=updated_reservation.pk)
        response_serializer = ReservationReviewDecisionResponseSerializer(
            {
                "message": decision_labels[decision],
                "reservation": updated_reservation,
                "intervention": intervention,
            },
            context={"request": request},
        )
        return Response(response_serializer.data, status=status.HTTP_200_OK)


class ReservationManagementDepositReleaseView(generics.GenericAPIView):
    """Libère la caution encore autorisée/bloquée d'une réservation (action manager distincte)."""

    permission_classes = [IsAuthenticated, IsManagerOrAdministrator]
    lookup_field = "id"
    lookup_url_kwarg = "pk"

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return Reservation.objects.none()

        return ReservationManagementDetailView().get_queryset()

    @extend_schema(
        request=None,
        tags=["Reservation Management"],
        description=(
            "Libere la caution AUTORISEE ou A_VERIFIER de cette reservation en reutilisant le service "
            "de liberation existant (aucune nouvelle logique Stripe)."
        ),
        responses={
            200: ReservationDepositReleaseResponseSerializer,
            400: ErrorDetailResponseSerializer,
            401: ErrorDetailResponseSerializer,
            403: ErrorDetailResponseSerializer,
            404: ErrorDetailResponseSerializer,
            409: ErrorDetailResponseSerializer,
            503: ErrorDetailResponseSerializer,
        },
    )
    def post(self, request, *args, **kwargs):
        reservation = self.get_object()
        additional_total = get_positive_provisional_additional_charges_total(reservation=reservation)
        if additional_total > 0:
            return Response(
                {
                    "code": "ADDITIONAL_CHARGES_PENDING",
                    "message": "La caution ne peut pas etre liberee tant que des frais supplémentaires provisoires sont positifs.",
                },
                status=status.HTTP_409_CONFLICT,
            )

        try:
            deposit = release_reservation_deposit_for_management(reservation=reservation, requested_by=request.user)
        except DepositReleaseError as exc:
            status_code = status.HTTP_503_SERVICE_UNAVAILABLE if exc.code == "STRIPE_UNAVAILABLE" else status.HTTP_400_BAD_REQUEST
            return Response({"code": exc.code, "message": exc.message}, status=status_code)

        updated_reservation = self.get_queryset().get(pk=reservation.pk)
        response_serializer = ReservationDepositReleaseResponseSerializer(
            {
                "message": "Caution liberee.",
                "reservation": updated_reservation,
                "deposit_status": deposit.status,
            },
            context={"request": request},
        )
        return Response(response_serializer.data, status=status.HTTP_200_OK)


class ReservationManagementDepositSettleView(generics.GenericAPIView):
    """Regularisation unique de la caution : capture le montant retenu et libere le reste."""

    permission_classes = [IsAuthenticated, IsManagerOrAdministrator]
    lookup_field = "id"
    lookup_url_kwarg = "pk"

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return Reservation.objects.none()

        return ReservationManagementDetailView().get_queryset()

    @extend_schema(
        tags=["Reservation Management"],
        # The confirmation has required fields when present, but the body can be omitted.
        request={
            "application/json": {"$ref": "#/components/schemas/ReservationManagementSettlementConfirmationRequest"},
            "application/x-www-form-urlencoded": ReservationManagementSettlementConfirmationSerializer,
            "multipart/form-data": ReservationManagementSettlementConfirmationSerializer,
        },
        description=(
            "Regularise la caution d'une reservation A_CONTROLER en une operation unique : "
            "frais = 0 EUR -> annulation de la preautorisation (liberation integrale) ; "
            "frais > 0 EUR -> capture partielle plafonnee a la caution, le reliquat etant "
            "libere automatiquement par Stripe. Operation idempotente (etat en base + cles "
            "d'idempotence Stripe). Le corps de confirmation est facultatif."
        ),
        responses={
            200: inline_serializer(name="ReservationDepositSettlement", fields={
                "message": serializers.CharField(),
                "deposit_status": serializers.ChoiceField(choices=Deposit.Status.choices),
                "deposit_amount": serializers.CharField(),
                "charges_total": serializers.CharField(),
                "captured_amount": serializers.CharField(),
                "released_amount": serializers.CharField(),
                "over_deposit_amount": serializers.CharField(),
                "stripe_payment_intent_id": serializers.CharField(allow_null=True),
            }),
            400: ErrorDetailResponseSerializer,
            401: ErrorDetailResponseSerializer,
            403: ErrorDetailResponseSerializer,
            404: ErrorDetailResponseSerializer,
            409: ErrorDetailResponseSerializer,
            502: ErrorDetailResponseSerializer,
            503: ErrorDetailResponseSerializer,
        },
    )
    def post(self, request, *args, **kwargs):
        reservation = self.get_object()
        check_confirmation = None
        if "charges" in request.data or "deposit_id" in request.data:
            serializer = ReservationManagementSettlementConfirmationSerializer(data=request.data)
            serializer.is_valid(raise_exception=True)

            def check_confirmation(locked_reservation, deposit):
                assert_return_settlement_matches_confirmation(
                    reservation=locked_reservation, deposit=deposit, **serializer.validated_data,
                )

        try:
            result = settle_reservation_deposit(
                reservation=reservation, requested_by=request.user, check_confirmation=check_confirmation,
            )
        except ReservationCompletionError as exc:
            return Response({"code": exc.code, "message": exc.message}, status=exc.http_status)
        except DepositSettlementOperationError as exc:
            payload = {"code": exc.code, "message": exc.message}
            if exc.details:
                payload["details"] = exc.details
            return Response(payload, status=exc.http_status)

        return Response(
            {
                "message": "Caution regularisee.",
                "deposit_status": result.deposit.status,
                "deposit_amount": str(result.deposit_amount),
                "charges_total": str(result.charges_total),
                "captured_amount": str(result.captured_amount),
                "released_amount": str(result.released_amount),
                "over_deposit_amount": str(result.over_deposit_amount),
                "stripe_payment_intent_id": result.stripe_payment_intent_id,
            },
            status=status.HTTP_200_OK,
        )
