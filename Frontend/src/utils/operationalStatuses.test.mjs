import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { test } from 'node:test'
import { getReservationStatusUi } from './reservationStatus.ts'
import { getVehicleOperationalState } from './vehicleOperationalStatus.ts'

const vehicle = { id: 6, is_active: true, public_status: 'DISPONIBLE' }
const reservation = (status) => ({ vehicle, status })
const state = (status, { jobs = [], bookings = [], pending = false, ...flags } = {}) =>
  getVehicleOperationalState({ ...vehicle, public_status: status, ...flags }, jobs, bookings, pending)

test('a validated departure stays rented before pickup time and after expected return', () => {
  for (const [start_at, end_at] of [['2099-01-01', '2099-01-02'], ['2000-01-01', '2000-01-02']]) {
    const rental = { ...reservation('EN_COURS'), start_at, end_at }
    const ui = state('LOUE', { bookings: [rental] })
    assert.equal(ui.variant, 'info')
    assert.equal(ui.rental, rental)
    assert.equal(ui.canPlanIntervention, false)
    assert.equal(ui.canWithdraw, false)
  }
  assert.equal(state('LOUE').labelKey, 'vehicleStatus.rented')
  assert.equal(state('LOUE').canWithdraw, false)
  assert.equal(state('DISPONIBLE', { bookings: [reservation('EN_COURS')] }).variant, 'info')
  assert.equal(state('DISPONIBLE', { bookings: [reservation('EN_COURS')] }).canWithdraw, false)
  assert.equal(state('DISPONIBLE', { bookings: [reservation('A_CONTROLER')] }).variant, 'success')
  assert.equal(state('DISPONIBLE', { bookings: [reservation('A_CONTROLER')] }).canWithdraw, true)
  assert.equal(state('RESERVE', { bookings: [reservation('CONFIRMEE')] }).variant, 'success')
})

test('a blocking vehicle state displays a red badge and its actual reason', () => {
  const cases = [
    ['MAINTENANCE', {}, 'maintenance'],
    ['NETTOYAGE', {}, 'cleaning'],
    ['ACCIDENTE', {}, 'accident'],
    ['A_CONTROLER', { has_urgent_checkin_anomaly: true }, 'blockingInspection'],
    ['INDISPONIBLE', { jobs: [{ vehicle, status: 'A_ATTRIBUER' }] }, 'waitingIntervention'],
    ['DISPONIBLE', { is_active: false }, 'retired'],
    ['INDISPONIBLE', {}, 'temporarilyUnavailable'],
    ['DISPONIBLE', { jobs: [{ vehicle, status: 'EN_PAUSE', intervention_type: 'MECANIQUE' }] }, 'maintenance'],
  ]
  for (const [status, options, reason] of cases) {
    const ui = state(status, options)
    assert.equal(ui.labelKey, 'vehicleStatus.unavailable')
    assert.equal(ui.variant, 'danger')
    assert.equal(ui.reasonKey, `vehicleStatus.${reason}`)
  }
})

test('reservation statuses share badge colors and have explicit cancellation sources', () => {
  const cases = [
    ['CONFIRMEE', null, 'confirmee', 'success'],
    ['EN_COURS', null, 'en_cours', 'info'],
    ['A_CONTROLER', null, 'a_controler', 'warning'],
    ['TERMINEE', null, 'terminee', 'success'],
    ['REAFFECTATION_REQUIRED', null, 'a_reaffecter', 'warning'],
    ['NON_UTILISEE', null, 'non_utilisee', 'neutral'],
    ['ANNULEE', 'CLIENT', 'annulee_par_le_client', 'danger'],
    ['ANNULEE', 'GESTIONNAIRE', 'annulee_par_le_gestionnaire', 'danger'],
    ['ANNULEE', 'SYSTEME', 'annulee_automatiquement', 'danger'],
    ['ANNULEE', null, 'annulee', 'danger'],
  ]
  const catalogs = ['fr', 'nl', 'en'].map((locale) =>
    JSON.parse(readFileSync(new URL(`../i18n/${locale}.json`, import.meta.url), 'utf8')),
  )
  for (const [status, source, key, variant] of cases) {
    assert.deepEqual(getReservationStatusUi(status, source), { labelKey: `client.${key}`, variant })
    assert.ok(catalogs.every((catalog) => catalog.client[key]))
  }
  for (const key of Object.keys(catalogs[0].vehicleStatus)) {
    assert.ok(catalogs.every((catalog) => catalog.vehicleStatus[key]))
  }
})
