/**
 * @fileoverview 主题切换按钮
 *
 * 左栏窄栏、右栏折叠窄条与右栏顶部共用同一套三态循环
 * （浅色 → 深色 → 跟随系统），统一为无背景的线性图标按钮。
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
 * @returns 当前主题对应的图标切换按钮
 */
export default function ThemeButton({ lang }: { lang: UiLanguage }) {
  const { theme, toggleTheme } = useTheme();
  const ThemeIcon = theme === 'light' ? SunIcon : theme === 'dark' ? MoonIcon : MonitorIcon;
  const label = t(lang, `theme_${theme}`);
  const title = `${t(lang, 'theme')}: ${label}`;

  return (
    <button
      onClick={toggleTheme}
      title={title}
      aria-label={title}
      className="w-8 h-8 shrink-0 flex items-center justify-center rounded-lg text-content-secondary hover:bg-surface-hover hover:text-primary focus-visible:ring-2 focus-visible:ring-primary transition-colors cursor-pointer"
    >
      <ThemeIcon className="w-[15px] h-[15px]" />
    </button>
  );
}
