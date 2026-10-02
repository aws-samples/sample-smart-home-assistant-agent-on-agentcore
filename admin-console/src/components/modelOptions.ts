import type { CatalogModel } from '../api/adminApi';

/**
 * The model picker's options, shared by the Models page and the Brands page so the
 * two cannot disagree on how a model is labelled or what an unknown id looks like.
 */

export interface ModelOption {
  value: string;
  label: string;
  description?: string;
}

export type ModelOptionEntry = ModelOption | { label: string; options: ModelOption[] };

/** Catalog entries as Cloudscape option groups, one group per provider.
 *
 *  The endpoint is on the label rather than hidden, because it is the field that
 *  decides which code path a turn takes and it is the first thing to check when
 *  a model misbehaves. The model id is in the description for the same reason:
 *  the label is a best-effort display string for Mantle models, the id is what
 *  the docs and the logs use. */
export function catalogOptions(
  catalog: CatalogModel[],
  predicate: (m: CatalogModel) => boolean,
  emptyLabel: string,
  deprecatedLabel: string,
): ModelOptionEntry[] {
  const byProvider = new Map<string, CatalogModel[]>();
  for (const m of catalog) {
    if (!predicate(m)) continue;
    const list = byProvider.get(m.provider) ?? [];
    list.push(m);
    byProvider.set(m.provider, list);
  }
  return [
    { value: '', label: emptyLabel },
    ...[...byProvider.entries()].map(([provider, models]) => ({
      label: provider,
      options: models.map((m) => ({
        value: m.id,
        label: m.deprecated ? `${m.label} (${deprecatedLabel})` : m.label,
        description: `${m.id} · ${m.endpoint}`,
      })),
    })),
  ];
}

/** The selected option for a stored id.
 *
 *  Falls back to a synthetic option rather than to the first entry, so a model
 *  the catalog no longer offers is shown as itself with a warning instead of
 *  silently reading as "Not set" — which would invite an admin to save and
 *  thereby wipe a working configuration. */
export function findCatalogOption(
  opts: ModelOptionEntry[],
  value: string,
  notInCatalogLabel: string,
): ModelOption {
  if (!value) return opts[0] as ModelOption;
  for (const entry of opts) {
    if ('options' in entry) {
      const hit = entry.options.find((o) => o.value === value);
      if (hit) return hit;
    } else if (entry.value === value) {
      return entry;
    }
  }
  return { value, label: `${value} (${notInCatalogLabel})`, description: value };
}

/** The endpoint serving a model id, or "" when the catalog does not know it. The
 *  API treats "" as unset and the agent resolves the endpoint itself. */
export function endpointFor(catalog: CatalogModel[], modelId: string): string {
  return catalog.find((m) => m.id === modelId)?.endpoint ?? '';
}
