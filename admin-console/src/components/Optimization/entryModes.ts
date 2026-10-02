import type { EntryEnvironmentMode } from '../../api/adminApi';

/** The entry-environment modes, shared by the user rows, the brand rows and the
 *  Brands page so the three offer the same choices under the same names. */
export const ENTRY_MODES: EntryEnvironmentMode[] = ['default', 'ab-bundles', 'ab-targets'];

/** Not a mode: the choice that DELETES a brand's row, so the brand inherits again. */
export const INHERIT = 'inherit' as const;

export function entryModeLabelKey(m: EntryEnvironmentMode): string {
  return m === 'default' ? 'optimization.tenantEnv.modeDefault'
    : m === 'ab-bundles' ? 'optimization.tenantEnv.modeAbBundles'
    : 'optimization.tenantEnv.modeAbTargets';
}
