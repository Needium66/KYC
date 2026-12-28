// KYC - Main Application Entry Point
// Firebase + React Frontend
import { useState, useEffect } from "react";
import { initializeApp } from "firebase/app";
import { getAuth, onAuthStateChanged } from "firebase/auth";
import { getFirestore } from "firebase/firestore";
import { getStorage } from "firebase/storage";

import AuthGate from "./components/AuthGate";
import Dashboard from "./components/Dashboard";
import KYCWizard from "./components/KYCWizard";
import AIAgentChat from "./components/AIAgentChat";
import VerificationStatus from "./components/VerificationStatus";
import ComplianceDashboard from "./components/ComplianceDashboard";

// Firebase config — replace with your Firebase project values
const firebaseConfig = {
  apiKey: process.env.REACT_APP_FIREBASE_API_KEY,
  authDomain: process.env.REACT_APP_FIREBASE_AUTH_DOMAIN,
  projectId: process.env.REACT_APP_FIREBASE_PROJECT_ID,
  storageBucket: process.env.REACT_APP_FIREBASE_STORAGE_BUCKET,
  messagingSenderId: process.env.REACT_APP_FIREBASE_MESSAGING_SENDER_ID,
  appId: process.env.REACT_APP_FIREBASE_APP_ID,
};

const app = initializeApp(firebaseConfig);
export const auth = getAuth(app);
export const db = getFirestore(app);
export const storage = getStorage(app);

export default function App() {
  const [user, setUser] = useState(null);
  const [loading, setLoading] = useState(true);
  const [activeView, setActiveView] = useState("dashboard");

  useEffect(() => {
    const unsub = onAuthStateChanged(auth, (u) => {
      setUser(u);
      setLoading(false);
    });
    return unsub;
  }, []);

  if (loading) return <SplashScreen />;
  if (!user) return <AuthGate />;

  return (
    <div className="app-root">
      <Sidebar activeView={activeView} setActiveView={setActiveView} user={user} />
      <main className="main-content">
        {activeView === "dashboard" && <Dashboard user={user} />}
        {activeView === "kyc-wizard" && <KYCWizard user={user} />}
        {activeView === "ai-agent" && <AIAgentChat user={user} />}
        {activeView === "verification" && <VerificationStatus user={user} />}
        {activeView === "compliance" && <ComplianceDashboard user={user} />}
      </main>
    </div>
  );
}

function SplashScreen() {
  return (
    <div className="splash">
      <div className="splash-logo">
        <span className="logo-jp">JP</span>
        <span className="logo-dimon">Dimon</span>
        <span className="logo-kyc">KYC</span>
      </div>
      <div className="splash-spinner" />
    </div>
  );
}

function Sidebar({ activeView, setActiveView, user }) {
  const navItems = [
    { id: "dashboard", icon: "⬛", label: "Dashboard" },
    { id: "kyc-wizard", icon: "🔷", label: "KYC Wizard" },
    { id: "ai-agent", icon: "🤖", label: "AI Agent" },
    { id: "verification", icon: "✅", label: "Verifications" },
    { id: "compliance", icon: "📋", label: "Compliance" },
  ];

  return (
    <aside className="sidebar">
      <div className="sidebar-logo">
        <span>JP<strong>Dimon</strong>KYC</span>
      </div>
      <nav>
        {navItems.map((item) => (
          <button
            key={item.id}
            className={`nav-item ${activeView === item.id ? "active" : ""}`}
            onClick={() => setActiveView(item.id)}
          >
            <span className="nav-icon">{item.icon}</span>
            <span className="nav-label">{item.label}</span>
          </button>
        ))}
      </nav>
      <div className="sidebar-user">
        <div className="user-avatar">{user.email?.[0]?.toUpperCase()}</div>
        <span className="user-email">{user.email}</span>
      </div>
    </aside>
  );
}