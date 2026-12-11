import { CardCvcElement, CardExpiryElement, CardNumberElement, useElements, useStripe } from '@stripe/react-stripe-js'
import { useId, useRef, useState } from 'react'
import { useTranslation } from 'react-i18next'
import bancontactLogo from '../../assets/payments/bancontact.svg'
import mastercardLogo from '../../assets/payments/mastercard.svg'
import visaLogo from '../../assets/payments/visa.svg'
import Alert from '../feedback/Alert'
import Button from '../ui/Button'
import Input from '../ui/Input'
import { cancelUnpaidReservationDeposit, createReservationDeposit, createReservationPaymentIntent } from '../../services/paymentService'
import { confirmReservationCheckout } from '../../utils/stripeReservationCheckout'

interface Props {
  reservationId: number
  initialCardholderName?: string
  isSubmitting: boolean
  returnUrl: string
  depositOnly?: boolean
  onBack?: () => void
  onSubmit: (status: 'succeeded' | 'processing') => Promise<void>
  verifyBeforePayment?: () => Promise<boolean>
}

const stripeInputStyle = { base: { fontSize: '16px', color: '#0f172a', '::placeholder': { color: '#64748b' } } }
const stripeInputClass = 'mt-1 rounded-lg border border-slate-300 bg-white px-3 py-3 focus-within:border-blue-600 focus-within:ring-1 focus-within:ring-blue-600'
const tabClass = 'flex min-h-16 flex-wrap items-center gap-2 rounded-xl border border-slate-300 bg-white px-3 py-2 text-sm font-medium text-slate-700 peer-checked:border-blue-600 peer-checked:bg-blue-50 peer-checked:text-blue-800 peer-focus-visible:outline-2 peer-focus-visible:outline-offset-2 peer-focus-visible:outline-blue-600 peer-disabled:opacity-60'

export default function StripeReservationCheckout({
  reservationId, initialCardholderName = '', isSubmitting, returnUrl, depositOnly = false, onBack, onSubmit, verifyBeforePayment,
}: Props) {
  const { t } = useTranslation()
  const stripe = useStripe()
  const elements = useElements()
  const methodGroup = useId()
  const inFlight = useRef(false)
  const [confirming, setConfirming] = useState(false)
  const [fields, setFields] = useState({ number: false, expiry: false, cvc: false })
  const complete = fields.number && fields.expiry && fields.cvc
  const [name, setName] = useState(initialCardholderName)
  const [rentalMethod, setRentalMethod] = useState<'card' | 'bancontact'>('card')
  const [error, setError] = useState<string | null>(null)

  const submit = async () => {
    const card = elements?.getElement(CardNumberElement)
    if (!stripe || !card || !complete || !name.trim() || inFlight.current || isSubmitting) return
    inFlight.current = true
    setConfirming(true)
    setError(null)
    const billingDetails = { name: name.trim() }
    const resumeAuthentication = async (secret: string) => {
      const result = await stripe.handleNextAction({ clientSecret: secret })
      if (result.error) return { error: result.error }
      if (result.paymentIntent) return { paymentIntent: result.paymentIntent }
      return stripe.retrievePaymentIntent(secret)
    }
    const confirmCard = (secret: string) => stripe.confirmCardPayment(secret, {
      payment_method: { card, billing_details: billingDetails },
    })
    try {
      if (verifyBeforePayment && !await verifyBeforePayment()) {
        setError('public.les_verifications_avant_paiement_ont_echoue_ou_sont_indisponibles')
        return
      }
      const result = await confirmReservationCheckout({
        prepareDeposit: () => createReservationDeposit(reservationId, { mode: 'STRIPE_TEST' }),
        confirmDeposit: async (secret) => {
          const current = await stripe.retrievePaymentIntent(secret)
          if (current.error || current.paymentIntent?.status === 'requires_capture'
            || current.paymentIntent?.status === 'processing') return current
          return current.paymentIntent?.status === 'requires_action' ? resumeAuthentication(secret) : confirmCard(secret)
        },
        prepareRental: () => createReservationPaymentIntent(reservationId),
        readRental: (secret) => stripe.retrievePaymentIntent(secret),
        confirmRental: (secret, status) => {
          if (status === 'requires_action') return resumeAuthentication(secret)
          if (rentalMethod === 'card') return confirmCard(secret)
          return stripe.confirmBancontactPayment(secret, { payment_method: { billing_details: billingDetails }, return_url: returnUrl })
        },
        cancelUnpaidDeposit: () => cancelUnpaidReservationDeposit(reservationId),
      }, depositOnly)
      if (result === 'succeeded' || result === 'processing') await onSubmit(result)
      else setError(`stripeCheckout.${result}`)
    } catch {
      setError('stripeCheckout.pending')
    } finally {
      inFlight.current = false
      setConfirming(false)
    }
  }

  const busy = confirming || isSubmitting
  const stripeOptions = { disabled: busy, style: stripeInputStyle }
  const updateField = (field: keyof typeof fields, value: boolean) => {
    setFields((current) => ({ ...current, [field]: value }))
  }

  return (
    <div className="space-y-4">
      {!depositOnly ? (
        <fieldset className="grid grid-cols-2 gap-3" disabled={busy}>
          <legend className="sr-only">{t('stripeCheckout.rentalMethod')}</legend>
          <label className="cursor-pointer">
            <input className="peer sr-only" type="radio" name={methodGroup} value="card"
              checked={rentalMethod === 'card'} onChange={() => setRentalMethod('card')} />
            <span className={tabClass}>
              {t('stripeCheckout.card')}
              <span className="ml-auto flex items-center gap-1">
                <img className="h-5 w-8 object-contain" src={visaLogo} alt="Visa" />
                <img className="h-5 w-8 object-contain" src={mastercardLogo} alt="Mastercard" />
              </span>
            </span>
          </label>
          <label className="cursor-pointer">
            <input className="peer sr-only" type="radio" name={methodGroup} value="bancontact"
              checked={rentalMethod === 'bancontact'} onChange={() => setRentalMethod('bancontact')} />
            <span className={tabClass}>
              Bancontact
              <img className="ml-auto h-6 w-10 object-contain" src={bancontactLogo} alt="" />
            </span>
          </label>
        </fieldset>
      ) : null}
      <p className="text-sm text-slate-600">{t('stripeCheckout.holdExplanation')}</p>
      {!depositOnly && rentalMethod === 'bancontact' ? (
        <p className="rounded-lg bg-blue-50 p-3 text-sm text-blue-900">{t('stripeCheckout.bancontactCardRequired')}</p>
      ) : null}
      <div className="space-y-3 rounded-2xl border border-slate-200 bg-white p-4">
        <Input label={t('public.nom_et_prenom_du_titulaire')} autoComplete="cc-name" value={name}
          onChange={(event) => setName(event.target.value)} disabled={busy} />
        <div>
          <p className="text-sm font-medium text-slate-700">{t('stripeCheckout.cardNumber')}</p>
          <div className={stripeInputClass}>
            <CardNumberElement options={{ ...stripeOptions, showIcon: true }}
              onChange={(event) => updateField('number', event.complete)} />
          </div>
        </div>
        <div className="grid grid-cols-2 gap-3">
          <div>
            <p className="text-sm font-medium text-slate-700">{t('stripeCheckout.cardExpiry')}</p>
            <div className={stripeInputClass}>
              <CardExpiryElement options={stripeOptions} onChange={(event) => updateField('expiry', event.complete)} />
            </div>
          </div>
          <div>
            <p className="text-sm font-medium text-slate-700">{t('stripeCheckout.cardCvc')}</p>
            <div className={stripeInputClass}>
              <CardCvcElement options={stripeOptions} onChange={(event) => updateField('cvc', event.complete)} />
            </div>
          </div>
        </div>
      </div>
      {error ? <Alert variant="danger" message={t(error)} /> : null}
      <div className="flex flex-wrap justify-between gap-2">
        {onBack ? <Button variant="secondary" disabled={busy} onClick={onBack}>{t('public.retour')}</Button> : null}
        <Button disabled={!stripe || !complete || !name.trim() || busy} onClick={submit}>
          {t(busy ? 'public.paiement_en_cours' : depositOnly ? 'stripeCheckout.validateDeposit' : 'public.payer_et_confirmer')}
        </Button>
      </div>
    </div>
  )
}
