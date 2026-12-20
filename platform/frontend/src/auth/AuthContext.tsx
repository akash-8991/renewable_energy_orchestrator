import React, { createContext, useContext, useEffect, useState } from "react";
import { getToken, login as apiLogin, me, setToken } from "../api/client";

interface AuthState {
  isAuthenticated: boolean;
  loading: boolean;
  displayName: string | null;
  roles: string[];
  permissions: string[];
  isPlatformAdmin: boolean;
  login: (tenantSlug: string, email: string, password: string) => Promise<void>;
  logout: () => void;
  hasPermission: (p: string) => boolean;
}

function isPlatformAdminRole(r: string): boolean {
  if (!r) return false;
  const norm = r.toLowerCase().trim().replace(/[\s-]+/g, "_");
  return norm === "platform_admin" || norm === "superuser";
}

const AuthContext = createContext<AuthState | null>(null);

export function AuthProvider({ children }: { children: React.ReactNode }) {
  const [loading, setLoading] = useState(true);
  const [isAuthenticated, setIsAuthenticated] = useState(false);
  const [displayName, setDisplayName] = useState<string | null>(null);
  const [roles, setRoles] = useState<string[]>([]);
  const [permissions, setPermissions] = useState<string[]>([]);

  useEffect(() => {
    const token = getToken();
    if (!token) {
      setLoading(false);
      return;
    }
    me()
      .then((data) => {
        setIsAuthenticated(true);
        setRoles(data.roles || []);
        setPermissions(data.permissions || []);
        setDisplayName(data.display_name || data.email || data.user_id);
      })
      .catch(() => setToken(null))
      .finally(() => setLoading(false));
  }, []);

  async function login(tenantSlug: string, email: string, password: string) {
    const data = await apiLogin(tenantSlug, email, password);
    setToken(data.access_token);
    setIsAuthenticated(true);
    setRoles(data.roles);
    setDisplayName(data.display_name);
    const profile = await me();
    setPermissions(profile.permissions || []);
  }

  function logout() {
    setToken(null);
    setIsAuthenticated(false);
    setRoles([]);
    setPermissions([]);
    setDisplayName(null);
  }

  const isPlatformAdmin = roles.some(isPlatformAdminRole);

  function hasPermission(p: string) {
    if (isPlatformAdmin) return true;
    return permissions.includes(p);
  }

  return (
    <AuthContext.Provider value={{ isAuthenticated, loading, displayName, roles, permissions, isPlatformAdmin, login, logout, hasPermission }}>
      {children}
    </AuthContext.Provider>
  );
}

export function useAuth(): AuthState {
  const ctx = useContext(AuthContext);
  if (!ctx) throw new Error("useAuth must be used within AuthProvider");
  return ctx;
}
