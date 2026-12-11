import { PageHeader } from '@/components/layout/PageHeader'
import { ApiKeyManager } from '@/components/settings/ApiKeyManager'
import { AutoDeleteChatsCard } from '@/components/settings/AutoDeleteChatsCard'
import { EnvPreview } from '@/components/settings/EnvPreview'
import { t, useLanguage } from '@/lib/i18n'

export default function SettingsPage() {
  useLanguage()
  return (
    <div className="space-y-6 animate-fade-in">
      <PageHeader
        title={t('设置')}
        description={t('管理客户端 API Key、上游会话清理，并查看当前运行时配置')}
      />
      <ApiKeyManager />
      <AutoDeleteChatsCard />
      <EnvPreview />
    </div>
  )
}
