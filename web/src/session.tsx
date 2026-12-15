import { createContext, useCallback, useContext, useEffect, useMemo, useState, type ReactNode } from "react";
import { api, isApiError, setCsrfToken, type Me } from "./api/client";

type Session = {
  me: Me | null;
  loading: boolean;
  logout: () => Promise<void>;
};

const SessionContext = createContext<Session>({ me: null, loading: true, logout: async () => undefined });

export function SessionProvider({ children }: { children: ReactNode }) {
  const [me, setMe] = useState<Me | null>(null);
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    let cancelled = false;
    api
      .me()
      .then((value) => {
        if (!cancelled) {
          setCsrfToken(value.csrf_token);
          setMe(value);
        }
      })
      .catch((error: unknown) => {
        if (!cancelled && !(isApiError(error) && error.status === 401)) {
          console.warn("session check failed");
        }
      })
      .finally(() => {
        if (!cancelled) {
          setLoading(false);
        }
      });
    return () => {
      cancelled = true;
    };
  }, []);

  const logout = useCallback(async () => {
    try {
      await api.logout();
    } finally {
      setCsrfToken(null);
      setMe(null);
    }
  }, []);

  const value = useMemo(() => ({ me, loading, logout }), [me, loading, logout]);
  return <SessionContext.Provider value={value}>{children}</SessionContext.Provider>;
}

export function useSession(): Session {
  return useContext(SessionContext);
}
