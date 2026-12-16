import { createContext, useContext, type ReactNode } from "react";
import { LEGACY_OWNER_PRINCIPAL, resolvePrincipal, type Principal } from "./rbac";

const PrincipalContext = createContext<Principal>(LEGACY_OWNER_PRINCIPAL);

export function PrincipalProvider({
  principal,
  children,
}: {
  principal: Principal | null | undefined;
  children: ReactNode;
}) {
  return (
    <PrincipalContext.Provider value={resolvePrincipal(principal)}>
      {children}
    </PrincipalContext.Provider>
  );
}

export function usePrincipal(): Principal {
  return useContext(PrincipalContext);
}
