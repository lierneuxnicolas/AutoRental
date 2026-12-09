import type { PaymentIntent, PaymentIntentResult } from '@stripe/stripe-js'
import type { ReservationDepositResponse, ReservationPaymentIntentResponse } from '../types/payment'

export function isDepositRenewalRequired(code: unknown): boolean {
  return code === 'DEPOSIT_AUTHORIZATION_EXPIRED' || code === 'DEPOSIT_NOT_AUTHORIZED'
}

export async function confirmReservationCheckout(actions: {
  prepareDeposit: () => Promise<ReservationDepositResponse>
  confirmDeposit: (secret: string) => Promise<PaymentIntentResult>
  prepareRental: () => Promise<ReservationPaymentIntentResponse>
  readRental: (secret: string) => Promise<PaymentIntentResult>
  confirmRental: (secret: string, status: PaymentIntent.Status | undefined) => Promise<PaymentIntentResult>
  cancelUnpaidDeposit: () => Promise<void>
}, depositOnly = false): Promise<'depositFailed' | 'rentalFailed' | 'cleanupPending' | 'pending' | 'succeeded' | 'processing'> {
  const deposit = await actions.prepareDeposit()
  if (deposit.deposit_status !== 'AUTORISEE') {
    if (!deposit.client_secret) return 'depositFailed'
    const result = await actions.confirmDeposit(deposit.client_secret)
    if (result.paymentIntent?.status !== 'requires_capture') {
      return result.paymentIntent?.status === 'processing' ? 'pending' : 'depositFailed'
    }
    if ((await actions.prepareDeposit()).deposit_status !== 'AUTORISEE') return 'depositFailed'
  }
  if (depositOnly) return 'succeeded'

  const cancelAfterFailure = async () => {
    try {
      await actions.cancelUnpaidDeposit()
      return 'rentalFailed' as const
    } catch {
      return 'cleanupPending' as const
    }
  }
  let rental: ReservationPaymentIntentResponse
  try {
    rental = await actions.prepareRental()
  } catch {
    return cancelAfterFailure()
  }
  if (!rental.client_secret) return cancelAfterFailure()
  const current = await actions.readRental(rental.client_secret)
  const currentStatus = current.paymentIntent?.status
  if (currentStatus === 'succeeded' || currentStatus === 'processing') return currentStatus
  if (current.error) return 'pending'
  const result = await actions.confirmRental(rental.client_secret, currentStatus)
  const status = result.paymentIntent?.status ?? result.error?.payment_intent?.status
  if (status === 'succeeded' || status === 'processing') return status
  if (status === 'requires_payment_method' || status === 'canceled' || result.error?.type === 'card_error') {
    return cancelAfterFailure()
  }
  // An ambiguous confirmation is reconciled on the next attempt using the same intent.
  return 'pending'
}
