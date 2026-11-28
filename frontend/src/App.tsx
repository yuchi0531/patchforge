import { Navigate, Route, Routes } from "react-router-dom"

import { AppShell } from "@/components/app-shell"
import { AppsPage } from "@/pages/apps"
import { BuildsPage } from "@/pages/builds"
import { DashboardPage } from "@/pages/dashboard"
import { PatchesPage } from "@/pages/patches"
import { RepoSettingsPage } from "@/pages/repo-settings"
import { SettingsPage } from "@/pages/settings"
import { SourcesPage } from "@/pages/sources"

export default function App() {
  return (
    <Routes>
      <Route element={<AppShell />}>
        <Route index element={<DashboardPage />} />
        <Route path="sources" element={<SourcesPage />} />
        <Route path="apps" element={<AppsPage />} />
        <Route path="patches" element={<PatchesPage />} />
        <Route path="builds" element={<BuildsPage />} />
        <Route path="repository" element={<RepoSettingsPage />} />
        <Route path="settings" element={<SettingsPage />} />
        <Route path="*" element={<Navigate to="/" replace />} />
      </Route>
    </Routes>
  )
}
