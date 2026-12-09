import type { ManagementInterventionResponse } from '../types/managementIntervention'
import type { ReservationManagementDetail } from '../types/managementReservation'
import type { ManagementVehicleListItem } from '../types/managementVehicle'

const badges = {
  parked: { labelKey: 'vehicleStatus.parked', variant: 'success' },
  rented: { labelKey: 'vehicleStatus.rented', variant: 'info' },
  unavailable: { labelKey: 'vehicleStatus.unavailable', variant: 'danger' },
} as const

function getUnavailableReason(
  status: string,
  active: boolean,
  blockingInspection: boolean,
  activeJob: ManagementInterventionResponse | undefined,
  waitingJob: boolean,
) {
  if (!active) return 'vehicleStatus.retired'
  if (blockingInspection) return 'vehicleStatus.blockingInspection'
  if (status === 'ACCIDENTE') return 'vehicleStatus.accident'
  if (status === 'MAINTENANCE' || activeJob?.intervention_type === 'MECANIQUE') return 'vehicleStatus.maintenance'
  if (status === 'NETTOYAGE' || activeJob?.intervention_type === 'NETTOYAGE') return 'vehicleStatus.cleaning'
  if (waitingJob && ['INDISPONIBLE', 'A_CONTROLER'].includes(status)) return 'vehicleStatus.waitingIntervention'
  if (status === 'A_CONTROLER') return 'vehicleStatus.blockingInspection'
  if (status === 'INDISPONIBLE') return 'vehicleStatus.temporarilyUnavailable'
  return null
}

export function getVehicleOperationalState(
  vehicle: ManagementVehicleListItem,
  interventions: ManagementInterventionResponse[],
  reservations: ReservationManagementDetail[],
  pendingValidation: boolean,
) {
  const status = vehicle.public_status.trim().toUpperCase()
  const bookings = reservations.filter((reservation) => reservation.vehicle.id === vehicle.id)
  const rental = bookings.find((reservation) => reservation.status === 'EN_COURS')
  const reassignment = bookings.find((reservation) => reservation.status === 'REAFFECTATION_REQUIRED')
  const scheduled = bookings
    .filter((reservation) => reservation.status === 'CONFIRMEE')
    .sort((left, right) => Date.parse(left.start_at) - Date.parse(right.start_at))[0]
  const jobs = interventions.filter((intervention) => intervention.vehicle.id === vehicle.id)
  const activeJob = jobs.find((intervention) => ['EN_COURS', 'EN_PAUSE'].includes(intervention.status))
  const waitingJob = jobs.some((intervention) => ['A_ATTRIBUER', 'ATTRIBUEE', 'PLANIFIEE'].includes(intervention.status))
  const urgent = status === 'A_CONTROLER' && vehicle.has_urgent_checkin_anomaly
  const rented = status === 'LOUE' || Boolean(rental)
  const reasonKey = getUnavailableReason(status, vehicle.is_active, urgent || pendingValidation, activeJob, waitingJob)

  return {
    ...(reasonKey ? badges.unavailable : rented ? badges.rented : badges.parked),
    reasonKey,
    rental,
    activeJob,
    urgent,
    canWithdraw: !rented,
    reservation: rental ?? reassignment ?? scheduled ?? null,
    canPlanIntervention: vehicle.is_active && !rented && activeJob?.status !== 'EN_COURS' && !pendingValidation,
  }
}
