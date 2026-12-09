import { MANAGER_PAGE_SIZE } from '../../config/managerPagination'
import { professionalDisplay } from '../../i18n/professionalDisplay'
import { clientLocale } from '../../i18n/clientDisplay'
import { useTranslation } from 'react-i18next'
import { useMemo, useState, type ReactNode } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import axios from 'axios'
import { Link, useLocation, useNavigate } from 'react-router-dom'
import Alert from '../../components/feedback/Alert'
import EmptyState from '../../components/feedback/EmptyState'
import LoadingSpinner from '../../components/feedback/LoadingSpinner'
import VehicleStatusForm from '../../components/vehicles/VehicleStatusForm'
import Button from '../../components/ui/Button'
import Card from '../../components/ui/Card'
import Input from '../../components/ui/Input'
import StatusBadge, { type StatusVariant } from '../../components/ui/StatusBadge'
import {
  assignManagementIntervention,
  createManagementIntervention,
  getManagementInterventionAssignees,
  getAllManagementInterventions,
  planManagementIntervention,
} from '../../services/managementInterventionService'
import { getManagementReservations } from '../../services/managementReservationService'
import { getManagementVehicles, updateVehicle, updateVehicleStatus } from '../../services/managementVehicleService'
import type { InterventionPlanningConflictReservation, InterventionType, ManagementInterventionResponse } from '../../types/managementIntervention'
import type { ManagementVehicleListItem, VehicleManagementStatus, VehicleManagementStatusUpdateRequest } from '../../types/managementVehicle'
import { getVehicleOperationalState } from '../../utils/vehicleOperationalStatus'
import { resolveMediaUrl } from '../../utils/media'

interface ManagerVehiclesPageProps {
  basePath?: string
}

type ManagerDecision = 'DISPONIBLE' | 'A_CONTROLER' | 'INDISPONIBLE' | 'RELANCER'

interface PendingValidation {
  intervention: ManagementInterventionResponse
  interventionType: InterventionType
  label: string
}

interface SelectedValidation {
  vehicle: ManagementVehicleListItem
  validation: PendingValidation
}

type OperationalState = ReturnType<typeof getVehicleOperationalState>

function mapStatusToUi(status: string): { label: string; variant: StatusVariant } {
  const normalized = status.trim().toUpperCase()

  switch (normalized) {
    case 'DISPONIBLE':
      return { label: 'Disponible', variant: 'success' }
    case 'RESERVE':
      return { label: 'Réservé', variant: 'warning' }
    case 'LOUE':
      return { label: 'Loué', variant: 'info' }
    case 'A_CONTROLER':
      return { label: 'À contrôler', variant: 'warning' }
    case 'MAINTENANCE':
      return { label: 'Maintenance', variant: 'danger' }
    case 'NETTOYAGE':
      return { label: 'Nettoyage', variant: 'neutral' }
    case 'ACCIDENTE':
      return { label: 'Accidenté', variant: 'danger' }
    case 'INDISPONIBLE':
      return { label: 'Indisponible', variant: 'danger' }
    default:
      return { label: status, variant: 'neutral' }
  }
}

function getPendingValidation(vehicle: ManagementVehicleListItem, interventions: ManagementInterventionResponse[]): PendingValidation | null {
  if (vehicle.public_status.trim().toUpperCase() !== 'A_CONTROLER') {
    return null
  }

  const latest = interventions.find((intervention) => intervention.vehicle.id === vehicle.id && intervention.status === 'TERMINEE')

  if (!latest) {
    return null
  }

  const interventionType = latest.intervention_type
  if (interventionType === 'MECANIQUE') {
    return null
  }
  return {
    intervention: latest,
    interventionType,
    label: 'Nettoyage terminé — à valider',
  }
}

function formatOperationalDateTime(value: unknown): string | null {
  if (typeof value !== 'string' || !value.trim()) {
    return null
  }
  const date = new Date(value)
  if (!Number.isFinite(date.getTime())) {
    return null
  }
  const formatted = new Intl.DateTimeFormat(clientLocale(), {
    day: '2-digit',
    month: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
  }).format(date).replace(',', '')
  return formatted
}

function getRegistrationNumber(vehicle: ManagementVehicleListItem): string | null {
  return vehicle.registration_number.trim() || null
}

function getParkingLabel(vehicle: ManagementVehicleListItem): string {
  return [vehicle.parking_name, vehicle.parking_space_number]
    .filter((value): value is string => Boolean(value?.trim()))
    .join(' · ') || '—'
}

interface VehicleCardProps {
  vehicle: ManagementVehicleListItem
  pendingValidation: PendingValidation | null
  operationalState: OperationalState
  onPlanIntervention: (vehicle: ManagementVehicleListItem) => void
  onToggleActive: (vehicle: ManagementVehicleListItem) => void
  onOpenValidation: (selection: SelectedValidation) => void
  basePath: string
  statusForm?: ReactNode
  validationPanel?: ReactNode
}

function OperationalStateDisplay({ state, vehicle, pendingValidation }: {
  state: OperationalState
  vehicle: ManagementVehicleListItem
  pendingValidation: PendingValidation | null
}) {
  const { t } = useTranslation()
  const end = formatOperationalDateTime(state.rental?.end_at)
  const plannedEnd = formatOperationalDateTime(state.activeJob?.planned_end_at)
  const started = formatOperationalDateTime(asRecord(state.activeJob?.check_in).created_at)
  const plannedStart = formatOperationalDateTime(state.reservation?.start_at)

  return (
    <div className="space-y-1">
      <StatusBadge variant={state.variant} label={t(state.labelKey)} />
      {state.reasonKey ? <p className="text-xs leading-5 text-slate-500">{t(state.reasonKey)}</p> : null}
      {state.urgent ? <p className="text-xs font-semibold text-red-700">{t('vehicleStatus.urgent')}</p> : null}
      {vehicle.needs_supervision ? <p className="text-xs text-amber-700">{t('vehicleStatus.supervision')}</p> : null}
      {pendingValidation ? <p className="text-xs text-amber-700">{t('vehicleStatus.validation')}</p> : null}
      {state.activeJob?.status === 'EN_PAUSE' ? <p className="text-xs text-amber-700">{t('vehicleStatus.paused')}</p> : null}
      {state.activeJob && (plannedEnd || started) ? (
        <p className="text-xs text-slate-500">{plannedEnd ? t('vehicleStatus.until', { date: plannedEnd }) : t('vehicleStatus.since', { date: started })}</p>
      ) : null}
      {state.rental && end ? <p className="text-xs text-slate-500">{t('vehicleStatus.expectedReturn', { date: end })}</p> : null}
      {state.labelKey === 'vehicleStatus.parked' && state.reservation?.status === 'CONFIRMEE' && plannedStart ? (
        <p className="text-xs text-slate-500">{t('vehicleStatus.reservedFrom', { date: plannedStart })}</p>
      ) : null}
    </div>
  )
}

function asRecord(value: unknown): Record<string, unknown> {
  return value && typeof value === 'object' && !Array.isArray(value) ? value as Record<string, unknown> : {}
}

function asText(value: unknown): string | null {
  if (typeof value === 'string' && value.trim().length > 0) {
    return value.trim()
  }
  if (typeof value === 'number' || typeof value === 'boolean') {
    return String(value)
  }
  return null
}

function asBooleanLabel(value: unknown): string | null {
  if (value === true) {
    return 'Oui'
  }
  if (value === false) {
    return 'Non'
  }
  return null
}

function formatDateTime(value: unknown): string | null {
  if (typeof value !== 'string' || value.trim().length === 0) {
    return null
  }

  const parsed = new Date(value)
  if (!Number.isFinite(parsed.getTime())) {
    return value
  }

  return new Intl.DateTimeFormat(clientLocale(), {
    day: '2-digit',
    month: '2-digit',
    year: 'numeric',
    hour: '2-digit',
    minute: '2-digit',
  }).format(parsed)
}

function formatInterventionType(value: unknown): string | null {
  const text = asText(value)
  if (text === 'MECANIQUE') {
    return 'Mécanique'
  }
  if (text === 'NETTOYAGE') {
    return 'Nettoyage'
  }
  return text
}

function formatAnomalyType(value: unknown): string | null {
  const text = asText(value)
  if (!text) {
    return null
  }

  const labels: Record<string, string> = {
    autre: 'Autre',
    dommage: 'Dommage',
    nettoyage: 'Besoin de nettoyage',
    objet_trouve: 'Objet trouvé',
    salissure_exceptionnelle: 'Salissure exceptionnelle',
    securite: 'Problème de sécurité',
    technique: 'Problème technique',
  }

  return labels[text] ?? text
}

type ReportPhoto = {
  file: string
  caption: string | null
  id: string
}

function getInspectionPhotos(inspection: unknown): ReportPhoto[] {
  const photos = asRecord(inspection).photos
  if (!Array.isArray(photos)) {
    return []
  }

  return photos
    .map((photo, index) => {
      const record = asRecord(photo)
      const file = asText(record.file)
      if (!file) {
        return null
      }

      return {
        file,
        caption: asText(record.caption),
        id: asText(record.id) ?? `${file}-${index}`,
      }
    })
    .filter((photo): photo is ReportPhoto => photo !== null)
}

function isBeforeInterventionPhoto(photo: ReportPhoto): boolean {
  return (photo.caption ?? '').toLowerCase().includes('avant intervention')
}

function isInterruptPhoto(photo: ReportPhoto): boolean {
  return (photo.caption ?? '').toLowerCase().includes('interruption')
}

function compactJoin(parts: Array<string | null>): string | null {
  const values = parts.filter((part): part is string => Boolean(part))
  return values.length > 0 ? values.join(' - ') : null
}

function ReportField({ label, value }: { label: string; value: unknown }) {
  const text = asText(value)
  if (!text) {
    return null
  }

  return (
    <div className="min-w-0">
      <p className="text-[11px] font-semibold uppercase tracking-[0.14em] text-slate-500">{label}</p>
      <p className="mt-1 whitespace-pre-line text-sm leading-5 text-[#1F2937]">{text}</p>
    </div>
  )
}

function ReportPhotos({ title, photos }: { title: string; photos: ReportPhoto[] }) {
  if (photos.length === 0) {
    return null
  }

  return (
    <div className="md:col-span-2">
      <p className="text-[11px] font-semibold uppercase tracking-[0.14em] text-slate-500">{title}</p>
      <div className="mt-2 grid grid-cols-3 gap-2 sm:grid-cols-4 md:grid-cols-6">
        {photos.map((photo, index) => (
          <img
            key={`${photo.id}-${index}`}
            src={resolveMediaUrl(photo.file) ?? undefined}
            alt={photo.caption ?? `${title} ${index + 1}`}
            className="h-16 w-full rounded-lg border border-[#E5E7EB] object-cover"
            loading="lazy"
          />
        ))}
      </div>
    </div>
  )
}

function ReportSection({ title, children }: { title: string; children: React.ReactNode }) {
  return (
    <section className="rounded-2xl border border-[#E5E7EB] bg-[#F8FAFC] p-3">
      <h3 className="text-xs font-semibold uppercase tracking-[0.14em] text-[#2563EB]">{title}</h3>
      <div className="mt-3 grid gap-3 md:grid-cols-2">{children}</div>
    </section>
  )
}

function InterventionReport({ intervention }: { intervention: ManagementInterventionResponse }) {
  const { t } = useTranslation()
  const finalReport = asRecord(intervention.final_report)
  const vehicle = asRecord(finalReport.vehicle)
  const checkIn = asRecord(finalReport.check_in)
  const work = asRecord(finalReport.work)
  const checkOut = asRecord(finalReport.check_out)
  const estimatedCost = asText(finalReport.estimated_cost ?? intervention.estimated_cost)
  const checkInPhotos = getInspectionPhotos(intervention.check_in)
  const checkOutPhotos = getInspectionPhotos(intervention.check_out)
  const beforePhotos = checkInPhotos.filter(isBeforeInterventionPhoto)
  const duringPhotos = checkInPhotos.filter((photo) => !isBeforeInterventionPhoto(photo) && !isInterruptPhoto(photo))
  const finalObservations = compactJoin([asText(checkOut.conclusions), asText(checkOut.final_comment)])
  const parkingLabel = compactJoin([asText(vehicle.parking_name), asText(vehicle.parking_space_number)])
  const assigneeLabel = intervention.assigned_to
    ? `${intervention.assigned_to.first_name} ${intervention.assigned_to.last_name}`.trim() || intervention.assigned_to.email
    : asText(finalReport.assignee)
  const hasFinalReport = Object.keys(finalReport).length > 0

  if (!hasFinalReport) {
    return <p className="text-sm text-slate-600">{t("professional.aucun_rapport_final_disponible")}</p>
  }

  return (
    <div className="grid gap-3 xl:grid-cols-2">
      <ReportSection title={t("professional.resume_intervention")}>
        <ReportField label={t("client.vehicule_alt")} value={`${asText(vehicle.brand) ?? intervention.vehicle.brand} ${asText(vehicle.model_name) ?? intervention.vehicle.model_name}`} />
        <ReportField label={t("professional.immatriculation")} value={asText(vehicle.registration_number) ?? intervention.vehicle.registration_number} />
        <ReportField label={t("professional.intervenant")} value={assigneeLabel} />
        <ReportField label={t("professional.type_d_intervention")} value={formatInterventionType(finalReport.intervention_type ?? intervention.intervention_type)} />
        <ReportField label={t("professional.motif_consigne")} value={asText(finalReport.description) ?? intervention.description} />
        <ReportField label={t("professional.date_debut")} value={formatDateTime(finalReport.started_at)} />
        <ReportField label={t("professional.date_fin")} value={formatDateTime(finalReport.completed_at)} />
        <ReportField label={t("professional.parking_place")} value={parkingLabel} />
      </ReportSection>

      <ReportSection title={t("professional.check_in")}>
        <ReportField label={t("professional.kilometrage_initial")} value={checkIn.mileage} />
        <ReportField label={t("professional.observations")} value={checkIn.observations} />
        <ReportPhotos title={t("professional.photos_avant_intervention")} photos={beforePhotos} />
      </ReportSection>

      <ReportSection title={t("professional.travail_effectue")}>
        <ReportField label={t("professional.travail_effectue")} value={work.cleaning_work ?? work.diagnostic ?? work.repairs_done} />
        <ReportField label={t("professional.anomalie_eventuelle")} value={formatAnomalyType(work.anomaly_type)} />
        <ReportField label={t("professional.commentaire_anomalie")} value={work.anomaly_comment} />
        <ReportField label={t("professional.cout_eventuel")} value={estimatedCost ? `${estimatedCost} EUR` : null} />
        <ReportPhotos title={t("professional.photos_pendant_intervention")} photos={duringPhotos} />
      </ReportSection>

      <ReportSection title={t("professional.check_out")}>
        <ReportField label={t("professional.kilometrage_final")} value={checkOut.mileage} />
        <ReportField label={t("professional.etat_final")} value={checkOut.final_vehicle_state ?? checkOut.observations} />
        <ReportField label={t("professional.vehicule_operationnel")} value={asBooleanLabel(checkOut.vehicle_operational)} />
        <ReportField label={t("professional.vehicule_propre")} value={asBooleanLabel(checkOut.vehicle_clean)} />
        <ReportField label={t("professional.nouvelle_intervention_necessaire")} value={asBooleanLabel(checkOut.new_intervention_needed)} />
        <ReportField label={t("professional.observations_finales")} value={finalObservations} />
        <ReportPhotos title={t("professional.photos_apres_intervention")} photos={checkOutPhotos} />
      </ReportSection>
    </div>
  )
}

function VehicleServiceButton({ vehicle, canWithdraw, onToggleActive }: {
  vehicle: ManagementVehicleListItem
  canWithdraw: boolean
  onToggleActive: VehicleCardProps['onToggleActive']
}) {
  const { t } = useTranslation()
  const disabled = vehicle.is_active && !canWithdraw

  return (
    <Button
      variant={disabled ? 'secondary' : vehicle.is_active ? 'danger' : 'success'}
      size="sm"
      disabled={disabled}
      onClick={() => onToggleActive(vehicle)}
    >
      {vehicle.is_active ? t('professional.retirer_du_service') : t('professional.reactiver')}
    </Button>
  )
}

function VehicleMobileCard({ vehicle, operationalState, pendingValidation, onPlanIntervention, onToggleActive, basePath, statusForm, validationPanel }: VehicleCardProps) {
  const { t } = useTranslation()
  const planningEnabled = operationalState.canPlanIntervention
  const registrationNumber = getRegistrationNumber(vehicle)
  const mainPhotoUrl = resolveMediaUrl(vehicle.main_photo?.file)

  return (
    <Card>
      <div className="flex flex-col gap-4">
        <div className="flex items-start gap-4">
          {mainPhotoUrl ? (
            <img
              src={mainPhotoUrl}
              alt={`${vehicle.brand} ${vehicle.model_name}`}
              className="h-20 w-28 shrink-0 rounded-2xl border border-[#E5E7EB] bg-white object-contain"
              loading="lazy"
            />
          ) : (
            <div className="flex h-20 w-28 items-center justify-center rounded-2xl border border-dashed border-[#CBD5E1] bg-[#F8FAFC] text-xs font-medium text-slate-500">
              {t("professional.pas_de_photo")}</div>
          )}

          <div className="min-w-0 flex-1">
            <p className="break-words text-base font-semibold text-[#0F172A]">
              {vehicle.brand} {vehicle.model_name}
            </p>
            <p className="text-sm text-slate-500">{vehicle.category}</p>
            <div className="mt-2">
              <OperationalStateDisplay state={operationalState} vehicle={vehicle} pendingValidation={pendingValidation} />
            </div>
          </div>
        </div>

        <div className="grid grid-cols-2 gap-3 text-sm text-[#1F2937]">
          <p className="col-span-2"><span className="text-slate-500">{t("professional.parking_place_2")}</span> {getParkingLabel(vehicle)}</p>
          {registrationNumber ? (
            <p className="col-span-2"><span className="text-slate-500">{t("professional.immatriculation_2")}</span> {registrationNumber}</p>
          ) : null}
        </div>

        <div className="flex flex-wrap gap-2">
          <Link to={`${basePath}/vehicles/${vehicle.id}/edit`}>
            <Button variant="secondary" size="sm">{t("professional.modifier")}</Button>
          </Link>
          <Button variant="secondary" size="sm" disabled={!planningEnabled} onClick={() => onPlanIntervention(vehicle)}>{t("professional.planifier_une_intervention")}</Button>
          <VehicleServiceButton vehicle={vehicle} canWithdraw={operationalState.canWithdraw} onToggleActive={onToggleActive} />
        </div>
        {statusForm ? <div className="pt-2">{statusForm}</div> : null}
        {validationPanel ? <div className="pt-2">{validationPanel}</div> : null}
      </div>
    </Card>
  )
}

function VehicleDesktopRow({ vehicle, operationalState, pendingValidation, onPlanIntervention, onToggleActive, basePath, statusForm, validationPanel }: VehicleCardProps) {
  const { t } = useTranslation()
  const planningEnabled = operationalState.canPlanIntervention
  const registrationNumber = getRegistrationNumber(vehicle)
  const mainPhotoUrl = resolveMediaUrl(vehicle.main_photo?.file)

  return (
    <>
    <tr className="border-b border-[#E5E7EB] last:border-0 hover:bg-[#F9FAFB]">
      <td className="px-4 py-3">
        {mainPhotoUrl ? (
          <img
            src={mainPhotoUrl}
            alt={`${vehicle.brand} ${vehicle.model_name}`}
            className="h-14 w-20 rounded-xl border border-[#E5E7EB] bg-white object-contain"
            loading="lazy"
          />
        ) : (
          <div className="flex h-14 w-20 items-center justify-center rounded-xl border border-dashed border-[#CBD5E1] bg-[#F8FAFC] text-xs text-slate-500">
            {t("professional.sans_photo")}</div>
        )}
      </td>
      <td className="max-w-48 px-4 py-3 text-sm text-[#1F2937]">
        <p className="break-words font-medium">{vehicle.brand} {vehicle.model_name}</p>
        <p className="break-words text-slate-500">{vehicle.category}</p>
      </td>
      <td className="max-w-36 break-words px-4 py-3 text-sm text-[#1F2937]">{registrationNumber ?? '—'}</td>
      <td className="px-4 py-3">
        <OperationalStateDisplay state={operationalState} vehicle={vehicle} pendingValidation={pendingValidation} />
      </td>
      <td className="max-w-48 break-words px-4 py-3 text-sm text-[#1F2937]">
        {getParkingLabel(vehicle)}
      </td>
      <td className="px-4 py-3">
        <div className="flex flex-nowrap items-center gap-2">
          <Link className="shrink-0" to={`${basePath}/vehicles/${vehicle.id}/edit`}>
            <Button variant="secondary" size="sm">{t("professional.modifier")}</Button>
          </Link>
          <Button variant="secondary" className="h-auto min-h-9 max-w-52 whitespace-normal py-2 text-center leading-4" size="sm" disabled={!planningEnabled} onClick={() => onPlanIntervention(vehicle)}>{t("professional.planifier_une_intervention")}</Button>
          <VehicleServiceButton vehicle={vehicle} canWithdraw={operationalState.canWithdraw} onToggleActive={onToggleActive} />
        </div>
      </td>
    </tr>
    {statusForm ? (
      <tr className="border-b border-[#E5E7EB] bg-[#F8FAFC]">
        <td colSpan={6} className="px-4 py-4">
          {statusForm}
        </td>
      </tr>
    ) : null}
    {validationPanel ? (
      <tr className="border-b border-[#E5E7EB] bg-[#F8FAFC]">
        <td colSpan={6} className="px-4 py-4">
          {validationPanel}
        </td>
      </tr>
    ) : null}
    </>
  )
}

function getStatusSubmitError(error: unknown): string {
  if (!axios.isAxiosError(error)) {
    return 'Une erreur inattendue est survenue.'
  }

  if (!error.response) {
    return 'Erreur reseau: impossible de contacter le serveur.'
  }

  if (error.response.status === 403) {
    return 'Vous n\'avez pas les permissions pour changer le statut de ce vehicule.'
  }

  if (error.response.status === 404) {
    return 'Le vehicule est introuvable ou a ete supprime.'
  }

  const payload = error.response.data as { detail?: unknown; status?: unknown; non_field_errors?: unknown } | undefined

  if (Array.isArray(payload?.status) && payload.status.length > 0) {
    return String(payload.status[0])
  }

  if (typeof payload?.detail === 'string' && payload.detail.trim().length > 0) {
    return payload.detail
  }

  if (Array.isArray(payload?.non_field_errors) && payload.non_field_errors.length > 0) {
    return String(payload.non_field_errors[0])
  }

  return 'Impossible de changer le statut pour le moment.'
}

export default function ManagerVehiclesPage({ basePath = '/manager' }: ManagerVehiclesPageProps) {
  const { t } = useTranslation()
  const navigate = useNavigate()
  const location = useLocation()
  const queryClient = useQueryClient()

  const [page, setPage] = useState(1)
  const [selectedVehicle, setSelectedVehicle] = useState<ManagementVehicleListItem | null>(null)
  const [planningType, setPlanningType] = useState<'MAINTENANCE' | 'NETTOYAGE'>('MAINTENANCE')
  const [selectedValidation, setSelectedValidation] = useState<SelectedValidation | null>(null)
  const [validationDecision, setValidationDecision] = useState<ManagerDecision>('DISPONIBLE')
  const [validationReason, setValidationReason] = useState('')
  const [validationAssigneeId, setValidationAssigneeId] = useState('')
  const [validationError, setValidationError] = useState<string | null>(null)
  const [serviceToggleError, setServiceToggleError] = useState<string | null>(null)
  const [statusApiError, setStatusApiError] = useState<string | null>(null)
  const [statusConflict, setStatusConflict] = useState<InterventionPlanningConflictReservation | null>(null)
  const [statusSuccessMessage, setStatusSuccessMessage] = useState<string | null>(null)

  const state = location.state as { successMessage?: string } | null
  const successMessage = state?.successMessage

  const vehiclesQuery = useQuery({
    queryKey: ['manager-vehicles', page],
    queryFn: () => getManagementVehicles(page),
  })

  const assigneesQuery = useQuery({
    queryKey: ['manager-intervention-assignees'],
    queryFn: getManagementInterventionAssignees,
    enabled: selectedVehicle !== null || selectedValidation !== null,
  })

  const interventionsQuery = useQuery({
    queryKey: ['manager-interventions', 'fleet'],
    queryFn: getAllManagementInterventions,
  })

  const reservationsQuery = useQuery({
    queryKey: ['manager-reservations', 'fleet-state'],
    queryFn: () => getManagementReservations({ page_size: MANAGER_PAGE_SIZE, ordering: 'start_at' }),
  })

  // Fetched separately so a currently active rental is never dropped by the
  // page_size=100 cap on the general (mostly historical) reservations query.
  const activeRentalsQuery = useQuery({
    queryKey: ['manager-reservations', 'active-rentals'],
    queryFn: () => getManagementReservations({ status: 'EN_COURS', page_size: MANAGER_PAGE_SIZE, ordering: '-start_at' }),
  })

  const vehicles = useMemo(() => vehiclesQuery.data?.results ?? [], [vehiclesQuery.data?.results])
  const interventions = useMemo(() => interventionsQuery.data ?? [], [interventionsQuery.data])
  const reservations = useMemo(() => {
    const fleetStateReservations = reservationsQuery.data?.results ?? []
    const activeRentals = activeRentalsQuery.data?.results ?? []
    const byId = new Map(fleetStateReservations.map((reservation) => [reservation.id, reservation]))
    for (const reservation of activeRentals) {
      byId.set(reservation.id, reservation)
    }
    return Array.from(byId.values())
  }, [reservationsQuery.data?.results, activeRentalsQuery.data?.results])
  const vehicleRows = vehicles.map((vehicle) => {
    const pendingValidation = getPendingValidation(vehicle, interventions)
    const operationalState = getVehicleOperationalState(vehicle, interventions, reservations, Boolean(pendingValidation))
    return { vehicle, pendingValidation, operationalState }
  })

  const statusMutation = useMutation({
    mutationFn: ({ vehicleId, payload }: { vehicleId: number; payload: VehicleManagementStatusUpdateRequest }) =>
      updateVehicleStatus(vehicleId, payload),
  })

  const planInterventionMutation = useMutation({ mutationFn: planManagementIntervention })

  const validationStatusMutation = useMutation({
    mutationFn: ({ vehicleId, status }: { vehicleId: number; status: VehicleManagementStatus }) =>
      updateVehicleStatus(vehicleId, { status }),
  })

  const relaunchInterventionMutation = useMutation({
    mutationFn: createManagementIntervention,
  })

  const relaunchAssignMutation = useMutation({
    mutationFn: ({ id, assignedUserId }: { id: number; assignedUserId: number }) =>
      assignManagementIntervention(id, { assigned_user_id: assignedUserId }),
  })

  const totalPages = Math.max(1, Math.ceil((vehiclesQuery.data?.count ?? 0) / MANAGER_PAGE_SIZE))

  const validationAssignees = useMemo(() => {
    if (!selectedValidation) {
      return []
    }
    const assignees = Array.isArray(assigneesQuery.data) ? assigneesQuery.data : []
    const expectedRole = selectedValidation.validation.interventionType === 'MECANIQUE' ? 'MECANICIEN' : 'NETTOYEUR'
    return assignees.filter((assignee) => assignee.role === expectedRole)
  }, [assigneesQuery.data, selectedValidation])

  const handleOpenPlanningForm = (vehicle: ManagementVehicleListItem) => {
    setSelectedVehicle(vehicle)
    setPlanningType('MAINTENANCE')
    setStatusApiError(null)
    setStatusConflict(null)
    setStatusSuccessMessage(null)
  }

  const handleToggleActive = async (vehicle: ManagementVehicleListItem) => {
    setServiceToggleError(null)
    try {
      await updateVehicle(vehicle.id, { is_active: !vehicle.is_active })
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ['manager-vehicles'] }),
        queryClient.invalidateQueries({ queryKey: ['manager-reservations'] }),
      ])
    } catch (error) {
      const blocked = axios.isAxiosError(error) && error.response?.data?.code === 'VEHICLE_RENTAL_IN_PROGRESS'
      setServiceToggleError(blocked ? t('vehicleStatus.withdrawDuringRentalError') : professionalDisplay(t, getStatusSubmitError(error)))
    }
  }

  const handleOpenValidation = (selection: SelectedValidation) => {
    setSelectedValidation(selection)
    setSelectedVehicle(null)
    setValidationDecision('DISPONIBLE')
    setValidationReason('')
    setValidationAssigneeId('')
    setValidationError(null)
  }

  const handleSubmitStatus = async (payload: VehicleManagementStatusUpdateRequest & {
    assigned_user_id?: number
    planned_start_date?: string
    planned_end_date?: string
  }) => {
    if (!selectedVehicle) {
      return
    }

    const interventionType = payload.status === 'MAINTENANCE'
      ? 'MECANIQUE'
      : payload.status === 'NETTOYAGE'
        ? 'NETTOYAGE'
        : null

    if (interventionType && (!payload.assigned_user_id || !payload.planned_start_date || !payload.planned_end_date || !payload.reason)) {
      setStatusApiError('L’intervenant, la période prévue et le motif sont obligatoires.')
      return
    }

    setStatusApiError(null)
    setStatusConflict(null)
    setStatusSuccessMessage(null)

    try {
      let assignedInterventionReference: string | null = null
      let updatedStatus: VehicleManagementStatus = payload.status
        ?? (interventionType === 'NETTOYAGE' ? 'NETTOYAGE' : 'MAINTENANCE')

      if (interventionType && payload.assigned_user_id && payload.planned_start_date && payload.planned_end_date) {
        const intervention = await planInterventionMutation.mutateAsync({
          vehicle_id: selectedVehicle.id,
          type: interventionType,
          assigned_user_id: payload.assigned_user_id,
          planned_start_date: payload.planned_start_date,
          planned_end_date: payload.planned_end_date,
          description: payload.reason ?? '',
        })
        assignedInterventionReference = intervention.reference
      } else {
        const updatedVehicle = await statusMutation.mutateAsync({
          vehicleId: selectedVehicle.id,
          payload: { status: payload.status, reason: payload.reason },
        })
        updatedStatus = updatedVehicle.public_status as VehicleManagementStatus
      }

      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ['manager-vehicles'] }),
        queryClient.invalidateQueries({ queryKey: ['manager-vehicle-edit', selectedVehicle.id] }),
        queryClient.invalidateQueries({ queryKey: ['manager-vehicle-photos', selectedVehicle.id] }),
        queryClient.invalidateQueries({ queryKey: ['manager-interventions'] }),
        queryClient.invalidateQueries({ queryKey: ['manager-interventions-assigned'] }),
        queryClient.invalidateQueries({ queryKey: ['mechanic-interventions'] }),
        queryClient.invalidateQueries({ queryKey: ['cleaning-interventions'] }),
      ])

      const updatedStatusUi = mapStatusToUi(updatedStatus)
      setStatusSuccessMessage(
        assignedInterventionReference
          ? `Nouveau statut enregistré: ${updatedStatusUi.label}. Intervention ${assignedInterventionReference} assignée.`
          : `Nouveau statut enregistré: ${updatedStatusUi.label}.`,
      )
      setSelectedVehicle(null)
    } catch (error) {
      if (axios.isAxiosError(error)) {
        const data = error.response?.data as { code?: unknown; detail?: unknown; reservation?: unknown; intervention?: unknown } | undefined
        if (data?.code === 'RESERVATION_CONFLICT' && data.reservation && typeof data.reservation === 'object') {
          setStatusConflict(data.reservation as InterventionPlanningConflictReservation)
          setStatusApiError(null)
          return
        }
        if (data?.code === 'INTERVENTION_CONFLICT' && data.intervention && typeof data.intervention === 'object') {
          const conflict = data.intervention as { planned_start_at?: string; planned_end_at?: string; reference?: string }
          setStatusApiError(
            `${data.detail ?? 'Créneau indisponible'}${conflict.reference ? ` (${conflict.reference})` : ''}`
              + (typeof conflict.planned_start_at === 'string' && typeof conflict.planned_end_at === 'string' ? ` ${new Intl.DateTimeFormat(clientLocale(), { dateStyle: 'short', timeStyle: 'short' }).format(new Date(conflict.planned_start_at))} → ${new Intl.DateTimeFormat(clientLocale(), { dateStyle: 'short', timeStyle: 'short' }).format(new Date(conflict.planned_end_at))}` : ''),
          )
          return
        }
        if (typeof data?.detail === 'string' && data.detail.trim()) {
          setStatusApiError(data.detail)
          return
        }
      }
      setStatusApiError(getStatusSubmitError(error))
    }
  }

  const handleSubmitValidationDecision = async (event: React.FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    if (!selectedValidation) {
      return
    }

    setValidationError(null)

    try {
      if (validationDecision === 'RELANCER') {
        const assignedUserId = Number(validationAssigneeId)
        if (!Number.isInteger(assignedUserId) || assignedUserId <= 0) {
          setValidationError('Veuillez sélectionner une personne à affecter.')
          return
        }
        if (!validationReason.trim()) {
          setValidationError('Le motif est obligatoire pour relancer une intervention.')
          return
        }

        const intervention = await relaunchInterventionMutation.mutateAsync({
          vehicle_id: selectedValidation.vehicle.id,
          reservation_id: null,
          type: selectedValidation.validation.interventionType,
          description: validationReason.trim(),
        })
        await relaunchAssignMutation.mutateAsync({ id: intervention.id, assignedUserId })
        setStatusSuccessMessage(
          selectedValidation.validation.interventionType === 'MECANIQUE'
            ? 'Nouvelle intervention de maintenance créée et assignée.'
            : 'Nouvelle intervention de nettoyage créée et assignée.',
        )
      } else {
        await validationStatusMutation.mutateAsync({
          vehicleId: selectedValidation.vehicle.id,
          status: validationDecision,
        })
        setStatusSuccessMessage(
          validationDecision === 'DISPONIBLE'
            ? 'Le véhicule est maintenant disponible.'
            : 'La décision du gestionnaire a été enregistrée.',
        )
      }

      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ['manager-vehicles'] }),
        queryClient.invalidateQueries({ queryKey: ['manager-interventions'] }),
        queryClient.invalidateQueries({ queryKey: ['manager-interventions-assigned'] }),
        queryClient.invalidateQueries({ queryKey: ['mechanic-interventions'] }),
        queryClient.invalidateQueries({ queryKey: ['cleaning-interventions'] }),
      ])
      setSelectedValidation(null)
    } catch (error) {
      setValidationError(getStatusSubmitError(error))
    }
  }

  const renderStatusFormFor = (vehicle: ManagementVehicleListItem): ReactNode => {
    if (selectedVehicle?.id !== vehicle.id) {
      return null
    }

    return (
      <VehicleStatusForm
        key={vehicle.id}
        currentStatus={vehicle.public_status as VehicleManagementStatus}
        vehicleLabel={`${vehicle.brand} ${vehicle.model_name}${getRegistrationNumber(vehicle) ? ` · ${getRegistrationNumber(vehicle)}` : ''}`}
        assignees={assigneesQuery.data ?? []}
        isLoadingAssignees={assigneesQuery.isLoading}
        onSubmit={handleSubmitStatus}
        onCancel={() => {
          setSelectedVehicle(null)
          setStatusApiError(null)
          setStatusConflict(null)
        }}
        isSubmitting={statusMutation.isPending || planInterventionMutation.isPending}
        apiError={statusApiError}
        conflictReservation={statusConflict}
        reservationBasePath={`${basePath}/reservations`}
        forcedStatus={planningType}
        vehicleId={selectedVehicle.id}
        reservations={reservations}
        interventions={interventions}
      />
    )
  }

  const renderValidationPanelFor = (vehicle: ManagementVehicleListItem): ReactNode => {
    if (!selectedValidation || selectedValidation.vehicle.id !== vehicle.id) {
      return null
    }

    return (
      <div className="space-y-4 rounded-2xl border border-[#DCE8FF] bg-white p-4 shadow-[0_1px_2px_rgba(15,23,42,0.04)]">
        <div className="flex flex-col gap-2 sm:flex-row sm:items-start sm:justify-between">
          <div>
            <p className="text-sm font-semibold text-[#0F172A]">{t("professional.rapport_intervention")}</p>
            <p className="mt-1 text-xs text-slate-500">{selectedValidation.validation.label}</p>
          </div>
          <Button type="button" variant="secondary" size="sm" onClick={() => setSelectedValidation(null)}>
            {t("client.fermer")}</Button>
        </div>

        <InterventionReport intervention={selectedValidation.validation.intervention} />

        {validationError ? <Alert variant="danger" title={t("professional.validation_impossible")} message={professionalDisplay(t, validationError)} /> : null}

        <form className="space-y-4 border-t border-[#E5E7EB] pt-4" onSubmit={handleSubmitValidationDecision}>
          <div className="grid gap-4 md:grid-cols-2">
            <div className="space-y-2">
              <label className="block text-sm font-medium text-[#1F2937]" htmlFor={`manager-validation-decision-${vehicle.id}`}>
                {t("professional.decision_du_gestionnaire")}</label>
              <select
                id={`manager-validation-decision-${vehicle.id}`}
                value={validationDecision}
                onChange={(event) => setValidationDecision(event.target.value as ManagerDecision)}
                className="block h-12 w-full rounded-2xl border border-[#E5E7EB] bg-white px-4 text-sm text-[#1F2937] shadow-sm outline-none transition focus:border-[#2563EB] focus:ring-2 focus:ring-blue-100"
              >
                <option value="DISPONIBLE">{t("professional.remettre_disponible")}</option>
                <option value="A_CONTROLER">{t("client.a_controler_alt")}</option>
                <option value="INDISPONIBLE">{t("public.indisponible")}</option>
                <option value="RELANCER">{selectedValidation.validation.interventionType === 'MECANIQUE' ? t("professional.relancer_une_maintenance") : t("professional.relancer_un_nettoyage")}</option>
              </select>
            </div>

            {validationDecision === 'RELANCER' ? (
              <div className="space-y-2">
                <label className="block text-sm font-medium text-[#1F2937]" htmlFor={`manager-validation-assignee-${vehicle.id}`}>
                  {selectedValidation.validation.interventionType === 'MECANIQUE' ? t("professional.mecanicien_affecte") : t("professional.agent_de_nettoyage_affecte")}
                </label>
                <select
                  id={`manager-validation-assignee-${vehicle.id}`}
                  value={validationAssigneeId}
                  onChange={(event) => setValidationAssigneeId(event.target.value)}
                  className="block h-12 w-full rounded-2xl border border-[#E5E7EB] bg-white px-4 text-sm text-[#1F2937] shadow-sm outline-none transition focus:border-[#2563EB] focus:ring-2 focus:ring-blue-100"
                >
                  <option value="">{t("professional.selectionner")}</option>
                  {validationAssignees.map((assignee) => (
                    <option key={assignee.id} value={assignee.id}>
                      {`${assignee.first_name} ${assignee.last_name}`.trim() || assignee.email}
                    </option>
                  ))}
                </select>
              </div>
            ) : null}
          </div>

          {validationDecision === 'RELANCER' ? (
            <Input
              label={t("professional.motif")}
              value={validationReason}
              onChange={(event) => setValidationReason(event.target.value)}
              placeholder={selectedValidation.validation.interventionType === 'MECANIQUE' ? t("professional.motif_de_la_nouvelle_maintenance") : t("professional.motif_du_nouveau_nettoyage")}
            />
          ) : null}

          <div className="flex flex-wrap justify-end gap-3">
            <Button type="button" variant="secondary" onClick={() => setSelectedValidation(null)}>
              {t("client.annuler")}</Button>
            <Button type="submit" disabled={validationStatusMutation.isPending || relaunchInterventionMutation.isPending || relaunchAssignMutation.isPending}>
              {t("professional.confirmer_la_decision")}</Button>
          </div>
        </form>
      </div>
    )
  }

  return (
    <section className="mx-auto max-w-7xl space-y-6 px-4 py-8 sm:px-6 lg:px-8">
      <div className="flex flex-wrap items-start justify-between gap-4">
        <h1 className="text-3xl font-semibold text-[#0F172A]">{t("professional.gestion_des_vehicules")}</h1>

        <div className="flex flex-wrap items-center gap-3">
          <Link to={`${basePath}/vehicles/new`}>
            <Button>{t("professional.ajouter_un_vehicule")}</Button>
          </Link>
          <Button variant="secondary" onClick={() => navigate('/')}>{t("public.retour")}</Button>
        </div>
      </div>

      {successMessage ? (
        <Alert
          variant="success"
          title={t("professional.operation_reussie")}
          message={
            <div className="flex items-center justify-between gap-3">
              <span>{successMessage}</span>
              <Button
                variant="secondary"
                size="sm"
                onClick={() => navigate(location.pathname, { replace: true, state: null })}
              >
                {t("client.fermer")}</Button>
            </div>
          }
        />
      ) : null}

      {statusSuccessMessage ? (
        <Alert variant="success" title={t("professional.statut_mis_a_jour")} message={professionalDisplay(t, statusSuccessMessage)} />
      ) : null}

      {serviceToggleError ? <Alert variant="danger" message={serviceToggleError} /> : null}

      {vehiclesQuery.isLoading ? (
        <div className="flex min-h-[35vh] items-center justify-center">
          <LoadingSpinner size="lg" aria-label={t("professional.chargement_des_vehicules")} />
        </div>
      ) : null}

      {vehiclesQuery.isError ? (
        <Alert
          variant="danger"
          title={t("public.erreur_de_chargement")}
          message={
            <div className="flex flex-col gap-3">
              <span>{t("professional.impossible_de_charger_la_liste_des_vehicules")}</span>
              <div>
                <Button variant="danger" size="sm" onClick={() => void vehiclesQuery.refetch()}>
                  {t("client.reessayer_alt")}</Button>
              </div>
            </div>
          }
        />
      ) : null}

      {!vehiclesQuery.isLoading && !vehiclesQuery.isError && vehicles.length === 0 ? (
        <EmptyState
          title={t("professional.aucun_vehicule")}
          description={t("professional.aucun_vehicule_n_est_actuellement_enregistre_dans_la_flotte")}
          action={
            <Button variant="secondary" size="sm" onClick={() => void vehiclesQuery.refetch()}>
              {t("client.reessayer_alt")}</Button>
          }
        />
      ) : null}

      {!vehiclesQuery.isLoading && !vehiclesQuery.isError && vehicles.length > 0 ? (
        <>
          <div className="flex flex-col gap-4 xl:hidden">
            {vehicleRows.map(({ vehicle, pendingValidation, operationalState }) => {
              return (
                <VehicleMobileCard
                  key={vehicle.id}
                  vehicle={vehicle}
                  pendingValidation={pendingValidation}
                  operationalState={operationalState}
                  onPlanIntervention={handleOpenPlanningForm}
                  onToggleActive={handleToggleActive}
                  onOpenValidation={handleOpenValidation}
                  basePath={basePath}
                  statusForm={renderStatusFormFor(vehicle)}
                  validationPanel={renderValidationPanelFor(vehicle)}
                />
              )
            })}
          </div>

          <div className="hidden overflow-x-auto rounded-3xl border border-[#E5E7EB] bg-white shadow-[0_1px_3px_rgba(15,23,42,0.06)] xl:block">
            <table className="w-full min-w-[1120px] border-collapse text-left">
              <thead className="border-b border-[#E5E7EB] bg-[#F8FAFC]">
                <tr>
                  <th className="px-4 py-3 text-xs font-semibold uppercase tracking-wide text-slate-500">{t("professional.photo")}</th>
                  <th className="px-4 py-3 text-xs font-semibold uppercase tracking-wide text-slate-500">{t("client.vehicule_alt")}</th>
                  <th className="px-4 py-3 text-xs font-semibold uppercase tracking-wide text-slate-500">{t("professional.immatriculation")}</th>
                  <th className="min-w-[8.5rem] whitespace-nowrap px-4 py-3 text-xs font-semibold uppercase tracking-wide text-slate-500">{t("professional.etat_actuel")}</th>
                  <th className="px-4 py-3 text-xs font-semibold uppercase tracking-wide text-slate-500">{t("professional.parking_place")}</th>
                  <th className="w-[30rem] px-4 py-3 text-xs font-semibold uppercase tracking-wide text-slate-500">{t("professional.actions")}</th>
                </tr>
              </thead>
              <tbody>
                {vehicleRows.map(({ vehicle, pendingValidation, operationalState }) => {
                  return (
                    <VehicleDesktopRow
                      key={vehicle.id}
                      vehicle={vehicle}
                      pendingValidation={pendingValidation}
                      operationalState={operationalState}
                      onPlanIntervention={handleOpenPlanningForm}
                      onToggleActive={handleToggleActive}
                      onOpenValidation={handleOpenValidation}
                      basePath={basePath}
                      statusForm={renderStatusFormFor(vehicle)}
                      validationPanel={renderValidationPanelFor(vehicle)}
                    />
                  )
                })}
              </tbody>
            </table>
          </div>

          <div className="flex flex-wrap items-center justify-between gap-3 rounded-2xl border border-[#E5E7EB] bg-white px-4 py-3">
            <p className="text-sm text-slate-600">
              {t("client.total")}<span className="font-semibold text-[#1F2937]">{vehiclesQuery.data?.count ?? 0}</span>
            </p>

            <div className="flex items-center gap-2">
              <Button
                variant="secondary"
                size="sm"
                disabled={!vehiclesQuery.data?.previous || page <= 1}
                onClick={() => setPage((current) => Math.max(1, current - 1))}
              >
                {t("client.precedent_alt")}</Button>
              <span className="text-sm font-medium text-slate-700">{t("client.page")} {page} / {totalPages}</span>
              <Button
                variant="secondary"
                size="sm"
                disabled={!vehiclesQuery.data?.next}
                onClick={() => setPage((current) => current + 1)}
              >
                {t("client.suivant")}</Button>
            </div>
          </div>
        </>
      ) : null}
    </section>
  )
}
