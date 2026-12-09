import type { StatusVariant } from '../components/ui/StatusBadge'

// Single source of truth so client and manager reservation lists show identical labels and colors.
export function getReservationStatusUi(
  status: string | undefined,
  cancellationSource?: string | null,
): { labelKey: string; variant: StatusVariant } {
  switch (status) {
    case 'CONFIRMEE':
      return { labelKey: 'client.confirmee', variant: 'success' }
    case 'REAFFECTATION_REQUIRED':
      return { labelKey: 'client.a_reaffecter', variant: 'warning' }
    case 'EN_COURS':
      return { labelKey: 'client.en_cours', variant: 'info' }
    case 'A_CONTROLER':
      return { labelKey: 'client.a_controler', variant: 'warning' }
    case 'TERMINEE':
      return { labelKey: 'client.terminee', variant: 'success' }
    case 'NON_UTILISEE':
      return { labelKey: 'client.non_utilisee', variant: 'neutral' }
    case 'ANNULEE':
      if (cancellationSource === 'CLIENT') return { labelKey: 'client.annulee_par_le_client', variant: 'danger' }
      if (cancellationSource === 'GESTIONNAIRE') return { labelKey: 'client.annulee_par_le_gestionnaire', variant: 'danger' }
      if (cancellationSource === 'SYSTEME') return { labelKey: 'client.annulee_automatiquement', variant: 'danger' }
      return { labelKey: 'client.annulee', variant: 'danger' }
    default:
      return { labelKey: 'client.non_confirmee', variant: 'neutral' }
  }
}
