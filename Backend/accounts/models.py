from django.contrib.auth.models import AbstractUser, BaseUserManager, Group, Permission
from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.utils import timezone
from django.utils.translation import gettext_lazy as _


class Role(models.Model):
	"""Plusieurs comptes peuvent partager ce rôle. Tant qu’il est utilisé, il ne peut pas être supprimé."""

	class Code(models.TextChoices):
		CLIENT = "CLIENT", "Client"
		GESTIONNAIRE_COMPTABLE = "GESTIONNAIRE_COMPTABLE", "Gestionnaire comptable"
		ADMINISTRATEUR = "ADMINISTRATEUR", "Administrateur"
		MECANICIEN = "MECANICIEN", "Mecanicien"
		NETTOYEUR = "NETTOYEUR", "Nettoyeur"

	code = models.CharField(max_length=40, choices=Code.choices, unique=True)
	label = models.CharField(max_length=120)
	description = models.TextField(blank=True, null=True)
	is_active = models.BooleanField(default=True)
	created_at = models.DateTimeField(auto_now_add=True)
	updated_at = models.DateTimeField(auto_now=True)

	class Meta:
		ordering = ["label"]
		indexes = [
			models.Index(fields=["is_active"], name="role_is_active_idx"),
			models.Index(fields=["created_at"], name="role_created_at_idx"),
		]
		constraints = [
			models.UniqueConstraint(fields=["code"], name="role_code_unique"),
		]

	def __str__(self) -> str:
		return f"{self.label} ({self.code})"


class UserManager(BaseUserManager):
	use_in_migrations = True

	def create_user(self, email, password=None, **extra_fields):
		if not email:
			raise ValueError("The email field must be set")
		email = self.normalize_email(email)
		user = self.model(email=email, **extra_fields)
		user.set_password(password)
		user.save(using=self._db)
		return user

	def create_superuser(self, email, password=None, **extra_fields):
		extra_fields.setdefault("is_staff", True)
		extra_fields.setdefault("is_superuser", True)
		extra_fields.setdefault("is_active", True)

		if extra_fields.get("is_staff") is not True:
			raise ValueError("Superuser must have is_staff=True.")
		if extra_fields.get("is_superuser") is not True:
			raise ValueError("Superuser must have is_superuser=True.")

		return self.create_user(email, password, **extra_fields)


class User(AbstractUser):
	"""Compte de connexion. Les données de location sont dans ClientProfile."""

	username = None
	email = models.EmailField(_("email address"), unique=True)
	first_name = models.CharField(max_length=150)
	last_name = models.CharField(max_length=150)
	phone = models.CharField(max_length=30, blank=True)
	role = models.ForeignKey(
		Role,
		on_delete=models.PROTECT,
		related_name="users",
		null=True,
		blank=True,
	)
	email_verified = models.BooleanField(default=False)
	# On garde la date et la version des conditions acceptées à l’inscription.
	terms_accepted_at = models.DateTimeField(null=True, blank=True, editable=False)
	terms_version = models.CharField(max_length=32, blank=True, editable=False)
	is_active = models.BooleanField(default=True)
	date_joined = models.DateTimeField(auto_now_add=True)
	# La clôture désactive le compte et conserve ses liens avec les locations et paiements.
	account_closed_at = models.DateTimeField(null=True, blank=True, editable=False)

	# Keep distinct reverse names while AUTH_USER_MODEL is not switched yet.
	groups = models.ManyToManyField(
		Group,
		verbose_name=_("groups"),
		blank=True,
		help_text=_(
			"The groups this user belongs to. A user will get all permissions "
			"granted to each of their groups."
		),
		related_name="accounts_user_set",
		related_query_name="accounts_user",
	)
	user_permissions = models.ManyToManyField(
		Permission,
		verbose_name=_("user permissions"),
		blank=True,
		help_text=_("Specific permissions for this user."),
		related_name="accounts_user_set",
		related_query_name="accounts_user",
	)

	USERNAME_FIELD = "email"
	REQUIRED_FIELDS = []

	objects = UserManager()

	class Meta:
		ordering = ["-date_joined", "id"]
		# La base refuse de réactiver un compte clôturé.
		constraints = [
			models.CheckConstraint(
				condition=models.Q(account_closed_at__isnull=True) | models.Q(is_active=False),
				name="account_closed_requires_inactive",
			),
		]
		indexes = [
			models.Index(fields=["last_name", "first_name"], name="user_name_idx"),
			models.Index(fields=["role", "is_active"], name="user_role_active_idx"),
			models.Index(fields=["date_joined"], name="user_joined_idx"),
		]

	def __str__(self) -> str:
		return self.email


class AccountErasureRequest(models.Model):
	"""Suit la fermeture du compte et l’effacement des données, qui peut avoir lieu plus tard."""

	class Status(models.TextChoices):
		PENDING = "PENDING", "En attente"
		CLOSED = "CLOSED", "Compte clôturé"

	class Reason(models.TextChoices):
		RESERVATION = "RESERVATION", "Une réservation ou location est encore ouverte."
		RETURN_REVIEW = "RETURN_REVIEW", "Une restitution est en attente de contrôle."
		VEHICLE_ACCESS = "VEHICLE_ACCESS", "Un accès véhicule est encore actif."
		DEPOSIT = "DEPOSIT", "Une caution reste à régulariser."
		PAYMENT = "PAYMENT", "Un paiement reste à régulariser."
		REFUND = "REFUND", "Un remboursement reste à régulariser."
		DISPUTE = "DISPUTE", "Un litige de paiement reste ouvert."

	class ProcessingStatus(models.TextChoices):
		PENDING = "PENDING", "À traiter"
		HELD = "HELD", "Conservation temporaire"
		FAILED = "FAILED", "À reprendre"
		COMPLETED = "COMPLETED", "Traité"

	# Une demande par compte. PROTECT empêche de supprimer le compte qui lui est lié.
	user = models.OneToOneField(User, on_delete=models.PROTECT, related_name="erasure_request")
	requested_at = models.DateTimeField(auto_now_add=True)
	status = models.CharField(max_length=12, choices=Status, default=Status.PENDING)
	reason = models.CharField(max_length=20, choices=Reason, blank=True)
	processing_status = models.CharField(max_length=12, choices=ProcessingStatus, default=ProcessingStatus.PENDING)
	processed_at = models.DateTimeField(null=True, blank=True)
	processing_error = models.CharField(max_length=30, blank=True)
	# Un litige ou une obligation de conservation peut retarder l’effacement.
	# Le service retire les justificatifs et remplace l’adresse e-mail par une adresse technique.
	retention_hold = models.BooleanField(default=False, help_text="Conservation temporaire pour litige ou obligation légale documentée.")


class ClientProfile(models.Model):
	"""Dossier de location et de vérification du client."""

	# Le minimum sert à autoriser la location. Le maximum limite l’âge déclaré.
	MINIMUM_AGE_YEARS = 21
	MAXIMUM_AGE_YEARS = 90

	class ProfileStatus(models.TextChoices):
		INCOMPLET = "INCOMPLET", "Incomplet"
		EN_ATTENTE = "EN_ATTENTE", "En attente"
		VALIDE = "VALIDE", "Valide"
		REFUSE = "REFUSE", "Refuse"
		EXPIRE = "EXPIRE", "Expire"

	user = models.OneToOneField(User, on_delete=models.CASCADE, related_name="client_profile")
	# Le client saisit cette date. La pièce d’identité permet de la vérifier séparément.
	date_of_birth = models.DateField(null=True, blank=True)
	address = models.TextField(blank=True)
	profile_status = models.CharField(
		max_length=20,
		choices=ProfileStatus.choices,
		default=ProfileStatus.INCOMPLET,
	)
	rejection_reason = models.TextField(blank=True)
	created_at = models.DateTimeField(auto_now_add=True)
	updated_at = models.DateTimeField(auto_now=True)

	class Meta:
		ordering = ["-updated_at", "id"]
		indexes = [
			models.Index(fields=["profile_status"], name="client_profile_status_idx"),
			models.Index(fields=["created_at"], name="client_profile_created_idx"),
			models.Index(fields=["updated_at"], name="client_profile_updated_idx"),
		]

	@staticmethod
	def _subtract_years(reference_date, years):
		"""Subtract years while keeping leap-day boundaries stable (29/02 -> 28/02)."""
		try:
			return reference_date.replace(year=reference_date.year - years)
		except ValueError:
			return reference_date.replace(year=reference_date.year - years, month=2, day=28)

	@classmethod
	def validate_date_of_birth_value(cls, date_of_birth, *, reference_date=None):
		"""Refuse les dates futures et les âges au-dessus du maximum."""
		if not date_of_birth:
			return

		today = reference_date or timezone.localdate()
		if date_of_birth > today:
			raise ValidationError("La date de naissance ne peut pas etre dans le futur.")

		oldest_allowed = cls._subtract_years(today, cls.MAXIMUM_AGE_YEARS)
		if date_of_birth < oldest_allowed:
			raise ValidationError("L'âge maximum autorisé pour une location GetACar est de 90 ans.")

	def clean(self):
		super().clean()
		if self.date_of_birth:
			try:
				self.validate_date_of_birth_value(self.date_of_birth)
			except ValidationError as exc:
				raise ValidationError({"date_of_birth": exc.messages[0]})

	@property
	def is_actionable(self) -> bool:
		return self.profile_status in {
			self.ProfileStatus.INCOMPLET,
			self.ProfileStatus.EN_ATTENTE,
			self.ProfileStatus.REFUSE,
		}

	def __str__(self) -> str:
		return f"ClientProfile<{self.user.email}>"


class ClientDocument(models.Model):
	"""Justificatif déposé par un client. On garde les anciennes versions."""

	class DocumentType(models.TextChoices):
		CARTE_IDENTITE = "CARTE_IDENTITE", "Carte d'identite"
		PERMIS_CONDUIRE = "PERMIS_CONDUIRE", "Permis de conduire"

	class DrivingLicenseCategory(models.TextChoices):
		AM = "AM", "AM"
		A1 = "A1", "A1"
		A2 = "A2", "A2"
		A = "A", "A"
		B = "B", "B"
		BE = "BE", "BE"
		C1 = "C1", "C1"
		C1E = "C1E", "C1E"
		C = "C", "C"
		CE = "CE", "CE"
		D1 = "D1", "D1"
		D1E = "D1E", "D1E"
		D = "D", "D"
		DE = "DE", "DE"

	class DrivingLicenseTransmission(models.TextChoices):
		MANUAL_AND_AUTOMATIC = "MANUAL_AND_AUTOMATIC", "Manuelle et automatique"
		AUTOMATIC_ONLY = "AUTOMATIC_ONLY", "Automatique uniquement (code 78)"

	class Status(models.TextChoices):
		EN_ATTENTE = "EN_ATTENTE", "En attente"
		VALIDE = "VALIDE", "Valide"
		REFUSE = "REFUSE", "Refuse"
		EXPIRE = "EXPIRE", "Expire"

	client = models.ForeignKey(
		ClientProfile,
		on_delete=models.CASCADE,
		related_name="documents",
	)
	document_type = models.CharField(max_length=30, choices=DocumentType.choices)
	document_number = models.CharField(max_length=120)
	file = models.FileField(upload_to="client_documents/")
	expiration_date = models.DateField(null=True, blank=True)
	verified_date_of_birth = models.DateField(null=True, blank=True)
	driving_license_category = models.CharField(
		max_length=3,
		choices=DrivingLicenseCategory.choices,
		null=True,
		blank=True,
	)
	driving_license_transmission = models.CharField(
		max_length=20,
		choices=DrivingLicenseTransmission.choices,
		null=True,
		blank=True,
	)
	driving_license_transmission_declared = models.CharField(
		max_length=20,
		choices=DrivingLicenseTransmission.choices,
		null=True,
		blank=True,
	)
	status = models.CharField(max_length=20, choices=Status.choices, default=Status.EN_ATTENTE)
	rejection_reason = models.TextField(blank=True)
	uploaded_at = models.DateTimeField(auto_now_add=True)
	validated_at = models.DateTimeField(null=True, blank=True)
	validated_by = models.ForeignKey(
		User,
		on_delete=models.SET_NULL,
		null=True,
		blank=True,
		related_name="validated_documents",
	)
	is_active = models.BooleanField(default=True)
	created_at = models.DateTimeField(auto_now_add=True)
	updated_at = models.DateTimeField(auto_now=True)

	class Meta:
		ordering = ["-created_at", "id"]
		indexes = [
			models.Index(fields=["client", "document_type", "is_active"], name="client_doc_active_type_idx"),
			models.Index(fields=["status"], name="client_doc_status_idx"),
			models.Index(fields=["expiration_date"], name="client_doc_exp_idx"),
			models.Index(fields=["is_active"], name="client_doc_active_idx"),
		]

	def clean(self):
		"""Vérifie les dates et réserve la validation au gestionnaire-comptable."""
		super().clean()
		today = timezone.localdate()
		if self.expiration_date and self.expiration_date < today:
			raise ValidationError({"expiration_date": "La date d'expiration ne peut pas etre depassee."})

		if self.validated_at and self.validated_at.date() > today:
			raise ValidationError({"validated_at": "La date de validation ne peut pas etre dans le futur."})

		if self.validated_by and (
			not self.validated_by.role
			or self.validated_by.role.code != Role.Code.GESTIONNAIRE_COMPTABLE
		):
			raise ValidationError(
				{"validated_by": "Le validateur doit avoir le role GESTIONNAIRE_COMPTABLE."}
			)

	def save(self, *args, **kwargs):
		"""Désactive les autres justificatifs du même type dans la même transaction."""
		with transaction.atomic():
			if self.is_active and self.client_id and self.document_type:
				active_qs = (
					ClientDocument.objects.select_for_update()
					.filter(
						client_id=self.client_id,
						document_type=self.document_type,
						is_active=True,
					)
				)
				if self.pk:
					active_qs = active_qs.exclude(pk=self.pk)
				active_qs.update(is_active=False)

			super().save(*args, **kwargs)

	def __str__(self) -> str:
		return f"{self.document_type} - {self.client.user.email}"


class DocumentVerificationChange(models.Model):
	"""Garde une trace des changements apportés à un justificatif et de leur auteur."""

	document = models.ForeignKey(ClientDocument, on_delete=models.PROTECT, related_name="verification_changes")
	manager = models.ForeignKey(User, on_delete=models.PROTECT, related_name="document_verification_changes")
	changes = models.JSONField()
	created_at = models.DateTimeField(auto_now_add=True)
