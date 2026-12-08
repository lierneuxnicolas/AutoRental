import { useTranslation } from 'react-i18next'
import heroImage from '../../assets/home-clio-brussels.webp'

const sloganStyle = 'text-4xl font-semibold tracking-tight text-[#1F2937] sm:text-5xl lg:text-6xl'

export default function Hero() {
  const { t } = useTranslation()
  return (
    <section className="relative overflow-hidden rounded-[32px] border border-slate-200 bg-white pb-36 shadow-[0_10px_30px_rgba(15,23,42,0.06)] sm:pb-44 md:pb-0">
      <img
        src={heroImage}
        alt=""
        width={1280}
        height={853}
        fetchPriority="high"
        className="absolute inset-y-0 right-0 h-full w-[70%] object-cover object-[72%_45%] [mask-image:linear-gradient(to_right,transparent,black_76%)] md:object-[center_45%] md:[mask-image:linear-gradient(to_right,transparent,black_55%)]"
      />
      <div className="relative z-10 p-6 pb-2 sm:p-8 sm:pb-2 md:w-3/5 md:py-8 lg:p-10">
        <div className="relative">
          {/* Le slogan français fixe la hauteur à chaque largeur d’écran. */}
          <div aria-hidden="true" className={`invisible ${sloganStyle}`}>
            {t('public.louez_une_voiture_simplement', { lng: 'fr' })}
            <br />
            {t('public.partout_a_tout_moment', { lng: 'fr' })}
          </div>
          <div className="absolute inset-0 flex items-center">
            <h1 className={sloganStyle}>
              {t('public.louez_une_voiture_simplement')}
              <br />
              <span className="text-[#2563EB]">{t('public.partout_a_tout_moment')}</span>
            </h1>
          </div>
        </div>
      </div>
    </section>
  )
}
