import { useI18n } from 'vue-i18n'
import { useNavigateTo } from '@/core/navigation/navigateTo'
import { openConfirm } from '@/shared/composables/useConfirm'
import type { InstalledPluginView, LifecycleAction } from '../pluginCenterModel'
import { usePluginCenter } from '../usePluginCenter'

export function useInstalledActions() {
  const navigateTo = useNavigateTo()
  const { t } = useI18n()
  const { batch, data, installation, runLifecycle } = usePluginCenter()

  const request = async (view: InstalledPluginView, action: LifecycleAction): Promise<boolean> => {
    if (view.drift === 'package_removed') {
      const confirmed = await openConfirm({
        title: t('bootstrap.failure.missing'),
        description: t('bootstrap.failure.missingNext'),
        okText: t('bootstrap.failure.market'),
        cancelText: t('core.common.cancel'),
      })
      if (confirmed) await navigateTo('/plugins/market')
      return false
    }
    if (action !== 'uninstall') return runLifecycle(view, action)
    if (!view.pluginId || !(await batch.enabled())) return false
    if (!batch.isRemoving(view.pluginId)) return batch.queueUninstall(view.pluginId)
    if (batch.running.value || batch.state.value.phase === 'confirm') return false
    batch.remove(view.pluginId)
    return true
  }

  const upgrade = (view: InstalledPluginView): Promise<boolean> =>
    view.upgrade && !batch.isRemoving(view.pluginId)
      ? installation.install(view.upgrade.document)
      : Promise.resolve(false)

  return { retryUsage: () => data.reloadUsage(), request, upgrade }
}
