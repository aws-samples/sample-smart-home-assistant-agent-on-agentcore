import { useCallback, useEffect, useState } from 'react';
import { BrandInfo, listBrands } from '../../api/adminApi';

/**
 * The brand registry, for scope pickers and the Brands page.
 *
 * A failure is returned rather than thrown: a page that offers brand scopes still
 * works at the platform and user layers without them, and the caller decides whether
 * the missing list is worth an alert (the Brands page) or not (a scope picker).
 */
export function useBrands() {
  const [brands, setBrands] = useState<BrandInfo[]>([]);
  const [error, setError] = useState('');
  const [loading, setLoading] = useState(true);

  const reload = useCallback(async () => {
    setLoading(true);
    try {
      setBrands(await listBrands());
      setError('');
    } catch (err: any) {
      setError(err?.message || String(err));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => { void reload(); }, [reload]);

  return { brands, error, loading, reload };
}
