import { useCallback, useEffect, useState } from 'react';
import { BrandInfo, CatalogDevice, getBrandsAndCatalog } from '../../api/adminApi';

/**
 * The brand registry, for scope pickers and the Brands page.
 *
 * A failure is returned rather than thrown: a page that offers brand scopes still
 * works at the platform and user layers without them, and the caller decides whether
 * the missing list is worth an alert (the Brands page) or not (a scope picker).
 *
 * `deviceCatalog` rides on the same GET /brands, for the Devices tab: it is the
 * list a brand's `deviceIds` picks from.
 */
export function useBrands() {
  const [brands, setBrands] = useState<BrandInfo[]>([]);
  const [deviceCatalog, setDeviceCatalog] = useState<CatalogDevice[]>([]);
  const [error, setError] = useState('');
  const [loading, setLoading] = useState(true);

  const reload = useCallback(async () => {
    setLoading(true);
    try {
      const data = await getBrandsAndCatalog();
      setBrands(data.brands);
      setDeviceCatalog(data.deviceCatalog);
      setError('');
    } catch (err: any) {
      setError(err?.message || String(err));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => { void reload(); }, [reload]);

  return { brands, deviceCatalog, error, loading, reload };
}
