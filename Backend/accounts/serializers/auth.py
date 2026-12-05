import logging

from common.models import SystemLog
from common.services import create_system_log
from django.contrib.auth.password_validation import validate_password
from django.contrib.auth.tokens import default_token_generator
from django.core.exceptions import ValidationError as DjangoValidationError
from django.utils.http import urlsafe_base64_decode
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers
from rest_framework.exceptions import AuthenticationFailed
from rest_framework_simplejwt.serializers import TokenObtainPairSerializer

from accounts.models import User
from accounts.services.registration import CURRENT_TERMS_VERSION
from accounts.validators import validate_person_name, validate_phone_number

logger = logging.getLogger(__name__)


def _validate_new_password(password, user, field):
    messages = {
        "password_too_common": "Ce mot de passe est trop courant.",
        "password_entirely_numeric": "Ce mot de passe ne peut pas contenir uniquement des chiffres.",
        "password_too_similar": "Ce mot de passe ressemble trop à vos informations personnelles.",
    }
    try:
        validate_password(password, user=user)
    except DjangoValidationError as exc:
        raise serializers.ValidationError(
            {field: [messages.get(error.code, error.message) for error in exc.error_list]}
        ) from exc


class RegisterSerializer(serializers.Serializer):
    email = serializers.EmailField()
    password = serializers.CharField(write_only=True, trim_whitespace=False, style={"input_type": "password"})
    password_confirm = serializers.CharField(write_only=True, trim_whitespace=False, style={"input_type": "password"})
    first_name = serializers.CharField(max_length=150)
    last_name = serializers.CharField(max_length=150)
    phone = serializers.CharField(max_length=30, required=False, allow_blank=True)
    terms_accepted = serializers.BooleanField(write_only=True)
    terms_version = serializers.CharField(max_length=32, write_only=True)

    def validate_terms_accepted(self, value):
        if not value:
            raise serializers.ValidationError("Vous devez accepter les conditions générales d’utilisation.")
        return value

    def validate_terms_version(self, value):
        if value != CURRENT_TERMS_VERSION:
            raise serializers.ValidationError("Les conditions ont changé. Actualisez la page et relisez-les avant de les accepter.")
        return value

    def validate_first_name(self, value):
        return validate_person_name(value, label="prénom")

    def validate_last_name(self, value):
        return validate_person_name(value, label="nom")

    def validate_phone(self, value):
        return validate_phone_number(value)

    def validate_email(self, value):
        email = value.strip().lower()
        if User.objects.filter(email__iexact=email).exists():
            raise serializers.ValidationError("Un compte avec cet e-mail existe deja.")
        return email

    def validate(self, attrs):
        password = attrs.get("password")
        password_confirm = attrs.pop("password_confirm", None)

        if password != password_confirm:
            raise serializers.ValidationError({"password_confirm": "Les mots de passe ne correspondent pas."})

        user = User(
            email=attrs.get("email"),
            first_name=attrs.get("first_name", ""),
            last_name=attrs.get("last_name", ""),
            phone=attrs.get("phone", ""),
        )
        _validate_new_password(password, user, "password")
        return attrs


class CurrentUserSerializer(serializers.ModelSerializer):
    role = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = (
            "id",
            "email",
            "first_name",
            "last_name",
            "phone",
            "role",
            "email_verified",
            "is_active",
            "date_joined",
        )

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_role(self, obj) -> str | None:
        if obj.role is None:
            return None
        return obj.role.code


class VerifyEmailSerializer(serializers.Serializer):
    token = serializers.CharField(write_only=True)


def _extract_request_ip(request) -> str | None:
    if request is None:
        return None

    forwarded_for = request.META.get("HTTP_X_FORWARDED_FOR")
    if forwarded_for:
        return forwarded_for.split(",")[0].strip()

    return request.META.get("REMOTE_ADDR")


class LoginSerializer(TokenObtainPairSerializer):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["password"].trim_whitespace = False

    def validate(self, attrs):
        email = attrs.get(self.username_field, "")
        attrs[self.username_field] = email.strip().lower()

        try:
            data = super().validate(attrs)
        except AuthenticationFailed as exc:
            try:
                create_system_log(
                    user=None,
                    action="LOGIN_FAILED",
                    message="Tentative de connexion échouée.",
                    level=SystemLog.Level.WARNING,
                    ip_address=_extract_request_ip(self.context.get("request")),
                )
            except Exception:
                logger.warning("Unable to persist the failed-login audit record.")
            raise AuthenticationFailed("Identifiants invalides.") from exc

        user = self.user
        if not user.is_active:
            raise AuthenticationFailed("Ce compte est desactive.")

        if not user.email_verified and not user.is_superuser:
            raise AuthenticationFailed("Confirmez votre adresse e-mail avant de vous connecter.")

        create_system_log(
            user=user,
            action="LOGIN_SUCCESS",
            message="Utilisateur connecte avec succes.",
            level=SystemLog.Level.INFO,
            ip_address=_extract_request_ip(self.context.get("request")),
        )

        data["user"] = {
            "id": user.id,
            "email": user.email,
            "first_name": user.first_name,
            "last_name": user.last_name,
            "role": user.role.code if user.role else None,
            "email_verified": user.email_verified,
        }
        return data


class LogoutSerializer(serializers.Serializer):
    refresh = serializers.CharField(required=True, write_only=True)


class PasswordResetRequestSerializer(serializers.Serializer):
    email = serializers.EmailField(required=True)

    def validate_email(self, value):
        return value.strip().lower()


class PasswordResetConfirmSerializer(serializers.Serializer):
    uid = serializers.CharField(required=True)
    token = serializers.CharField(required=True)
    new_password = serializers.CharField(write_only=True, required=True, trim_whitespace=False, style={"input_type": "password"})
    new_password_confirm = serializers.CharField(
        write_only=True,
        trim_whitespace=False,
        required=True,
        style={"input_type": "password"},
    )

    default_error_messages = {
        "invalid_link": "Lien de reinitialisation invalide ou expire.",
    }

    def validate(self, attrs):
        password = attrs.get("new_password")
        password_confirm = attrs.get("new_password_confirm")
        if password != password_confirm:
            raise serializers.ValidationError(
                {"new_password_confirm": "Les mots de passe ne correspondent pas."}
            )

        uid = attrs.get("uid")
        token = attrs.get("token")

        try:
            user_id = urlsafe_base64_decode(uid).decode()
        except (TypeError, ValueError, OverflowError, UnicodeDecodeError):
            self.fail("invalid_link")

        user = User.objects.select_for_update().filter(pk=user_id, is_active=True).first()
        if user is None:
            self.fail("invalid_link")

        if not default_token_generator.check_token(user, token):
            self.fail("invalid_link")

        _validate_new_password(password, user, "new_password")

        attrs["user"] = user
        return attrs
