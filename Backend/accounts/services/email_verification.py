import logging
from smtplib import SMTPException

from django.conf import settings
from django.core.mail import get_connection, send_mail
from django.core.signing import BadSignature, SignatureExpired, dumps, loads
from django.db import transaction

from accounts.models import User
from notifications.services import create_notification

EMAIL_VERIFICATION_SALT = "accounts.email-verification"
logger = logging.getLogger(__name__)


class EmailVerificationError(Exception):
    pass


class InvalidEmailVerificationToken(EmailVerificationError):
    pass


class ExpiredEmailVerificationToken(EmailVerificationError):
    pass


class AlreadyUsedEmailVerificationToken(EmailVerificationError):
    pass


def generate_email_verification_token(user):
    payload = {
        "user_id": user.id,
        "email": user.email,
    }
    return dumps(payload, salt=EMAIL_VERIFICATION_SALT)


def send_verification_email(user, request=None):
    token = generate_email_verification_token(user)
    frontend_url = getattr(settings, "FRONTEND_URL", "") or ""
    verify_url = f"{frontend_url.rstrip('/')}/verify-email?token={token}"
    first_name = (getattr(user, "first_name", "") or "").strip()
    greeting = f"Bonjour {first_name}," if first_name else "Bonjour,"
    max_age_seconds = int(getattr(settings, "EMAIL_VERIFICATION_MAX_AGE", 0) or 0)

    backend = get_connection(fail_silently=False)
    backend_name = f"{type(backend).__module__}.{type(backend).__qualname__}"
    message = (
        f"{greeting}\n\n"
        "Merci pour votre inscription sur GetACar.\n"
        "Pour finaliser votre inscription, veuillez confirmer votre adresse e-mail en ouvrant ce lien :\n"
        f"{verify_url}\n\n"
        f"Ce lien expire selon la configuration actuelle ({max_age_seconds} secondes).\n\n"
        "Signature GetACar"
    )
    try:
        sent = send_mail(
            subject="Confirmez votre inscription GetACar",
            message=message,
            from_email=getattr(settings, "DEFAULT_FROM_EMAIL", None),
            recipient_list=[user.email],
            connection=backend,
            fail_silently=False,
        )
    except (SMTPException, OSError) as exc:
        logger.error(
            "Confirmation email failed user_id=%s backend=%s error_type=%s smtp_code=%s",
            user.pk, backend_name, type(exc).__name__, getattr(exc, "smtp_code", None),
        )
        raise

    level = logging.INFO if sent == 1 else logging.WARNING
    logger.log(
        level, "Confirmation email result user_id=%s backend=%s sent=%s",
        user.pk, backend_name, sent,
    )
    return sent


def verify_email_verification_token(token):
    try:
        payload = loads(
            token,
            salt=EMAIL_VERIFICATION_SALT,
            max_age=settings.EMAIL_VERIFICATION_MAX_AGE,
        )
    except SignatureExpired as exc:
        raise ExpiredEmailVerificationToken("Le lien de confirmation a expire.") from exc
    except BadSignature as exc:
        raise InvalidEmailVerificationToken("Le jeton de confirmation est invalide.") from exc

    user_id = payload.get("user_id")
    token_email = payload.get("email")
    if not user_id or not token_email:
        raise InvalidEmailVerificationToken("Le jeton de confirmation est invalide.")

    user = User.objects.filter(id=user_id).first()
    if user is None:
        raise InvalidEmailVerificationToken("Le jeton de confirmation est invalide.")

    if user.email_verified:
        raise AlreadyUsedEmailVerificationToken("Ce lien de confirmation a deja ete utilise.")

    if not user.is_active:
        raise InvalidEmailVerificationToken("Le jeton de confirmation est invalide.")

    if user.email.lower() != str(token_email).lower():
        raise InvalidEmailVerificationToken("Le jeton de confirmation est invalide.")

    user.email_verified = True
    user.save(update_fields=["email_verified"])

    transaction.on_commit(
        lambda: create_notification(
            user=user,
            notification_type="EMAIL_VERIFIED",
            title="Adresse e-mail confirmee",
            message="Votre adresse e-mail AutoRental a bien ete confirmee.",
            related_object_type="user",
            related_object_id=user.id,
        )
    )

    return user
