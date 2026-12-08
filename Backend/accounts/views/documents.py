from azure.core.exceptions import ResourceNotFoundError
from django.db import transaction
from django.db.models import Q
from django.http import FileResponse
from django.shortcuts import get_object_or_404
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiResponse, extend_schema
from rest_framework import generics
from rest_framework import status
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.models import ClientDocument, ClientProfile, User
from accounts.permissions import IsClient, IsManager, IsManagerOrAdministrator
from accounts.serializers.documents import (
    ClientDocumentCreateSerializer,
    ClientDocumentReadSerializer,
    ManagerClientDocumentDetailSerializer,
    ManagerClientDocumentListSerializer,
    ManagerRejectDocumentSerializer,
    ManagerValidateDocumentSerializer,
)
from accounts.services.document_review import reject_document, validate_document
from common.models import SystemLog
from common.pagination import ManagerPagination
from common.services import create_system_log


ErrorDetailResponseSerializer = OpenApiResponse(description="Erreur de validation ou d'autorisation.")


def _extract_request_ip(request) -> str | None:
    forwarded_for = request.META.get("HTTP_X_FORWARDED_FOR")
    if forwarded_for:
        return forwarded_for.split(",")[0].strip()

    return request.META.get("REMOTE_ADDR")


class _ClientProfileMixin:
    def _get_client_profile(self):
        user = self.request.user
        profile = getattr(user, "client_profile", None)
        if profile is not None:
            return profile
        profile, _ = ClientProfile.objects.get_or_create(
            user=user,
            defaults={"profile_status": ClientProfile.ProfileStatus.INCOMPLET},
        )
        return profile


class ClientDocumentListCreateView(_ClientProfileMixin, generics.ListCreateAPIView):
    permission_classes = [IsAuthenticated, IsClient]
    parser_classes = [MultiPartParser, FormParser]
    queryset = ClientDocument.objects.none()

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return self.queryset
        return ClientDocument.objects.filter(client__user=self.request.user).select_related("client", "client__user")

    def get_serializer_class(self):
        if self.request.method == "POST":
            return ClientDocumentCreateSerializer
        return ClientDocumentReadSerializer

    def get_serializer_context(self):
        context = super().get_serializer_context()
        context["client_profile"] = self._get_client_profile()
        return context

    @extend_schema(
        tags=["Client Documents"],
        responses={
            200: ClientDocumentReadSerializer(many=True),
            401: ErrorDetailResponseSerializer,
            403: ErrorDetailResponseSerializer,
        },
    )
    def get(self, request, *args, **kwargs):
        return super().get(request, *args, **kwargs)

    @extend_schema(
        tags=["Client Documents"],
        request={
            "multipart/form-data": {
                "type": "object",
                "properties": {
                    "document_type": {"$ref": "#/components/schemas/DocumentTypeEnum"},
                    "document_number": {"type": "string", "maxLength": 120},
                    "file": {"type": "string", "format": "binary"},
                    "expiration_date": {"type": "string", "format": "date", "nullable": True},
                    "driving_license_transmission_declared": {
                        "type": "string",
                        "enum": [choice[0] for choice in ClientDocument.DrivingLicenseTransmission.choices],
                    },
                },
                "required": ["document_type", "document_number", "file"],
            }
        },
        responses={
            201: ClientDocumentReadSerializer,
            400: ErrorDetailResponseSerializer,
            401: ErrorDetailResponseSerializer,
            403: ErrorDetailResponseSerializer,
        },
    )
    @transaction.atomic
    def post(self, request, *args, **kwargs):
        if User.objects.select_for_update().get(pk=request.user.pk).account_closed_at:
            raise PermissionDenied("Ce compte est clôturé.")
        return super().post(request, *args, **kwargs)


class ClientDocumentDetailView(generics.RetrieveAPIView):
    serializer_class = ClientDocumentReadSerializer
    permission_classes = [IsAuthenticated, IsClient]
    queryset = ClientDocument.objects.none()

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return self.queryset
        return ClientDocument.objects.filter(client__user=self.request.user).select_related("client", "client__user")

    @extend_schema(
        tags=["Client Documents"],
        responses={
            200: ClientDocumentReadSerializer,
            401: ErrorDetailResponseSerializer,
            403: ErrorDetailResponseSerializer,
            404: ErrorDetailResponseSerializer,
        },
    )
    def get(self, request, *args, **kwargs):
        return super().get(request, *args, **kwargs)


class _DocumentFileResponseMixin:
    allowed_content_types = {
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".png": "image/png",
        ".webp": "image/webp",
        ".pdf": "application/pdf",
    }

    def _file_response(self, document):
        if not document.file:
            return Response({"detail": "Aucun fichier n'est associé à ce document."}, status=status.HTTP_404_NOT_FOUND)

        extension = document.file.name.rsplit(".", 1)[-1].lower() if "." in document.file.name else ""
        content_type = self.allowed_content_types.get(f".{extension}")
        if content_type is None:
            return Response(
                {"detail": "Le format du document n'est pas pris en charge."},
                status=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            )

        file_handle = None
        try:
            # Django lit le fichier via le stockage configuré, Azure en production, après le contrôle d’accès.
            file_handle = document.file.open("rb")
            prefix = file_handle.read(5)
            if content_type == "application/pdf" and prefix != b"%PDF-":
                file_handle.close()
                return Response(
                    {"detail": "Le fichier ne correspond pas au format PDF."},
                    status=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
                )
            file_handle.seek(0)
        except (FileNotFoundError, ResourceNotFoundError):
            if file_handle is not None:
                file_handle.close()
            return Response(
                {"detail": "Le fichier du document est introuvable."},
                status=status.HTTP_404_NOT_FOUND,
            )

        response = FileResponse(
            file_handle,
            content_type=content_type,
            as_attachment=False,
            filename=f"document.{extension}",
        )
        # Demande au navigateur et aux intermédiaires de ne pas stocker ce document privé.
        response["Cache-Control"] = "private, no-store"
        response["X-Content-Type-Options"] = "nosniff"
        response["Cross-Origin-Resource-Policy"] = "same-origin"
        return response


DOCUMENT_FILE_SCHEMA_RESPONSES = {
    (200, "application/pdf"): OpenApiTypes.BINARY,
    (200, "image/jpeg"): OpenApiTypes.BINARY,
    (200, "image/png"): OpenApiTypes.BINARY,
    (200, "image/webp"): OpenApiTypes.BINARY,
    401: ErrorDetailResponseSerializer,
    403: ErrorDetailResponseSerializer,
    404: ErrorDetailResponseSerializer,
    415: OpenApiResponse(description="Format de fichier non pris en charge."),
}


class ClientDocumentFileView(_DocumentFileResponseMixin, APIView):
    permission_classes = [IsAuthenticated, IsClient]

    @extend_schema(tags=["Documents"], responses=DOCUMENT_FILE_SCHEMA_RESPONSES)
    def get(self, request, pk):
        document = get_object_or_404(
            # Un client accède uniquement aux justificatifs de son propre compte.
            ClientDocument.objects.filter(client__user=request.user),
            pk=pk,
        )
        return self._file_response(document)


class ManagementClientDocumentFileView(_DocumentFileResponseMixin, APIView):
    permission_classes = [IsAuthenticated, IsManagerOrAdministrator]

    @extend_schema(tags=["Documents"], responses=DOCUMENT_FILE_SCHEMA_RESPONSES)
    def get(self, request, pk):
        document = get_object_or_404(ClientDocument.objects.all(), pk=pk)
        return self._file_response(document)


class ManagementClientDocumentListView(generics.ListAPIView):
    pagination_class = ManagerPagination
    permission_classes = [IsAuthenticated, IsManagerOrAdministrator]
    serializer_class = ManagerClientDocumentListSerializer

    def get_queryset(self):
        queryset = ClientDocument.objects.select_related(
            "client",
            "client__user",
            "validated_by",
        )

        document_type = self.request.query_params.get("document_type")
        status_param = self.request.query_params.get("status")
        is_active_param = self.request.query_params.get("is_active")
        search = self.request.query_params.get("search")
        user_id = self.request.query_params.get("user_id")

        if user_id is not None:
            try:
                user_id = int(user_id)
            except ValueError as error:
                raise ValidationError({"user_id": "Veuillez fournir un identifiant utilisateur valide."}) from error
            queryset = queryset.filter(client__user_id=user_id)

        if document_type:
            queryset = queryset.filter(document_type=document_type)

        if status_param:
            queryset = queryset.filter(status=status_param)

        if is_active_param is not None:
            normalized = str(is_active_param).strip().lower()
            if normalized in {"true", "1", "yes"}:
                queryset = queryset.filter(is_active=True)
            elif normalized in {"false", "0", "no"}:
                queryset = queryset.filter(is_active=False)

        if search:
            query = search.strip()
            if query:
                queryset = queryset.filter(
                    Q(client__user__email__icontains=query)
                    | Q(client__user__first_name__icontains=query)
                    | Q(client__user__last_name__icontains=query)
                    | Q(document_number__icontains=query)
                )

        return queryset.order_by("-uploaded_at")

    @extend_schema(
        tags=["Document Management"],
        responses={
            200: ManagerClientDocumentListSerializer(many=True),
            401: ErrorDetailResponseSerializer,
            403: ErrorDetailResponseSerializer,
        },
    )
    def get(self, request, *args, **kwargs):
        return super().get(request, *args, **kwargs)


class ManagementClientDocumentDetailView(generics.RetrieveAPIView):
    permission_classes = [IsAuthenticated, IsManagerOrAdministrator]
    serializer_class = ManagerClientDocumentDetailSerializer

    def get_queryset(self):
        return ClientDocument.objects.select_related("client", "client__user", "validated_by")

    @extend_schema(
        tags=["Document Management"],
        responses={
            200: ManagerClientDocumentDetailSerializer,
            401: ErrorDetailResponseSerializer,
            403: ErrorDetailResponseSerializer,
            404: ErrorDetailResponseSerializer,
        },
    )
    def get(self, request, *args, **kwargs):
        return super().get(request, *args, **kwargs)


class ManagementClientDocumentValidateView(APIView):
    permission_classes = [IsAuthenticated, IsManager]
    serializer_class = ManagerValidateDocumentSerializer

    @extend_schema(
        tags=["Document Management"],
        request=ManagerValidateDocumentSerializer,
        responses={
            200: ManagerClientDocumentDetailSerializer,
            400: ErrorDetailResponseSerializer,
            401: ErrorDetailResponseSerializer,
            403: ErrorDetailResponseSerializer,
            404: ErrorDetailResponseSerializer,
        },
    )
    def post(self, request, pk):
        request_serializer = ManagerValidateDocumentSerializer(data=request.data)
        request_serializer.is_valid(raise_exception=True)
        document = get_object_or_404(
            ClientDocument.objects.select_related("client", "client__user", "validated_by"),
            pk=pk,
        )

        try:
            validate_document(
                document=document,
                manager=request.user,
                **request_serializer.validated_data,
            )
        except ValueError as exc:
            raise ValidationError({"detail": str(exc)})

        client_email = document.client.user.email
        create_system_log(
            user=request.user,
            action="DOCUMENT_VALIDATED",
            message=(
                f"Document #{document.id} ({document.document_type}) valide pour client {client_email}."
            ),
            level=SystemLog.Level.INFO,
            ip_address=_extract_request_ip(request),
        )

        serializer = ManagerClientDocumentDetailSerializer(document)
        return Response(serializer.data, status=status.HTTP_200_OK)

class ManagementClientDocumentRejectView(APIView):
    permission_classes = [IsAuthenticated, IsManager]
    serializer_class = ManagerRejectDocumentSerializer

    @extend_schema(
        tags=["Document Management"],
        request=ManagerRejectDocumentSerializer,
        responses={
            200: ManagerClientDocumentDetailSerializer,
            400: ErrorDetailResponseSerializer,
            401: ErrorDetailResponseSerializer,
            403: ErrorDetailResponseSerializer,
            404: ErrorDetailResponseSerializer,
        },
    )
    def post(self, request, pk):
        serializer = ManagerRejectDocumentSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        document = get_object_or_404(
            ClientDocument.objects.select_related("client", "client__user", "validated_by"),
            pk=pk,
        )

        try:
            reject_document(
                document=document,
                manager=request.user,
                reason=serializer.validated_data["reason"],
            )
        except ValueError as exc:
            raise ValidationError({"detail": str(exc)})

        client_email = document.client.user.email
        create_system_log(
            user=request.user,
            action="DOCUMENT_REJECTED",
            message=(
                f"Document #{document.id} ({document.document_type}) refuse pour client {client_email}."
            ),
            level=SystemLog.Level.WARNING,
            ip_address=_extract_request_ip(request),
        )

        response_serializer = ManagerClientDocumentDetailSerializer(document)
        return Response(response_serializer.data, status=status.HTTP_200_OK)
