import React, { createContext, useContext, useState, useCallback, useMemo } from 'react';
import en from './locales/en';
import zh from './locales/zh';

type Language = 'en' | 'zh';

const STORAGE_KEY = 'smarthome-language';

const locales: Record<Language, Record<string, string>> = { en, zh };

function getInitialLanguage(): Language {
  try {
    const stored = localStorage.getItem(STORAGE_KEY);
    if (stored === 'en' || stored === 'zh') return stored;
  } catch { /* ignore */ }
  return 'en';
}

// `{{name}}` placeholders are substituted rather than having callers concatenate
// around a translated fragment. Word order differs between the locales — "expire
// in 5 min" against "5 分钟后撤销" — so a string built by concatenation can only
// be right in one of them. The older `{name}` form is substituted too: most
// strings use it with a caller-side `.replace`, and a string in that form passed
// `params` here used to reach the screen with the braces still in it.
function fill(language: Language, key: string, params?: Record<string, string | number>): string {
  const template = locales[language][key] ?? locales.en[key] ?? key;
  if (!params) return template;
  return Object.entries(params).reduce(
    (out, [name, value]) => out
      .split(`{{${name}}}`).join(String(value))
      .split(`{${name}}`).join(String(value)),
    template,
  );
}

/** `t` for code that runs outside React, such as an Error the API layer throws, in
 *  the language the console is showing: the provider keeps the choice in
 *  localStorage, so reading it there gives the same answer the hook would. */
export function translate(key: string, params?: Record<string, string | number>): string {
  return fill(getInitialLanguage(), key, params);
}

interface I18nContextValue {
  language: Language;
  setLanguage: (lang: Language) => void;
  t: (key: string, params?: Record<string, string | number>) => string;
}

const I18nContext = createContext<I18nContextValue>({
  language: 'en',
  setLanguage: () => {},
  t: (key) => key,
});

export const I18nProvider: React.FC<{ children: React.ReactNode }> = ({ children }) => {
  const [language, setLanguageState] = useState<Language>(getInitialLanguage);

  const setLanguage = useCallback((lang: Language) => {
    setLanguageState(lang);
    try { localStorage.setItem(STORAGE_KEY, lang); } catch { /* ignore */ }
  }, []);

  const t = useCallback(
    (key: string, params?: Record<string, string | number>): string => fill(language, key, params),
    [language],
  );

  const value = useMemo(() => ({ language, setLanguage, t }), [language, setLanguage, t]);

  return <I18nContext.Provider value={value}>{children}</I18nContext.Provider>;
};

export const useI18n = () => useContext(I18nContext);
