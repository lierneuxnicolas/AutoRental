import { useTranslation } from 'react-i18next'
import { useEffect, useMemo, useState } from 'react'
import { Link } from 'react-router-dom'
import { Alert, LoadingSpinner } from '../feedback'
import { VehicleCard } from '../vehicles'
import type { VehicleCardProps } from '../vehicles'
import { getPopularVehicles } from '../../services/vehicleService'
import type { PublicVehicle } from '../../types/vehicle'
import { resolveMediaUrl } from '../../utils/media'

export default function PopularVehicles() {
  const { t } = useTranslation()
  const [vehicles, setVehicles] = useState<PublicVehicle[]>([])
  const [isLoading, setIsLoading] = useState(true)
  const [errorMessage, setErrorMessage] = useState<string | null>(null)

  useEffect(() => {
    let isMounted = true

    async function loadVehicles() {
      setIsLoading(true)
      setErrorMessage(null)

      try {
        const payload = await getPopularVehicles()

        if (!isMounted) {
          return
        }

        setVehicles(payload)
      } catch {
        if (!isMounted) {
          return
        }

        setVehicles([])
        setErrorMessage('public.impossible_de_charger_les_vehicules_populaires_pour_le_moment')
      } finally {
        if (isMounted) {
          setIsLoading(false)
        }
      }
    }

    void loadVehicles()

    return () => {
      isMounted = false
    }
  }, [])

  const popularCards = useMemo(() => {
    return vehicles.slice(0, 3).map<VehicleCardProps>((vehicle) => ({
      id: vehicle.id,
      brand: vehicle.brand,
      modelName: vehicle.model_name,
      category: vehicle.category,
      pricePerDay: vehicle.category_daily_rate,
      fuelType: vehicle.fuel_type,
      transmission: vehicle.transmission,
      seats: vehicle.seats,
      imageUrl: resolveMediaUrl(vehicle.main_photo?.file) ?? undefined,
      status: vehicle.public_status,
    }))
  }, [vehicles])

  return (
    <section aria-labelledby="popular-vehicles-title">
      <div className="rounded-[32px] border border-slate-200 bg-white p-6 shadow-[0_10px_30px_rgba(15,23,42,0.06)] sm:p-8 lg:p-10">
        <div className="flex flex-col gap-4 sm:flex-row sm:items-end sm:justify-between">
          <div className="max-w-3xl">
            <h2 id="popular-vehicles-title" className="text-3xl font-semibold tracking-tight text-[#1F2937] sm:text-4xl">
              {t('public.vehicules_populaires')}
            </h2>
          </div>

          <Link
            to="/vehicles"
            className="inline-flex h-11 items-center justify-center rounded-2xl border border-slate-200 bg-white px-4 text-sm font-medium text-[#1F2937] shadow-sm transition-colors hover:bg-slate-50 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#2563EB] focus-visible:ring-offset-2"
          >
            {t('public.voir_tous_les_vehicules')}
          </Link>
        </div>

        {errorMessage ? (
          <Alert variant="danger" title={t('public.erreur_de_chargement')} message={t(errorMessage)} className="mt-8" />
        ) : null}

        {isLoading ? (
          <div className="mt-10 flex justify-center">
            <LoadingSpinner aria-label={t('public.chargement_des_vehicules_populaires')} />
          </div>
        ) : null}

        {!isLoading ? (
          <div className="mt-8 grid grid-cols-1 gap-5 sm:mt-10 md:grid-cols-2 lg:grid-cols-3">
            {popularCards.map((vehicle, index) => (
              <div key={vehicle.id} className="relative">
                <span className="absolute left-8 top-7 z-10 rounded-full bg-violet-50 px-2.5 py-0.5 text-xs font-semibold text-violet-700">
                  {t('public.rang_vehicule_populaire', { rank: index + 1 })}
                </span>
                <VehicleCard {...vehicle} />
              </div>
            ))}
          </div>
        ) : null}
      </div>
    </section>
  )
}