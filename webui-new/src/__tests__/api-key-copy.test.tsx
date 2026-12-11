import { afterEach, expect, it, vi } from 'vitest'
import { cleanup, render, screen } from '@testing-library/react'
import { ApiKeyManager } from '@/components/settings/ApiKeyManager'
import { useLangStore } from '@/stores/lang'

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

it('offers repeat copy only for keys the server marks as recoverable', async () => {
  useLangStore.setState({ lang: 'zh' })
  const common = { prefix: 'sk-test', enabled: true, created_at: 1_700_000_000 }
  vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({
    keys: [
      { ...common, id: 'legacy', name: 'legacy-client', can_reveal: false },
      { ...common, id: 'encrypted', name: 'encrypted-client', can_reveal: true },
    ],
  }), { headers: { 'Content-Type': 'application/json' } })))

  render(<ApiKeyManager />)

  expect(await screen.findByText('legacy-client')).toBeTruthy()
  expect(screen.queryByRole('button', { name: '复制 legacy-client' })).toBeNull()
  expect(screen.getByText('完整 Key 无法再次复制')).toBeTruthy()
  expect(screen.getByRole('button', { name: '复制 encrypted-client' })).toBeTruthy()
})
