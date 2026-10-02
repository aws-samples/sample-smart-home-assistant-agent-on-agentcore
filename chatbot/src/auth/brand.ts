/**
 * The brand this page signs in as (see brandConfig.ts for the rules).
 *
 * Resolved once per page load: CognitoAuth.ts builds its user pool on the
 * current brand's app client, so it must not change under a running session.
 * Never sent to the backend, which reads the brand from the verified token.
 */
import { getConfig } from '../config';
import { Brand, BRAND_STORAGE_KEY, normalizeBrands, resolveBrand } from './brandConfig';

export type { Brand } from './brandConfig';

let resolved: Brand | null = null;

export function brands(): Brand[] {
  const config = getConfig();
  return normalizeBrands(config.brands, config.cognitoClientId);
}

function storedBrandId(): string | null {
  try { return localStorage.getItem(BRAND_STORAGE_KEY); } catch { return null; }
}

function persistBrandId(id: string): void {
  try { localStorage.setItem(BRAND_STORAGE_KEY, id); } catch { /* ignore */ }
}

export function currentBrand(): Brand {
  if (resolved) return resolved;
  const { brand, persist } = resolveBrand(brands(), window.location.search, storedBrandId());
  if (persist) persistBrandId(persist);
  resolved = brand;
  return brand;
}

/**
 * Switches to the brand a managed-login redirect was started for, before its
 * tokens are stored under that brand's app client. Unknown ids are refused.
 */
export function setCurrentBrand(id: string): Brand | null {
  const brand = brands().find((b) => b.id === id);
  if (!brand) return null;
  persistBrandId(brand.id);
  resolved = brand;
  return brand;
}
