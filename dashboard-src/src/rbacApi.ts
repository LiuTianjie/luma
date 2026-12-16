import { apiGet, apiPost } from "./apiClient.ts";
import type { Principal, Role } from "./lib/rbac";

export type RbacUserStatus = "active" | "disabled";

export type RbacUser = {
  id: string;
  username: string;
  displayName: string;
  email: string;
  role: Role;
  appScopes: string[];
  status: RbacUserStatus;
  builtin: boolean;
  passkeyCount: number;
  sessionCount: number;
  tokenCount: number;
  createdAt: number;
  updatedAt: number;
};

export type RbacTokenKind = "user" | "service";
export type RbacTokenStatus = "active" | "expired" | "revoked";

export type RbacApiToken = {
  id: string;
  name: string;
  tokenPrefix: string;
  userId: string;
  username: string;
  kind: RbacTokenKind;
  role: Role;
  appScopes: string[];
  permissions: string[];
  status: RbacTokenStatus;
  expiresAt: number | null;
  lastUsedAt: number | null;
  revokedAt: number | null;
  createdBy: string;
  createdAt: number;
};

export type RbacInviteEnrollment = {
  url: string;
  token: string;
  expiresAt: number;
  userId: string;
  username: string;
};

export type CreateRbacUserInput = {
  username: string;
  displayName?: string;
  email?: string;
  role: Role;
  appScopes?: string[];
};

export type UpdateRbacUserInput = {
  displayName?: string;
  email?: string;
  role?: Role;
  appScopes?: string[];
  status?: RbacUserStatus;
};

export type CreateRbacTokenInput = {
  name: string;
  userId?: string;
  kind?: RbacTokenKind;
  role?: Role;
  appScopes?: string[];
  permissions?: string[];
  expiresInDays?: number | null;
};

export const fetchCurrentPrincipal = (token: string, signal?: AbortSignal) =>
  apiGet<{ principal: Principal }>("/v1/rbac/me", token, signal);

export const listRbacUsers = (token: string, signal?: AbortSignal) =>
  apiGet<{ users: RbacUser[] }>("/v1/rbac/users", token, signal);

export const createRbacUser = (token: string, body: CreateRbacUserInput) =>
  apiPost<{ user: RbacUser }>("/v1/rbac/users", token, body);

export const updateRbacUser = (token: string, id: string, body: UpdateRbacUserInput) =>
  apiPost<{ user: RbacUser }>(`/v1/rbac/users/${encodeURIComponent(id)}`, token, body);

export const inviteRbacUser = (token: string, id: string, body?: { name?: string }) =>
  apiPost<{ enrollment: RbacInviteEnrollment }>(`/v1/rbac/users/${encodeURIComponent(id)}/invite`, token, body ?? {});

export const disableRbacUser = (token: string, id: string) =>
  apiPost<{ user: RbacUser }>(`/v1/rbac/users/${encodeURIComponent(id)}/disable`, token, {});

export const enableRbacUser = (token: string, id: string) =>
  apiPost<{ user: RbacUser }>(`/v1/rbac/users/${encodeURIComponent(id)}/enable`, token, {});

export const listRbacTokens = (token: string, signal?: AbortSignal) =>
  apiGet<{ tokens: RbacApiToken[] }>("/v1/rbac/tokens", token, signal);

export const createRbacToken = (token: string, body: CreateRbacTokenInput) =>
  apiPost<{ token: string; record: RbacApiToken }>("/v1/rbac/tokens", token, body);

export const revokeRbacToken = (token: string, id: string) =>
  apiPost<{ revoked: boolean; id: string }>(`/v1/rbac/tokens/${encodeURIComponent(id)}/revoke`, token, {});
