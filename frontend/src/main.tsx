import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { App } from "./App";
import { ErrorBoundary } from "./components/ErrorBoundary";
import "./styles/fonts.css";
import "./index.css";
import "./styles/workbench-refinements.css";
import "./styles/approved-workbench.css";
import "./styles/approved-workbench-adapters.css";
import "./styles/krim-dialogs.css";
createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <ErrorBoundary title="工作台发生异常">
      <App />
    </ErrorBoundary>
  </StrictMode>,
);
