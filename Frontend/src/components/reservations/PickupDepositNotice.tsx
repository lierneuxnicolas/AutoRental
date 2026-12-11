import { useTranslation } from 'react-i18next'
import { Link } from 'react-router-dom'
import Button from '../ui/Button'

export default function PickupDepositNotice({ reservationId }: { reservationId: number }) {
  const { t } = useTranslation()

  return (
    <div className="space-y-2 rounded-xl bg-amber-50 p-3 text-sm text-amber-950">
      <p role="status">{t('stripeCheckout.pickupDepositRequired')}</p>
      <Link className="inline-block" to={`/payment?reservationId=${reservationId}&renewDeposit=1&step=unlock`}>
        <Button size="sm">{t('stripeCheckout.validateDeposit')}</Button>
      </Link>
    </div>
  )
}
