import { useTranslation } from 'react-i18next'
export default function Hero() {
  const { t } = useTranslation()
  return (
    <section className="rounded-[32px] border border-slate-200 bg-white p-6 shadow-[0_10px_30px_rgba(15,23,42,0.06)] sm:p-8 lg:p-10">
      <div className="max-w-3xl">
        <h1 className="text-4xl font-semibold tracking-tight text-[#1F2937] sm:text-5xl lg:text-6xl">
          {t('public.louez_une_voiture_simplement')}
          <br />
          <span className="text-[#2563EB]">{t('public.partout_a_tout_moment')}</span>
        </h1>
      </div>
    </section>
  )
}
