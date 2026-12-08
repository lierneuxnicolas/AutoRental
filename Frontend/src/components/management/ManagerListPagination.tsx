import { useTranslation } from 'react-i18next'
import { MANAGER_PAGE_SIZE } from '../../config/managerPagination'
import Button from '../ui/Button'

export default function ManagerListPagination({ count, page, onPageChange }: {
  count: number
  page: number
  onPageChange: (page: number) => void
}) {
  const { t } = useTranslation()
  const totalPages = Math.max(1, Math.ceil(count / MANAGER_PAGE_SIZE))

  return (
    <div className="flex flex-wrap items-center justify-between gap-3 text-sm text-slate-600">
      <p>{t('client.total')} {count}</p>
      {totalPages > 1 ? (
        <div className="flex items-center gap-2">
          <Button size="sm" variant="secondary" disabled={page <= 1} onClick={() => onPageChange(page - 1)}>
            {t('client.precedent_alt')}
          </Button>
          <span>{t('client.page')} {page} / {totalPages}</span>
          <Button size="sm" variant="secondary" disabled={page >= totalPages} onClick={() => onPageChange(page + 1)}>
            {t('client.suivant')}
          </Button>
        </div>
      ) : null}
    </div>
  )
}
