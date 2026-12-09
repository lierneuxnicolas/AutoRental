import assert from 'node:assert/strict'
import { test } from 'node:test'
import { confirmReservationCheckout } from './stripeReservationCheckout.ts'

const intent = (status) => ({ paymentIntent: { status } })

function checkout({ deposit = 'requires_capture', rental = 'succeeded', existing = 'requires_payment_method' } = {}) {
  const calls = []
  let depositPrepared = false
  const actions = {
    prepareDeposit: async () => {
      calls.push('prepare deposit')
      const current = depositPrepared ? 'AUTORISEE' : 'EN_ATTENTE'
      depositPrepared = true
      return { deposit_status: current, client_secret: 'deposit' }
    },
    confirmDeposit: async () => { calls.push('confirm deposit'); return intent(deposit) },
    prepareRental: async () => { calls.push('prepare rental'); return { client_secret: 'rental' } },
    readRental: async () => { calls.push('read rental'); return intent(existing) },
    confirmRental: async () => { calls.push('confirm rental'); return intent(rental) },
    cancelUnpaidDeposit: async () => { calls.push('cancel deposit') },
  }
  return { actions, calls }
}

test('confirms the hold and checks it server side before confirming rental', async () => {
  const { actions, calls } = checkout()
  assert.equal(await confirmReservationCheckout(actions), 'succeeded')
  assert.deepEqual(calls, ['prepare deposit', 'confirm deposit', 'prepare deposit', 'prepare rental', 'read rental', 'confirm rental'])
})

test('a refused deposit stops the rental payment', async () => {
  const { actions, calls } = checkout({ deposit: 'requires_payment_method' })
  assert.equal(await confirmReservationCheckout(actions), 'depositFailed')
  assert.deepEqual(calls, ['prepare deposit', 'confirm deposit'])
})

test('a refused rental requests cancellation of its hold', async () => {
  const { actions, calls } = checkout({ rental: 'requires_payment_method' })
  assert.equal(await confirmReservationCheckout(actions), 'rentalFailed')
  assert.equal(calls.at(-1), 'cancel deposit')
})

test('resuming a successful rental never confirms it twice', async () => {
  const { actions, calls } = checkout({ existing: 'succeeded' })
  assert.equal(await confirmReservationCheckout(actions), 'succeeded')
  assert.ok(!calls.includes('confirm rental'))
})

test('renewing the deposit does not prepare a second rental payment', async () => {
  const { actions, calls } = checkout()
  assert.equal(await confirmReservationCheckout(actions, true), 'succeeded')
  assert.deepEqual(calls, ['prepare deposit', 'confirm deposit', 'prepare deposit'])
})
