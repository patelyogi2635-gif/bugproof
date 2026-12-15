import type { ReactNode } from "react";
import { BrowserRouter, Link, Navigate, NavLink, Route, Routes } from "react-router";
import { LOGIN_URL } from "./api/client";
import { Finding } from "./pages/Finding";
import { Home } from "./pages/Home";
import { RunDetail } from "./pages/RunDetail";
import { Runs } from "./pages/Runs";
import { SessionProvider, useSession } from "./session";

function RequireLogin({ children }: { children: ReactNode }) {
  const { me, loading } = useSession();
  if (loading) {
    return <p className="muted">Loading…</p>;
  }
  return me ? children : <Navigate to="/" replace />;
}

function Header() {
  const { me, logout } = useSession();
  return (
    <header className="top">
      <Link to="/" className="brand">
        BugProof
      </Link>
      <nav>
        {me ? (
          <>
            <NavLink to="/">New run</NavLink>
            <NavLink to="/runs">My runs</NavLink>
            <span className="muted">
              {me.login}
              {me.is_admin ? " (admin)" : ""}
            </span>
            <button className="link" onClick={() => void logout()}>
              Log out
            </button>
          </>
        ) : (
          <a href={LOGIN_URL}>Log in</a>
        )}
      </nav>
    </header>
  );
}

export function App() {
  return (
    <SessionProvider>
      <BrowserRouter>
        <Header />
        <main>
          <Routes>
            <Route path="/" element={<Home />} />
            <Route
              path="/runs"
              element={
                <RequireLogin>
                  <Runs />
                </RequireLogin>
              }
            />
            <Route
              path="/runs/:runId"
              element={
                <RequireLogin>
                  <RunDetail />
                </RequireLogin>
              }
            />
            <Route
              path="/runs/:runId/findings/:seq"
              element={
                <RequireLogin>
                  <Finding />
                </RequireLogin>
              }
            />
            <Route path="*" element={<p className="muted">Page not found.</p>} />
          </Routes>
        </main>
        <footer className="muted">
          Confirmed means a failing test proved it. Everything else is a suggestion.
        </footer>
      </BrowserRouter>
    </SessionProvider>
  );
}
