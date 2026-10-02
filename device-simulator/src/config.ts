/**
 * One sign-in brand, as the deploy scripts write it. All brands share the
 * platform user pool; each signs in through its own app client. Read through
 * auth/brand.ts, which validates the entries and falls back to a single
 * password brand on `cognitoClientId` when the list is absent or empty.
 */
export interface BrandConfig {
  id: string;
  displayName: string;
  clientId: string;
  login: 'password' | 'oidc';
  idpName?: string;
  color?: string;
}

interface AppConfig {
  iotEndpoint: string;
  region: string;
  cognitoIdentityPoolId: string;
  cognitoUserPoolId: string;
  cognitoClientId: string;
  // Platform pool's managed-login domain (bare host), used by `oidc` brands.
  cognitoDomain?: string;
  brands?: BrandConfig[];
}

export function getConfig(): AppConfig {
  return (window as any).__CONFIG__ || {
    iotEndpoint: 'localhost',
    region: 'us-east-1',
    cognitoIdentityPoolId: '',
    cognitoUserPoolId: '',
    cognitoClientId: '',
  };
}
