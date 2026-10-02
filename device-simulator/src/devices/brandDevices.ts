/**
 * The devices this page renders: the signed-in brand's part of the catalog.
 *
 * Each brand sells a subset of the one catalog (`deviceIds` on its registry row,
 * published into config.js by scripts/setup-brands.py), and the device Lambdas
 * serve, query and command only that subset. Rendering more would show the user
 * controls for devices the agent cannot see, and an agent command could never
 * reach them, so the page draws exactly what the Lambdas serve: the whole
 * catalog when the brand lists none, nothing when it lists `[]`, catalog order
 * either way.
 *
 * Dependency-free so `node --test` can load it.
 */
import type { Brand } from '../auth/brandConfig';

export function devicesForBrand<T extends { deviceId: string }>(
  devices: readonly T[],
  brand: Pick<Brand, 'deviceIds'>,
): T[] {
  if (brand.deviceIds === undefined) return [...devices];
  const allowed = new Set(brand.deviceIds);
  return devices.filter((d) => allowed.has(d.deviceId));
}
