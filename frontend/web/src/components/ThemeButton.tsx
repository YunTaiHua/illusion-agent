/**
 * @fileoverview 主题切换按钮
 *
 * 左栏窄栏、右栏折叠窄条与右栏底部共用同一套三态循环
 * （浅色 → 深色 → 跟随系统），仅外观随容器形态变化。
 *
 * @module ThemeButton
 */

import { useTheme } from '../hooks/useTheme';
import { t, type UiLanguage } from '../i18n';
import { MonitorIcon, MoonIcon, SunIcon } from './icons';

/**
 * 主题切换按钮
 *
 * @param props.lang - 当前 UI 语言
 * @param props.variant - 外观：icon 为无背景的线性图标按钮（窄栏/折叠窄条），
 *   badge 为带主题名称的胶囊按钮（右栏底部）
 * @returns 当前主题对应的切换按钮
 */
export default function ThemeButton({ lang, variant = 'badge' }: {
  lang: UiLanguage;
  variant?: 'icon' | 'badge';
}) {
  const { theme, toggleTheme } = useTheme();
  const ThemeIcon = theme === 'light' ? SunIcon : theme === 'dark' ? MoonIcon : MonitorIcon;
  const label = t(lang, `theme_${theme}`);
  const title = `${t(lang, 'theme')}: ${label}`;
  const isIcon = variant === 'icon';

  return (
    <button
      onClick={toggleTheme}
      title={title}
      aria-label={title}
      className={isIcon
        ? 'w-8 h-8 shrink-0 flex items-center justify-center rounded-lg text-content-secondary hover:bg-surface-hover hover:text-primary focus-visible:ring-2 focus-visible:ring-primary transition-colors cursor-pointer'
        : 'pill-badge w-full flex items-center justify-center gap-2 text-xs text-content-secondary hover:text-content-primary rounded-lg px-2 py-2 transition-colors cursor-pointer'}
      style={isIcon ? undefined : { borderColor: 'var(--border-medium)' }}
    >
      <ThemeIcon className={isIcon ? 'w-[15px] h-[15px]' : 'w-3.5 h-3.5'} />
      {!isIcon && <span className="text-[11px] font-medium">{label}</span>}
    </button>
  );
}
