import { Component, StrictMode, type ReactNode } from "react";
import { createRoot } from "react-dom/client";
import App from "./App";
import { installBubbleDismissal } from "./lib/tips";
import { migrateLegacyPreferences, windowStorage } from "./state/preferences";
import "./styles/theme.css";

class Boundary extends Component<{ children: ReactNode }, { error: Error | null }> {
  override state: { error: Error | null } = { error: null };

  static getDerivedStateFromError(error: Error): { error: Error } {
    return { error };
  }

  override componentDidCatch(error: Error): void {
    console.error("UI failure:", error);
  }

  override render() {
    if (!this.state.error) return this.props.children;
    return (
      <div className="shell">
        <div className="stage" style={{ gridColumn: "1 / -1" }}>
          <div className="empty-state">
            <b>interface fault</b>
            The interface hit an unexpected error: {this.state.error.message}. The backend
            is unaffected — reload the window (Ctrl+R) to bring the interface back.
          </div>
        </div>
      </div>
    );
  }
}

const container = document.getElementById("root");
if (!container) throw new Error("missing #root element");

// Before the first read of any preference, and therefore before the first render: the WebView
// profile arrived with the old key names still in it (ADR-090), and `App` reads them on mount.
// Printed rather than left silent — a preference that changed its own name is a change the person
// should be able to find, and the console is the only log this half of the app has.
const renamedPreferences = migrateLegacyPreferences(windowStorage());
if (renamedPreferences.length) {
  console.log(`maximus: window preferences renamed: ${renamedPreferences.join(", ")}`);
}

// Document-level, and before the first render: the listeners read where a press landed rather than
// belonging to any control, so there is no call site that could forget them.
installBubbleDismissal();

createRoot(container).render(
  <StrictMode>
    <Boundary>
      <App />
    </Boundary>
  </StrictMode>,
);
