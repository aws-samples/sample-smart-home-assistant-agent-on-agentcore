import React from 'react';
import Badge from '@cloudscape-design/components/badge';
import { BrandInfo } from '../../api/adminApi';
import { useI18n } from '../../i18n';

/**
 * A user's brand, in a table cell.
 *
 * "Unbound" is shown as a state of its own rather than as a blank: an unbound user's
 * token carries no `brand` claim, so they get the platform layer only — no brand
 * persona, grants or skills — and that is worth seeing at a glance. `undefined`
 * (a backend that does not report brands) renders as a dash, not as "unbound".
 */
export const BrandBadge: React.FC<{ brand?: string; brands: BrandInfo[] }> = ({ brand, brands }) => {
  const { t } = useI18n();
  if (brand === undefined) return <>-</>;
  if (!brand) return <Badge color="grey">{t('brands.unbound')}</Badge>;
  const info = brands.find((b) => b.id === brand);
  return (
    <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }} title={brand}>
      <span
        aria-hidden
        style={{
          width: 10, height: 10, borderRadius: '50%', display: 'inline-block',
          background: info?.color || '#8d99a8',
        }}
      />
      {info?.displayName || brand}
    </span>
  );
};

export default BrandBadge;
