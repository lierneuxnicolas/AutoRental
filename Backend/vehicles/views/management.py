from drf_spectacular.utils import OpenApiResponse, extend_schema
from rest_framework import generics, status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.permissions import IsManagerOrAdministrator
from common.pagination import ManagerPagination
from vehicles.models import Vehicle
from vehicles.serializers.management import VehicleManagementListSerializer, VehicleManagementWriteSerializer, VehicleStatusUpdateSerializer
from vehicles.services.reassignment import update_vehicle_status_and_flag_reassignments
from vehicles.serializers.public import VehiclePublicSerializer


ErrorDetailResponseSerializer = OpenApiResponse(
	description="Erreur de validation ou ressource introuvable."
)


class VehicleManagementCreateView(generics.ListCreateAPIView):
	pagination_class = ManagerPagination
	permission_classes = [IsAuthenticated, IsManagerOrAdministrator]
	serializer_class = VehicleManagementWriteSerializer

	def get_queryset(self):
		if getattr(self, "swagger_fake_view", False):
			return Vehicle.objects.none()
		return Vehicle.objects.select_related(
			"brand",
			"category",
			"parking_space",
			"parking_space__parking",
		).prefetch_related("photos")

	def get_serializer_class(self):
		if self.request.method == "GET":
			return VehicleManagementListSerializer
		return VehicleManagementWriteSerializer

	def get(self, request, *args, **kwargs):
		return self.list(request, *args, **kwargs)

	@extend_schema(
		tags=["Vehicle Management"],
		responses={
			201: VehiclePublicSerializer,
			400: ErrorDetailResponseSerializer,
			401: ErrorDetailResponseSerializer,
			403: ErrorDetailResponseSerializer,
		},
	)
	def post(self, request, *args, **kwargs):
		serializer = self.get_serializer(data=request.data)
		serializer.is_valid(raise_exception=True)
		vehicle = serializer.save()
		response_serializer = VehiclePublicSerializer(vehicle, context=self.get_serializer_context())
		return Response(response_serializer.data, status=status.HTTP_201_CREATED)


class VehicleManagementUpdateView(generics.UpdateAPIView):
	permission_classes = [IsAuthenticated, IsManagerOrAdministrator]
	serializer_class = VehicleManagementWriteSerializer
	lookup_field = "id"
	lookup_url_kwarg = "pk"
	http_method_names = ["get", "patch"]

	def get_queryset(self):
		if getattr(self, "swagger_fake_view", False):
			return Vehicle.objects.none()
		return Vehicle.objects.select_related("brand", "category", "parking_space", "parking_space__parking")

	@extend_schema(
		tags=["Vehicle Management"],
		responses={
			200: VehicleManagementWriteSerializer,
			401: ErrorDetailResponseSerializer,
			403: ErrorDetailResponseSerializer,
			404: ErrorDetailResponseSerializer,
		},
	)
	def get(self, request, *args, **kwargs):
		vehicle = self.get_object()
		serializer = self.get_serializer(vehicle)
		return Response(serializer.data, status=status.HTTP_200_OK)

	@extend_schema(
		tags=["Vehicle Management"],
		responses={
			200: VehiclePublicSerializer,
			400: ErrorDetailResponseSerializer,
			401: ErrorDetailResponseSerializer,
			403: ErrorDetailResponseSerializer,
			404: ErrorDetailResponseSerializer,
		},
	)
	def patch(self, request, *args, **kwargs):
		partial = kwargs.pop("partial", True)
		instance = self.get_object()
		serializer = self.get_serializer(instance, data=request.data, partial=partial)
		serializer.is_valid(raise_exception=True)
		vehicle = serializer.save()
		response_serializer = VehiclePublicSerializer(vehicle, context=self.get_serializer_context())
		return Response(response_serializer.data, status=status.HTTP_200_OK)


class VehicleManagementStatusUpdateView(APIView):
	permission_classes = [IsAuthenticated, IsManagerOrAdministrator]

	def get_vehicle(self, pk):
		return generics.get_object_or_404(
			Vehicle.objects.select_related("brand", "category", "parking_space", "parking_space__parking"),
			id=pk,
		)

	@extend_schema(
		tags=["Vehicle Management"],
		request=VehicleStatusUpdateSerializer,
		responses={
			200: VehiclePublicSerializer,
			400: ErrorDetailResponseSerializer,
			401: ErrorDetailResponseSerializer,
			403: ErrorDetailResponseSerializer,
			404: ErrorDetailResponseSerializer,
		},
	)
	def patch(self, request, pk):
		vehicle = self.get_vehicle(pk)
		serializer = VehicleStatusUpdateSerializer(data=request.data, context={"vehicle": vehicle})
		serializer.is_valid(raise_exception=True)

		vehicle = update_vehicle_status_and_flag_reassignments(
			vehicle=vehicle,
			new_status=serializer.validated_data["status"],
		)

		response_serializer = VehiclePublicSerializer(vehicle, context={"request": request})
		return Response(response_serializer.data, status=status.HTTP_200_OK)
