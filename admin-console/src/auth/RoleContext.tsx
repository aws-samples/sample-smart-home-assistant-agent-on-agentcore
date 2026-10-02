/**
 * The signed-in caller's console role (roles.ts), for any page that narrows what it
 * offers by role. App resolves it once from the idToken and provides it around the
 * console; the default is "none", which no rendered page ever sees, because App shows
 * the access-denied page instead of the console for that role.
 */
import { createContext, useContext } from 'react';
import { AdminRole, NO_ROLE } from './roles';

const RoleContext = createContext<AdminRole>(NO_ROLE);

export const RoleProvider = RoleContext.Provider;

export const useRole = (): AdminRole => useContext(RoleContext);
