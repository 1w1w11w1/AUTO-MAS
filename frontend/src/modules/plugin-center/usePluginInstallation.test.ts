import { ref, computed } from 'vue'
import { expect, it, vi } from 'vite-plus/test'
import type { PluginCatalogDocument } from '@/api'
import type { PluginBatchController } from './usePluginBatch'
import { usePluginInstallation } from './usePluginInstallation'

it('安装和全部更新只加入同一批次，取消后不残留独立进度', async () => {
  const queueInstalls = vi.fn(async () => true)
  const draft = ref({ installs: [{ uid: 'a', pluginName: 'probe' }] })
  const batch = {
    draft,
    queueInstalls,
    state: ref({ phase: 'idle' }),
    running: computed(() => false),
  } as unknown as PluginBatchController
  const controller = usePluginInstallation(batch, () => true)
  const row = {
    uid: 'a',
    ui: { hints: { info: [{ field: 'install', editable: true }] } },
  } as PluginCatalogDocument
  await controller.install(row)
  await controller.installSequence([row, { uid: 'blocked' } as PluginCatalogDocument])
  expect(queueInstalls.mock.calls).toEqual([[[row]], [[row]]])
  expect(controller.taskOf('a')?.phase).toBe('queued')
  draft.value.installs = []
  expect(controller.taskOf('a')).toBeNull()
})
