import {
  GitBranchIcon,
  HammerIcon,
  LayoutDashboardIcon,
  ListChecksIcon,
  MenuIcon,
  PackageIcon,
  ServerIcon,
  SettingsIcon,
  SlidersHorizontalIcon,
  XIcon,
} from "lucide-react"
import { useState } from "react"
import { NavLink, Outlet } from "react-router-dom"

import { ThemeToggle } from "@/components/theme-toggle"
import { Button } from "@/components/ui/button"
import { cn } from "@/lib/utils"

const navigation = [
  { to: "/", label: "ダッシュボード", icon: LayoutDashboardIcon, end: true },
  { to: "/sources", label: "パッチソース", icon: GitBranchIcon },
  { to: "/apps", label: "アプリ", icon: PackageIcon },
  { to: "/patches", label: "パッチ設定", icon: SlidersHorizontalIcon },
  { to: "/builds", label: "ビルド履歴", icon: HammerIcon },
  { to: "/repository", label: "F-Droid 配布", icon: ServerIcon },
  { to: "/settings", label: "設定", icon: SettingsIcon },
]

export function AppShell() {
  const [mobileOpen, setMobileOpen] = useState(false)

  return (
    <div className="min-h-svh bg-background">
      {mobileOpen ? (
        <button
          type="button"
          className="fixed inset-0 z-40 bg-black/40 backdrop-blur-sm md:hidden"
          aria-label="メニューを閉じる"
          onClick={() => setMobileOpen(false)}
        />
      ) : null}

      <aside
        className={cn(
          "fixed inset-y-0 left-0 z-50 flex w-64 flex-col border-r bg-sidebar text-sidebar-foreground transition-transform duration-200 md:translate-x-0",
          mobileOpen ? "translate-x-0" : "-translate-x-full",
        )}
      >
        <div className="flex h-16 items-center justify-between border-b px-4">
          <NavLink to="/" className="flex items-center gap-3" onClick={() => setMobileOpen(false)}>
            <span className="relative flex size-9 items-center justify-center rounded-xl bg-primary text-primary-foreground shadow-sm">
              <HammerIcon className="size-5" />
              <span className="absolute -right-1 -bottom-1 size-3 rounded-full border-2 border-sidebar bg-emerald-500" />
            </span>
            <span className="leading-tight">
              <span className="block font-heading text-base font-semibold tracking-tight">
                PatchForge
              </span>
              <span className="block text-[10px] font-medium tracking-[0.16em] text-muted-foreground uppercase">
                LAN build console
              </span>
            </span>
          </NavLink>
          <Button
            variant="ghost"
            size="icon"
            className="md:hidden"
            onClick={() => setMobileOpen(false)}
            aria-label="メニューを閉じる"
          >
            <XIcon />
          </Button>
        </div>

        <nav className="flex-1 space-y-1 overflow-y-auto p-3">
          {navigation.map((item) => (
            <NavLink
              key={item.to}
              to={item.to}
              end={item.end}
              onClick={() => setMobileOpen(false)}
              className={({ isActive }) =>
                cn(
                  "group flex items-center gap-3 rounded-lg px-3 py-2 text-sm font-medium text-sidebar-foreground/65 transition-colors hover:bg-sidebar-accent hover:text-sidebar-accent-foreground",
                  isActive &&
                    "bg-sidebar-accent text-sidebar-accent-foreground shadow-sm ring-1 ring-sidebar-border",
                )
              }
            >
              {({ isActive }) => (
                <>
                  <item.icon
                    className={cn(
                      "size-4 text-muted-foreground transition-colors",
                      isActive && "text-sidebar-primary",
                    )}
                  />
                  <span>{item.label}</span>
                  {isActive ? (
                    <span className="ml-auto size-1.5 rounded-full bg-sidebar-primary" />
                  ) : null}
                </>
              )}
            </NavLink>
          ))}
        </nav>

        <div className="border-t p-3">
          <div className="rounded-lg bg-sidebar-accent/60 px-3 py-2.5 text-xs text-muted-foreground">
            <p className="font-medium text-foreground">ローカル管理</p>
            <p className="mt-1">LAN 内専用コンソール</p>
          </div>
        </div>
      </aside>

      <div className="flex min-h-svh flex-col md:pl-64">
        <header className="sticky top-0 z-30 flex h-16 items-center gap-3 border-b bg-background/80 px-4 backdrop-blur-md md:px-8">
          <Button
            variant="ghost"
            size="icon"
            className="md:hidden"
            onClick={() => setMobileOpen(true)}
            aria-label="メニューを開く"
          >
            <MenuIcon />
          </Button>
          <div className="flex items-center gap-2 text-xs text-muted-foreground">
            <ListChecksIcon className="size-3.5" />
            <span className="hidden sm:inline">F-Droid 互換リポジトリ管理</span>
            <span className="sm:hidden">PatchForge</span>
          </div>
          <div className="ml-auto flex items-center gap-2">
            <span className="hidden rounded-full border bg-muted/40 px-3 py-1 text-[11px] font-medium tracking-wide text-muted-foreground sm:inline-block">
              LAN ONLY
            </span>
            <ThemeToggle />
          </div>
        </header>
        <main className="flex-1 px-4 py-6 md:px-8 md:py-8">
          <Outlet />
        </main>
      </div>
    </div>
  )
}
